"""Helpers to load the hardware discovery and benchmarking data from the sc-inspector-data repository."""

import csv
import json
import xml.etree.ElementTree as xmltree
from atexit import register
from contextlib import suppress
from datetime import UTC, datetime
from functools import cache
from itertools import groupby
from operator import itemgetter
from os import PathLike, getenv, makedirs, path
from pathlib import Path
from re import compile, match, search, sub
from shutil import rmtree
from statistics import mode
from tempfile import mkdtemp
from typing import TYPE_CHECKING, List, Union
from zipfile import ZipFile

from requests import get
from yaml import safe_load as yaml_safe_load

from .inspector_helpers import (
    StorageInfo,
    _get_cpu_cache_info,
    _parse_dmidecode_memory_amount_mib,
    _parse_lshw_memory_amount_mib,
    _parse_lstopo_memory_amount_mib,
)
from .logger import logger
from .table_bases import ServerBase
from .table_fields import (
    DISK_SPEED_FIELDS,
    AcceleratorType,
    DdrGeneration,
    Disk,
    Parallelism,
    StorageType,
)

if TYPE_CHECKING:
    from .tables import Database, Server

SERVER_CLIENT_FRAMEWORK_MAPS = {
    "static_web": {
        "keys": ["size", "connections_per_vcpus"],
        "measurements": [
            "rps",
            "rps-extrapolated",
            "throughput",
            "throughput-extrapolated",
            "latency",
        ],
    },
    "redis": {
        "keys": ["operation", "pipeline"],
        "measurements": ["rps", "rps-extrapolated", "latency"],
    },
}

PASSMARK_MAPS = {
    "SUMM_CPU": "CPU Mark",
    "CPU_INTEGER_MATH": "CPU Integer Maths Test",
    "CPU_FLOATINGPOINT_MATH": "CPU Floating Point Maths Test",
    "CPU_PRIME": "CPU Prime Numbers Test",
    "CPU_SORTING": "CPU String Sorting Test",
    "CPU_ENCRYPTION": "CPU Encryption Test",
    "CPU_COMPRESSION": "CPU Compression Test",
    "CPU_SINGLETHREAD": "CPU Single Threaded Test",
    "CPU_PHYSICS": "CPU Physics Test",
    "CPU_MATRIX_MULT_SSE": "CPU Extended Instructions Test",
    "SUMM_ME": "Memory Mark",
    "ME_ALLOC_S": "Database Operations",
    "ME_READ_S": "Memory Read Cached",
    "ME_READ_L": "Memory Read Uncached",
    "ME_WRITE": "Memory Write",
    "ME_LATENCY": "Memory Latency",
}


@cache
def _inspector_data_root() -> str | PathLike:
    """Download current inspector data into a temp folder once per process."""
    if getenv("SC_CRAWLER_INSPECTOR_DATA_PATH"):
        temp_dir = getenv("SC_CRAWLER_INSPECTOR_DATA_PATH")
        makedirs(temp_dir, exist_ok=True)
    else:
        temp_dir = mkdtemp()
        register(rmtree, temp_dir)
    zip_path = path.join(temp_dir, "downloaded.zip")
    if not path.exists(zip_path):
        response = get(
            "https://github.com/SpareCores/sc-inspector-data/archive/refs/heads/main.zip"
        )
        with open(zip_path, "wb") as f:
            f.write(response.content)
        with ZipFile(zip_path, "r") as zip_ref:
            zip_ref.extractall(temp_dir)
    return path.join(temp_dir, "sc-inspector-data-main")


def inspector_task_images() -> dict[str, list[str]]:
    """Read the container image(s) of each task from the k8s-inspector task catalogue.

    The catalogue is downloaded from GitHub, unless the
    `SC_CRAWLER_INSPECTOR_TASKS_PATH` environment variable points to a local copy.
    Image digests are not included.

    Returns:
        Dictionary of the image references keyed by the task (or task group) name.
    """
    if getenv("SC_CRAWLER_INSPECTOR_TASKS_PATH"):
        with open(getenv("SC_CRAWLER_INSPECTOR_TASKS_PATH"), "r") as fp:
            catalogue = yaml_safe_load(fp)
    else:
        response = get(
            "https://raw.githubusercontent.com/SpareCores/k8s-inspector/main/controller/k8s_inspector/catalogue/tasks.yaml",
            timeout=60,
        )
        response.raise_for_status()
        catalogue = yaml_safe_load(response.text)
    # the vLLM ladder lists several images
    return {
        task["name"]: task["images"] if "images" in task else [task["image"]]
        for task in catalogue["tasks"]
    }


def inspector_data_path(dir_name: str = "data") -> str | PathLike:
    """Return a subpath under the cached inspector data root."""
    return path.join(_inspector_data_root(), dir_name)


def _server_ids(server: "Server") -> dict:
    return {"vendor_id": server.vendor_id, "server_id": server.server_id}


def _server_path(server: "Server") -> str | PathLike:
    return path.join(inspector_data_path(), server.vendor_id, server.api_reference)


def _database_ids(database: "Database") -> dict:
    return {"vendor_id": database.vendor_id, "database_id": database.database_id}


def _database_path(database: "Database") -> str | PathLike:
    return path.join(
        inspector_data_path("dbaas"), database.vendor_id, database.api_reference
    )


def _get_server_framework_run_ids(server: "Server", framework: str) -> List[str]:
    try:
        return [
            p.name
            for p in Path(_server_framework_path(server, framework)).iterdir()
            if p.is_dir()
        ]
    except FileNotFoundError:
        return []


def _server_variant_basepath(server: "Server", variant: int) -> str | PathLike:
    """Return the base path for a server's hardware variant."""
    return path.join(_server_path(server), str(variant))


def _server_variant_framework_basepath(
    server: "Server", variant: int, framework: str
) -> str | PathLike:
    """Return the base path for a server's hardware variant and framework."""
    return path.join(_server_variant_basepath(server, variant), framework)


def _server_variant_framework_path(
    server: "Server",
    variant: int,
    framework: str,
    relpath: str | list[str] | None = None,
) -> str | PathLike:
    """Return the path for a server's hardware variant and framework with an optional relative path."""
    relpath_list = [relpath] if isinstance(relpath, str) else (relpath or [])
    return path.join(
        _server_variant_framework_basepath(server, variant, framework), *relpath_list
    )


def _server_variants(server: "Server") -> list[int]:
    """Return the hardware variants recorded for a server, in ascending order."""
    try:
        return sorted(
            int(p.name)
            for p in Path(_server_path(server)).iterdir()
            if p.is_dir() and p.name.isdigit()
        )
    except FileNotFoundError:
        return []


def _server_framework_path(
    server: "Server", framework: str, relpath: str | list[str] | None = None
) -> str | PathLike:
    """Return the path for a server's framework with an optional relative path.

    Use variant 0 if it has a successful run of the framework, otherwise the
    lowest-numbered variant that has (e.g. a benchmark that only ran after the
    server landed on new hardware). If no variant has a successful run, use the
    first one that has the framework at all, and variant 0 if none has (so the
    caller gets a missing path). The variant is picked by the framework folder,
    so all files of a framework (meta.json, stdout, ...) come from the same run.
    """
    first_variant = None
    for variant in _server_variants(server):
        basepath = _server_variant_framework_basepath(server, variant, framework)
        if not path.isdir(basepath):
            continue
        if _framework_run_succeeded(basepath):
            return _server_variant_framework_path(server, variant, framework, relpath)
        if first_variant is None:
            first_variant = variant
    return _server_variant_framework_path(
        server, first_variant if first_variant is not None else 0, framework, relpath
    )


def _server_subtasks(server: "Server", task: str) -> list[str]:
    """Return the `<task>__<subtask>` folder names recorded for a server, sorted.

    Split tasks store each subtask in its own sibling folder of the variant
    (e.g. `llm__phi_4`). The names are collected over all hardware variants, and
    each one can be used as a framework name with the `_server_framework_*` helpers.
    """
    names = set()
    for variant in _server_variants(server):
        names.update(
            p.name
            for p in Path(_server_variant_basepath(server, variant)).iterdir()
            if p.is_dir() and p.name.startswith(f"{task}__")
        )
    return sorted(names)


def _framework_run_succeeded(basepath: str | PathLike) -> bool:
    """Whether a framework folder holds a successful run.

    Folders without a readable meta.json count as successful, so only runs
    recorded as failed or unfinished are skipped.
    """
    try:
        with open(path.join(basepath, "meta.json"), "r") as fp:
            return json.load(fp).get("exit_code") == 0
    except (OSError, ValueError, AttributeError):
        return True


def _database_framework_path(
    database: "Database", framework: str, relpath: str | list[str] | None = None
) -> str | PathLike:
    path_extra_parts = ["postgres", "18", "standalone"]
    path_parts = (
        [_database_path(database), *path_extra_parts, framework, *relpath]
        if isinstance(relpath, list)
        else [
            _database_path(database),
            *path_extra_parts,
            framework,
            relpath,
        ]
    )
    path_parts = [path_part for path_part in path_parts if path_part is not None]
    return path.join(*path_parts)


def _server_framework_stdout_path(server: "Server", framework: str) -> str | PathLike:
    return _server_framework_path(server, framework, "stdout")


def _database_framework_stdout_path(
    database: "Database", framework: str
) -> str | PathLike:
    return _database_framework_path(database, framework, "stdout")


def _server_framework_stderr_path(server: "Server", framework: str) -> str | PathLike:
    return _server_framework_path(server, framework, "stderr")


def _database_framework_stderr_path(
    database: "Database", framework: str
) -> str | PathLike:
    return _database_framework_path(database, framework, "stderr")


def _server_framework_stdout_from_json(server: "Server", framework: str) -> dict:
    with open(_server_framework_stdout_path(server, framework), "r") as fp:
        return json.load(fp)


def _database_framework_stdout_from_json(database: "Database", framework: str) -> dict:
    with open(_database_framework_stdout_path(database, framework), "r") as fp:
        return json.load(fp)


def _server_framework_meta(server: "Server", framework: str) -> dict:
    with open(_server_framework_path(server, framework, "meta.json"), "r") as fp:
        return json.load(fp)


def _database_framework_meta(database: "Database", framework: str) -> dict:
    with open(_database_framework_path(database, framework, "meta.json"), "r") as fp:
        return json.load(fp)


def _server_lscpu(server: "Server") -> dict:
    with open(_server_framework_path(server, "lscpu", "stdout"), "r") as fp:
        return json.load(fp)["lscpu"]


def _listsearch(items: List, key: str, value: str):
    return next((item for item in items if item[key] == value))


def _server_lscpu_field(server: "Server", field: str) -> str:
    return _listsearch(_server_lscpu(server), "field", field)["data"]


def _server_lshw(server: "Server") -> dict:
    with open(_server_framework_path(server, "lshw", "stdout"), "r") as fp:
        return json.load(fp)


def _server_dmidecode(server: "Server") -> dict:
    with open(_server_framework_path(server, "dmidecode", "parsed.json"), "r") as fp:
        return json.load(fp)


def _server_dmidecode_section(server: "Server", section: str) -> dict:
    return _listsearch(_server_dmidecode(server), "name", section)["props"]


def _server_dmidecode_sections(server: "Server", section: str) -> List[dict]:
    return [s["props"] for s in _server_dmidecode(server) if s["name"] == section]


def _server_lsblk(server: "Server") -> dict:
    with open(_server_framework_path(server, "lsblk", "stdout"), "r") as fp:
        return json.load(fp)


def _server_lsblk_discard(server: "Server") -> dict:
    with open(_server_framework_path(server, "lsblk_discard", "stdout"), "r") as fp:
        return json.load(fp)


def _server_lsblk_topo(server: "Server") -> dict:
    with open(_server_framework_path(server, "lsblk_topo", "stdout"), "r") as fp:
        return json.load(fp)


def _server_nvidiasmi(server: "Server") -> xmltree.ElementTree:
    return xmltree.parse(_server_framework_path(server, "nvidia_smi", "stdout"))


def _server_lstopo(server: "Server") -> xmltree.ElementTree:
    return xmltree.parse(_server_framework_path(server, "lstopo", "stdout"))


def _server_geekbench(server: "Server") -> List[str]:
    with open(_server_framework_path(server, "geekbench", "stdout"), "r") as fp:
        return [line.strip() for line in fp.readlines()]


def _server_passmark(server: "Server") -> List[str]:
    with open(_server_framework_path(server, "passmark", "stdout"), "r") as fp:
        return [line.strip() for line in fp.readlines()]


def _server_virtualization(server: "Server") -> dict:
    with open(_server_framework_path(server, "virtualization", "stdout"), "r") as fp:
        return json.load(fp)


def _server_stressngfull(server: "Server") -> List[tuple[int, float]]:
    with open(_server_framework_stdout_path(server, "stressngfull"), newline="") as f:
        return [
            (int(row[0]), float(row[1]))
            for row in csv.reader(f, quoting=csv.QUOTE_NONNUMERIC)
        ]


def _server_timing_value(server: "Server", run_id: str, key: str) -> datetime | None:
    try:
        with open(_server_framework_path(server, "timing", [run_id, key]), "r") as fp:
            return datetime.fromisoformat(fp.read().strip())
    except (FileNotFoundError, ValueError):
        return None


def _server_average_time_to_start(server: "Server") -> float | None:
    durations = []
    for run_id in _get_server_framework_run_ids(server, "timing"):
        api_start = _server_timing_value(server, run_id, "api_start")
        machine_start = _server_timing_value(server, run_id, "machine_start")
        if api_start is None or machine_start is None:
            continue
        average_time_to_start = (machine_start - api_start).total_seconds()
        if average_time_to_start > 0:
            durations.append(average_time_to_start)
    return round(sum(durations) / len(durations), 2) if durations else None


def _framework_meta(resource: Union["Server", "Database"], framework: str) -> dict:
    if isinstance(resource, ServerBase):
        return _server_framework_meta(resource, framework)
    return _database_framework_meta(resource, framework)


def _meta_timestamp(meta: dict, key: str) -> datetime | None:
    """Parse a timestamp from meta.json.

    sc-inspector records naive timestamps in UTC, so make that explicit.
    """
    ts = meta.get(key)
    if ts is None:
        return None
    if isinstance(ts, str):
        ts = datetime.fromisoformat(ts)
    return ts.replace(tzinfo=UTC) if ts.tzinfo is None else ts.astimezone(UTC)


def _measured_at(resource: Union["Server", "Database"], framework: str) -> str:
    """End timestamp of the benchmark run, as recorded in its meta.json."""
    ts = _meta_timestamp(_framework_meta(resource, framework), "end")
    assert ts is not None
    return ts.isoformat()


def _duration(resource: Union["Server", "Database"], framework: str) -> dict:
    """Duration of the benchmarking framework run (seconds), as recorded in its meta.json."""
    meta = _framework_meta(resource, framework)
    start = _meta_timestamp(meta, "start")
    end = _meta_timestamp(meta, "end")
    if start is None or end is None:
        return {}
    return {"duration": round((end - start).total_seconds(), 1)}


def _framework_version(resource: Union["Server", "Database"], framework: str) -> dict:
    if isinstance(resource, ServerBase):
        framework_version = _server_framework_meta(resource, framework).get("version")
    else:
        framework_version = _database_framework_meta(resource, framework).get("version")
    return (
        {"framework_version": framework_version}
        if framework_version is not None
        else {}
    )


def _kernel_version(resource: Union["Server", "Database"], framework: str) -> dict:
    kernel_version = None
    if isinstance(resource, ServerBase):
        kernel_version = _server_framework_meta(resource, framework).get(
            "kernel_version"
        )
    return (
        {"environment": {"kernel_version": kernel_version}}
        if kernel_version is not None
        else {}
    )


def _benchmark_metafields(
    resource: Union["Server", "Database"],
    framework: str | None = None,
    benchmark_id: str | None = None,
    framework_version_fallback: str | dict | None = None,
    kernel_version_fallback: str | dict | None = None,
    override_framework_version: bool = False,
    override_kernel_version: bool = False,
    extend_environment: dict = {},
) -> dict:
    if benchmark_id is None:
        if framework is None:
            raise ValueError("At least framework or benchmark_id is to be provided.")
        benchmark_id = framework
    if framework is None:
        framework = benchmark_id.split(":")[0]
    framework_version = _framework_version(resource, framework)
    kernel_version = _kernel_version(resource, framework)
    if framework_version_fallback and (
        override_framework_version or not framework_version
    ):
        framework_version = (
            {"framework_version": framework_version_fallback}
            if isinstance(framework_version_fallback, str)
            else framework_version_fallback
        )
    if kernel_version_fallback and (override_kernel_version or not kernel_version):
        kernel_version = (
            {"environment": {"kernel_version": kernel_version_fallback}}
            if isinstance(kernel_version_fallback, str)
            else {"environment": kernel_version_fallback}
        )
    environment = {
        **kernel_version.get("environment", {}),
        "measured_at": _measured_at(resource, framework),
        **_duration(resource, framework),
        **extend_environment,
    }
    if isinstance(resource, ServerBase):
        _resource_ids = _server_ids(resource)
    else:
        _resource_ids = _database_ids(resource)
    return {
        **_resource_ids,
        **framework_version,
        "environment": environment,
        "benchmark_id": benchmark_id,
    }


def _extract_line_from_file(file_path: str | PathLike, pattern: str) -> str | None:
    """Find the first line of a text file matching the regular expression."""
    regex = compile(pattern)
    with open(file_path, "r") as lines:
        for line in lines:
            if regex.search(line):
                return line.strip()
    return None


def _log_cannot_load_benchmarks(
    resource: Union["Server", "Database"], benchmark_id, e, exc_info=False
):
    logger.debug(
        "%s benchmark(s) not loaded for %s/%s: %s",
        benchmark_id,
        resource.vendor_id,
        resource.api_reference,
        e,
        stacklevel=2,
        exc_info=exc_info,
    )


def _log_cannot_update_server(server: "Server", key, e, exc_info=False):
    logger.debug(
        "Cannot update %s loaded for %s/%s: %s",
        key,
        server.vendor_id,
        server.api_reference,
        e,
        stacklevel=2,
        exc_info=exc_info,
    )


def _llm_resource_tracker_note(
    model_name: str, record: dict, measurement: str, metafields: dict
) -> str | None:
    """Note on LLM scores slowed down by resource-tracker 0.1.7 to 0.1.18.

    These versions read `/proc/<pid>/smaps_rollup` on every sample, which walks
    all resident pages of the memory-mapped model, so CPU inference with
    llama.cpp got slower in proportion to the model size. Only Llama 3.3 70B
    lost more than about 6% (see SpareCores/resource-tracker-rs#40), so only
    its scores get a note. A note goes away when the server is benchmarked
    again with resource-tracker 0.1.19 or later.

    The affected runs are selected by date, as meta.json does not record the
    resource-tracker version: all LLM runs from May 26 to December 10, 2026 used
    an affected version.

    Args:
        model_name: File name of the model.
        record: A row of the llama-bench JSON output.
        measurement: `text_generation` or `prompt_processing`.
        metafields: The benchmark metafields, including `environment.measured_at`.

    Returns:
        The note for CPU runs of Llama 3.3 70B measured with the affected
        resource-tracker versions (May 26 to December 10, 2026), otherwise `None`.
    """
    if model_name != "Llama-3.3-70B-Instruct-Q4_K_M.gguf":
        return None
    # 999 is the full GPU offload of benchmark.py, lower values are its
    # fallbacks to (partial) CPU inference
    if record.get("n_gpu_layers", 0) >= 999:
        return None
    measured_at = datetime.fromisoformat(metafields["environment"]["measured_at"])
    if not (
        datetime(2026, 5, 26, tzinfo=UTC)
        <= measured_at
        < datetime(2026, 12, 11, tzinfo=UTC)
    ):
        return None
    underestimate = {
        "text_generation": "about 30%",
        "prompt_processing": "5-17%",
    }[measurement]
    return (
        "Measured with resource-tracker <0.1.19, which slowed down CPU inference "
        f"of large models: this score is likely underestimated by {underestimate}."
    )


def inspect_server_benchmarks(server: "Server") -> List[dict]:
    """Generate a list of BenchmarkScore-like dicts for the Server."""
    benchmarks = []

    framework = "bogomips"
    try:
        benchmarks.append(
            {
                **_benchmark_metafields(
                    server, framework="lscpu", benchmark_id=framework
                ),
                "score": round(float(_server_lscpu_field(server, "BogoMIPS:"))),
            }
        )
    except Exception as e:
        _log_cannot_load_benchmarks(server, framework, e)

    framework = "bw_mem"
    try:
        with open(_server_framework_stdout_path(server, framework), "r") as lines:
            for line in lines:
                # filter out error messages
                if match(r"^(rd|wr|rdwr) \d+(\.\d+) \d+(\.\d+)$", line):
                    row = line.strip().split()
                    benchmarks.append(
                        {
                            **_benchmark_metafields(server, framework=framework),
                            "config": {"operation": row[0], "size": float(row[1])},
                            "score": float(row[2]),
                        }
                    )
    except Exception as e:
        _log_cannot_load_benchmarks(server, framework, e)

    framework = "compression_text"
    try:
        algos = _server_framework_stdout_from_json(server, framework)
        for algo, levels in algos.items():
            for level, datas in levels.items():
                for data in datas:
                    threads = data["threads"]
                    config = {
                        "algo": algo,
                        "compression_level": None if level == "null" else int(level),
                        "cores": (
                            Parallelism.MULTI if threads > 1 else Parallelism.SINGLE
                        ),
                    }
                    if data.get("extra_args", {}).get("block_size") is not None:
                        config["block_size"] = data["extra_args"]["block_size"]
                    for measurement in ["ratio", "compress", "decompress"]:
                        if data[measurement]:
                            benchmarks.append(
                                {
                                    **_benchmark_metafields(
                                        server,
                                        benchmark_id=":".join([framework, measurement]),
                                    ),
                                    "config": config,
                                    "score": float(data[measurement]),
                                }
                            )
    except Exception as e:
        _log_cannot_load_benchmarks(server, framework, e, True)

    framework = "geekbench"
    try:
        with open(_server_framework_path(server, framework, "results.json"), "r") as fp:
            scores = json.load(fp)
        kernel_version = next(
            (
                m.group(1)
                for line in _server_geekbench(server)
                if line.startswith("Kernel")
                for m in [search(r"(\d+\.\d+\.\d+\S*)", line)]
                if m
            ),
            None,
        )
        for cores, workloads in scores.items():
            parallelism = (
                Parallelism.SINGLE
                if cores == "Single-Core Performance"
                else Parallelism.MULTI
            )
            for workload, values in workloads.items():
                workload_fields = {
                    "config": {"cores": parallelism},
                    "score": float(values["score"]),
                }
                if values.get("description"):
                    workload_fields["note"] = values["description"]
                benchmarks.append(
                    {
                        **_benchmark_metafields(
                            server,
                            benchmark_id=":".join(
                                [framework, sub(r"\W+", "_", workload.lower())]
                            ),
                            kernel_version_fallback=kernel_version,
                        ),
                        **workload_fields,
                    }
                )
    except Exception as e:
        _log_cannot_load_benchmarks(server, framework, e, True)

    framework = "passmark"
    try:
        with open(_server_framework_stdout_path(server, framework), "r") as fp:
            scores = yaml_safe_load(fp)
        passmark_version = ".".join(
            [str(scores["Version"][i]) for i in ["Major", "Minor", "Build"]]
        )
        kernel_version = next(
            (
                line.split("Kernel:")[1].strip()
                for line in _server_passmark(server)
                if line.startswith("Kernel:")
            ),
            None,
        )
        for key, name in PASSMARK_MAPS.items():
            benchmarks.append(
                {
                    **_benchmark_metafields(
                        server,
                        benchmark_id=":".join(
                            [framework, sub(r"\W+", "_", name.lower())]
                        ),
                        framework_version_fallback=passmark_version,
                        kernel_version_fallback=kernel_version,
                    ),
                    "score": float(scores["Results"][key]),
                }
            )
    except Exception as e:
        _log_cannot_load_benchmarks(server, framework, e, True)

    framework = "openssl"
    try:
        with open(_server_framework_path(server, framework, "parsed.json"), "r") as fp:
            workloads = json.load(fp)
        for workload in workloads:
            benchmarks.append(
                {
                    **_benchmark_metafields(server, framework=framework),
                    "config": {
                        "algo": workload["algo"],
                        "block_size": workload["block_size"],
                    },
                    "score": float(workload["speed"]),
                }
            )
    except Exception as e:
        _log_cannot_load_benchmarks(server, framework, e, True)

    framework = "stress_ng"
    # TODO deprecate
    try:
        cores_per_path = {"stressng": server.vcpus, "stressngsinglecore": 1}
        for cores_path in cores_per_path.keys():
            line = _extract_line_from_file(
                _server_framework_stderr_path(server, cores_path),
                "bogo-ops-per-second-real-time",
            )
            benchmarks.append(
                {
                    **_benchmark_metafields(
                        server,
                        framework=cores_path,
                        benchmark_id=":".join([framework, "cpu_all"]),
                    ),
                    "config": {"cores": cores_per_path[cores_path]},
                    "score": float(line.split(": ")[1]),
                }
            )
    except Exception:
        # backfill with newer method - can be dropped once we deprecate stress_ng:cpu_all
        try:
            records = []
            with open(
                _server_framework_stdout_path(server, "stressngfull"), newline=""
            ) as f:
                rows = csv.reader(f, quoting=csv.QUOTE_NONNUMERIC)
                for row in rows:
                    records.append(row)
            for i in [0, len(records) - 1]:
                benchmarks.append(
                    {
                        **_benchmark_metafields(
                            server,
                            framework="stressngfull",
                            benchmark_id=":".join([framework, "cpu_all"]),
                        ),
                        "config": {"cores": records[i][0]},
                        "score": records[i][1],
                    }
                )
        except Exception as e:
            _log_cannot_load_benchmarks(server, framework, e, True)

    workload = "div16"
    try:
        records = []
        with open(
            _server_framework_stdout_path(server, "stressngfull"), newline=""
        ) as f:
            rows = csv.reader(f, quoting=csv.QUOTE_NONNUMERIC)
            for row in rows:
                records.append(row)
        for record in records:
            benchmarks.append(
                {
                    **_benchmark_metafields(
                        server,
                        framework="stressngfull",
                        benchmark_id=":".join([framework, workload]),
                    ),
                    "config": {"cores": record[0]},
                    "score": record[1],
                }
            )
        # best single and multi core performance
        bests = {"best1": records[0][1], "bestn": max([r[1] for r in records])}
        for k, v in bests.items():
            benchmarks.append(
                {
                    **_benchmark_metafields(
                        server,
                        framework="stressngfull",
                        benchmark_id=":".join([framework, k]),
                    ),
                    "score": v,
                }
            )
    except Exception as e:
        _log_cannot_load_benchmarks(server, framework, e, True)

    for framework in SERVER_CLIENT_FRAMEWORK_MAPS.keys():
        try:
            versions = _server_framework_meta(server, framework)["version"]
            # drop the build number at the end of the redis server version
            if framework == "redis":
                versions = sub(r" build=[a-zA-Z0-9]+", "", versions)

            records = []
            with open(
                _server_framework_stdout_path(server, framework), newline=""
            ) as f:
                rows = csv.DictReader(f, quoting=csv.QUOTE_NONNUMERIC)
                for row in rows:
                    if "connections" in row.keys():
                        row["connections_per_vcpus"] = row["connections"] / server.vcpus
                    records.append(row)

            framework_config = SERVER_CLIENT_FRAMEWORK_MAPS[framework]
            keys = framework_config["keys"]
            measurements = framework_config["measurements"]

            # don't care about threads, keep the records with the highest rps
            records = sorted(records, key=lambda x: (*[x[k] for k in keys], -x["rps"]))
            records = groupby(records, key=itemgetter(*keys))
            records = [next(group) for _, group in records]

            for record in records:
                for measurement in measurements:
                    score_field = measurement.split("-")[0]
                    if score_field == "throughput":
                        score_field = "rps"
                    score = record[score_field]
                    server_usrsys = record["server_usr"] + record["server_sys"]
                    client_usrsys = record["client_usr"] + record["client_sys"]
                    note = (
                        "CPU usage (server/client usr+sys): "
                        f"{round(server_usrsys, 4)}/{round(client_usrsys, 4)}."
                    )
                    if measurement.endswith("-extrapolated"):
                        note += f" Original RPS: {score}."
                        score = round(
                            score / server_usrsys * (server_usrsys + client_usrsys), 2
                        )
                    if measurement.startswith("throughput"):
                        # drop the "k" suffix and multiply by 1024
                        size = int(record["size"][:-1]) * 1024
                        score = score * size
                    benchmarks.append(
                        {
                            **_benchmark_metafields(
                                server,
                                framework=framework,
                                benchmark_id=":".join([framework, measurement]),
                                framework_version_fallback=versions,
                                override_framework_version=True,
                            ),
                            "config": {k: record[k] for k in keys},
                            "score": score,
                            "note": note,
                        }
                    )
        except Exception as e:
            _log_cannot_load_benchmarks(server, framework, e, True)

    framework = "membench"
    try:
        with open(_server_framework_stdout_path(server, framework), newline="") as fp:
            reader = csv.DictReader(fp)
            ram_scope_dict = {
                "read": False,
                "write": False,
                "copy": False,
                "latency": False,
            }
            cpu_cache_total_kib = (
                server.cpu_l3_cache_total
                or server.cpu_l2_cache_total
                or server.cpu_l1d_cache_total
            )
            for row in reader:
                operation = row["operation"]
                size_kb = int(float(row["size_kb"]))
                config = {"size_kb": size_kb}
                if operation == "latency":
                    score = float(row["latency_ns"])
                    if score == 0:
                        continue
                    benchmarks.append(
                        {
                            **_benchmark_metafields(
                                server,
                                framework=framework,
                                benchmark_id="membench:latency",
                            ),
                            "config": config,
                            "score": score,
                        }
                    )
                    if (
                        cpu_cache_total_kib is not None
                        and size_kb > cpu_cache_total_kib
                        and not ram_scope_dict[operation]
                    ):
                        ram_scope_dict[operation] = True
                        benchmarks.append(
                            {
                                **_benchmark_metafields(
                                    server,
                                    framework=framework,
                                    benchmark_id="membench:latency",
                                ),
                                "config": {"scope": "RAM"},
                                "score": score,
                            }
                        )
                elif operation in ("read", "write", "copy"):
                    score = float(row["bandwidth_mb_s"])
                    if score == 0:
                        continue
                    benchmarks.append(
                        {
                            **_benchmark_metafields(
                                server,
                                framework=framework,
                                benchmark_id=f"membench:bandwidth_{operation}",
                            ),
                            "config": config,
                            "score": score,
                        }
                    )
                    if (
                        cpu_cache_total_kib is not None
                        and size_kb > cpu_cache_total_kib
                        and not ram_scope_dict[operation]
                    ):
                        ram_scope_dict[operation] = True
                        benchmarks.append(
                            {
                                **_benchmark_metafields(
                                    server,
                                    framework=framework,
                                    benchmark_id=f"membench:bandwidth_{operation}",
                                ),
                                "config": {"scope": "RAM"},
                                "score": score,
                            }
                        )
    except Exception as e:
        _log_cannot_load_benchmarks(server, framework, e, True)

    framework = "llm_speed"
    # one folder per model (`llm__<subtask>`); the legacy `llm` folder is only used
    # for the models that have no subtask folder. Exit code 3 is the stop code of
    # a subtask, which keeps its partial rows as the final result.
    llm_models = set()
    for llm_folder in [*_server_subtasks(server, "llm"), "llm"]:
        legacy = llm_folder == "llm"
        try:
            exit_code = _server_framework_meta(server, llm_folder)["exit_code"]
            assert exit_code == 0 or (not legacy and exit_code == 3)
            rows = []
            with open(_server_framework_stdout_path(server, llm_folder), "r") as fp:
                for line in fp:
                    record = json.loads(line)
                    model_name = path.basename(record.get("model_filename", "unknown"))
                    if legacy and model_name in llm_models:
                        continue
                    measurement = "text_generation"
                    if record.get("n_prompt") != 0:
                        measurement = "prompt_processing"
                    tokens = record.get("n_prompt") + record.get("n_gen")
                    config = {
                        "model": model_name,
                        "tokens": tokens,
                    }
                    metafields = _benchmark_metafields(
                        server,
                        framework=llm_folder,
                        benchmark_id=":".join([framework, measurement]),
                    )
                    rows.append(
                        {
                            **metafields,
                            "config": config,
                            "score": float(record["avg_ts"]),
                            "note": _llm_resource_tracker_note(
                                model_name, record, measurement, metafields
                            ),
                        }
                    )
            benchmarks.extend(rows)
            if not legacy:
                llm_models.update(row["config"]["model"] for row in rows)
        except Exception as e:
            # a missing legacy folder is the normal case for migrated servers
            _log_cannot_load_benchmarks(server, llm_folder, e, True)

    framework = "nvbandwidth"
    try:
        with open(_server_framework_stdout_path(server, framework), "r") as fp:
            data = json.load(fp)["nvbandwidth"]
        # aborted runs (e.g. failed pattern check) still list the testcases
        # passed before the error, but the whole run is untrustworthy
        if data.get("error"):
            raise ValueError(f"nvbandwidth run aborted: {data['error']}")
        passed = {
            testcase["name"]: testcase
            for testcase in data["testcases"]
            if testcase.get("status") == "Passed"
        }
        gpu_count = 0
        for testcase in passed.values():
            matrix = testcase.get("bandwidth_matrix")
            if matrix:
                # columns are GPUs in all testcases (rows can be stacked blocks)
                gpu_count = max(gpu_count, len(matrix[0]))
        extend_environment = {
            "driver_version": data["Driver Version"],
            "cuda_version": data["CUDA Runtime Version"],
            "nvbandwidth_version": data["version"],
            "gpu_count": gpu_count,
            "p2p_supported": any(
                name.startswith("device_to_device_") for name in passed
            ),
        }
        for metric, source in (
            ("host_to_gpu", "host_to_all_memcpy_ce"),
            ("gpu_to_host", "all_to_host_memcpy_ce"),
        ):
            if source not in passed:
                continue
            benchmarks.append(
                {
                    **_benchmark_metafields(
                        server,
                        framework=framework,
                        benchmark_id=":".join([framework, "all", metric]),
                        extend_environment=extend_environment,
                    ),
                    "score": passed[source]["sum"],
                }
            )
        duplex_sources = [
            "host_to_all_bidirectional_memcpy_ce",
            "all_to_host_bidirectional_memcpy_ce",
        ]
        if all(source in passed for source in duplex_sources):
            benchmarks.append(
                {
                    **_benchmark_metafields(
                        server,
                        framework=framework,
                        benchmark_id=":".join([framework, "all", "duplex"]),
                        extend_environment=extend_environment,
                    ),
                    "score": min(passed[source]["sum"] for source in duplex_sources),
                }
            )
        for group, metric, source in (
            ("slot", "host_to_gpu", "host_to_device_memcpy_ce"),
            ("slot", "gpu_to_host", "device_to_host_memcpy_ce"),
            ("slot", "local_copy", "device_local_copy"),
            ("slot", "latency", "host_device_latency_sm"),
            ("p2p", "single", "device_to_device_memcpy_write_ce"),
            ("p2p", "duplex", "device_to_device_bidirectional_memcpy_write_ce"),
            ("p2p", "latency", "device_to_device_latency_sm"),
            ("p2p", "gather", "all_to_one_write_ce"),
        ):
            testcase = passed.get(source)
            if testcase is None:
                continue
            matrix = testcase["bandwidth_matrix"]
            directions = 1
            if len(matrix) == 3 * len(matrix[0]):
                # v0.6+ bidirectional tests stack the two directional blocks and
                # their Total, with `sum` covering only the Total block
                matrix = matrix[-len(matrix[0]) :]
                directions = 2
            elif len(matrix) > len(matrix[0]):
                _log_cannot_load_benchmarks(
                    server,
                    ":".join([framework, group, metric]),
                    f"unexpected {len(matrix)}x{len(matrix[0])} matrix",
                )
                continue
            cell_count = sum(cell != "N/A" for row in matrix for cell in row)
            if not cell_count:
                continue
            benchmarks.append(
                {
                    **_benchmark_metafields(
                        server,
                        framework=framework,
                        benchmark_id=":".join([framework, group, metric]),
                        extend_environment=extend_environment,
                    ),
                    "score": testcase["sum"] / cell_count / directions,
                }
            )
        sm = passed.get("host_to_device_memcpy_sm")
        ce = passed.get("host_to_device_memcpy_ce")
        if sm is not None and ce is not None and ce["sum"]:
            benchmarks.append(
                {
                    **_benchmark_metafields(
                        server,
                        framework=framework,
                        benchmark_id=":".join([framework, "efficiency", "sm_ce_ratio"]),
                        extend_environment=extend_environment,
                    ),
                    "score": min(sm["sum"] / ce["sum"], 1.0),
                }
            )
    except Exception as e:
        _log_cannot_load_benchmarks(server, framework, e, True)

    framework = "stressng_benchmarks"
    try:
        # lookup imports tables, which imports this module
        from .lookup import stress_ng_benchmark_id

        stressors = _server_framework_stdout_from_json(server, framework)["stressors"]
        benchmark_metafields = _benchmark_metafields(
            server, framework=framework, benchmark_id=framework
        )
        for method, by_cores in stressors.items():
            try:
                benchmark_id = stress_ng_benchmark_id(method)
                if benchmark_id is None:
                    _log_cannot_load_benchmarks(
                        server, framework, f"unknown stressor {method!r}"
                    )
                    continue
                for cores, result in by_cores.items():
                    if result is None:
                        continue
                    score = float(result["bogo_ops_per_sec"])
                    if score <= 0:
                        continue
                    cores_count = int(cores)
                    row = {
                        **benchmark_metafields,
                        "benchmark_id": benchmark_id,
                        "config": {
                            "cores": (
                                Parallelism.SINGLE
                                if cores_count == 1
                                else Parallelism.MULTI
                            )
                        },
                        "score": score,
                    }
                    benchmarks.append(row)
                    # 1-vCPU servers only have a "1" key, also emit MULTI so
                    # cores=multi filters still include them
                    if cores_count == 1 and server.vcpus == 1:
                        benchmarks.append(
                            {
                                **row,
                                "config": {"cores": Parallelism.MULTI},
                            }
                        )
            except Exception as e:
                _log_cannot_load_benchmarks(server, f"{framework}:{method}", e, True)
    except Exception as e:
        _log_cannot_load_benchmarks(server, framework, e, True)

    # add server related pgbench benchmark scores
    benchmarks.extend(_pgbench_benchmark_scores(server))

    return benchmarks


def _pgbench_benchmark_scores(
    resource: Union["Server", "Database"],
    framework_path_postfix: str = "_postgres_ro_durable",
) -> list[dict]:
    framework = "pgbench"
    framework_path = framework + framework_path_postfix
    if isinstance(resource, ServerBase):
        framework_stdout_path = _server_framework_stdout_path(resource, framework_path)
    else:
        framework_stdout_path = _database_framework_stdout_path(
            resource, framework_path
        )
    try:
        with open(framework_stdout_path, "r") as fp:
            data = json.load(fp)
            measurement = "heavy_read_only"
            profiles = data["sizes"][0]["profile"]
            extend_environment = {}
            database_engine_version = data.get("postgres", {}).get("server_version")
            if database_engine_version:
                extend_environment["database_engine_version"] = (
                    database_engine_version.split()[0]
                )
            benchmark_metafields = _benchmark_metafields(
                resource,
                framework=framework_path,
                benchmark_id=":".join([framework, measurement]),
                extend_environment=extend_environment,
            )
            base_environment = benchmark_metafields.get("environment", {})
            scores = [
                {
                    **benchmark_metafields,
                    "config": {"concurrency": int(profile["concurrency"])},
                    "score": profile["score"],
                    "environment": {
                        **base_environment,
                        "latency_avg_ms": profile["latency_avg_ms"],
                    },
                    "note": f"Latency: {profile['latency_avg_ms']} ms.",
                }
                for profile in profiles
            ]
            single_profile = next((p for p in profiles if p["concurrency"] == 1), None)
            if single_profile is not None:
                scores.append(
                    {
                        **benchmark_metafields,
                        "benchmark_id": ":".join([framework, measurement, "single"]),
                        "score": single_profile["score"],
                        "environment": {
                            **base_environment,
                            "latency_avg_ms": single_profile["latency_avg_ms"],
                        },
                        "note": f"Latency: {single_profile['latency_avg_ms']} ms.",
                    }
                )
            scores.append(
                {
                    **benchmark_metafields,
                    "benchmark_id": ":".join([framework, measurement, "peak"]),
                    "score": data["score"],
                    "environment": {
                        **base_environment,
                        "latency_avg_ms": data["latency_avg_ms"],
                        "peak_concurrency": data["peak_concurrency"],
                    },
                    "note": (
                        f"Latency: {data['latency_avg_ms']} ms, "
                        f"concurrency: {data['peak_concurrency']}."
                    ),
                }
            )
            return scores
    except Exception as e:
        _log_cannot_load_benchmarks(resource, framework_path, e, True)
    return []


def inspect_database_benchmarks(database: "Database") -> list[dict]:
    """Generate a list of BenchmarkScore-like dicts for the Database."""
    return _pgbench_benchmark_scores(
        database, framework_path_postfix="_postgres_dbaas_ro_durable"
    )


def _extract_manufacturer(name: str) -> str:
    """Extract the manufacturer from a CPU model name."""
    nl = name.strip().lower()
    for m in ["Intel", "AMD", "NVIDIA", "Microsoft", "Alibaba", "Ampere", "Hygon"]:
        if m.lower() in nl:
            return m
    for p in ["xeon"]:
        if p in nl:
            return "Intel"
    for p in ["epyc", "turin", "genoa"]:
        if p in nl:
            return "AMD"
    if "yitian" in nl:
        return "Alibaba"
    return None


def _extract_family(name: str) -> str:
    """Extract the family from a CPU model name."""
    nl = name.strip().lower()
    if "xeon" in nl:
        return "Xeon"
    for p in ["epyc", "turin", "genoa"]:
        if p in nl:
            return "EPYC"
    if "ampere" in nl:
        return "Ampere Altra"
    if "yitian" in nl:
        return "Yitian"
    return None


def _standardize_manufacturer(manufacturer):
    # standardize to short names
    if manufacturer == "Advanced Micro Devices, Inc.":
        return "AMD"
    if manufacturer == "Intel(R) Corporation":
        return "Intel"
    if manufacturer in ["Nvidia", "NVIDIA", "Tesla"]:
        return "NVIDIA"
    if manufacturer == "MICROSOFT CORPORATION":
        return "Microsoft"
    if manufacturer in ["Alibaba Cloud"]:
        return "Alibaba"
    # drop invalid manufacturers
    if manufacturer in [
        "(invalid)",
        "Not Specified",
        "QEMU",
        "Google",
        "Amazon EC2",
    ]:
        return None
    # drop the copyright symbol
    manufacturer = sub(r"(\([rRcC]\)|®|©)", "", manufacturer)
    # rest should be fine
    return manufacturer.strip()


def _standardize_cpu_family(family):
    if family in ["Other", "<OUT OF SPEC>"]:
        return None
    for prefix in ["Ampere "]:
        if family.startswith(prefix):
            family = family[len(prefix) :].lstrip()
    return family


def _standardize_cpu_model(model):
    model = model.strip()
    if model in [
        "Not Specified",
        "NotSpecified",
        "(invalid)",
        "GENUINE INTEL(R) 0000",
        "pc-i440fx-9.2",
    ]:
        return None
    for prefix in [
        "Alibaba",
        "Hygon",
        "Intel®",
        "Intel",
        "INTEL",
        "AMD",
        "(R)",
        "Xeon®",
        "Xeon",
        "XEON",
        "EPYC ",
        "EPYC™ ",
        "EPYC-",
        "AWS ",
        "(R)",
        "™",
        "Platinum",
        "PLATINUM",
        "Gold",
        "CPU",
        "Core Processor ",
        "Processor",
        "(Broadwell, no TSX, IBRS)",
        "(Ice Lake)",
        "(Cascadelake)",
        "(Cascade Lake)",
        "(Skylake)",
        "(Skylake, IBRS)",
        "(Skylake, IBRS, no TSX)",
        "(Cooper Lake)",
        "(Sapphire Rapid)",
        "(Sapphire Rapids)",
        "(Emerald Rapids)",
        "(EMR)",
        "EMR ",
        "Genoa",
        "Milan",
        "Rome",
        "ROME",
        "Turin-C",
        "Turin",
        "Platinum",
        "Gold",
        "Processor",
    ]:
        if model.startswith(prefix):
            model = model[len(prefix) :].lstrip()
    # drop trailing "CPU @ 2.50GHz"
    model = sub(r"( CPU)? ?@ \d+\.\d+GHz$", "", model)
    # drop trailing "48-Core Processor" or "48-Core"
    model = sub(r"( \d+-Core)?( Processor)?$", "", model)
    # drop anything after a slash
    model = sub(r"/.*$", "", model)
    # or an odd unicode paren start
    model = sub(r"（.*$", "", model)
    # at least product family is known
    if model == "Intel Core Processor (Haswell, no TSX)":
        return "Haswell"
    if model == "EPYC-Genoa":
        return "Genoa"
    if model == "EPYC-Milan":
        return "Milan"

    if model.strip() == "":
        return None
    return model


def _standardize_gpu_count(
    gpu_model: str | None = None,
    gpu_count: int | float = 0,
    gpu_memory: int = 0,
    description: str | None = None,
) -> float:
    """Extract GPU count from model name suffixes or machine description.

    Parses model patterns like:
        "/4" -> 0.25
        "*1/2" -> 0.5
        "*1/12" -> 0.0833
        "*1" -> 1
        (no suffix) -> fall through

    And description patterns (e.g. GCP G4 vGPU machine types):
        "1/8 NVIDIA RTX PRO 6000 GPU" -> 0.125
        "4 NVIDIA H100 GPU" -> 4

    Returns:
        Fractional GPU counts rounded to 4 decimal places, whole counts as int.
        If no fraction is found, returns the original gpu_count.
    """
    if gpu_model:
        gpu_model = gpu_model.strip()

        if gpu_memory and not gpu_count:
            # AWS g6f and gr6f instances
            if gpu_model == "L4":
                # L4 GPU has 22888 MiB total memory
                return round(gpu_memory / 22888, 4)

        # Match patterns like "*1/4" or "/4" at the end
        fractional_match = match(r".*(\*(\d+))?/(\d+)$", gpu_model)
        if fractional_match:
            numerator = (
                int(fractional_match.group(2)) if fractional_match.group(2) else 1
            )
            denominator = int(fractional_match.group(3))
            if denominator > 0:
                return round(numerator / denominator, 4)

        # Match pattern like "*1" at the end (whole number multiplier)
        multiplier_match = match(r".*\*(\d+)$", gpu_model)
        if multiplier_match:
            return int(multiplier_match.group(1))

    # GCP encodes fractional vGPUs only in the machine type description
    # https://cloud.google.com/compute/docs/accelerator-optimized-machines#g4_machine_types
    if description:
        description_match = search(r"(\d+)(?:/(\d+))? NVIDIA\b", description)
        if description_match:
            numerator = int(description_match.group(1))
            if description_match.group(2):
                return round(numerator / int(description_match.group(2)), 4)
            return numerator

    return gpu_count


def _standardize_gpu_model(model, server=None):
    model = model.strip()
    if model in ["", "0", "NULL", "NA", "N/A"]:
        return None
    for prefix in [
        "NVIDIA ",
        "Tesla ",
        "Radeon Pro ",
        "Nvidia Tesla ",
        "Gaudi ",
        "Quadro ",
        "GeeForce ",
        "AMD ",
        "Xilinx ",
        "NETINT ",
        "INTEL ",
        "intel ",
    ]:
        if model.startswith(prefix):
            model = model[len(prefix) :].lstrip()
    # AliCloud GPUSpec spellings
    if model == "ARRIA 10 GX 1150":
        model = "Arria 10 GX 1150"
    if model == "VU9p":
        model = "VU9P"
    if model == "AGF 027":
        model = "AGF027"
    if model == "MI-308X":
        model = "MI308X"
    if model == "5880":
        model = "RTX 5880"
    if model == "nvidia-a100-80gb":
        model = "A100-SXM4-80GB"
    if model == "nvidia-b200":
        model = "B200"
    if model == "nvidia-h200-141gb":
        model = "H200"
    if model == "nvidia-rtx-pro-6000":
        model = "RTX PRO 6000"
    if model == "nvidia-gb200":
        model = "GB200"
    if model == "nvidia-gb300":
        model = "GB300"
    # GCP TPU VMs expose the machine-series accelerator type, not the version
    if model in ["ct3", "ct3p"]:
        model = "v3"
    if model in ["ct5l", "ct5lp"]:
        model = "v5e"
    if model == "ct5p":
        model = "v5p"
    if model == "ct6e":
        model = "v6e"
    # Google writes "TPU7x", normalize to v7x to match v5e/v6e
    if model in ["tpu7x", "TPU7x"]:
        model = "v7x"
    # migrate earlier "TPU v5e"-style display names
    if model.startswith("TPU "):
        model = model.removeprefix("TPU ")
    if server and server["vendor_id"] and server["server_id"] == "p4de.24xlarge":
        model = "A100-SXM4-40GB"
    if model in ["RTX 5880 Ada", "RTX5880"]:
        return "RTX 5880"
    if model == "RTX6000":
        return "RTX 6000"
    if model in [
        "RTX PRO 6000",
        "RTX PRO 6000 Blackwell",
        "RTX PRO Server 6000",
        "RTX PRO 6000 Blackwell Server Edition",
    ]:
        return "RTX PRO 6000"
    if model == "T4g":
        return "T4G"
    # drop too specific parts
    model = sub(r" NVL$", "", model)
    model = sub(r"-SXM[0-9]-[0-9]*GB$", "", model)
    model = sub(r" [0-9]*GB (HBM3|PCIe)$", "", model)
    model = sub(r"( |-)[0-9]*GB?$", "", model)
    model = sub(r"-PCI(e|E)$", "", model)
    model = sub(r"-virt1$", "", model)
    # strip fractional suffixes already handled by _standardize_gpu_count
    # (e.g. AliCloud "P4*1/4" or "T4/8")
    model = sub(r"(\*1)?/\d+$", "", model)
    # yes, sometimes it's written out that there's 1
    model = sub(r"\*1$", "", model)
    # NVIDIA styles the brand as "RTX PRO" (all-caps PRO):
    # https://www.nvidia.com/en-us/products/workstations/professional-desktop-gpus/
    if model[:7].upper() == "RTX PRO":
        model = "RTX PRO" + model[7:]
    return model


def _standardize_gpu_family(server):
    family = server.get("accelerator_family")
    model = server.get("accelerator_model") or ""
    if "A100" in model:
        family = "Ampere"
    if "K80" in model:
        family = "Kepler"
    if "H100" in model or "H200" in model:
        family = "Hopper"
    # RTX PRO series (6000, 5000, 4500 etc.) are Blackwell:
    # https://www.nvidia.com/en-us/products/workstations/professional-desktop-gpus/
    if (
        "B200" in model
        or "GB200" in model
        or "GB300" in model
        or model.upper().startswith("RTX PRO")
    ):
        family = "Blackwell"
    if "L4" in model:
        family = "Ada Lovelace"
    # non-PRO RTX 6000 is either the RTX 6000 Ada Generation (48 GB, Ada Lovelace):
    # https://www.nvidia.com/en-us/products/workstations/rtx-6000/
    # or the earlier Quadro RTX 6000 (24 GB, Turing):
    # https://www.nvidia.com/en-gb/products/workstations/quadro/rtx-6000/
    if model == "RTX 6000":
        memory = server.get("accelerator_memory_min")
        if memory == 48 * 1024:
            family = "Ada Lovelace"
        elif memory == 24 * 1024:
            family = "Turing"
    if model in ["v3", "v5e", "v5p", "v6e", "v7x"] or model.startswith("TPU"):
        family = "TPU"
    if "V520" in model:
        family = "Radeon Pro Navi"
    if "HL-205" in model:
        family = "Gaudi"
    return family


# Manufacturer of the standardized accelerator models, used when the vendor
# does not report the manufacturer.
_ACCELERATOR_MANUFACTURERS = {
    **dict.fromkeys(
        [
            "A10",
            "A30",
            "A100",
            "A800",
            "B200",
            "GA107",
            "GB200",
            "GB300",
            "GeForce GTX 1060",
            "GeForce GTX 1070",
            "GeForce GTX 1080 Ti",
            "H100",
            "H200",
            "K80",
            "L4",
            "M40",
            "M60",
            "P100",
            "P4",
            "RTX 5880",
            "RTX 6000",
            "RTX PRO 6000",
            "T4",
            "T4G",
            "V100",
        ],
        "NVIDIA",
    ),
    **dict.fromkeys(
        ["Alveo U250", "MI25", "MI300X", "MI308X", "S7150", "V620", "V710"], "AMD"
    ),
    **dict.fromkeys(["Arria 10 GX 1150", "SG1"], "Intel"),
    "AGF027": "Altera",
    "VU9P": "Xilinx",
    "T408": "NETINT",
    # Hanguang 800
    "ALINPU 800": "T-Head",
    # Zhenwu 810E
    "PPU 810": "T-Head",
}


def _dropna(text: str) -> str:
    if text in ["N/A"]:
        return None
    return text


def _gpu_details(gpu: xmltree.Element) -> dict:
    res = {}
    res["manufacturer"] = _standardize_manufacturer(gpu.find("product_brand").text)
    res["family"] = gpu.find("product_architecture").text
    res["model"] = gpu.find("product_name").text
    memstring = gpu.find("fb_memory_usage").find("total").text
    # TODO move computer_readable from sc-inspector to here or sc-helpers?
    res["memory"] = int(memstring[:-4])
    res["firmware_version"] = _dropna(gpu.find("gsp_firmware_version").text)
    res["bios_version"] = _dropna(gpu.find("vbios_version").text)
    for clock in ["graphics_clock", "sm_clock", "mem_clock", "video_clock"]:
        clockstring = gpu.find("max_clocks").find(clock).text
        res[clock] = int(clockstring[:-4])
    # fix known issues in hypervisor reports
    if res["manufacturer"] == "Quadro RTX":  # OVH / rtx5000 series
        res["manufacturer"] = "NVIDIA"
    return res


def _gpus_details(gpus: List[xmltree.Element]) -> List[dict]:
    return [_gpu_details(gpu) for gpu in gpus]


def _gpu_most_common(gpus: List[dict], field: str) -> str:
    return mode([gpu[field] for gpu in gpus])


def _find_storage_disks_from_lsblk(
    lsblk_data: dict | Exception,
    lsblk_discard_data: dict | Exception,
    lsblk_topo_data: dict | Exception,
    server: ServerBase,
) -> List[Disk]:
    """Find storage devices in lsblk JSON outputs.
    Currently, lsblk_discard and lsblk_topo are not used; they are included here for future expansion if needed.
    """

    if isinstance(lsblk_data, Exception):
        return []

    disks: List[Disk] = []

    # Info from sc_runner/resources
    _boot_from_attached_network_drive = {
        "alicloud": True,
        "aws": True,
        "azure": True,
        "gcp": True,
        "hcloud": False,
        "oci": True,
        "ovh": False,
        "upcloud": True,
        "vultr": False,
    }
    # Performance class for virtio-scsi root disks (vendors above with False)
    _virtio_root_storage_type = {
        "hcloud": StorageType.NVME_SSD,
        "ovh": StorageType.SSD,
        "vultr": StorageType.NVME_SSD,
    }

    for d in lsblk_data.get("blockdevices", []):
        subsystems = d.get("subsystems", "")
        name = d.get("name", "")
        size_bytes = d.get("size", 0)
        size_gb = size_bytes // 1000**3
        nvme_match = match(r"nvme(\d+)", name)
        nvme_storage_count = int(nvme_match.group(1)) if nvme_match else -1
        model = (d.get("model") or "").strip()
        if server.vendor_id == "gcp" and model:
            # the boot Persistent Disk is not always nvme0 (or it is sda), but it's
            # named "nvme_card-pd" while local SSDs are "nvme_card" or "nvme_card<N>"
            is_local_nvme = nvme_match is not None and not model.endswith("-pd")
        else:
            # attached boot network drive is always first
            is_local_nvme = nvme_storage_count >= (
                1 if _boot_from_attached_network_drive[server.vendor_id] else 0
            )
        if is_local_nvme:
            disks.append(
                Disk(
                    size=size_gb,
                    storage_type=StorageType.NVME_SSD,
                    # description is only used for ordering drives
                    description=str(nvme_storage_count),
                )
            )
        # Local/root disk presented as virtio-scsi (Hetzner, OVH, Vultr)
        if (
            not _boot_from_attached_network_drive[server.vendor_id]
            and name == "sda"
            and subsystems == "block:scsi:virtio:pci"
        ):
            disks.append(
                Disk(
                    size=size_gb,
                    storage_type=_virtio_root_storage_type[server.vendor_id],
                )
            )

    return disks


def _find_storage_disks_from_lshw(
    node: dict, disks: List[Disk], server: ServerBase
) -> None:
    """Recursively find storage devices in lshw JSON output."""
    node_class = node.get("class", "")

    if node_class == "storage":
        for child in node.get("children", []):
            if child.get("class") == "disk" and "size" in child:
                size_gb = child.get("size", 0) // 1000**3
                device_type = _determine_storage_type(node, child, server)
                # GCP Persistent Disk is added manually, not bundled
                if device_type is None:
                    continue
                disks.append(
                    Disk(
                        size=size_gb,
                        storage_type=device_type,
                        description=node.get("product", "").lower(),
                    )
                )

    # Recurse into children
    for child in node.get("children", []):
        _find_storage_disks_from_lshw(child, disks, server)


def _determine_storage_type(
    parent_node: dict, disk_node: dict, server: ServerBase
) -> StorageType | None:
    """Determine disk type based on parent controller and disk properties."""
    vendor_id = server.vendor_id
    storage_product = parent_node.get("product", "").lower()
    disk_description = disk_node.get("description", "").lower()

    if vendor_id == "gcp" and "-pd" in storage_product:
        return None

    if vendor_id == "aws" and "amazon elastic block store" in storage_product:
        return StorageType.SSD

    if vendor_id == "upcloud" and "virtio block device" in storage_product:
        return StorageType.SSD

    if "nvme" in disk_description:
        return StorageType.NVME_SSD

    return StorageType.SSD


def _parse_storage_info(
    lshw_data: dict | Exception,
    lsblk_data: dict | Exception,
    lsblk_discard_data: dict | Exception,
    lsblk_topo_data: dict | Exception,
    server: ServerBase,
) -> StorageInfo:
    """Parse lsblk and lshw JSONs and extract storage information."""

    def sort_by_storage_product(d: Disk):
        """Sort disks by storage product name characteristics and size."""
        numbers = search(r"(\d+)", d.description or "")
        desc_length = len(d.description) if d.description else 0
        if numbers:
            return 0, int(numbers.group(1)), desc_length, d.size
        else:
            return 1, 0, desc_length, d.size

    storage_info = StorageInfo()

    if not isinstance(lsblk_data, Exception):
        storage_info.storages = _find_storage_disks_from_lsblk(
            lsblk_data, lsblk_discard_data, lsblk_topo_data, server
        )

    if not isinstance(lshw_data, Exception) and not storage_info:
        _find_storage_disks_from_lshw(lshw_data, storage_info.storages, server)

    if storage_info.storages:
        storage_info.storages.sort(key=sort_by_storage_product)
        # Remove descriptions because they are not informative enough
        for disk in storage_info.storages:
            disk.description = None
        largest_disk = max(storage_info.storages, key=lambda d: d.size)
        storage_info.storage_type = largest_disk.storage_type
        storage_info.storage_size = sum(d.size for d in storage_info.storages)

    return storage_info


def _share_disk_speeds(server: dict, vendor_storage_size: int) -> None:
    """Share the vendor-published speed totals over the inspected disks.

    Inspected disks (GCP override) have no speed. The vendor totals cover identical
    disks, so each disk gets the share of its size in the vendor-reported storage
    size: robust when the inspector sees a different number of disks.
    """
    disks = server.get("storages") or []
    if not vendor_storage_size or not all(isinstance(d, Disk) for d in disks):
        return
    if any(getattr(d, field) for d in disks for field in DISK_SPEED_FIELDS):
        return
    # all (or more) disks seen: divide by their sum, so the shares add up to the
    # total (inspected sizes are rounded down, e.g. 2x 402 GB vs 805 GB from the
    # vendor); fewer disks seen: each gets its share of the vendor size
    inspected_size = sum(d.size for d in disks)
    if inspected_size >= 0.99 * vendor_storage_size:
        vendor_storage_size = inspected_size
    for disk in disks:
        for field in DISK_SPEED_FIELDS:
            total = server.get(f"storage_{field}")
            if total:
                setattr(disk, field, round(total * disk.size / vendor_storage_size))


def inspect_update_server_dict(server: dict) -> dict:
    """Update a Server-like dict based on inspector data."""
    server_obj = ServerBase.model_validate(server)

    lookups = {
        "dmidecode_cpu": lambda: _server_dmidecode_section(
            server_obj, "Processor Information"
        ),
        "dmidecode_cpus": lambda: _server_dmidecode_sections(
            server_obj, "Processor Information"
        ),
        "dmidecode_memory": lambda: _server_dmidecode_section(
            server_obj, "Memory Device"
        ),
        "dmidecode_memory_devices": lambda: _server_dmidecode_sections(
            server_obj, "Memory Device"
        ),
        "lscpu": lambda: _server_lscpu(server_obj),
        "lshw": lambda: _server_lshw(server_obj),
        "lstopo": lambda: _server_lstopo(server_obj),
        "lsblk": lambda: _server_lsblk(server_obj),
        "lsblk_discard": lambda: _server_lsblk_discard(server_obj),
        "lsblk_topo": lambda: _server_lsblk_topo(server_obj),
        "nvidiasmi": lambda: _server_nvidiasmi(server_obj),
        "virtualization": lambda: _server_virtualization(server_obj),
        "stressngfull": lambda: _server_stressngfull(server_obj),
        "gpu": lambda: lookups["nvidiasmi"].find("gpu"),
        "gpus": lambda: lookups["nvidiasmi"].findall("gpu"),
    }
    for k, f in lookups.items():
        try:
            lookups[k] = f()
        except Exception as e:
            lookups[k] = Exception(str(e))

    def lscpu_lookup(field: str):
        return _listsearch(lookups["lscpu"], "field", field)["data"]

    # Parse lsblk/lshw storage info once (default StorageInfo instance if lsblk/lshw lookup failed)
    inspector_storage_info = _parse_storage_info(
        lookups["lshw"],
        lookups["lsblk"],
        lookups["lsblk_discard"],
        lookups["lsblk_topo"],
        server_obj,
    )

    # Parse CPU cache info once (empty dict if lscpu lookup failed)
    cpu_cache_info = (
        {}
        if isinstance(lookups["lscpu"], Exception)
        else _get_cpu_cache_info(lookups["lscpu"], lookups["lstopo"])
    )

    def get_cpu_speed():
        """Extract CPU speed from lscpu or dmidecode."""
        # lscpu is more reliable, extracting from "Model name: ... @ X.XGHz"
        speed = None
        with suppress(Exception):
            cpu_model = lscpu_lookup("Model name:")
            match = search(r" @ ([0-9\.]*)GHz$", cpu_model)
            if match:
                speed = float(match.group(1))
        # fall back to dmidecode
        if not speed:
            with suppress(Exception):
                # use 1st CPU's speed, convert to Ghz
                cpu = lookups["dmidecode_cpu"]
                speed = cpu["Max Speed"] / 1e9
                # 2 GHz is the hardcoded default of QEMU, not the real speed
                # https://github.com/qemu/qemu/blob/v10.2.0/hw/smbios/smbios.c
                if cpu["Manufacturer"] == "QEMU" and speed == 2:
                    speed = None
        # 2 GHz CPU speed is a lie at GCP
        if server_obj.vendor_id == "gcp" and speed == 2:
            speed = None
        return speed

    def get_cpu_manufacturer():
        """Extract CPU manufacturer from lscpu or dmidecode."""
        with suppress(Exception):
            cpu_model = lscpu_lookup("Model name:")
            for manufacturer in ["Intel", "AMD", "Ampere"]:
                if manufacturer.lower() in cpu_model.lower():
                    return manufacturer
        # fall back to dmidecode
        with suppress(Exception):
            return _standardize_manufacturer(lookups["dmidecode_cpu"]["Manufacturer"])
        # no CPU manufacturer data available
        return None

    def get_cpu_family():
        """Extract CPU family from lscpu or dmidecode."""
        with suppress(Exception):
            cpu_model = lscpu_lookup("Model name:")
            for family in ["Xeon", "EPYC", "Altra"]:
                if family.lower() in cpu_model.lower():
                    return family
        # fall back to dmidecode
        with suppress(Exception):
            return _standardize_cpu_family(lookups["dmidecode_cpu"]["Family"])
        # no CPU family data available
        return None

    def get_cpu_model():
        """Extract CPU model from lscpu or dmidecode."""
        with suppress(Exception):
            return _standardize_cpu_model(lscpu_lookup("Model name:"))
        with suppress(Exception):
            return _standardize_cpu_model(lookups["dmidecode_cpu"]["Version"])
        return None

    def calculate_ecpus():
        """Calculate ecpus from stressngfull."""
        stressngfull = lookups.get("stressngfull")
        if (
            isinstance(stressngfull, Exception)
            or not isinstance(stressngfull, list)
            or not stressngfull
        ):
            return None
        with suppress(Exception):
            best1_score = stressngfull[0][1]
            bestn_score = max(score for _, score in stressngfull)
            return round(bestn_score / best1_score, 1)
        return None

    def get_memory_amount_actual():
        """Extract memory amount from lstopo, lshw or dmidecode."""
        return (
            _parse_lstopo_memory_amount_mib(lookups["lstopo"])
            or _parse_lshw_memory_amount_mib(lookups["lshw"])
            or _parse_dmidecode_memory_amount_mib(lookups["dmidecode_memory_devices"])
            or None
        )

    mappings = {
        "vcpus": lambda: int(lscpu_lookup("CPU(s):")),
        "cpu_cores": lambda: (
            int(lscpu_lookup("Core(s) per socket:")) * int(lscpu_lookup("Socket(s):"))
        ),
        "cpu_speed": get_cpu_speed,
        "cpu_manufacturer": get_cpu_manufacturer,
        "cpu_family": get_cpu_family,
        "cpu_model": get_cpu_model,
        "cpu_l1d_cache": lambda: cpu_cache_info.get("L1d", {}).get("per_instance_KiB"),
        "cpu_l1d_cache_total": lambda: cpu_cache_info.get("L1d", {}).get("total_KiB"),
        "cpu_l1i_cache": lambda: cpu_cache_info.get("L1i", {}).get("per_instance_KiB"),
        "cpu_l1i_cache_total": lambda: cpu_cache_info.get("L1i", {}).get("total_KiB"),
        "cpu_l2_cache": lambda: cpu_cache_info.get("L2", {}).get("per_instance_KiB"),
        "cpu_l2_cache_total": lambda: cpu_cache_info.get("L2", {}).get("total_KiB"),
        "cpu_l3_cache": lambda: cpu_cache_info.get("L3", {}).get("per_instance_KiB"),
        "cpu_l3_cache_total": lambda: cpu_cache_info.get("L3", {}).get("total_KiB"),
        "cpu_flags": lambda: lscpu_lookup("Flags:").split(" "),
        "ecpus": calculate_ecpus,
        "scalability": lambda: (
            round(server["ecpus"] / server["vcpus"] * 100, 2)
            if server.get("ecpus") is not None and server.get("vcpus") is not None
            else None
        ),
        "hw_virt": lambda: lookups["virtualization"].get("kvm", None),
        "memory_amount_actual": get_memory_amount_actual,
        "memory_generation": lambda: DdrGeneration[lookups["dmidecode_memory"]["Type"]],
        # convert to Mhz
        "memory_speed": lambda: int(lookups["dmidecode_memory"]["Speed"]) / 1e6,
        "accelerators": lambda: _gpus_details(lookups["gpus"]),
        "accelerator_manufacturer": lambda: _gpu_most_common(
            server["accelerators"], "manufacturer"
        ),
        "accelerator_family": lambda: _gpu_most_common(
            server["accelerators"], "family"
        ),
        "accelerator_model": lambda: _gpu_most_common(server["accelerators"], "model"),
        # skip update if there is no HW-inspected GPU info
        "accelerator_count": lambda: (
            len(server["accelerators"]) if len(server["accelerators"]) else None
        ),
        # nvidia-smi only reports GPUs
        "accelerator_type": lambda: (
            AcceleratorType.GPU
            if isinstance(lookups["gpus"], list) and lookups["gpus"]
            else None
        ),
        "accelerator_memory_min": lambda: min(
            [gpu["memory"] for gpu in server["accelerators"]]
        ),
        # skip update (keep unknown vendor data) if there is no HW-inspected GPU info
        "accelerator_memory_total": lambda: (
            sum([gpu["memory"] for gpu in server["accelerators"]])
            if server["accelerators"]
            else None
        ),
        # skip storage update if lshw parsing failed or API data is present
        "storage_type": lambda: (
            inspector_storage_info.storage_type if inspector_storage_info else None
        ),
        "storage_size": lambda: (
            inspector_storage_info.storage_size if inspector_storage_info else None
        ),
        "storages": lambda: (
            inspector_storage_info.storages if inspector_storage_info else None
        ),
        "average_time_to_start": lambda: _server_average_time_to_start(server_obj),
    }

    def override_mapping(server, field, inspector_data):
        """Decide whether to override vendor-provided server data with inspector data.

        Args:
            server: Server-like dict with vendor-provided data.
            field: Server table column name.
            inspector_data: New data provided by inspector.

        Returns:
            The data provided by inspector, or the vendor.
        """
        vendor_id = server.get("vendor_id")
        vendor_data = server.get(field)

        # TODO drop once we have full lsblk coverage
        # always override GCP fields where vendor data is known to be missing
        storage_fields = ["storage_type", "storage_size", "storages"]
        if vendor_id == "gcp" and field in ["accelerator_model", *storage_fields]:
            return inspector_data
        # don't trust HDD/SSD inspection data at other vendors yet
        if vendor_id != "gcp" and field in storage_fields:
            return vendor_data

        # keep inspector data for detailed fields that's not available from vendor API
        if (
            field == "accelerators"
            and inspector_data
            and isinstance(inspector_data, list)
            and len(inspector_data) > 0
            and inspector_data[0].get("bios_version")
        ):
            return inspector_data
        # never override vendor data with None
        if inspector_data is None:
            return vendor_data
        # return inspector data if vendor data is missing
        if not vendor_data:
            return inspector_data
        # last resort: keep vendor data
        return vendor_data

    for k, f in mappings.items():
        try:
            newval = f()
            if newval is not None:
                server[k] = override_mapping(server, k, newval)
        except Exception as e:
            _log_cannot_update_server(server_obj, k, e)

    # GCP storages are replaced by the inspected disks, which have no speed
    if server.get("vendor_id") == "gcp":
        _share_disk_speeds(server, server_obj.storage_size)

    # standardize GPU model / fractional count (suffixes stripped from model)
    if server.get("accelerator_model"):
        server["accelerator_count"] = _standardize_gpu_count(
            server["accelerator_model"],
            server.get("accelerator_count", 0),
            server.get("accelerator_memory_total", 0),
            description=server.get("description"),
        )
        server["accelerator_model"] = _standardize_gpu_model(
            server["accelerator_model"], server
        )
        server["accelerator_family"] = _standardize_gpu_family(server)
        if not server.get("accelerator_manufacturer"):
            server["accelerator_manufacturer"] = _ACCELERATOR_MANUFACTURERS.get(
                server["accelerator_model"]
            )

    return server
