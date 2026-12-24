from contextlib import ExitStack
from copy import deepcopy
from os import path
from unittest.mock import patch

import pytest

from sc_crawler.inspector import (
    _ACCELERATOR_MANUFACTURERS,
    _server_framework_meta,
    _server_framework_path,
    _server_subtasks,
    _standardize_gpu_count,
    _standardize_gpu_model,
    inspect_server_benchmarks,
    inspect_update_server_dict,
    inspector_task_images,
)
from sc_crawler.table_bases import ServerBase
from sc_crawler.table_fields import CpuAllocation, CpuArchitecture, Status, StorageType

_INSPECTOR_LOOKUPS = (
    "_server_dmidecode_section",
    "_server_dmidecode_sections",
    "_server_lscpu",
    "_server_lshw",
    "_server_lstopo",
    "_server_lsblk",
    "_server_lsblk_discard",
    "_server_lsblk_topo",
    "_server_nvidiasmi",
    "_server_virtualization",
    "_server_stressngfull",
)


def _patch_missing_inspector_lookups(stack, **overrides):
    for name in _INSPECTOR_LOOKUPS:
        if name in overrides:
            stack.enter_context(
                patch(f"sc_crawler.inspector.{name}", return_value=overrides[name])
            )
        else:
            stack.enter_context(
                patch(
                    f"sc_crawler.inspector.{name}",
                    side_effect=FileNotFoundError(name),
                )
            )
    stack.enter_context(
        patch("sc_crawler.inspector._get_server_framework_run_ids", return_value=[])
    )


def test_standardize_gpu_count_from_aws_gpu_memory():
    """AWS g6f / gr6f report no GPU count, only the L4 slice memory."""
    assert _standardize_gpu_count("L4", 0, 5722) == pytest.approx(0.25)
    assert _standardize_gpu_count("L4", 0, 22888) == pytest.approx(1)
    # other models without a count stay untouched
    assert _standardize_gpu_count("A100", 0, 40960) == 0


def test_standardize_gpu_count_from_gcp_description():
    """GCP machineTypes report count=1 for G4 vGPU slices, fraction is in description."""
    assert (
        _standardize_gpu_count(
            gpu_count=1,
            description="Graphics Optimized: 1/8 NVIDIA RTX PRO 6000 GPU, 6 vCPUs, 22GB RAM",
        )
        == 0.125
    )
    assert (
        _standardize_gpu_count(
            gpu_count=4,
            description="Accelerator Optimized: 4 NVIDIA GB300 GPU, 144 vCPUs, 960GB RAM",
        )
        == 4
    )
    # TPU machines and vendor descriptions without GPUs keep the API count
    assert (
        _standardize_gpu_count(
            gpu_count=1, description="24 vCPUs, 48 GB RAM, 1 Google TPUs"
        )
        == 1
    )
    assert _standardize_gpu_count(gpu_count=2, description="g2 family (8 vCPUs)") == 2


def _z4d_server():
    storage_size = round(24 * 3500 * 1024**3 / 1000**3)
    return {
        "vendor_id": "gcp",
        "server_id": "z4d-highmem-192-highlssd",
        "name": "z4d-highmem-192-highlssd",
        "api_reference": "z4d-highmem-192-highlssd",
        "display_name": "z4d-highmem-192-highlssd",
        "description": "Storage Optimized",
        "vcpus": 192,
        "cpu_allocation": CpuAllocation.DEDICATED,
        "cpu_architecture": CpuArchitecture.X86_64,
        "memory_amount": 1548288,
        "storage_size": storage_size,
        "storage_type": StorageType.NVME_SSD,
        "storages": [{"size": storage_size, "storage_type": StorageType.NVME_SSD}],
    }


def test_gcp_keeps_api_storage_when_inspector_has_no_sample():
    expected = _z4d_server()
    with ExitStack() as stack:
        _patch_missing_inspector_lookups(stack)
        updated = inspect_update_server_dict(_z4d_server())

    assert updated["memory_amount"] == expected["memory_amount"]
    assert updated["storage_size"] == expected["storage_size"]
    assert updated["storage_type"] == expected["storage_type"]
    assert updated["storages"] == expected["storages"]


def test_gcp_inspector_lsblk_still_overrides_api_storage():
    partition_gb = (3500 * 1024**3) // 1000**3
    lsblk = {
        "blockdevices": [
            {"name": "nvme0n1", "size": 10 * 1000**3},
            {"name": "nvme1n1", "size": 3500 * 1024**3},
        ]
    }
    with ExitStack() as stack:
        _patch_missing_inspector_lookups(stack, _server_lsblk=lsblk)
        updated = inspect_update_server_dict(_z4d_server())

    assert updated["storage_size"] == partition_gb
    assert updated["storage_type"] == StorageType.NVME_SSD
    assert len(updated["storages"]) == 1
    assert updated["storages"][0].size == partition_gb


@pytest.mark.parametrize(
    "boot_name, boot_model, local_names",
    [
        # the boot Persistent Disk is not always nvme0, e.g. on a3-highgpu-8g
        ("nvme1n1", "nvme_card-pd", ["nvme0n1", "nvme2n1"]),
        ("nvme0n1", "nvme_card-pd", ["nvme1n1", "nvme2n1"]),
        ("sda", "PersistentDisk", ["nvme0n1", "nvme1n1"]),
    ],
)
def test_gcp_inspector_lsblk_skips_boot_persistent_disk_by_model(
    boot_name, boot_model, local_names
):
    partition_gb = (375 * 1024**3) // 1000**3
    lsblk = {
        "blockdevices": [
            {"name": boot_name, "size": 128 * 1024**3, "model": boot_model},
            *(
                {"name": name, "size": 375 * 1024**3, "model": f"nvme_card{i}"}
                for i, name in enumerate(local_names)
            ),
        ]
    }
    with ExitStack() as stack:
        _patch_missing_inspector_lookups(stack, _server_lsblk=lsblk)
        updated = inspect_update_server_dict(_z4d_server())

    assert updated["storage_size"] == 2 * partition_gb
    assert [disk.size for disk in updated["storages"]] == [partition_gb] * 2


def _speeds(disk):
    return (
        disk.read_iops_max,
        disk.write_iops_max,
        disk.read_throughput_max,
        disk.write_throughput_max,
    )


def _z4d_server_with_speed():
    return {
        **_z4d_server(),
        "storage_read_iops_max": 15_600_000,
        "storage_write_iops_max": 12_288_000,
        "storage_read_throughput_max": 79_272,
        "storage_write_throughput_max": 60_398,
    }


def _local_ssd_lsblk(count):
    return {
        "blockdevices": [
            {"name": "nvme0n1", "size": 10 * 1000**3, "model": "nvme_card-pd"},
            *(
                {"name": f"nvme{i}n1", "size": 3500 * 1024**3, "model": "nvme_card"}
                for i in range(1, count + 1)
            ),
        ]
    }


def test_gcp_inspected_disks_more_than_vendor_share_the_totals():
    # inspector sees twice the vendor capacity: shares still add up to the total
    with ExitStack() as stack:
        _patch_missing_inspector_lookups(stack, _server_lsblk=_local_ssd_lsblk(48))
        updated = inspect_update_server_dict(_z4d_server_with_speed())

    assert len(updated["storages"]) == 48
    assert sum(d.read_iops_max for d in updated["storages"]) == pytest.approx(
        15_600_000, abs=48
    )


@pytest.mark.parametrize("count", [24, 1])
def test_gcp_inspected_disks_share_the_vendor_speed_totals(count):
    with ExitStack() as stack:
        _patch_missing_inspector_lookups(stack, _server_lsblk=_local_ssd_lsblk(count))
        updated = inspect_update_server_dict(_z4d_server_with_speed())

    assert len(updated["storages"]) == count
    # each disk gets its size share of the vendor total (24 partitions), also
    # when the inspector sees fewer disks; exact split when all disks are seen
    share = (
        1 / 24
        if count == 24
        else ((3500 * 1024**3) // 1000**3) / round(24 * 3500 * 1024**3 / 1000**3)
    )
    for disk in updated["storages"]:
        assert _speeds(disk) == (
            round(15_600_000 * share),
            round(12_288_000 * share),
            round(79_272 * share),
            round(60_398 * share),
        )
    assert _speeds(updated["storages"][0])[0] == pytest.approx(650_000, rel=0.001)
    if count == 24:
        assert _speeds(updated["storages"][0])[0] == 650_000
    # the server totals stay the vendor-published ones
    assert updated["storage_read_iops_max"] == 15_600_000


def test_gcp_inspected_disks_without_vendor_speed_stay_empty():
    with ExitStack() as stack:
        _patch_missing_inspector_lookups(stack, _server_lsblk=_local_ssd_lsblk(2))
        updated = inspect_update_server_dict(_z4d_server())

    assert [_speeds(d) for d in updated["storages"]] == [(None,) * 4] * 2


def test_gcp_vendor_storages_kept_without_inspector_sample():
    server = _z4d_server_with_speed()
    server["storages"] = [
        {
            **server["storages"][0],
            "read_iops_max": 15_600_000,
            "write_iops_max": 12_288_000,
            "read_throughput_max": 79_272,
            "write_throughput_max": 60_398,
        }
    ]
    expected = deepcopy(server["storages"])
    with ExitStack() as stack:
        _patch_missing_inspector_lookups(stack)
        updated = inspect_update_server_dict(server)

    # vendor entry untouched: speed of all partitions on the single entry
    assert updated["storages"] == expected


@pytest.mark.parametrize(
    ("vendor_id", "manufacturer", "max_speed", "cpu_speed"),
    [
        # default of QEMU
        ("upcloud", "QEMU", 2_000_000_000, None),
        ("gcp", "Google", 2_000_000_000, None),
        ("upcloud", "QEMU", 2_500_000_000, 2.5),
        ("vultr", "Advanced Micro Devices, Inc.", 2_000_000_000, 2),
    ],
)
def test_dmidecode_cpu_speed_skips_qemu_default(
    vendor_id, manufacturer, max_speed, cpu_speed
):
    cpu = {"Manufacturer": manufacturer, "Max Speed": max_speed}
    with ExitStack() as stack:
        _patch_missing_inspector_lookups(stack, _server_dmidecode_section=cpu)
        updated = inspect_update_server_dict(_z4d_server() | {"vendor_id": vendor_id})

    assert updated.get("cpu_speed") == cpu_speed


def test_missing_nvidia_smi_does_not_mark_server_as_gpu():
    with ExitStack() as stack:
        _patch_missing_inspector_lookups(stack)
        updated = inspect_update_server_dict(_z4d_server())

    assert updated.get("accelerator_type") is None


def _variant_server(tmp_path, monkeypatch, layout):
    """Create an inspector data tree for one server: {relpath: content}."""
    monkeypatch.setattr(
        "sc_crawler.inspector.inspector_data_path",
        lambda dir_name="data": str(tmp_path / dir_name),
    )
    base = tmp_path / "data" / "azure" / "Standard_D2ds_v5"
    for relpath, content in layout.items():
        file = base / relpath
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(content)
    return ServerBase(
        vendor_id="azure",
        server_id="Standard_D2ds_v5",
        name="Standard_D2ds_v5",
        api_reference="Standard_D2ds_v5",
        display_name="Standard_D2ds_v5",
        description="test",
        vcpus=2,
        memory_amount=8192,
        storage_size=0,
        status=Status.ACTIVE,
    )


def test_server_framework_path_prefers_variant_0(tmp_path, monkeypatch):
    server = _variant_server(
        tmp_path,
        monkeypatch,
        {
            "0/lscpu/stdout": "v0",
            "1/lscpu/stdout": "v1",
            "schedule/lscpu/meta.json": "{}",
        },
    )
    with open(_server_framework_path(server, "lscpu", "stdout")) as fp:
        assert fp.read() == "v0"


def test_server_framework_path_falls_back_to_other_variant(tmp_path, monkeypatch):
    """A benchmark that only ran on a newer hardware variant is still found."""
    server = _variant_server(
        tmp_path,
        monkeypatch,
        {
            "0/lscpu/stdout": "v0",
            "2/pgbench_postgres_ro_durable/stdout": "v2",
            "10/pgbench_postgres_ro_durable/stdout": "v10",
            "1/pgbench_postgres_ro_durable/stdout": "v1",
            "1/pgbench_postgres_ro_durable/meta.json": '{"exit_code": 0}',
            "schedule/pgbench_postgres_ro_durable/meta.json": '{"exit_code": 1}',
        },
    )
    framework = "pgbench_postgres_ro_durable"
    with open(_server_framework_path(server, framework, "stdout")) as fp:
        assert fp.read() == "v1"
    assert _server_framework_meta(server, framework) == {"exit_code": 0}


def test_server_framework_path_missing_framework(tmp_path, monkeypatch):
    """A framework no variant has resolves to a missing path under variant 0."""
    server = _variant_server(tmp_path, monkeypatch, {"1/lscpu/stdout": "v1"})
    missing = _server_framework_path(server, "geekbench", "stdout")
    assert not path.exists(missing)
    assert path.join("Standard_D2ds_v5", "0", "geekbench", "stdout") in str(missing)
    with pytest.raises(FileNotFoundError):
        _server_framework_meta(server, "geekbench")


def test_server_framework_path_skips_failed_or_unfinished_runs(tmp_path, monkeypatch):
    """An aborted run on one variant doesn't hide a successful run on another."""
    server = _variant_server(
        tmp_path,
        monkeypatch,
        {
            "0/pgbench_postgres_ro_durable/meta.json": '{"exit_code": 1}',
            "0/pgbench_postgres_ro_durable/stdout": "v0",
            "1/pgbench_postgres_ro_durable/meta.json": '{"exit_code": null}',
            "2/pgbench_postgres_ro_durable/meta.json": '{"exit_code": 0}',
            "2/pgbench_postgres_ro_durable/stdout": "v2",
        },
    )
    framework = "pgbench_postgres_ro_durable"
    with open(_server_framework_path(server, framework, "stdout")) as fp:
        assert fp.read() == "v2"
    assert _server_framework_meta(server, framework) == {"exit_code": 0}


def test_server_framework_path_keeps_failed_run_without_alternative(
    tmp_path, monkeypatch
):
    server = _variant_server(
        tmp_path,
        monkeypatch,
        {
            "1/geekbench/meta.json": '{"exit_code": 1}',
            "2/geekbench/meta.json": '{"exit_code": 2}',
        },
    )
    assert _server_framework_meta(server, "geekbench") == {"exit_code": 1}


@pytest.mark.parametrize(
    "raw,model,manufacturer",
    [
        ("INTEL ARRIA 10 GX 1150", "Arria 10 GX 1150", "Intel"),
        ("intel SG1", "SG1", "Intel"),
        ("Xilinx VU9p", "VU9P", "Xilinx"),
        ("NETINT T408", "T408", "NETINT"),
        ("AGF 027", "AGF027", "Altera"),
        ("MI-308X", "MI308X", "AMD"),
        ("Alveo U250", "Alveo U250", "AMD"),
        ("5880", "RTX 5880", "NVIDIA"),
        ("A10", "A10", "NVIDIA"),
        ("ALINPU 800", "ALINPU 800", "T-Head"),
        # unknown chips stay without manufacturer
        ("PPU 810", "PPU 810", "T-Head"),
        ("A910X", "A910X", None),
        ("VG1000", "VG1000", None),
    ],
)
def test_standardize_accelerator_model_and_manufacturer(raw, model, manufacturer):
    assert _standardize_gpu_model(raw) == model
    assert _ACCELERATOR_MANUFACTURERS.get(model) == manufacturer


def _llm_row(model, n_prompt, n_gen, avg_ts):
    return (
        f'{{"model_filename": "/models/{model}.gguf", "n_prompt": {n_prompt}, '
        f'"n_gen": {n_gen}, "avg_ts": {avg_ts}}}\n'
    )


def _llm_meta(exit_code, end, version="b1"):
    return (
        f'{{"exit_code": {exit_code}, "start": "2026-01-01T00:00:00", '
        f'"end": "{end}", "version": "{version}"}}'
    )


def _llm_scores(server):
    return {
        (
            b["benchmark_id"],
            b["config"]["model"],
            b["config"]["tokens"],
            b["score"],
            b["environment"]["measured_at"],
            b["framework_version"],
        )
        for b in inspect_server_benchmarks(server)
        if b["benchmark_id"].startswith("llm_speed")
    }


def test_server_subtasks_lists_sibling_folders_over_variants(tmp_path, monkeypatch):
    server = _variant_server(
        tmp_path,
        monkeypatch,
        {
            "0/llm__b/stdout": "",
            "0/llm__a/stdout": "",
            "1/llm__c/stdout": "",
            "0/llm/stdout": "",
            "0/llmx__d/stdout": "",
            "0/vllm__e/stdout": "",
            "0/llm__file": "",
        },
    )
    assert _server_subtasks(server, "llm") == ["llm__a", "llm__b", "llm__c"]
    assert _server_subtasks(server, "vllm") == ["vllm__e"]
    assert _server_subtasks(server, "nvidia_smi") == []


def test_llm_scores_merged_from_subtask_folders(tmp_path, monkeypatch):
    server = _variant_server(
        tmp_path,
        monkeypatch,
        {
            "0/llm__small/stdout": _llm_row("small", 512, 0, 10.0)
            + _llm_row("small", 0, 128, 2.0),
            "0/llm__small/meta.json": _llm_meta(0, "2026-01-01T01:00:00", "b1"),
            "0/llm__big/stdout": _llm_row("big", 512, 0, 5.0),
            "0/llm__big/meta.json": _llm_meta(0, "2026-01-02T01:00:00", "b2"),
            # failed subtask is skipped, the others are still loaded
            "0/llm__failed/stdout": _llm_row("failed", 512, 0, 1.0),
            "0/llm__failed/meta.json": _llm_meta(1, "2026-01-03T01:00:00"),
            # stop code: partial rows are kept as the final result
            "0/llm__stopped/stdout": _llm_row("stopped", 512, 0, 3.0),
            "0/llm__stopped/meta.json": _llm_meta(3, "2026-01-05T01:00:00", "b3"),
            # legacy folder only contributes the models without a subtask folder
            "0/llm/stdout": _llm_row("legacy", 512, 0, 99.0)
            + _llm_row("big", 512, 0, 98.0),
            "0/llm/meta.json": _llm_meta(0, "2026-01-04T01:00:00", "b0"),
        },
    )
    assert _llm_scores(server) == {
        (
            "llm_speed:prompt_processing",
            "small.gguf",
            512,
            10.0,
            "2026-01-01T01:00:00+00:00",
            "b1",
        ),
        (
            "llm_speed:text_generation",
            "small.gguf",
            128,
            2.0,
            "2026-01-01T01:00:00+00:00",
            "b1",
        ),
        (
            "llm_speed:prompt_processing",
            "big.gguf",
            512,
            5.0,
            "2026-01-02T01:00:00+00:00",
            "b2",
        ),
        (
            "llm_speed:prompt_processing",
            "stopped.gguf",
            512,
            3.0,
            "2026-01-05T01:00:00+00:00",
            "b3",
        ),
        (
            "llm_speed:prompt_processing",
            "legacy.gguf",
            512,
            99.0,
            "2026-01-04T01:00:00+00:00",
            "b0",
        ),
    }


def test_llm_scores_fall_back_to_legacy_folder(tmp_path, monkeypatch):
    server = _variant_server(
        tmp_path,
        monkeypatch,
        {
            "0/llm/stdout": _llm_row("legacy", 512, 0, 7.0),
            "0/llm/meta.json": _llm_meta(0, "2026-01-04T01:00:00"),
        },
    )
    assert _llm_scores(server) == {
        (
            "llm_speed:prompt_processing",
            "legacy.gguf",
            512,
            7.0,
            "2026-01-04T01:00:00+00:00",
            "b1",
        ),
    }


@pytest.mark.parametrize(
    "folder, end, n_gpu_layers, notes",
    [
        # CPU run in the window: one note per measurement
        (
            "llm__llama_3_3_70b",
            "2026-12-10T15:00:00",
            0,
            {
                "llm_speed:prompt_processing": "5-17%",
                "llm_speed:text_generation": "about 30%",
            },
        ),
        # partial GPU offload is still mostly CPU inference
        (
            "llm__llama_3_3_70b",
            "2026-06-10T00:00:00",
            40,
            {
                "llm_speed:prompt_processing": "5-17%",
                "llm_speed:text_generation": "about 30%",
            },
        ),
        # inclusive start of the window
        (
            "llm__llama_3_3_70b",
            "2026-05-26T00:00:00",
            0,
            {
                "llm_speed:prompt_processing": "5-17%",
                "llm_speed:text_generation": "about 30%",
            },
        ),
        # no `n_gpu_layers` in the row: CPU run
        (
            "llm__llama_3_3_70b",
            "2026-07-01T00:00:00",
            None,
            {
                "llm_speed:prompt_processing": "5-17%",
                "llm_speed:text_generation": "about 30%",
            },
        ),
        # full GPU offload, or measured before or after the window
        ("llm__llama_3_3_70b", "2026-07-01T00:00:00", 999, {}),
        ("llm__llama_3_3_70b", "2026-05-22T00:00:00", 0, {}),
        ("llm__llama_3_3_70b", "2026-12-11T00:00:00", 0, {}),
        # smaller models are slowed down much less, so they get no note
        ("llm__phi_4", "2026-07-01T00:00:00", 0, {}),
    ],
)
def test_llm_resource_tracker_slowdown_note(
    tmp_path, monkeypatch, folder, end, n_gpu_layers, notes
):
    model = (
        "Llama-3.3-70B-Instruct-Q4_K_M" if folder == "llm__llama_3_3_70b" else "phi-4"
    )
    gpu_layers = "" if n_gpu_layers is None else f', "n_gpu_layers": {n_gpu_layers}'
    rows = "".join(
        f'{{"model_filename": "/models/{model}.gguf", "n_prompt": {n_prompt}, '
        f'"n_gen": {n_gen}, "avg_ts": 1.0{gpu_layers}}}\n'
        for n_prompt, n_gen in [(512, 0), (0, 128)]
    )
    server = _variant_server(
        tmp_path,
        monkeypatch,
        {f"0/{folder}/stdout": rows, f"0/{folder}/meta.json": _llm_meta(0, end)},
    )
    scores = [
        b
        for b in inspect_server_benchmarks(server)
        if b["benchmark_id"].startswith("llm_speed")
    ]
    assert len(scores) == 2
    for score in scores:
        expected = notes.get(score["benchmark_id"])
        if expected is None:
            assert score["note"] is None
        else:
            assert score["note"].endswith(f"underestimated by {expected}.")


def test_inspector_task_images(tmp_path, monkeypatch):
    catalogue = tmp_path / "tasks.yaml"
    catalogue.write_text(
        """
tasks:
  - name: stressngfull
    image: ghcr.io/sparecores/stress-ng:main
    digest: sha256:3d11
    timeout: 30m
  - name: llm
    image: ghcr.io/sparecores/benchmark-llm:main
    timeout: 90m
    subtasks:
      - name: gemma_2b
        command: --model-urls https://example.com/gemma-2b.gguf
  - name: vllm
    images:
      - ghcr.io/sparecores/benchmark-vllm-gpu:main
      - ghcr.io/sparecores/benchmark-vllm-cpu:main
    digests:
      ghcr.io/sparecores/benchmark-vllm-gpu:main: sha256:33b9
      ghcr.io/sparecores/benchmark-vllm-cpu:main: sha256:85b6
    timeout: 3h
services:
  - name: fetcher
    image: ghcr.io/sparecores/fetcher:main
"""
    )
    monkeypatch.setenv("SC_CRAWLER_INSPECTOR_TASKS_PATH", str(catalogue))
    assert inspector_task_images() == {
        "stressngfull": ["ghcr.io/sparecores/stress-ng:main"],
        "llm": ["ghcr.io/sparecores/benchmark-llm:main"],
        "vllm": [
            "ghcr.io/sparecores/benchmark-vllm-gpu:main",
            "ghcr.io/sparecores/benchmark-vllm-cpu:main",
        ],
    }
