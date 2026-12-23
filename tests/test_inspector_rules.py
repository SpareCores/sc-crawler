import math
from types import SimpleNamespace

import pytest

from sc_crawler.inspector_rules import (
    block_reasons,
    has_related_database,
    is_credit_exempt,
)
from sc_crawler.table_bases import DatabaseBase
from sc_crawler.table_fields import (
    AcceleratorType,
    DatabaseHaLevel,
    DatabaseHaStrategy,
    Status,
)

_SINGLE_NODE_BLOCK = "Database doesn't support single-node deployment."


def _server(**overrides):
    """Minimal server stub with defaults that pass every rule."""
    defaults = dict(
        vendor_id="hcloud",
        api_reference="cx22",
        accelerator_count=1,
        accelerator_type=AcceleratorType.GPU,
        memory_amount=8 * 1024,
        vcpus=4,
        storage_size=100,
    )
    defaults.update(overrides)
    return SimpleNamespace(**defaults)


def _database(**overrides):
    """Minimal DatabaseBase that supports single-node deployment by default."""
    defaults = dict(
        vendor_id="hcloud",
        database_id="db-dedicated-2",
        name="db-dedicated-2",
        api_reference="db-dedicated-2",
        display_name="db-dedicated-2",
        description="test database",
        status=Status.ACTIVE,
        ha=[DatabaseHaLevel.NONE],
        ha_strategy=[DatabaseHaStrategy.NONE],
    )
    defaults.update(overrides)
    return DatabaseBase(**defaults)


def test_block_reasons_accepts_string_or_list():
    server = _server()
    assert block_reasons(server, "membench") == {"membench": []}
    assert block_reasons(server, ["membench", "ffmpeg"]) == {
        "membench": [],
        "ffmpeg": [],
    }


def test_database_allows_tasks_when_single_node_supported():
    database = _database(
        ha=[DatabaseHaLevel.MULTI_ZONE, DatabaseHaLevel.NONE],
        ha_strategy=[DatabaseHaStrategy.PASSIVE_STANDBY, DatabaseHaStrategy.NONE],
    )
    assert block_reasons(database, "membench") == {"membench": []}
    assert block_reasons(database, ["nvidia_smi", "membench", "storage"]) == {
        "nvidia_smi": [],
        "membench": [],
        "storage": [],
    }


def test_database_blocked_without_ha_none():
    database = _database(ha=[DatabaseHaLevel.MULTI_ZONE])
    assert block_reasons(database, "membench")["membench"] == [_SINGLE_NODE_BLOCK]


def test_database_blocked_without_ha_strategy_none():
    database = _database(ha_strategy=[DatabaseHaStrategy.PASSIVE_STANDBY])
    assert block_reasons(database, "membench")["membench"] == [_SINGLE_NODE_BLOCK]


def test_database_blocked_without_either_none():
    database = _database(
        ha=[DatabaseHaLevel.SINGLE_ZONE],
        ha_strategy=[DatabaseHaStrategy.READABLE_CLUSTER],
    )
    reasons = block_reasons(database, ["membench", "storage"])
    assert reasons == {
        "membench": [_SINGLE_NODE_BLOCK],
        "storage": [_SINGLE_NODE_BLOCK],
    }


def test_database_vendor_and_single_node_reasons_stack():
    database = _database(
        vendor_id="alicloud",
        ha=[DatabaseHaLevel.MULTI_ZONE],
    )
    assert block_reasons(database, "membench")["membench"] == [
        "Cloud credit/budget exhausted.",
        _SINGLE_NODE_BLOCK,
    ]


def test_database_skips_server_only_rules():
    # Would fail mem/storage/GPU server rules if those ran; Database continues early
    database = _database(memory_amount=1, storage_size=0, vcpus=64)
    assert block_reasons(database, ["membench", "storage", "geekbench"]) == {
        "membench": [],
        "storage": [],
        "geekbench": [],
    }


def test_cloud_credit_exhausted():
    for vendor_id in ["alicloud"]:
        reasons = block_reasons(_server(vendor_id=vendor_id), "membench")
        assert reasons["membench"] == ["Cloud credit/budget exhausted."]


def test_cloud_credit_not_applied_to_other_vendors():
    for vendor_id in ["aws", "hcloud"]:
        reasons = block_reasons(_server(vendor_id=vendor_id), "membench")
        assert reasons["membench"] == []


def test_nvidia_tasks_blocked_without_gpus():
    server = _server(accelerator_count=0)
    reasons = block_reasons(server, ["nvidia_smi", "nvbandwidth", "membench"])
    assert reasons["nvidia_smi"] == ["No GPUs available."]
    assert reasons["nvbandwidth"] == ["No GPUs available."]
    assert reasons["membench"] == []


@pytest.mark.parametrize(
    "accelerator_type", [t for t in AcceleratorType if t != AcceleratorType.GPU]
)
def test_nvidia_tasks_blocked_for_non_gpu_accelerators(accelerator_type):
    """NVIDIA tasks are skipped on all non-GPU accelerator types."""
    server = _server(accelerator_count=4, accelerator_type=accelerator_type)
    reasons = block_reasons(server, ["nvidia_smi", "nvbandwidth"])
    assert reasons["nvidia_smi"] == ["No GPUs available."]
    assert reasons["nvbandwidth"] == ["No GPUs available."]


def test_nvidia_tasks_allowed_on_gpu_servers():
    for api_reference in ["g4dn.xlarge", "g3.4xlarge"]:
        server = _server(
            vendor_id="aws", api_reference=api_reference, accelerator_count=1
        )
        reasons = block_reasons(server, ["nvidia_smi", "nvbandwidth"])
        assert reasons == {"nvidia_smi": [], "nvbandwidth": []}


def test_memory_requirements():
    cases = [
        ("membench", 0.9),
        ("compression_text", 1.0),
        ("ffmpeg", 1.0),
        ("llm", 1.0),
        ("vllm", 8.0),
        ("geekbench", 2.1),
        ("pgbench_postgres_ro_durable", 2.0),
    ]
    for task, min_gb in cases:
        min_mib = min_gb * 1024
        below = _server(memory_amount=math.ceil(min_mib) - 1)
        at = _server(memory_amount=math.ceil(min_mib))
        assert block_reasons(below, task)[task] == [
            f"Insufficient memory ({min_gb} GB minimum)."
        ]
        assert block_reasons(at, task)[task] == []


def test_subtask_specific_rule_blocks_only_that_subtask():
    tasks = ["vllm", "vllm__llama_70b", "vllm__smol_135m"]
    no_gpu = _server(accelerator_count=0, accelerator_type=None)
    assert block_reasons(no_gpu, tasks) == {
        "vllm": [],
        "vllm__llama_70b": ["No GPUs available."],
        "vllm__smol_135m": [],
    }
    assert block_reasons(_server(), tasks) == {task: [] for task in tasks}
    npu = _server(accelerator_count=1, accelerator_type=AcceleratorType.TPU)
    assert block_reasons(npu, tasks)["vllm__llama_70b"] == ["No GPUs available."]


def test_subtask_blocked_by_parent_and_own_rules():
    server = _server(accelerator_count=0, memory_amount=1024)
    assert block_reasons(server, "vllm__llama_70b") == {
        "vllm__llama_70b": [
            "No GPUs available.",
            "Insufficient memory (8.0 GB minimum).",
        ]
    }


def test_subtasks_follow_the_rules_of_their_parent_task():
    small = _server(memory_amount=512, vcpus=1)
    big = _server(memory_amount=16 * 1024, vcpus=2)
    tasks = ["llm__phi_4", "vllm__smol_135m", "geekbench__x"]
    assert block_reasons(small, tasks) == {
        "llm__phi_4": ["Insufficient memory (1.0 GB minimum)."],
        "vllm__smol_135m": [
            "Insufficient memory (8.0 GB minimum).",
            "Benchmark needs at least 2 vCPUs.",
        ],
        "geekbench__x": ["Insufficient memory (2.1 GB minimum)."],
    }
    assert block_reasons(big, tasks) == {task: [] for task in tasks}
    assert block_reasons(_server(vcpus=64), "geekbench__x") == {
        "geekbench__x": ["Benchmark doesn't scale beyond 32 cores."]
    }


def test_geekbench_and_passmark_blocked_above_32_vcpus():
    server = _server(vcpus=33, memory_amount=8 * 1024)
    reasons = block_reasons(server, ["geekbench", "passmark", "membench"])
    assert reasons["geekbench"] == ["Benchmark doesn't scale beyond 32 cores."]
    assert reasons["passmark"] == ["Benchmark doesn't scale beyond 32 cores."]
    assert reasons["membench"] == []


def test_geekbench_and_passmark_allowed_at_32_vcpus():
    server = _server(vcpus=32, memory_amount=8 * 1024)
    reasons = block_reasons(server, ["geekbench", "passmark"])
    assert reasons == {"geekbench": [], "passmark": []}


def test_vllm_blocked_below_2_vcpus():
    server = _server(vcpus=1, memory_amount=8 * 1024)
    assert block_reasons(server, "vllm")["vllm"] == [
        "Benchmark needs at least 2 vCPUs."
    ]


def test_vllm_allowed_at_2_vcpus():
    server = _server(vcpus=2, memory_amount=8 * 1024)
    assert block_reasons(server, "vllm")["vllm"] == []


def test_storage_blocked_without_bundled_disk():
    server = _server(storage_size=0)
    assert block_reasons(server, "storage")["storage"] == [
        "No bundled storage available."
    ]


def test_storage_allowed_with_bundled_disk():
    server = _server(storage_size=1)
    assert block_reasons(server, "storage")["storage"] == []


def test_stressnglongrun_limited_to_allowlisted_skus():
    allowed = [
        ("aws", "t4g.medium"),
        ("aws", "c7g.large"),
        ("gcp", "e2-medium"),
        ("gcp", "c2d-highcpu-2"),
        ("hcloud", "cx21"),
        ("hcloud", "cx22"),
        ("hcloud", "cax11"),
        ("hcloud", "ccx13"),
    ]
    for vendor_id, api_reference in allowed:
        reasons = block_reasons(
            _server(vendor_id=vendor_id, api_reference=api_reference),
            "stressnglongrun",
        )["stressnglongrun"]
        if vendor_id == "gcp":
            assert reasons == ["Cloud credit/budget exhausted."]
        else:
            assert reasons == []

    blocked = block_reasons(
        _server(vendor_id="hcloud", api_reference="cx33"), "stressnglongrun"
    )["stressnglongrun"]
    assert blocked == ["Benchmark limited to a few SKUs."]


def test_multiple_reasons_can_stack():
    server = _server(
        vendor_id="alicloud",
        accelerator_count=0,
        memory_amount=512,
        vcpus=64,
    )
    reasons = block_reasons(server, ["nvidia_smi", "geekbench"])
    assert reasons["nvidia_smi"] == [
        "Cloud credit/budget exhausted.",
        "No GPUs available.",
    ]
    assert reasons["geekbench"] == [
        "Cloud credit/budget exhausted.",
        "Insufficient memory (2.1 GB minimum).",
        "Benchmark doesn't scale beyond 32 cores.",
    ]


def test_has_related_database():
    vendor = SimpleNamespace(
        databases=[
            SimpleNamespace(server_id="Standard_D2ds_v5", status=Status.ACTIVE),
            SimpleNamespace(server_id="Standard_M64ds_v2", status=Status.INACTIVE),
            SimpleNamespace(server_id=None, status=Status.ACTIVE),
        ]
    )
    related = _server(vendor_id="azure", server_id="Standard_D2ds_v5", vendor=vendor)
    unrelated = _server(vendor_id="azure", server_id="Standard_F2s_v2", vendor=vendor)
    inactive = _server(vendor_id="azure", server_id="Standard_M64ds_v2", vendor=vendor)
    assert has_related_database(related)
    assert not has_related_database(inactive)
    assert not has_related_database(unrelated)
    assert not has_related_database(
        _server(server_id="cx22", vendor=SimpleNamespace(databases=[]))
    )


def _server_with_database(vendor_id="azure", **overrides):
    """Server stub that is the underlying server of a managed database."""
    vendor = SimpleNamespace(
        databases=[SimpleNamespace(server_id="related", status=Status.ACTIVE)]
    )
    return _server(vendor_id=vendor_id, server_id="related", vendor=vendor, **overrides)


@pytest.mark.parametrize("vendor_id", ["azure", "gcp"])
@pytest.mark.parametrize("memory_amount", [8 * 1024, 4 * 1024**2])
def test_server_with_database_is_credit_exempt(vendor_id, memory_amount):
    server = _server_with_database(vendor_id, memory_amount=memory_amount)
    reasons = block_reasons(
        server, ["pgbench_postgres_ro_durable", "membench", "nvidia_smi", "llm"]
    )
    assert reasons["pgbench_postgres_ro_durable"] == []
    assert reasons["membench"] == []
    assert reasons["nvidia_smi"] == []
    # not a cheap task
    assert reasons["llm"] == ["Cloud credit/budget exhausted."]


def test_credit_exemption_applies_to_subtasks_of_cheap_tasks():
    server = _server_with_database()
    assert block_reasons(server, ["membench__x", "llm__x"]) == {
        "membench__x": [],
        "llm__x": ["Cloud credit/budget exhausted."],
    }


@pytest.mark.parametrize("vendor_id", ["azure", "gcp"])
def test_server_without_database_is_not_credit_exempt(vendor_id):
    server = _server(
        vendor_id=vendor_id,
        server_id="unrelated",
        vendor=SimpleNamespace(databases=[]),
    )
    assert not is_credit_exempt(server, "membench")
    assert block_reasons(server, "membench")["membench"] == [
        "Cloud credit/budget exhausted."
    ]


def test_alicloud_is_not_credit_exempt():
    assert not is_credit_exempt(_server_with_database("alicloud"), "membench")
    assert not is_credit_exempt(_database(vendor_id="alicloud"), "membench")


def test_credit_exemption_keeps_other_block_reasons():
    server = _server_with_database(accelerator_count=0, memory_amount=512, vcpus=64)
    reasons = block_reasons(server, ["nvidia_smi", "nvbandwidth", "geekbench"])
    assert reasons["nvidia_smi"] == ["No GPUs available."]
    assert reasons["nvbandwidth"] == ["No GPUs available."]
    assert reasons["geekbench"] == [
        "Insufficient memory (2.1 GB minimum).",
        "Benchmark doesn't scale beyond 32 cores.",
    ]
    tpu = _server_with_database(
        accelerator_count=4, accelerator_type=AcceleratorType.TPU
    )
    assert block_reasons(tpu, "nvidia_smi")["nvidia_smi"] == ["No GPUs available."]


@pytest.mark.parametrize("vendor_id", ["azure", "gcp"])
@pytest.mark.parametrize("memory_amount", [4 * 1024, 4 * 1024**2])
def test_database_is_credit_exempt(vendor_id, memory_amount):
    database = _database(vendor_id=vendor_id, memory_amount=memory_amount)
    assert block_reasons(database, "membench")["membench"] == []
    multi_node = _database(
        vendor_id=vendor_id,
        memory_amount=memory_amount,
        ha=[DatabaseHaLevel.MULTI_ZONE],
    )
    assert block_reasons(multi_node, "membench")["membench"] == [_SINGLE_NODE_BLOCK]


def test_expensive_aws_servers_blocked():
    for api_reference in [
        "u7i-12tb.224xlarge",
        "u-6tb1.56xlarge",
        "trn2.48xlarge",
        "trn3.48xlarge",
    ]:
        server = _server(vendor_id="aws", api_reference=api_reference)
        assert block_reasons(server, "membench")["membench"] == [
            "High-memory and super expensive servers are on hold."
        ]
    assert (
        block_reasons(
            _server(vendor_id="aws", api_reference="u-3tb1.56xlarge"), "membench"
        )["membench"]
        == []
    )
