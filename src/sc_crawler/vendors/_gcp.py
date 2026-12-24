"""Inventory of Google Cloud Platform via its APIs: servers, storages, traffic, IPv4 addresses and managed PostgreSQL (Cloud SQL), with their prices."""

from datetime import date, datetime
from functools import cache
from logging import DEBUG, WARNING
from re import compile as recompile
from re import sub
from typing import List, Optional

from cachier import cachier
from google.auth import default
from google.cloud import billing_v1, compute_v1
from googleapiclient.discovery import build

from ..inspector import _standardize_gpu_count
from ..logger import logger
from ..lookup import map_compliance_frameworks_to_vendor
from ..sentry import sentry_capture_or_raise
from ..table_fields import (
    AcceleratorType,
    Allocation,
    CpuAllocation,
    CpuArchitecture,
    DatabaseEngine,
    DatabaseHaLevel,
    DatabaseHaStrategy,
    DatabaseSecurityFeature,
    DatabaseStorageScope,
    DatabaseWireProtocol,
    Hypervisor,
    PriceUnit,
    Status,
    StorageType,
    TrafficDirection,
)
from ..tables import (
    Vendor,
)
from ..utils import (
    _GIB_TO_GB,
    _HOURS_PER_MONTH,
    _MIB_PER_GIB,
    _MIB_TO_MB,
    nesteddefaultdict,
    scmodels_to_dict,
)
from ..vendor_helpers import (
    add_vendor_id,
    bootable_storage_ids,
    parallel_fetch_servers,
    preprocess_servers,
    split_disk_speed,
)

# ##############################################################################
# Cached gcp client wrappers


@cache
def _project_id() -> str:
    """Returns the project id for the current user as per Application Default Credentials."""
    return default()[1]


def _paginate_list(client, zone=None, region=None):
    if zone:
        pager = client.list(project=_project_id(), zone=zone)
    elif region:
        pager = client.list(project=_project_id(), region=region)
    else:
        pager = client.list(project=_project_id())
    items = []
    for page in pager.pages:
        for item in page.items:
            items.append(item)
    return items


@cachier()
def _regions() -> List[compute_v1.types.compute.Region]:
    # example regions.list response:
    # {
    #     'kind': 'compute#regionList',
    #     'id': 'projects/example-project/regions',
    #     'items': [
    #         {
    #             'kind': 'compute#region',
    #             'id': '1610',
    #             'creationTimestamp': '1969-12-31T16:00:00.000-08:00',
    #             'name': 'africa-south1',
    #             'description': 'africa-south1',
    #             'status': 'UP',
    #             'zones': [
    #                 'https://www.googleapis.com/compute/v1/projects/example-project/zones/africa-south1-b',
    #                 'https://www.googleapis.com/compute/v1/projects/example-project/zones/africa-south1-a',
    #                 'https://www.googleapis.com/compute/v1/projects/example-project/zones/africa-south1-c'
    #             ],
    #             'quotas': [
    #                 {
    #                     'metric': 'CPUS',
    #                     'limit': 300,
    #                     'usage': 0
    #                 },
    #                 {
    #                     'metric': 'DISKS_TOTAL_GB',
    #                     'limit': 102400,
    #                     'usage': 0
    #                 },
    #                 {
    #                     'metric': 'SNAPSHOTS',
    #                     'limit': 10000,
    #                     'usage': 0
    #                 },
    #                 # ...
    #             ],
    #             'selfLink': 'https://www.googleapis.com/compute/v1/projects/example-project/regions/africa-south1',
    #             'supportsPzs': True
    #         },
    #         # ...
    #     ],
    #     'selfLink': 'https://www.googleapis.com/compute/v1/projects/example-project/regions'
    # }
    return _paginate_list(compute_v1.RegionsClient())


@cachier()
def _zones() -> List[compute_v1.types.compute.Zone]:
    # example zones.list response:
    # {
    #     'kind': 'compute#zoneList',
    #     'id': 'projects/example-project/zones',
    #     'items': [
    #         {
    #             'kind': 'compute#zone',
    #             'id': '2231',
    #             'creationTimestamp': '1969-12-31T16:00:00.000-08:00',
    #             'name': 'us-east1-b',
    #             'description': 'us-east1-b',
    #             'status': 'UP',
    #             'region': 'https://www.googleapis.com/compute/v1/projects/example-project/regions/us-east1',
    #             'selfLink': 'https://www.googleapis.com/compute/v1/projects/example-project/zones/us-east1-b',
    #             'availableCpuPlatforms': [
    #                 'ARM Generic',
    #                 'Intel Broadwell',
    #                 'Intel Cascade Lake',
    #                 'Intel Emerald Rapids',
    #                 # ...
    #             ],
    #             'supportsPzs': False
    #         },
    #         # ...
    #     ],
    #     'selfLink': 'https://www.googleapis.com/compute/v1/projects/example-project/zones'
    # }
    return _paginate_list(compute_v1.ZonesClient())


@cachier(separate_files=True)
def _servers(zone: str) -> List[compute_v1.types.compute.MachineType]:
    """List all machine types available in a Zone.

    Reference: <https://cloud.google.com/compute/docs/reference/rest/v1/machineTypes>."""
    # example machineTypes.list response:
    # {
    #     'kind': 'compute#machineTypeList',
    #     'id': 'projects/example-project/zones/us-central1-a/machineTypes',
    #     'items': [
    #         {
    #             'kind': 'compute#machineType',
    #             'id': '1720367',
    #             'creationTimestamp': '1969-12-31T16:00:00.000-08:00',
    #             'name': 'a3-edgegpu-8g',
    #             'description': 'Accelerator Optimized: 8 NVIDIA H100 GPU, 208 vCPUs, 1872GB RAM',
    #             'guestCpus': 208,
    #             'memoryMb': 1916928,
    #             'imageSpaceGb': 0,
    #             'maximumPersistentDisks': 128,
    #             'maximumPersistentDisksSizeGb': '524288',
    #             'zone': 'us-central1-a',
    #             'selfLink': 'https://www.googleapis.com/compute/v1/projects/example-project/zones/us-central1-a/machineTypes/a3-edgegpu-8g',
    #             'isSharedCpu': False,
    #             'accelerators': [
    #                 {
    #                     'guestAcceleratorType': 'nvidia-h100-80gb',
    #                     'guestAcceleratorCount': 8
    #                 }
    #             ],
    #             'architecture': 'X86_64',
    #             'bundledLocalSsds': {
    #                 'partitionCount': 16,
    #                 'defaultInterface': 'NVME'
    #             }
    #         },
    #         # ...
    #     ],
    #     'nextPageToken': 'Cg9uNGEtc3RhbmRhcmQt...',
    #     'selfLink': 'https://www.googleapis.com/compute/v1/projects/example-project/zones/us-central1-a/machineTypes'
    # }
    return _paginate_list(compute_v1.services.machine_types.MachineTypesClient(), zone)


@cache
def _servers_in_zone(zone: str) -> List[str]:
    """Return a list of server names available in a Zone."""
    return [server.name for server in _servers(zone)]


def _server_in_zone(server: str, zone: str) -> bool:
    """Checks if a server (referred by its name) is available in a Zone."""
    return server in _servers_in_zone(zone)


@cache
def _server_accelerators() -> dict:
    """Map server names to their `accelerators.guestAcceleratorType`.

    Needed for the GPU SKU lookup, as `Server.accelerator_model` is standardized for
    cross-vendor comparison, which drops the distinction between differently
    priced GPUs, e.g. both `nvidia-tesla-a100` (A2 High) and `nvidia-a100-80gb`
    (A2 Ultra) end up as "A100"."""
    accelerators = {}
    for zone in _zones():
        for server in _servers(zone.name):
            if server.accelerators:
                accelerators[server.name] = server.accelerators[
                    0
                ].guest_accelerator_type
    return accelerators


# https://cloud.google.com/compute/docs/disks/local-ssd
# Z4M Titanium SSD disks are 14,000 GiB, Z4D ones 3,500 GiB (both standardlssd
# and highlssd) or 7,000 GiB on bare metal:
# https://cloud.google.com/compute/docs/storage-optimized-machines
def _local_ssd_partition_gib(server_name: str) -> int:
    family = server_name.split("-")[0].lower()
    if family == "z4m":
        return 14000
    if family == "z4d":
        return 7000 if server_name.endswith("-metal") else 3500
    if family == "z3" and server_name.endswith("-metal"):
        return 6000
    if family in ["a4x", "z3"] or (
        family in ["c4", "c4d"] and server_name.endswith("-metal")
    ):
        return 3000
    return 375


# Maximum speed of the bundled Local SSD disks as
# (read IOPS, write IOPS, read MiB/s, write MiB/s), from the performance tables:
# https://docs.cloud.google.com/compute/docs/disks/local-ssd#performance
# Titanium SSD scales linearly with the number of attached disks, so listed per
# disk. Bare metal C4, C4D and Z4D have larger disks (3,000 and 7,000 GiB) with
# proportionally higher speed; Z3 and Z4M bare metal follow the VM rates.
_TITANIUM_SSD_SPEED_PER_DISK = {
    "c4": (150_000, 75_000, 625, 330),
    "c4-metal": (1_200_000, 600_000, 5_000, 2_640),
    "c4a": (150_000, 75_000, 650, 330),
    "c4d": (150_000, 75_000, 625, 330),
    "c4d-metal": (1_200_000, 600_000, 5_000, 2_640),
    "c4n": (150_000, 75_000, 625, 330),
    "g4": (150_000, 75_000, 625, 330),
    "h4d": (150_000, 75_000, 625, 330),
    "z3": (750_000, 500_000, 3_000, 2_500),
    "z4d": (650_000, 512_000, 3_150, 2_400),
    "z4d-metal": (1_300_000, 1_024_000, 6_300, 4_800),
    "z4m": (1_300_000, 1_024_000, 6_300, 4_800),
}
# Local SSD (non-Titanium) attached via NVMe does not scale linearly, so listed
# by the number of attached disks.
_LOCAL_SSD_SERIES = {"a2", "a3", "a4", "c3", "c3d"}
_LOCAL_SSD_SPEED_BY_DISK_COUNT = {
    1: (170_000, 90_000, 660, 350),
    2: (340_000, 180_000, 1_320, 700),
    3: (510_000, 270_000, 1_980, 1_050),
    **{count: (680_000, 360_000, 2_650, 1_400) for count in range(4, 9)},
    16: (1_600_000, 800_000, 6_240, 3_120),
    24: (2_400_000, 1_200_000, 9_360, 4_680),
    32: (3_200_000, 1_600_000, 12_480, 6_240),
}
# "To reach the stated performance levels": A2 machine types require at least
# 24 vCPUs (N1 and N2 have no bundled Local SSD)
_LOCAL_SSD_MIN_VCPUS = {"a2": 24}


@cache
def _warn_unknown_local_ssd_speed(name: str) -> None:
    """Warn about a machine type without documented Local SSD speed, once per run."""
    logger.warning(
        f"Unknown GCP Local SSD speed of {name}, leaving storage speed empty."
    )


def _local_ssd_speed(server_name: str, partition_count: int, vcpus: int) -> tuple:
    """(read IOPS, write IOPS, read MB/s, write MB/s) of the bundled Local SSD."""
    family = server_name.split("-")[0].lower()
    if vcpus < _LOCAL_SSD_MIN_VCPUS.get(family, 0):
        # documented rule, not a missing table row: no warning
        return (None, None, None, None)
    if server_name.endswith("-metal") and f"{family}-metal" in (
        _TITANIUM_SSD_SPEED_PER_DISK
    ):
        family = f"{family}-metal"
    speed = None
    if family in _TITANIUM_SSD_SPEED_PER_DISK:
        speed = tuple(v * partition_count for v in _TITANIUM_SSD_SPEED_PER_DISK[family])
    elif family in _LOCAL_SSD_SERIES:
        speed = _LOCAL_SSD_SPEED_BY_DISK_COUNT.get(partition_count)
    if speed is None:
        # e.g. A4X: no performance figures in the docs
        _warn_unknown_local_ssd_speed(server_name)
        return (None, None, None, None)
    read_iops, write_iops, read_mib, write_mib = speed
    return (
        read_iops,
        write_iops,
        round(read_mib * _MIB_TO_MB),
        round(write_mib * _MIB_TO_MB),
    )


# Disk types that cannot be boot disks, all others can:
# "Hyperdisk Extreme, Hyperdisk ML and Hyperdisk Throughput volumes can't be used as
# boot disks." https://docs.cloud.google.com/compute/docs/disks/hyperdisks
_NOT_BOOTABLE_STORAGES = {"hyperdisk-extreme", "hyperdisk-ml", "hyperdisk-throughput"}

# Machine series that support each Hyperdisk type
# https://docs.cloud.google.com/compute/docs/disks/hyperdisks#machine-type-support
# c2d, e2, n1, n2 and n2d are left out of Hyperdisk Balanced and Balanced HA: they
# need Google's account team to allow-list the project, and the API rejects
# Hyperdisk Balanced otherwise ("hyperdisk-balanced disk type cannot be used by
# e2-micro machine type.", launch-tested on all five); leaving them out of
# Balanced HA, and adding m4 to Hyperdisk Throughput, are from the docs only (not
# launch-tested).
# https://docs.cloud.google.com/compute/docs/disks/hyperdisks#restrictions-for-machine-series-support
_STORAGE_SERIES = {
    "hyperdisk-balanced": {
        "a3-h100",
        "a3-h200",
        "a4",
        "a4x",
        "a4x-max",
        "c3",
        "c3d",
        "c4",
        "c4a",
        "c4d",
        "c4n",
        "ct6e",
        "g4",
        "h3",
        "h4d",
        "m1",
        "m2",
        "m3",
        "m4",
        "m4n",
        "n4",
        "n4a",
        "n4d",
        "tpu7x",
        "x4",
        "x5",
        "z3",
        "z4d",
        "z4m",
    },
    "hyperdisk-balanced-high-availability": {
        "a3-h100",
        "a3-h200",
        "c3",
        "c3d",
        "c4",
        "c4a",
        "c4d",
        "c4n",
        "g4",
        "m3",
        "m4n",
        "n4",
        "n4a",
        "n4d",
        "x5",
        "z3",
        "z4d",
        "z4m",
    },
    "hyperdisk-extreme": {
        "a3-h100",
        "a3-h200",
        "a4",
        "a4x",
        "a4x-max",
        "c3",
        "c3d",
        "c4",
        "c4a",
        "c4d",
        "c4n",
        "g4",
        "m1",
        "m2",
        "m3",
        "m4",
        "m4n",
        "n2",
        "x4",
        "x5",
        "z3",
        "z4d",
        "z4m",
    },
    "hyperdisk-throughput": {
        "a3-h100",
        "a4x-max",
        "c3",
        "c3d",
        "c4",
        "c4a",
        "c4d",
        "c4n",
        "g2",
        "g4",
        "h3",
        "m3",
        "m4",
        "m4n",
        "n2",
        "n2d",
        "n4",
        "n4a",
        "n4d",
        "t2d",
        "x5",
        "z3",
        "z4d",
        "z4m",
    },
    "hyperdisk-ml": {
        "a2",
        "a3-h100",
        "a3-h200",
        "a4",
        "a4x",
        "a4x-max",
        "c3",
        "c3d",
        "c4",
        "c4a",
        "c4d",
        "c4n",
        "ct5l",
        "ct5lp",
        "ct5p",
        "ct6e",
        "g2",
        "g4",
        "m4n",
        "n4",
        "n4a",
        "n4d",
        "tpu7x",
        "x5",
        "z4d",
        "z4m",
    },
    # Persistent Disk support per machine series
    # https://docs.cloud.google.com/compute/docs/disks/persistent-disks
    # https://docs.cloud.google.com/compute/docs/disks/performance
    # (Extreme PD is left out on purpose: it is not in STORAGE_ALLOWLIST,
    # so it is not in the storage table.)
    # ct5l is not documented on either page, only ct5lp (TPU v5e) is: it is
    # assumed to support the same PD types as ct5lp.
    "pd-standard": {
        "a2",
        "c2",
        "c2d",
        "e2",
        "m1",
        "m2",
        "n1",
        "n2",
        "n2d",
        "t2a",
        "t2d",
    },
    "pd-balanced": {
        "a2",
        "a3-h100",
        "c2",
        "c2d",
        "c3",
        "c3d",
        "ct3",
        "ct3p",
        "ct5l",
        "ct5lp",
        "ct5p",
        "e2",
        "g2",
        "h3",
        "m1",
        "m2",
        "m3",
        "n1",
        "n2",
        "n2d",
        "t2a",
        "t2d",
        "z3",
    },
    "pd-ssd": {
        "a2",
        "a3-h100",
        "c2",
        "c2d",
        "c3",
        "c3d",
        "e2",
        "g2",
        "m1",
        "m2",
        "m3",
        "n1",
        "n2",
        "n2d",
        "t2a",
        "t2d",
        "z3",
    },
}

# Hyperdisk Extreme needs a minimum number of vCPUs on these series.
# https://docs.cloud.google.com/compute/docs/disks/hyperdisks#restrictions-for-machine-series-support
_EXTREME_MIN_VCPUS = {
    "a3-h100": 104,
    "a3-h200": 104,
    "c3": 88,
    "c3d": 60,
    "c4": 96,
    "g4": 96,
    "m1": 80,
    "c4a": 64,
    "c4d": 64,
    "m3": 64,
    "m4": 64,
    "n2": 80,
}

# Hyperdisk Throughput doesn't work on bare metal, except C4D and A4X Max.
# https://docs.cloud.google.com/compute/docs/disks/hyperdisks#restrictions-for-machine-series-support
_THROUGHPUT_BARE_METAL_OK = {"c4d", "a4x-max"}


def _is_n1_memory_optimized(server_name: str) -> bool:
    """n1-megamem and n1-ultramem are the M1 memory-optimized machine types."""
    return server_name.startswith(("n1-megamem", "n1-ultramem"))


def _support_key(server: dict) -> str:
    """Map our series to the row names Google uses in the table."""
    name_prefix = server["name"].split("-")[0]
    # the series of TPU machine types is their TPU version (v5e), but their table
    # rows use the name prefix (ct5lp)
    if _SERIES_TO_FAMILY.get(name_prefix) == "TPU Machines":
        series = name_prefix
    else:
        series = server["series"]
    gpu = server["accelerator_model"]
    if series == "a3":
        return "a3-h200" if gpu == "H200" else "a3-h100"
    if _is_n1_memory_optimized(server["name"]):
        return "m1"
    # tpu7 and ct4p come from the Compute Engine API, but no doc lists their disks:
    # assume the same support as their documented siblings (like ct5l below)
    # https://docs.cloud.google.com/compute/docs/tpus/tpu-machines
    return {"tpu7": "tpu7x", "ct4p": "ct5lp"}.get(series, series)


@cache
def _warn_unknown_storage_series(series: str) -> None:
    """Warn about a series missing from `_STORAGE_SERIES`, once per series and run."""
    logger.warning(
        f"Unknown GCP series {series} in the storage support tables, "
        "leaving compatible storage unknown."
    )


def _compatible_storage_names(server: dict) -> Optional[list[str]]:
    """Storage names usable with a server, None for a series missing from the tables."""
    key = _support_key(server)
    if not any(key in series for series in _STORAGE_SERIES.values()):
        _warn_unknown_storage_series(key)
        return None
    too_small_for_extreme = server["vcpus"] < _EXTREME_MIN_VCPUS.get(key, 0)
    bare_metal_no_throughput = (
        server["name"].endswith("-metal") and key not in _THROUGHPUT_BARE_METAL_OK
    )
    skip = set()
    if too_small_for_extreme:
        skip.add("hyperdisk-extreme")
    if bare_metal_no_throughput:
        skip.add("hyperdisk-throughput")
    return [
        name
        for name, series in _STORAGE_SERIES.items()
        if key in series and name not in skip
    ]


@cache
def _server_bundled_local_ssd_gib() -> dict:
    """Map server names to bundled Local SSD capacity in GiB.

    Capacity = `bundledLocalSsds.partitionCount` * partition size. Only machines
    with bundled Local SSD are billed for it as part of the VM
    (accelerator- and storage-optimized machines).
    """
    sizes = {}
    for zone in _zones():
        for server in _servers(zone.name):
            bundled = server.bundled_local_ssds
            if not bundled or not bundled.partition_count:
                continue
            partition_gib = _local_ssd_partition_gib(server.name)
            sizes[server.name] = bundled.partition_count * partition_gib
    return sizes


@cachier(separate_files=True)
def _storages(zone: str) -> List[compute_v1.types.compute.DiskType]:
    # example diskTypes.list response:
    # {
    #     'kind': 'compute#diskTypeList',
    #     'id': 'projects/example-project/zones/us-central1-a/diskTypes',
    #     'items': [
    #         {
    #             'kind': 'compute#diskType',
    #             'id': '30002',
    #             'creationTimestamp': '1969-12-31T16:00:00.000-08:00',
    #             'name': 'pd-ssd',
    #             'description': 'SSD Persistent Disk',
    #             'validDiskSize': '10GB-65536GB',
    #             'zone': 'https://www.googleapis.com/compute/v1/projects/example-project/zones/us-central1-a',
    #             'selfLink': 'https://www.googleapis.com/compute/v1/projects/example-project/zones/us-central1-a/diskTypes/pd-ssd',
    #             'defaultDiskSizeGb': '100'
    #         },
    #         # ...
    #     ],
    #     'selfLink': 'https://www.googleapis.com/compute/v1/projects/example-project/zones/us-central1-a/diskTypes'
    # }
    return _paginate_list(compute_v1.services.disk_types.DiskTypesClient(), zone)


@cachier(separate_files=True)
def _region_storages(region: str) -> List[compute_v1.types.compute.DiskType]:
    """Regional disk types (e.g. hyperdisk-balanced-high-availability).

    https://cloud.google.com/compute/docs/reference/rest/v1/regionDiskTypes
    """
    return _paginate_list(
        compute_v1.services.region_disk_types.RegionDiskTypesClient(),
        region=region,
    )


@cache
def _service_name_to_id(service_name: str) -> str:
    """Look up programmatic id to be used in _skus based on human-friendly service name.

    Examples:
        >>> _service_name_to_id("Compute Engine")  # doctest: +SKIP
        'services/6F81-5844-456A'
    """
    # example services.list response:
    # {
    #     'services': [
    #         {
    #             'name': 'services/6F81-5844-456A',
    #             'serviceId': '6F81-5844-456A',
    #             'displayName': 'Compute Engine',
    #             'businessEntityName': 'businessEntities/GCP'
    #         },
    #         # ...
    #     ],
    #     'nextPageToken': ''
    # }
    client = billing_v1.CloudCatalogClient()
    pager = client.list_services()
    for page in pager.pages:
        for service in page.services:
            if service.display_name == service_name:
                return service.name


@cachier(separate_files=True)
def _skus(service_name: str) -> List[compute_v1.types.compute.Zone]:
    """List all public SKUs of a GCP service.

    `services.skus.list` has no instance, disk, or database filter: one call
    returns the whole service (Compute Engine or Cloud SQL). Server, storage,
    traffic, and database prices are selected afterwards by `category` and
    `description`. Product shape and availability come from other APIs:
    `machineTypes`, `diskTypes`, and Cloud SQL `tiers`.

    https://cloud.google.com/billing/docs/reference/rest/v1/services.skus/list

    Args:
        service_name: Human-friendly service name, e.g. "Compute Engine".
    """
    # example services.skus.list response:
    # {
    #     'skus': [
    #         {
    #             'name': 'services/6F81-5844-456A/skus/003A-21C5-CA77',
    #             'skuId': '003A-21C5-CA77',
    #             'description': 'Network Standard Data Transfer Out to Internet from Seoul',
    #             'category': {
    #                 'serviceDisplayName': 'Compute Engine',
    #                 'resourceFamily': 'Network',
    #                 'resourceGroup': 'StandardInternetEgress',
    #                 'usageType': 'OnDemand'
    #             },
    #             'serviceRegions': [
    #                 'asia-northeast3'
    #             ],
    #             'pricingInfo': [
    #                 {
    #                     'summary': '',
    #                     'pricingExpression': {
    #                         'usageUnit': 'GiBy',
    #                         'displayQuantity': 1,
    #                         'tieredRates': [
    #                             {
    #                                 'startUsageAmount': 0,
    #                                 'unitPrice': {
    #                                     'currencyCode': 'USD',
    #                                     'units': '0',
    #                                     'nanos': 0
    #                                 }
    #                             },
    #                             {
    #                                 'startUsageAmount': 200,
    #                                 'unitPrice': {
    #                                     'currencyCode': 'USD',
    #                                     'units': '0',
    #                                     'nanos': 119000000
    #                                 }
    #                             },
    #                             {
    #                                 'startUsageAmount': 10240,
    #                                 'unitPrice': {
    #                                     'currencyCode': 'USD',
    #                                     'units': '0',
    #                                     'nanos': 109000000
    #                                 }
    #                             },
    #                             {
    #                                 'startUsageAmount': 153600,
    #                                 'unitPrice': {
    #                                     'currencyCode': 'USD',
    #                                     'units': '0',
    #                                     'nanos': 97000000
    #                                 }
    #                             }
    #                         ],
    #                         'usageUnitDescription': 'gibibyte',
    #                         'baseUnit': 'By',
    #                         'baseUnitDescription': 'byte',
    #                         'baseUnitConversionFactor': 1073741824
    #                     },
    #                     'aggregationInfo': {
    #                         'aggregationLevel': 'ACCOUNT',
    #                         'aggregationInterval': 'MONTHLY',
    #                         'aggregationCount': 1
    #                     },
    #                     'currencyConversionRate': 1,
    #                     'effectiveTime': '2026-09-23T07:00:00Z'
    #                 }
    #             ],
    #             'serviceProviderName': 'Google',
    #             'geoTaxonomy': {
    #                 'type': 'REGIONAL',
    #                 'regions': [
    #                     'asia-northeast3'
    #                 ]
    #             }
    #         },
    #         # ...
    #     ],
    #     'nextPageToken': 'NTAwMA=='
    # }
    client = billing_v1.CloudCatalogClient()
    pager = client.list_skus(parent=_service_name_to_id(service_name))
    items = []
    for page in pager.pages:
        for sku in page.skus:
            items.append(sku)
    return items


# ##############################################################################
# Internal helpers

# there are a few odd descriptions that needs lookup,
# otherwise the descriptions match the server family
# E2 shared-core machines have 2 vCPUs, but are billed for a fraction of a vCPU:
# https://cloud.google.com/compute/docs/general-purpose-machines#sharedcore
_SHARED_CORE_BILLED_VCPUS = {"e2-micro": 0.25, "e2-small": 0.5, "e2-medium": 1}

_C2_SKU_DESCRIPTION = recompile(
    r"^(Spot Preemptible )?Compute optimized (Core|Ram) running in "
)

SERVER_DESCRIPTION_TO_FAMILY = {
    "Compute optimized": "C2",
    "Memory-optimized": "M1",
    "Memory Optimized Upgrade Premium for Memory-optimized": "M2",
    "M3 Memory-optimized": "M3",
}

# GPU SKU descriptions, e.g. "Nvidia H100 80GB GPU running in Americas",
# "Nvidia Tesla T4 GPU attached to Spot Preemptible VMs running in Warsaw",
# or G4's "RTX 6000 96GB running in Belgium" (no "GPU" token).
# https://cloud.google.com/billing/docs/how-to/get-pricing-information-api
# https://cloud.google.com/skus/sku-groups/g4-on-demand-vms
GPU_DESCRIPTION = recompile(
    r"^(.+?)(?: GPU)? (?:running in|attached to Spot Preemptible VMs running in) "
)

# Machine-level GPU slice SKUs cover the complete share of the VM, not just the
# accelerator. G4: "1/8 vGPU no lssd running in Iowa". A4 Spot: "Spot
# Preemptible A4 Nvidia B200 (1 gpu slice) running in Americas". A4 OnDemand and
# DWS variants are excluded.
# https://cloud.google.com/skus/sku-groups/g4-on-demand-vms
GPU_SLICE_DESCRIPTION = recompile(
    r"^(?:(?:Spot Preemptible )?1/(\d+) vGPU no lssd|"
    r"Spot Preemptible (A4) Nvidia B200 \((\d+) gpu slice\)) running in "
)

# Cloud TPU VMs are billed per chip-hour, and the chip price includes the host
# VM. "TpuV5e running in Delhi", "TPU7x running in Americas", or
# "TpuV6e attached to Spot Preemptible VMs running in Americas".
# DWS, Calendar, Commitment, and Capacity Optimized variants do not match.
# https://cloud.google.com/tpu/pricing
TPU_DESCRIPTION = recompile(
    r"^(TpuV5e|TpuV5p|TpuV6e|TPU7x)"
    r"(?: attached to Spot Preemptible VMs)? running in "
)
_TPU_SKU_NAME_TO_VERSION = {
    "TpuV5e": "v5e",
    "TpuV5p": "v5p",
    "TpuV6e": "v6e",
    "TPU7x": "v7x",
}
# ct5l and ct5lp are both v5e chips and share the TpuV5e SKU.
_TPU_FAMILY_TO_VERSION = {
    "ct5l": "v5e",
    "ct5lp": "v5e",
    "ct5p": "v5p",
    "ct6e": "v6e",
    "tpu7x": "v7x",
}

# GPU names of the above SKU descriptions (after dropping the optional
# "Nvidia"/"Tesla" prefixes, as newer SKUs are e.g. "H200 141GB GPU running in
# Netherlands") mapped to machineTypes.accelerators.guestAcceleratorType.
# https://cloud.google.com/compute/docs/gpus
GPU_DESCRIPTION_TO_ACCELERATOR = {
    "K80": "nvidia-tesla-k80",
    "P4": "nvidia-tesla-p4",
    "P100": "nvidia-tesla-p100",
    "V100": "nvidia-tesla-v100",
    "T4": "nvidia-tesla-t4",
    "L4": "nvidia-l4",
    "A100": "nvidia-tesla-a100",
    "A100 80GB": "nvidia-a100-80gb",
    "H100 80GB": "nvidia-h100-80gb",
    "H100 80GB Mega": "nvidia-h100-mega-80gb",
    # current OnDemand and Spot catalog name for A3 Mega
    "H100 80GB Plus": "nvidia-h100-mega-80gb",
    "H200 141GB": "nvidia-h200-141gb",
    "B200": "nvidia-b200",
    "GB200": "nvidia-gb200",
    "GB300": "nvidia-gb300",
    # catalog name for nvidia-rtx-pro-6000 (G4)
    "RTX 6000 96GB": "nvidia-rtx-pro-6000",
}

# Per-accelerator memory (MiB), family and display model - used when
# sc-inspector has not yet measured the machine. Inspector data still overrides.
# NVIDIA: https://cloud.google.com/compute/docs/gpus
# TPU: https://cloud.google.com/compute/docs/tpus/tpu-machines
_GCP_ACCELERATOR = {
    "nvidia-tesla-k80": ("K80", "Kepler", 12 * _MIB_PER_GIB),
    "nvidia-tesla-p4": ("P4", "Pascal", 8 * _MIB_PER_GIB),
    "nvidia-tesla-p100": ("P100", "Pascal", 16 * _MIB_PER_GIB),
    "nvidia-tesla-v100": ("V100", "Volta", 16 * _MIB_PER_GIB),
    "nvidia-tesla-t4": ("T4", "Turing", 16 * _MIB_PER_GIB),
    "nvidia-l4": ("L4", "Ada Lovelace", 24 * _MIB_PER_GIB),
    "nvidia-tesla-a100": ("A100", "Ampere", 40 * _MIB_PER_GIB),
    "nvidia-a100-80gb": ("A100", "Ampere", 80 * _MIB_PER_GIB),
    "nvidia-h100-80gb": ("H100", "Hopper", 80 * _MIB_PER_GIB),
    "nvidia-h100-mega-80gb": ("H100", "Hopper", 80 * _MIB_PER_GIB),
    "nvidia-h200-141gb": ("H200", "Hopper", 141 * _MIB_PER_GIB),
    "nvidia-b200": ("B200", "Blackwell", 180 * _MIB_PER_GIB),
    "nvidia-gb200": ("GB200", "Blackwell", 186 * _MIB_PER_GIB),
    "nvidia-gb300": ("GB300", "Blackwell", 279 * _MIB_PER_GIB),
    "nvidia-rtx-pro-6000": ("RTX PRO 6000", "Blackwell", 96 * _MIB_PER_GIB),
    # machineTypes.accelerators.guestAcceleratorType for TPU VMs.
    # Google writes "TPU7x" with no space, we store v7x to match v5e/v6e.
    # https://cloud.google.com/tpu/docs/v3
    "ct3": ("v3", "TPU", 32 * _MIB_PER_GIB),
    "ct3p": ("v3", "TPU", 32 * _MIB_PER_GIB),
    # https://cloud.google.com/tpu/docs/v5e
    "ct5l": ("v5e", "TPU", 16 * _MIB_PER_GIB),
    "ct5lp": ("v5e", "TPU", 16 * _MIB_PER_GIB),
    # https://cloud.google.com/tpu/docs/v5p
    "ct5p": ("v5p", "TPU", 95 * _MIB_PER_GIB),
    # https://cloud.google.com/tpu/docs/v6e
    "ct6e": ("v6e", "TPU", 32 * _MIB_PER_GIB),
    # https://cloud.google.com/tpu/docs/tpu7x
    "tpu7x": ("v7x", "TPU", 192 * _MIB_PER_GIB),
}


def _gcp_accelerator_type(guest_accelerator_type: str) -> AcceleratorType | None:
    """Map machineTypes.accelerators.guestAcceleratorType to AcceleratorType."""
    info = _GCP_ACCELERATOR.get(guest_accelerator_type)
    if info:
        return AcceleratorType.NPU if info[1] == "TPU" else AcceleratorType.GPU
    if guest_accelerator_type.startswith("nvidia-"):
        return AcceleratorType.GPU
    if guest_accelerator_type.startswith(("ct", "tpu")):
        return AcceleratorType.NPU
    return None


STORAGE_DESCRIPTION_TO_FAMILY = {
    "Storage PD Capacity": "pd-standard",
    "SSD backed PD Capacity": "pd-ssd",
    "SSD backed Local Storage": "local-ssd",
    "Balanced PD Capacity": "pd-balanced",
    "Extreme PD Capacity": "pd-extreme",
    "Hyperdisk Extreme Capacity": "hyperdisk-extreme",
    "Hyperdisk Throughput Capacity": "hyperdisk-throughput",
    "Hyperdisk Balanced High Availability Capacity": (
        "hyperdisk-balanced-high-availability"
    ),
    "Hyperdisk Balanced Capacity": "hyperdisk-balanced",
    "Hyperdisk ML Capacity": "hyperdisk-ml",
}

# Max IOPS and throughput (MiB/s) per volume — Google's max provisionable / type peak.
# Schema stores these as MB/s integers; GCP docs quote MiB/s (same as Cloud SQL rows).
# PD (zonal type caps): https://cloud.google.com/compute/docs/disks/performance
# Hyperdisk overview: https://cloud.google.com/compute/docs/disks/hyperdisks
# https://cloud.google.com/compute/docs/disks/hd-types/hyperdisk-balanced
# https://cloud.google.com/compute/docs/disks/hd-types/hyperdisk-balanced-ha
# https://cloud.google.com/compute/docs/disks/hd-types/hyperdisk-extreme
# https://cloud.google.com/compute/docs/disks/hd-types/hyperdisk-ml
# https://cloud.google.com/compute/docs/disks/hd-types/hyperdisk-throughput
STORAGE_PERFORMANCE = {
    "pd-standard": {"max_iops": 15_000, "max_throughput": 1_200},
    "pd-balanced": {"max_iops": 80_000, "max_throughput": 1_200},
    "pd-ssd": {"max_iops": 100_000, "max_throughput": 1_200},
    "hyperdisk-balanced": {"max_iops": 160_000, "max_throughput": 2_400},
    "hyperdisk-balanced-high-availability": {
        "max_iops": 100_000,
        "max_throughput": 2_400,
    },
    "hyperdisk-extreme": {"max_iops": 350_000, "max_throughput": 5_000},
    "hyperdisk-throughput": {"max_iops": 9_600, "max_throughput": 2_400},
    "hyperdisk-ml": {"max_iops": 33_554_432, "max_throughput": 2_097_152},
}

# Capacity-priced disk types. Provisioned IOPS/throughput meters are not tracked.
STORAGE_ALLOWLIST = list(STORAGE_PERFORMANCE)

# Compute Engine machineTypes.deprecated.state.
# https://cloud.google.com/compute/docs/reference/rest/v1/machineTypes
# DEPRECATED: still creatable, with a replacement warning.
# OBSOLETE / DELETED: create is rejected.
_GCP_DEPRECATION_STATE_TO_STATUS = {
    "": Status.ACTIVE,
    "ACTIVE": Status.ACTIVE,
    "DEPRECATED": Status.PLANNED_FOR_RETIREMENT,
    "OBSOLETE": Status.RETIRED,
    "DELETED": Status.RETIRED,
}


def _gcp_machine_type_status(deprecated_state: str | None) -> Status:
    """Map Compute Engine DeprecationStatus.state to Server/Database status."""
    return _GCP_DEPRECATION_STATE_TO_STATUS.get(deprecated_state or "", Status.ACTIVE)


def _gcp_machine_type_retirement_date(deprecated) -> date | None:
    """Date of the `deleted`, or else `obsolete` (create rejected), DeprecationStatus timestamp.

    The timestamps are optional and were empty for all deprecated machine types
    (Nov 2026), and no retirement dates of machine types were found in the docs
    (deprecated N1/Z3 types are aliases of renamed types, M2 obsolete ones are
    undocumented), so there is no fallback table of dates as for Azure:
    - <https://docs.cloud.google.com/compute/docs/deprecations>
    - <https://docs.cloud.google.com/compute/docs/release-notes>
    """
    for timestamp in (deprecated.deleted, deprecated.obsolete):
        if timestamp:
            return datetime.fromisoformat(timestamp).date()
    return None


# machine types billed with their own Core/Ram SKUs instead of the ones named
# after the series, e.g. "A3Ultra Instance Core running in Americas" for
# a3-ultragpu-8g and "M4Ultramem224 Instance Ram running in Americas" for
# m4-ultramem-224. N1 mega/ultramem were renamed to M1.
# Z4D SKUs include the Titanium SSD ratio, e.g.
# "Z4D-HIGHMEM-HIGHLSSD Instance Core running in Iowa" for
# z4d-highmem-192-highlssd. standardlssd and highlssd Local SSD rates differ,
# so they cannot share the "z4d" series key.
# https://cloud.google.com/compute/docs/memory-optimized-machines#m1_series
# https://cloud.google.com/compute/docs/storage-optimized-machines
# https://cloud.google.com/products/compute/pricing/storage-optimized
_SERVER_NAME_SKU_FAMILIES = (
    (recompile(r"^n1-(?:mega|ultra)mem-\d+$"), "m1"),
    (recompile(r"^a3-megagpu-"), "a3plus"),
    (recompile(r"^a3-ultragpu-"), "a3ultra"),
    (recompile(r"^m4-ultramem-224$"), "m4ultramem224"),
    (recompile(r"^m4n-ultramem-224$"), "m4nultramem224"),
    (
        recompile(r"^z4d-highmem-\d+-standardlssd(?:-metal)?$"),
        "z4d-highmem-standardlssd",
    ),
    (recompile(r"^z4d-highmem-\d+-highlssd$"), "z4d-highmem-highlssd"),
)


def _server_family(server_name: str) -> str:
    """Look up server family based on server name to build the SKU lookup key."""
    for pattern, family in _SERVER_NAME_SKU_FAMILIES:
        if pattern.match(server_name):
            return family
    # example server names: f1-micro, n2d-standard-96
    return server_name.lower().split("-")[0]


@cache
def _skus_dict():
    """Look up all Compute Engine SKUs and return in a lookup dict."""
    skus = _skus("Compute Engine")
    lookup = nesteddefaultdict()
    for sku in skus:
        # skip not processed items early
        if sku.category.resource_family not in ["Compute", "Storage"]:
            continue
        if sku.category.resource_family == "Compute":
            if sku.category.usage_type not in ["OnDemand", "Preemptible"]:
                continue
        if sku.category.resource_family == "Storage":
            # Local SSD has both OnDemand and Spot (Preemptible) SKUs (resource
            # group LocalSSD); PD-style capacity SKUs are OnDemand-only. All of
            # these Catalog prices are GiB-month.
            if sku.category.usage_type == "OnDemand":
                if sku.category.resource_group not in [
                    "HDD",
                    "SSD",
                    "PDStandard",
                    "HDBSP",
                    "HDTSP",
                    "LocalSSD",
                ]:
                    continue
            elif sku.category.usage_type == "Preemptible":
                if "SSD backed Local Storage" not in sku.description:
                    continue
            else:
                continue

        # helper variables
        regions = sku.service_regions
        if sku.category.usage_type == "OnDemand":
            allocation = "ondemand"
        else:
            allocation = "spot"
        price_tiers = sku.pricing_info[0].pricing_expression.tiered_rates
        # Standard PD (and a few others) use a free tier then a paid tier;
        # take the last tier as the ongoing capacity rate.
        assert price_tiers
        unit_price = price_tiers[-1].unit_price
        # Catalog Money is units + nanos, and the whole-dollar part is non-zero
        # for e.g. the per GPU hourly rates
        price = unit_price.units + unit_price.nanos / 1e9
        currency = unit_price.currency_code

        if sku.category.resource_family == "Compute":
            # servers with pricing as-is
            if sku.category.resource_group in ["F1Micro", "G1Small"]:
                name = sku.category.resource_group[:2].lower()
                for region in regions:
                    lookup["instance"][name][region][allocation] = (price, currency)
                continue

            # servers with CPU + RAM pricing
            if (
                sku.category.resource_group
                in [
                    "CPU",
                    "RAM",
                    # this resource group is also using cpu/ram SKUs,
                    # but can only differentiate by the description
                    "N1Standard",
                ]
                and "Custom" not in sku.description
                and "Sole Tenancy" not in sku.description
                and (
                    "Instance Core running in" in sku.description
                    or "Instance Ram running in" in sku.description
                    # C2 SKUs are being renamed without "Instance", e.g.
                    # "Compute optimized Core running in Americas"
                    or _C2_SKU_DESCRIPTION.match(sku.description)
                )
            ):
                # sku.description examples:
                # - A2 Instance Ram running in Finland
                # - Spot Preemptible C3 Instance Core running in Toronto
                # - N2D AMD Instance Ram running in Virginia
                # - M3 Memory-optimized Instance Core running in Warsaw
                # - Spot Preemptible T2A Arm Instance Ram running in Netherlands
                # - N1 Predefined Instance Ram running in EMEA
                # the space before "Instance" is missing in some descriptions,
                # e.g. "M4NUltramem224Instance Ram running in Iowa"
                family = sub(r"^Spot Preemptible ", "", sku.description)
                family = sub(r" ?Instance.*", "", family)
                family = sub(r" (Core|Ram) running in.*", "", family)
                family = sub(r" Predefined$", "", family)
                family = sub(r" AMD$", "", family)
                family = sub(r" Arm$", "", family)

                resource = sku.category.resource_group.lower()
                if sku.category.resource_group == "N1Standard":
                    resource = "ram" if "Instance Ram" in sku.description else "cpu"

                # most memory SKUs are GiB-hour, but a few (e.g. C4D,
                # M4Ultramem224) are billed per decimal GB-hour
                if (
                    resource == "ram"
                    and sku.pricing_info[0].pricing_expression.usage_unit == "GBy.h"
                ):
                    price *= _GIB_TO_GB

                # extract instance family from description (?!)
                family = SERVER_DESCRIPTION_TO_FAMILY.get(family, family).lower()

                for region in regions:
                    lookup[resource][family][region][allocation] = (price, currency)
                continue

            # GPUs attached to accelerator-optimized and N1 machines are billed
            # as separate per GPU hourly SKUs
            if sku.category.resource_group == "GPU":
                # normalize fractional / per-slice machine SKUs to a whole-GPU
                # rate so inventory can scale them with gpu_count
                gpu_slice = GPU_SLICE_DESCRIPTION.match(sku.description)
                if gpu_slice:
                    if gpu_slice.group(2):
                        # A4 is Spot-only despite an OnDemand catalog usage_type
                        family = gpu_slice.group(2).lower()
                        slice_allocation = "spot"
                        price *= int(gpu_slice.group(3))
                    else:
                        family = "g4"
                        slice_allocation = allocation
                        price *= int(gpu_slice.group(1))
                    for region in regions:
                        lookup["gpu_slice"][family][region][slice_allocation] = (
                            price,
                            currency,
                        )
                    continue

                gpu_name = GPU_DESCRIPTION.match(sku.description)
                if not gpu_name:
                    continue
                accelerator = GPU_DESCRIPTION_TO_ACCELERATOR.get(
                    sub(r"^(Nvidia )?(Tesla )?", "", gpu_name.group(1))
                )
                if accelerator is None:
                    continue
                for region in regions:
                    lookup["gpu"][accelerator][region][allocation] = (price, currency)
                continue

            if sku.category.resource_group == "TPU":
                tpu_name = TPU_DESCRIPTION.match(sku.description)
                if not tpu_name:
                    continue
                version = _TPU_SKU_NAME_TO_VERSION[tpu_name.group(1)]
                for region in regions:
                    lookup["tpu"][version][region][allocation] = (price, currency)
                continue

            # family-specific Local SSD, billed per GiB-month instead of the
            # generic "SSD backed Local Storage" SKU when present
            if (
                "Instance Local SSD running in" in sku.description
                and "vGPU" not in sku.description
            ):
                family = sub(r"^Spot Preemptible ", "", sku.description)
                family = sub(r" Instance Local SSD.*", "", family).lower()
                for region in regions:
                    lookup["local_ssd"][family][region][allocation] = (price, currency)
                continue

        if sku.category.resource_family == "Storage":
            # Match capacity needles at the start of the description so
            # "Regional …" and "Asynchronous Replication Protection - …"
            # cannot overwrite zonal capacity rates.
            for needle, family in STORAGE_DESCRIPTION_TO_FAMILY.items():
                if sku.description.startswith(needle):
                    storage_name = family
                    break
            else:
                continue
            # skip commitment / DWS variants of Local SSD; keep the plain
            # OnDemand and Spot Preemptible capacity SKUs (GiB-month)
            if storage_name == "local-ssd" and (
                "Reserved" in sku.description or "DWS" in sku.description
            ):
                continue
            # Confidential Mode is a separate premium capacity meter
            if "Confidential Mode" in sku.description:
                continue
            for region in regions:
                lookup["storage"][storage_name][region][allocation] = (price, currency)
            continue

    # m2 prices are actually premium on the top of m1
    for region in lookup["ram"]["m2"].keys():
        for allocation in lookup["ram"]["m2"][region].keys():
            for what in ["cpu", "ram"]:
                lookup[what]["m2"][region][allocation] = (
                    (
                        lookup[what]["m1"][region][allocation][0]
                        + lookup[what]["m2"][region][allocation][0]
                    ),
                    lookup[what]["m2"][region][allocation][1],
                )

    return lookup


# Machine family category of each machine series.
# https://docs.cloud.google.com/compute/docs/machine-resource#machine_type_comparison
_SERIES_FAMILY = {
    "General Purpose": (
        "c3 c3d c4 c4a c4d e2 n1 n2 n2d n4 n4a n4d t2a t2d "
        # f1-micro and g1-small are the shared-core machine types of the N1 series
        # https://docs.cloud.google.com/compute/docs/machine-resource#shared-core-types
        # (name prefixes, not series: _search_servers maps them to n1)
        "f1 g1"
    ),
    "Compute Optimized": "c2 c2d h3 h4d",
    "Memory Optimized": "m1 m2 m3 m4 x4 x5",
    "Storage Optimized": "z3 z4d z4m",
    "Network Optimized": "c4n m4n",
    # Accelerator-optimized machines are split into GPU and TPU machines
    # https://docs.cloud.google.com/compute/docs/accelerator-optimized-machines
    "GPU Machines": "a2 a3 a4 a4x g2 g4",
    # https://docs.cloud.google.com/compute/docs/tpus/tpu-machines
    "TPU Machines": "ct3 ct3p ct4p ct5l ct5lp ct5p ct6e tpu7 tpu7x",
}
_SERIES_TO_FAMILY = {
    series: family
    for family, series_list in _SERIES_FAMILY.items()
    for series in series_list.split()
}


@cache
def _warn_unknown_family(kind: str, name: str) -> None:
    """Warn about a name missing from a family mapping, once per name and run."""
    logger.warning(f"Unknown GCP {kind} family of {name}, leaving family empty.")


def _machine_family(server_name: str) -> Optional[str]:
    """Look up the machine family category (e.g. General Purpose) of a machine type.

    Returns None for series not listed above, so new series are not mislabeled.
    """
    if _is_n1_memory_optimized(server_name):
        return "Memory Optimized"
    series = server_name.split("-")[0]
    family = _SERIES_TO_FAMILY.get(series)
    if family is None:
        _warn_unknown_family("server", series)
    return family


def _search_servers(zone_name: str) -> List[dict]:
    zone_servers = []
    for server in _servers(zone_name):
        name_prefix = server.name.split("-")[0]
        # f1-micro and g1-small are the shared-core machine types of the N1 series
        # https://docs.cloud.google.com/compute/docs/machine-resource#shared-core-types
        series = {"f1": "n1", "g1": "n1"}.get(name_prefix, name_prefix)
        if server.name.startswith("a4x-maxgpu"):
            # A4X Max is a separate series from A4X, named as in Google's disk tables
            # https://docs.cloud.google.com/compute/docs/machine-resource
            series = "a4x-max"
        elif _SERIES_TO_FAMILY.get(name_prefix) == "TPU Machines":
            # Google groups TPU machine types by TPU version (TPU v5e for
            # ct5lp-hightpu-1t), not by the name prefix; None if the version is
            # not documented (tpu7)
            # https://docs.cloud.google.com/compute/docs/tpus/tpu-machines
            series = _GCP_ACCELERATOR.get(name_prefix, (None,))[0]
        zone_servers.append(
            {
                "server_id": str(server.id),
                "name": server.name,
                "api_reference": server.name,
                # https://www.pulumi.com/registry/packages/gcp/api-docs/compute/instance/
                "api_reference_object": {"machine_type": server.name},
                "display_name": server.name,
                "description": server.description,
                "family": _machine_family(server.name),
                "series": series,
                "vcpus": server.guest_cpus,
                # bare metal machine types end with -metal, VMs run on a KVM-based hypervisor:
                # https://docs.cloud.google.com/compute/docs/instances/bare-metal-instances
                # https://docs.cloud.google.com/compute/docs/instances/nested-virtualization/overview
                "hypervisor": (
                    Hypervisor.BARE_METAL
                    if server.name.endswith("-metal")
                    else Hypervisor.KVM
                ),
                "cpu_allocation": (
                    CpuAllocation.SHARED
                    if server.is_shared_cpu
                    else CpuAllocation.DEDICATED
                ),
                "cpu_cores": None,
                "cpu_speed": None,
                # older machine types don't populate MachineType.architecture,
                # but it's confirmed to be present for t2a/c4a/n4a (ARM64)
                "cpu_architecture": (
                    CpuArchitecture.ARM64
                    if str(server.architecture or "").upper() == "ARM64"
                    else CpuArchitecture.X86_64
                ),
                "cpu_manufacturer": None,
                "cpu_family": None,
                "cpu_model": None,
                "cpus": [],
                "memory_amount": server.memory_mb,
                "accelerator_count": 0,
                "accelerator_memory_min": 0,
                "accelerator_memory_total": 0,
                "accelerator_manufacturer": None,
                "accelerator_family": None,
                "accelerator_model": None,
                "accelerators": [],
                "storage_size": 0,
                "storage_type": None,
                "storages": [],
                # TODO: have to implement manual mapping for network_speed related fields
                "network_speed_baseline": None,
                "network_speed_max": None,
                "network_storage_speed_baseline": None,
                "network_storage_speed_max": None,
                "inbound_traffic": 0,
                "outbound_traffic": 0,
                "ipv4": 0,
                "status": _gcp_machine_type_status(server.deprecated.state),
                "retirement_date": _gcp_machine_type_retirement_date(server.deprecated),
            }
        )
        if server.accelerators:
            accel = server.accelerators[0]
            # G4 fractional vGPUs report count=1 in the API; parse "1/8" etc.
            # from the description so inventory and pricing use the slice size
            gpu_count = _standardize_gpu_count(
                gpu_count=accel.guest_accelerator_count,
                description=server.description,
            )
            info = _GCP_ACCELERATOR.get(accel.guest_accelerator_type)
            zone_servers[-1]["accelerator_count"] = gpu_count
            zone_servers[-1]["accelerator_type"] = _gcp_accelerator_type(
                accel.guest_accelerator_type
            )
            zone_servers[-1]["accelerator_model"] = (
                info[0] if info else accel.guest_accelerator_type
            )
            if info:
                model, family, memory = info
                manufacturer = "Google" if family == "TPU" else "NVIDIA"
                if gpu_count < 1:
                    # one vGPU slice with proportional VRAM (e.g. 1/8 of 96 GiB)
                    slice_memory = int(memory * gpu_count)
                    gpus = [
                        {
                            "manufacturer": manufacturer,
                            "family": family,
                            "model": model,
                            "memory": slice_memory,
                        }
                    ]
                    gpu_memory_min = slice_memory
                    gpu_memory_total = slice_memory
                else:
                    n = int(gpu_count)
                    gpus = [
                        {
                            "manufacturer": manufacturer,
                            "family": family,
                            "model": model,
                            "memory": memory,
                        }
                        for _ in range(n)
                    ]
                    gpu_memory_min = memory
                    gpu_memory_total = memory * n
                zone_servers[-1].update(
                    {
                        "accelerator_manufacturer": manufacturer,
                        "accelerator_family": family,
                        "accelerator_memory_min": gpu_memory_min,
                        "accelerator_memory_total": gpu_memory_total,
                        "accelerators": gpus,
                    }
                )
            else:
                # known accelerator type missing from the catalog: leave memory
                # unset so inspector can still fill it later
                zone_servers[-1]["accelerator_memory_min"] = None
                zone_servers[-1]["accelerator_memory_total"] = None
                # TPUs are made by Google, even if not in the catalog yet
                if zone_servers[-1]["accelerator_type"] == AcceleratorType.NPU:
                    zone_servers[-1]["accelerator_manufacturer"] = "Google"
        bundled = server.bundled_local_ssds
        if bundled and bundled.partition_count:
            read_iops, write_iops, read_mbps, write_mbps = _local_ssd_speed(
                server.name, bundled.partition_count, server.guest_cpus
            )
            storage_size = round(
                bundled.partition_count
                * _local_ssd_partition_gib(server.name)
                * _GIB_TO_GB
            )
            zone_servers[-1].update(
                {
                    "storage_size": storage_size,
                    # third-gen+ Local SSD (incl. Titanium) is NVMe-only
                    # https://cloud.google.com/compute/docs/disks/local-ssd
                    "storage_type": StorageType.NVME_SSD,
                    # one entry per Local SSD partition, the documented VM-level
                    # speed split evenly
                    "storages": [
                        {
                            "storage_type": StorageType.NVME_SSD,
                            "size": round(
                                _local_ssd_partition_gib(server.name) * _GIB_TO_GB
                            ),
                            "read_iops_max": split_disk_speed(read_iops, count),
                            "write_iops_max": split_disk_speed(write_iops, count),
                            "read_throughput_max": split_disk_speed(read_mbps, count),
                            "write_throughput_max": split_disk_speed(write_mbps, count),
                        }
                        for count in [bundled.partition_count]
                        for _ in range(count)
                    ],
                    "storage_read_iops_max": read_iops,
                    "storage_write_iops_max": write_iops,
                    "storage_read_throughput_max": read_mbps,
                    "storage_write_throughput_max": write_mbps,
                }
            )
    return zone_servers


def _inventory_server_prices(vendor: Vendor, allocation: Allocation) -> List[dict]:
    regions = scmodels_to_dict(vendor.regions, keys=["name"])
    skus = _skus_dict()
    items = []

    for server in vendor.servers:
        # Spot VMs don't support bare metal instances:
        # https://docs.cloud.google.com/compute/docs/instances/spot#limitations
        if allocation == Allocation.SPOT and server.name.endswith("-metal"):
            continue
        family = _server_family(server.name)

        # shapes with a GPU slice have a single machine-level SKU instead of
        # separate vCPU, memory and GPU ones
        gpu_slice = bool(
            server.accelerator_count
            and ((server.accelerator_count < 1 and family == "g4") or family == "a4")
        )

        # TPU VMs are priced per chip. A4X, X4, and TPU v3 still have no
        # OnDemand or Spot Core/Ram or chip SKU in the Billing Catalog.
        tpu_version = _TPU_FAMILY_TO_VERSION.get(family)

        # price per instance or cpu/ram
        if tpu_version:
            server_regions = [*skus["tpu"][tpu_version].keys()]
        elif gpu_slice:
            server_regions = [*skus["gpu_slice"][family].keys()]
        else:
            server_regions = [
                *skus["instance"][family].keys(),
                *skus["cpu"][family].keys(),
            ]
        if not server_regions:
            vendor.log(
                f"Skip instance: no SKU found for family '{family}' ({server.name})",
                WARNING,
            )
            continue

        # accelerator-optimized machines are billed for the attached GPUs on the
        # top of the predefined vCPU and memory, and the GPUs dominate the bill:
        # <https://cloud.google.com/compute/docs/accelerator-optimized-machines>
        accelerator = None
        if server.accelerator_count and not gpu_slice and not tpu_version:
            accelerator = _server_accelerators().get(server.name)
            if accelerator not in skus["gpu"]:
                # rather skip than publish a vCPU + memory only price for a GPU machine
                vendor.log(
                    f"Skip instance: no GPU SKU found for '{accelerator}' ({server.name})",
                    WARNING,
                )
                continue

        for server_region in server_regions:
            # skip edge regions
            region = regions.get(server_region)
            if region is None:
                vendor.log(
                    f"Skip unknown '{server_region}' region for {server.name}",
                    DEBUG,
                )
                continue

            # TPU chip-hour SKU already includes the host VM
            # https://cloud.google.com/tpu/pricing
            if tpu_version:
                try:
                    price, currency = skus["tpu"][tpu_version][server_region][
                        allocation.value.lower()
                    ]
                except ValueError:
                    vendor.log(
                        f"{allocation.value} TPU price not found for "
                        f"'{server.name}' in '{server_region}'",
                        WARNING,
                    )
                    continue
                price *= server.accelerator_count
            # try the machine-level GPU slice pricing
            elif gpu_slice:
                try:
                    price, currency = skus["gpu_slice"][family][server_region][
                        allocation.value.lower()
                    ]
                except ValueError:
                    vendor.log(
                        f"{allocation.value} GPU slice price not found for "
                        f"'{server.name}' in '{server_region}'",
                        DEBUG,
                    )
                    continue
                price *= server.accelerator_count
            # try instance-level pricing
            elif skus["instance"][family]:
                try:
                    price, currency = skus["instance"][family][server_region][
                        allocation.value.lower()
                    ]
                except ValueError:
                    vendor.log(
                        f"{allocation.value} price not found for '{server.name}' in '{server_region}'",
                        DEBUG,
                    )
                    continue
            # add ram and cpu prices
            elif skus["cpu"][family]:
                try:
                    price = (
                        skus["cpu"][family][server_region][allocation.value.lower()][0]
                        * _SHARED_CORE_BILLED_VCPUS.get(server.name, server.vcpus)
                        + skus["ram"][family][server_region][allocation.value.lower()][
                            0
                        ]
                        * server.memory_amount
                        / 1024
                    )
                    currency = skus["cpu"][family][server_region][
                        allocation.value.lower()
                    ][1]
                except (ValueError, TypeError):
                    vendor.log(
                        f"{allocation.value} price not found for '{server.name}' in '{server_region}'",
                        DEBUG,
                    )
                    continue
            else:
                raise KeyError(f"SKU not found for {server.name}")

            if server.accelerator_count and not gpu_slice and not tpu_version:
                try:
                    gpu_price, _ = skus["gpu"][accelerator][server_region][
                        allocation.value.lower()
                    ]
                except ValueError:
                    vendor.log(
                        f"{allocation.value} GPU price not found for '{accelerator}' "
                        f"of '{server.name}' in '{server_region}'",
                        DEBUG,
                    )
                    continue
                price += gpu_price * server.accelerator_count

            # bundled Local SSD is billed for the life of the VM
            # https://cloud.google.com/compute/docs/accelerator-optimized-machines
            # Catalog Local SSD SKUs are GiB-month; convert to hourly for PriceUnit.HOUR
            local_ssd_gib = _server_bundled_local_ssd_gib().get(server.name)
            if local_ssd_gib and not gpu_slice:
                alloc = allocation.value.lower()
                try:
                    # prefer family-specific Local SSD SKU (e.g. G4) when present
                    ssd_price, _ = skus["local_ssd"][family][server_region][alloc]
                except ValueError:
                    try:
                        ssd_price, _ = skus["storage"]["local-ssd"][server_region][
                            alloc
                        ]
                    except ValueError:
                        vendor.log(
                            f"{allocation.value} Local SSD price not found for "
                            f"'{server.name}' ({local_ssd_gib} GiB) in '{server_region}'",
                            DEBUG,
                        )
                        continue
                price += ssd_price * local_ssd_gib / _HOURS_PER_MONTH

            for zone in region.zones:
                # server might not be actually available in the the region
                if zone.status == Status.ACTIVE and _server_in_zone(
                    server.name, zone.name
                ):
                    items.append(
                        {
                            "vendor_id": vendor.vendor_id,
                            "region_id": region.region_id,
                            "zone_id": zone.zone_id,
                            "server_id": server.server_id,
                            "operating_system": "Linux",
                            "allocation": allocation,
                            "unit": PriceUnit.HOUR,
                            "price": price,
                            "price_upfront": 0,
                            "price_tiered": [],
                            "currency": currency,
                        }
                    )

    return items


# ##############################################################################
# Public methods to fetch data


def inventory_compliance_frameworks(vendor):
    """Manual list of compliance frameworks known for GCP.

    Resources: <https://cloud.google.com/compliance?hl=en>"""
    return map_compliance_frameworks_to_vendor(
        vendor.vendor_id, ["hipaa", "soc2t2", "iso27001"]
    )


def inventory_regions(vendor):
    """List all available GCP regions via API calls.

    Some data sources are not available from APIs, and were collected manually:

    - location: <https://cloud.google.com/compute/docs/regions-zones#available> and <https://en.wikipedia.org/wiki/Google_data_centers>,
    - lon/lat coordinates: <https://en.wikipedia.org/wiki/Google_data_centers#Locations> and approximation based on the city when no more accurate data was available.
    - energy carbon data: <https://cloud.google.com/sustainability/region-carbon#data> and <https://github.com/GoogleCloudPlatform/region-carbon-info>,
    - launch dates were collected from [Wikipedia](https://en.wikipedia.org/wiki/Google_Cloud_Platform#Regions_and_zones) and GCP blog posts, such as <https://medium.com/@retomeier/an-annotated-history-of-googles-cloud-platform-90b90f948920> and <https://cloud.google.com/blog/products/infrastructure/introducing-new-google-cloud-regions>.

    Note that many GCP regions use more than 90% green energy,
    but the related flag in our database is set to `False` as not being 100%.
    """

    manual_data = {
        "africa-south1": {
            "country_id": "ZA",
            "city": "Johannesburg",
            # https://cloud.google.com/blog/products/infrastructure/heita-south-africa-new-cloud-region
            "founding_year": 2024,
            "green_energy": False,
            # approximation based on city
            "lat": -26.0420631,
            "lon": 28.0589808,
        },
        "asia-east1": {
            "country_id": "TW",
            "state": "Changhua County",
            "founding_year": 2013,
            "green_energy": False,
            "lat": 24.1385,
            "lon": 120.425722,
        },
        "asia-east2": {
            "country_id": "HK",
            # https://cloud.google.com/blog/products/gcp/gcps-region-in-hong-kong-is-now-open
            "founding_year": 2018,
            "green_energy": False,
            # approximation based on country
            "lat": 22.2772377,
            "lon": 114.1703066,
            "display_name": "Hong Kong",
        },
        "asia-northeast1": {
            "country_id": "JP",
            "city": "Tokyo",
            "state": "Japan",
            "founding_year": 2016,
            "green_energy": False,
            # approximation based on city
            "lat": 35.6433846,
            "lon": 139.7684933,
        },
        "asia-northeast2": {
            "country_id": "JP",
            "city": "Osaka",
            "founding_year": 2019,
            "green_energy": False,
            # approximation based on city
            "lat": 34.6696646,
            "lon": 135.4846612,
        },
        "asia-northeast3": {
            "country_id": "KR",
            "city": "Seoul",
            "founding_year": 2020,
            "green_energy": False,
            # approximation based on city
            "lat": 37.5514982,
            "lon": 126.97784,
        },
        "asia-south1": {
            "country_id": "IN",
            "city": "Mumbai",
            "founding_year": 2017,
            "green_energy": False,
            # approximation based on city
            "lat": 19.0709441,
            "lon": 72.8726468,
        },
        "asia-south2": {
            "country_id": "IN",
            "city": "Delhi",
            "founding_year": 2021,
            "green_energy": False,
            # approximation based on city
            "lat": 28.6439839,
            "lon": 76.9284239,
        },
        "asia-southeast1": {
            "country_id": "SG",
            "city": "Jurong West",
            "founding_year": 2017,
            "green_energy": False,
            "lat": 1.351333,
            "lon": 103.709778,
        },
        "asia-southeast2": {
            "country_id": "ID",
            "city": "Jakarta",
            "founding_year": 2020,
            "green_energy": False,
            # approximation based on city
            "lat": -6.2297401,
            "lon": 106.747117,
        },
        "asia-southeast3": {
            "country_id": "TH",
            "city": "Bangkok",
            "founding_year": 2025,
            "green_energy": False,
            # approximation based on city
            "lat": 15.870032,
            "lon": 100.992538,
        },
        "australia-southeast1": {
            "country_id": "AU",
            "city": "Sydney",
            "founding_year": 2017,
            "green_energy": False,
            # approximation based on city
            "lat": -33.8375583,
            "lon": 150.9488095,
        },
        "australia-southeast2": {
            "country_id": "AU",
            "city": "Melbourne",
            "founding_year": 2021,
            "green_energy": False,
            # approximation based on city
            "lat": -37.8038607,
            "lon": 144.7119569,
        },
        "europe-central2": {
            "country_id": "PL",
            "city": "Warsaw",
            "founding_year": 2021,
            "green_energy": False,
            # approximation based on city
            "lat": 52.2328871,
            "lon": 20.8966164,
        },
        "europe-north1": {
            "country_id": "FI",
            "city": "Hamina",
            "founding_year": 2018,
            "green_energy": False,
            "lat": 60.536578,
            "lon": 27.117003,
        },
        "europe-north2": {
            "country_id": "SE",
            "city": "Stockholm",
            "founding_year": 2025,
            "green_energy": False,
            # approximation based on city
            "lat": 59.334591,
            "lon": 18.06324,
        },
        "europe-southwest1": {
            "country_id": "ES",
            "city": "Madrid",
            "founding_year": 2022,
            "green_energy": False,
            "lat": 40.519533,
            "lon": -3.340937,
        },
        "europe-west1": {
            "country_id": "BE",
            "city": "St. Ghislain",
            # https://medium.com/@retomeier/an-annotated-history-of-googles-cloud-platform-90b90f948920
            "founding_year": 2015,
            "green_energy": False,
            "lat": 50.469333,
            "lon": 3.865472,
        },
        "europe-west10": {
            "country_id": "DE",
            "city": "Berlin",
            "founding_year": 2023,
            "green_energy": False,
            # approximation based on city
            "lat": 52.5105672,
            "lon": 13.3806972,
        },
        "europe-west12": {
            "country_id": "IT",
            "city": "Turin",
            "founding_year": 2023,
            "green_energy": False,
            "lat": 45.146729,
            "lon": 7.742147,
        },
        "europe-west2": {
            "country_id": "GB",
            "city": "London",
            "founding_year": 2017,
            "green_energy": False,
            # approximation based on city
            "lat": 51.5090133,
            "lon": -0.2118157,
        },
        "europe-west3": {
            "country_id": "DE",
            "city": "Frankfurt",
            "founding_year": 2017,
            "green_energy": False,
            "lat": 50.12263,
            "lon": 8.974168,
        },
        "europe-west4": {
            "country_id": "NL",
            "city": "Eemshaven",
            "founding_year": 2018,
            "green_energy": False,
            "lat": 52.790105,
            "lon": 5.029219,
        },
        "europe-west6": {
            "country_id": "CH",
            "city": "Zurich",
            "founding_year": 2019,
            "green_energy": False,
            "lat": 47.445926,
            "lon": 8.210909,
        },
        "europe-west8": {
            "country_id": "IT",
            "city": "Milan",
            "founding_year": 2022,
            "green_energy": False,
            # approximation based on city
            "lat": 45.4615551,
            "lon": 9.1389572,
        },
        "europe-west9": {
            "country_id": "FR",
            "city": "Paris",
            "founding_year": 2022,
            "green_energy": False,
            # approximation based on city
            "lat": 48.8641797,
            "lon": 2.3109137,
        },
        "me-central1": {
            "country_id": "QA",
            "city": "Doha",
            "founding_year": 2023,
            "green_energy": False,
            # approximation based on city
            "lat": 25.272868,
            "lon": 51.4717522,
        },
        "me-central2": {
            "country_id": "SA",
            "city": "Dammam",
            "founding_year": 2023,
            "green_energy": False,
            # approximation based on city
            "lat": 26.3826288,
            "lon": 49.9675732,
        },
        "me-west1": {
            "country_id": "IL",
            "city": "Tel Aviv",
            "founding_year": 2022,
            "green_energy": False,
            # approximation based on city
            "lat": 32.0491183,
            "lon": 34.7891105,
        },
        "northamerica-northeast1": {
            "country_id": "CA",
            "city": "Montréal",
            "founding_year": 2018,
            "green_energy": True,
            # approximation based on city
            "lat": 45.4933996,
            "lon": -73.728239,
        },
        "northamerica-northeast2": {
            "country_id": "CA",
            "city": "Toronto",
            "founding_year": 2021,
            "green_energy": False,
            # approximation based on city
            "lat": 43.72666,
            "lon": -79.5355309,
        },
        "southamerica-east1": {
            "country_id": "BR",
            "city": "Osasco",
            "state": "São Paulo",
            "founding_year": 2017,
            "green_energy": False,
            # approximation based on city
            "lat": -23.5267431,
            "lon": -46.8096539,
        },
        "southamerica-west1": {
            "country_id": "CL",
            "city": "Santiago",
            "founding_year": 2021,
            "green_energy": False,
            "lat": -33.520515,
            "lon": -70.721695,
        },
        # NOTE this is not announced yet, but showing up in API from time to time
        "northamerica-south1": {
            # https://mexicobusiness.news/cloudanddata/news/google-cloud-announces-first-mexican-data-region-queretaro
            "country_id": "MX",
            "city": "Queretaro",
            "founding_year": 2025,
            "green_energy": False,
            # approximation based on city
            "lat": 20.5896,
            "lon": -100.3897,
        },
        "us-central1": {
            "country_id": "US",
            "city": "Council Bluffs",
            "state": "Iowa",
            "founding_year": 2009,
            "green_energy": False,
            "lat": 41.168253,
            "lon": -95.796125,
        },
        "us-east1": {
            "country_id": "US",
            "city": "Moncks Corner",
            "state": "South Carolina",
            "founding_year": 2015,
            "green_energy": False,
            "lat": 33.064111,
            "lon": -80.043361,
        },
        "us-east4": {
            "country_id": "US",
            "city": "Ashburn",
            "state": "Virginia",
            "founding_year": 2017,
            "green_energy": False,
            "lat": 38.943331,
            "lon": -77.524336,
        },
        "us-east5": {
            "country_id": "US",
            "city": "Columbus",
            "state": "Ohio",
            "founding_year": 2022,
            "green_energy": False,
            # approximation based on city
            "lat": 39.9773124,
            "lon": -83.0423282,
        },
        "us-south1": {
            "country_id": "US",
            "city": "Dallas",
            "state": "Texas",
            "founding_year": 2022,
            "green_energy": False,
            "lat": 32.44317,
            "lon": -97.062324,
        },
        "us-west1": {
            "country_id": "US",
            "city": "The Dalles",
            "state": "Oregon",
            "founding_year": 2016,
            "green_energy": False,
            "lat": 45.632511,
            "lon": -121.202267,
        },
        "us-west2": {
            "country_id": "US",
            "city": "Los Angeles",
            "state": "California",
            "founding_year": 2018,
            "green_energy": False,
            # approximation based on city
            "lat": 34.0549694,
            "lon": -118.3753618,
        },
        "us-west3": {
            "country_id": "US",
            "city": "Salt Lake City",
            "state": "Utah",
            "founding_year": 2020,
            "green_energy": False,
            # approximation based on city
            "lat": 40.7386099,
            "lon": -111.9609998,
        },
        "us-west4": {
            "country_id": "US",
            "city": "Las Vegas",
            "state": "Nevada",
            "founding_year": 2020,
            "green_energy": False,
            "lat": 36.055625,
            "lon": -115.010226,
        },
    }

    # add API reference and display names
    for k, v in manual_data.items():
        v["api_reference"] = k
        if v.get("display_name") is None:
            v["display_name"] = v.get("city", v.get("state", ""))
            if v.get("display_name"):
                v["display_name"] = v["display_name"] + " (" + v["country_id"] + ")"
            else:
                v["display_name"] = v["country_id"]

    regions = _regions()
    items = []
    for region in regions:
        with sentry_capture_or_raise(vendor=vendor):
            if region.name not in manual_data:
                raise KeyError(f"Unknown region metadata for {region.name}")
            item = {
                "vendor_id": vendor.vendor_id,
                "region_id": str(region.id),
                "name": region.name,
            }
            for k, v in manual_data[region.name].items():
                item[k] = v
            items.append(item)
    return items


def inventory_zones(vendor):
    """List all available GCP zones via API calls."""
    items = []
    regions = scmodels_to_dict(vendor.regions, keys=["name"])
    for zone in _zones():
        items.append(
            {
                "vendor_id": vendor.vendor_id,
                # example `zone.region`:
                # https://www.googleapis.com/compute/v1/projects/algebraic-pier-412621/regions/us-east4
                "region_id": regions[zone.region.split("/")[-1]].region_id,
                "zone_id": str(zone.id),
                "name": zone.name,
                "api_reference": zone.name,
                "display_name": zone.name,
            }
        )
    return items


def inventory_servers(vendor):
    """List all available GCP servers available in all zones.

    Lifecycle (`machineTypes.deprecated.state`): DEPRECATED -> PLANNED_FOR_RETIREMENT,
    OBSOLETE / DELETED -> RETIRED, empty / ACTIVE -> ACTIVE.
    See `_gcp_machine_type_status`.
    """
    servers = parallel_fetch_servers(vendor, _search_servers, "name", "zones")
    servers = preprocess_servers(servers, vendor, add_vendor_id)

    # storage name -> storage ID, taken from the current storage inventory
    # (not from the database, which can be missing or stale in a servers-only pull)
    storages = {s["name"]: s["storage_id"] for s in inventory_storages(vendor)}
    for server in servers:
        names = _compatible_storage_names(server)
        if names is None:
            # series missing from the support tables: unknown, not "no storage"
            server["compatible_storage_ids"] = None
            server["bootable_storage_ids"] = None
            continue
        ids = []
        for name in names:
            if name in storages:
                ids.append(storages[name])
            else:
                vendor.log(f"Storage '{name}' not found for {server['name']}", WARNING)
        server["compatible_storage_ids"] = ids
        server["bootable_storage_ids"] = [
            storages[name]
            for name in bootable_storage_ids(names, _NOT_BOOTABLE_STORAGES)
            if name in storages
        ]
    return servers


def inventory_server_prices(vendor):
    """List all available GCP server ondemand prices in all regions.

    Prices cover the predefined vCPU, memory, attached GPUs, and bundled Local
    SSD (from `machineTypes.bundledLocalSsds`).
    """
    return _inventory_server_prices(vendor, Allocation.ONDEMAND)


def inventory_server_prices_spot(vendor):
    """List all available GCP server spot prices in all regions.

    Same components as `inventory_server_prices` (including bundled Local SSD).
    """
    return _inventory_server_prices(vendor, Allocation.SPOT)


def inventory_storages(vendor):
    """List GCP disk types for the storage catalog.

    Allowlisted zonal types (PD + Hyperdisk) share the same name/specs in every
    zone, so one zone is enough. Hyperdisk Balanced HA is regional-only
    (`regionDiskTypes`) and is not a zonal type.
    See <https://cloud.google.com/compute/docs/disks#disk-types>
    and <https://cloud.google.com/compute/docs/disks/hyperdisks>.
    """

    def _record(storage) -> dict:
        # `valid_disk_size` (e.g. "4GB-65536GB") is in GiB despite the "GB": the
        # docs list the same limits as "4 GiB" and "64 TiB", so convert to GB
        # https://cloud.google.com/compute/docs/disks/hyperdisks
        valid_sizes = storage.valid_disk_size.replace("GB", "").split("-")
        perf = STORAGE_PERFORMANCE[storage.name]
        return {
            "storage_id": str(storage.id),
            "vendor_id": vendor.vendor_id,
            "name": storage.name,
            "description": storage.description,
            "storage_type": (
                StorageType.HDD if storage.name == "pd-standard" else StorageType.SSD
            ),
            "max_iops": perf["max_iops"],
            "max_throughput": perf["max_throughput"],
            "min_size": round(int(valid_sizes[0]) * _GIB_TO_GB),
            "max_size": round(int(valid_sizes[1]) * _GIB_TO_GB),
        }

    ha_name = "hyperdisk-balanced-high-availability"
    by_name: dict[str, dict] = {}
    for zone in vendor.zones:
        if zone.status != Status.ACTIVE:
            continue
        for storage in _storages(zone.name):
            if storage.name not in STORAGE_ALLOWLIST or storage.name == ha_name:
                continue
            by_name[storage.name] = _record(storage)
        if by_name:
            vendor.log(f"{len(by_name)} storage(s) found in {zone.name}.")
            break

    # Hyperdisk Balanced HA is regional-only (regionDiskTypes).
    for region in vendor.regions:
        if region.status != Status.ACTIVE:
            continue
        for storage in _region_storages(region.name):
            if storage.name != ha_name:
                continue
            by_name[ha_name] = _record(storage)
            vendor.log(f"1 regional storage(s) found in {region.name}.")
            break
        if ha_name in by_name:
            break

    storages = list(by_name.values())
    vendor.log(f"{len(storages)} unique storage(s) found.")
    return storages


def inventory_storage_prices(vendor):
    """List all available GCP disk storage prices in all regions."""
    regions = scmodels_to_dict(vendor.regions, keys=["name"])
    skus = _skus_dict()
    items = []
    for storage in vendor.storages:
        storage_skus = skus["storage"].get(storage.name)
        if not storage_skus:
            vendor.log(
                f"Skip '{storage.name}': no capacity SKU in billing catalog",
                DEBUG,
            )
            continue
        for storage_region in storage_skus.keys():
            # skip edge regions
            region = regions.get(storage_region)
            if region is None:
                vendor.log(
                    f"Skip unknown '{storage_region}' region for {storage.name}",
                    DEBUG,
                )
                continue

            price, currency = storage_skus[storage_region]["ondemand"]
            items.append(
                {
                    "vendor_id": vendor.vendor_id,
                    "region_id": region.region_id,
                    "storage_id": storage.storage_id,
                    "unit": PriceUnit.GB_MONTH,
                    # capacity SKUs are per GiB-month (GiBy.mo), as are the
                    # sizes (converted to GB in inventory_storages)
                    "price": float(price) / _GIB_TO_GB,
                    "currency": currency,
                }
            )
    return items


def inventory_traffic_prices(vendor):
    """List inbound and outbound network traffic prices in all GCP regions."""
    regions = scmodels_to_dict(vendor.regions, keys=["name"])
    skus = _skus("Compute Engine")
    items = []
    for sku in skus:
        # skip not processed items early
        if sku.category.resource_family != "Network":
            continue
        if sku.category.resource_group not in [
            "StandardInternetEgress",
            "StandardInternetIngress",
        ]:
            continue

        # helper variables
        traffic_regions = sku.service_regions
        tiered_rates = sku.pricing_info[0].pricing_expression.tiered_rates
        price_tiers = []
        for i in range(len(tiered_rates)):
            price_tiers.append(
                {
                    "lower": tiered_rates[i].start_usage_amount,
                    "upper": "Infinity"
                    if i == len(tiered_rates) - 1
                    else tiered_rates[i + 1].start_usage_amount,
                    "price": tiered_rates[i].unit_price.nanos / 1e9,
                }
            )

        for traffic_region in traffic_regions:
            region = regions.get(traffic_region)
            if region is None:
                vendor.log(
                    f"Skip unknown '{traffic_region}' region for {sku.description}",
                    DEBUG,
                )
                continue
            items.append(
                {
                    "vendor_id": vendor.vendor_id,
                    "region_id": region.region_id,
                    "price": max([float(t["price"]) for t in price_tiers]),
                    "price_tiered": price_tiers,
                    "currency": tiered_rates[0].unit_price.currency_code,
                    "unit": PriceUnit.GB_MONTH,
                    "direction": (
                        TrafficDirection.OUT
                        if sku.category.resource_group == "StandardInternetEgress"
                        else TrafficDirection.IN
                    ),
                }
            )

    return items


def inventory_ipv4_prices(vendor):
    """List the price of an attached IPv4 address in all GCP regions.

    Note that this data was not found using the APIs (only unattached static IPs),
    so the values are recorded manually from <https://cloud.google.com/vpc/network-pricing#ipaddress>.
    """
    # skus = _skus("Compute Engine")
    # for sku in skus:
    #     if sku.category.resource_family != "Network":
    #         continue
    #     if sku.description == "Static Ip Charge":
    #         pass
    items = []
    for region in vendor.regions:
        items.append(
            {
                "vendor_id": vendor.vendor_id,
                "region_id": region.region_id,
                "price": 0.005,
                "currency": "USD",
                "unit": PriceUnit.HOUR,
            }
        )
    return items


# PostgreSQL Cloud SQL support
# https://cloud.google.com/sql/docs/postgres/storage-options-overview


@cachier(separate_files=True)
def _sqladmin_service():
    creds, _ = default()
    return build("sqladmin", "v1", credentials=creds, cache_discovery=False)


@cachier(separate_files=True)
def _pg_sqladmin_metadata() -> dict:
    service = _sqladmin_service()
    # example tiers.list response:
    # {
    #     'kind': 'sql#tiersList',
    #     'items': [
    #         {
    #             'tier': 'db-f1-micro',
    #             'RAM': '644245094',
    #             'kind': 'sql#tier',
    #             'DiskQuota': '3279207530496',
    #             'region': [
    #                 'africa-south1',
    #                 'asia-east1',
    #                 'asia-east2',
    #                 # ...
    #             ]
    #         },
    #         # ...
    #     ]
    # }
    tiers = service.tiers().list(project=_project_id()).execute().get("items", [])
    # example flags.list response:
    # {
    #     'kind': 'sql#flagsList',
    #     'items': [
    #         {
    #             'name': 'audit_log',
    #             'type': 'STRING',
    #             'appliesTo': [
    #                 'MYSQL_5_6',
    #                 'MYSQL_5_7',
    #                 'MYSQL_8_0',
    #                 # ...
    #             ],
    #             'allowedStringValues': [
    #                 'ON',
    #                 'OFF',
    #                 'FORCE',
    #                 'FORCE_PLUS_PERMANENT'
    #             ],
    #             'requiresRestart': True,
    #             'kind': 'sql#flag',
    #             'inBeta': True
    #         },
    #         # ...
    #     ]
    # }
    flags = service.flags().list().execute().get("items", [])
    engine_versions: set[str] = set()
    custom_config = custom_extensions = False
    for flag in flags:
        name = flag.get("name") or ""
        if name.startswith("cloudsql.enable_"):
            custom_config = True
        if name in _PG_EXTENSION_FLAGS:
            custom_extensions = True
        for version in flag.get("appliesTo", []):
            if not (isinstance(version, str) and version.startswith("POSTGRES_")):
                continue
            # flags.list appliesTo can include unreleased majors (e.g. POSTGRES_19).
            major = version.removeprefix("POSTGRES_").replace("_", ".")
            if major in _PG_SUPPORTED_MAJOR_VERSIONS:
                engine_versions.add(major)
    return {
        "tiers": tiers,
        "engine_versions": sorted(
            engine_versions,
            key=lambda value: tuple(int(part) for part in value.split(".")),
        ),
        "custom_config": custom_config or None,
        "custom_extensions": custom_extensions or None,
    }


@cachier(separate_files=True)
def _cloud_sql_skus():
    # example services.skus.list response:
    # {
    #     'skus': [
    #         {
    #             'name': 'services/9662-B51E-5089/skus/0636-5997-91DB',
    #             'skuId': '0636-5997-91DB',
    #             'description': 'Cloud SQL for PostgreSQL: Developer Storage in Frankfurt',
    #             'category': {
    #                 'serviceDisplayName': 'Cloud SQL',
    #                 'resourceFamily': 'ApplicationServices',
    #                 'resourceGroup': 'StorageUnit-DeveloperEdition',
    #                 'usageType': 'OnDemand'
    #             },
    #             'serviceRegions': [
    #                 'europe-west3'
    #             ],
    #             'pricingInfo': [
    #                 {
    #                     'summary': '',
    #                     'pricingExpression': {
    #                         'usageUnit': 'GiBy.mo',
    #                         'displayQuantity': 1,
    #                         'tieredRates': [
    #                             {
    #                                 'startUsageAmount': 0,
    #                                 'unitPrice': {
    #                                     'currencyCode': 'USD',
    #                                     'units': '0',
    #                                     'nanos': 0
    #                                 }
    #                             },
    #                             {
    #                                 'startUsageAmount': 10,
    #                                 'unitPrice': {
    #                                     'currencyCode': 'USD',
    #                                     'units': '0',
    #                                     'nanos': 138000000
    #                                 }
    #                             }
    #                         ],
    #                         'usageUnitDescription': 'gibibyte month',
    #                         'baseUnit': 'By.s',
    #                         'baseUnitDescription': 'byte second',
    #                         'baseUnitConversionFactor': 2783138807808000.0
    #                     },
    #                     'aggregationInfo': {
    #                         'aggregationLevel': 'ACCOUNT',
    #                         'aggregationInterval': 'MONTHLY',
    #                         'aggregationCount': 1
    #                     },
    #                     'currencyConversionRate': 1,
    #                     'effectiveTime': '2026-09-23T07:00:00Z'
    #                 }
    #             ],
    #             'serviceProviderName': 'Google',
    #             'geoTaxonomy': {
    #                 'type': 'REGIONAL',
    #                 'regions': [
    #                     'europe-west3'
    #                 ]
    #             }
    #         },
    #         # ...
    #     ],
    #     'nextPageToken': 'NTAwMA=='
    # }
    return _skus("Cloud SQL")


_PG_NAMED_TIER_CPU_RE = recompile(r"-(\d+)$")
# TODO: if PG19/PG20 become creatable, try using dynamic source again using _sqladmin_service().flags()
# https://cloud.google.com/sql/docs/postgres/faq
_PG_SUPPORTED_MAJOR_VERSIONS = frozenset(
    {"9.6", "10", "11", "12", "13", "14", "15", "16", "17", "18"}
)
# https://docs.cloud.google.com/sql/docs/postgres/editions-intro
_PG_ENTERPRISE_PLUS_MAJOR_VERSIONS = frozenset(
    {"12", "13", "14", "15", "16", "17", "18"}
)
# Shared-core tiers and their name in the billing SKUs, e.g. "Zonal - Micro instance in
# Americas": https://cloud.google.com/skus/sku-groups/cloud-sql-enterprise
_PG_SHARED_TIERS = {"db-f1-micro": "Micro", "db-g1-small": "Small"}
_PG_PLUS_PREFIXES = ("db-perf-optimized-", "db-memory-optimized-")
_PG_STORAGE_METERS = (
    (
        recompile(r": Zonal - Enterprise Storage Hyperdisk Balanced Capacity in "),
        "cloudsql-hyperdisk",
    ),
    (
        recompile(r": Zonal - Enterprise Plus Standard Storage in "),
        "cloudsql-ssd",
    ),
    (recompile(r": Zonal - Standard storage in "), "cloudsql-ssd-standard"),
    (recompile(r": Zonal - Low cost storage in "), "cloudsql-hdd"),
)
_PG_MAX_STORAGE_GB = 65536
_PG_STORAGE_SPECS: dict[str, dict] = {
    "cloudsql-ssd": {
        "name": "Enterprise Plus SSD",
        "description": (
            "Enterprise Plus standard SSD (Persistent Disk) for N2 / Enterprise Plus "
            "machine series; 10-65536 GB, up to 100k IOPS"
        ),
        "min_size": 10,
        "max_size": _PG_MAX_STORAGE_GB,
        "max_iops": 100_000,
        "max_throughput": 1200,
    },
    "cloudsql-ssd-standard": {
        "name": "Enterprise SSD",
        "description": (
            "Standard SSD storage for Enterprise edition (N1, custom, shared-core); "
            "10-65536 GB, up to 100k IOPS"
        ),
        "min_size": 10,
        "max_size": _PG_MAX_STORAGE_GB,
        "max_iops": 100_000,
        "max_throughput": 1200,
    },
    "cloudsql-hdd": {
        "name": "Low-cost HDD",
        "description": (
            "Low cost HDD for general-purpose shared or dedicated core series; "
            "10-65536 GB, up to 15k IOPS"
        ),
        "min_size": 10,
        "max_size": _PG_MAX_STORAGE_GB,
        "max_iops": 15_000,
        "max_throughput": 1200,
    },
    "cloudsql-hyperdisk": {
        "name": "Hyperdisk Balanced",
        "description": (
            "Hyperdisk Balanced capacity for N4 and C4A machine series; "
            "20-65536 GB, up to 160k IOPS"
        ),
        "min_size": 20,
        "max_size": _PG_MAX_STORAGE_GB,
        "max_iops": 160_000,
        "max_throughput": 2400,
    },
}
_PG_SHARED_INSTANCE_RE = recompile(r"(Micro|Small) instance in ")
_PG_EXTENSION_FLAGS = frozenset(
    {
        "cloudsql.enable_pg_cron",
        "cloudsql.enable_anon",
        "cloudsql.enable_pgaudit",
        "cloudsql.enable_pglogical",
    }
)
_PG_TIER_FAMILY_LABELS = {
    "f1-micro": "Shared f1-micro",
    "g1-small": "Shared g1-small",
    "n1-standard": "N1 Standard",
    "n1-highmem": "N1 High Memory",
    "perf-optimized-N": "Performance Optimized N",
    "perf-optimized-C4": "Performance Optimized C4",
    "c4a-highmem": "C4A High Memory",
    "memory-optimized-N": "Memory Optimized N",
}


# Family category and machine series of the Cloud SQL tiers that are not named after
# a Compute Engine machine series, by the tier name without the db- prefix and the
# size, e.g. perf-optimized-N for db-perf-optimized-N-8.
# Series and shared core: https://docs.cloud.google.com/sql/docs/postgres/machine-series-overview
# General purpose family of N2 and C4:
# https://docs.cloud.google.com/compute/docs/machine-resource
_PG_TIER_FAMILY_SERIES = {
    "f1-micro": ("General Purpose", "Shared Core"),
    "g1-small": ("General Purpose", "Shared Core"),
    "perf-optimized-N": ("General Purpose", "n2"),
    "perf-optimized-C4": ("General Purpose", "c4"),
    "perf-optimized-C4D": ("General Purpose", "c4d"),
    # the series is only documented for SQL Server, with the same machine types:
    # https://docs.cloud.google.com/sql/docs/sqlserver/machine-series-overview
    "memory-optimized-N": ("Memory Optimized", "Memory-optimized-N2"),
}
# Tiers named after the Compute Engine machine series, e.g. n1-standard for
# db-n1-standard-4 or c4a-highmem for db-c4a-highmem-4: the series is the first part
# of the name, the family category comes from the Compute Engine series table.
# (n1-* are legacy plans, not listed in the Cloud SQL for PostgreSQL docs)
_PG_TIER_MACHINE_SERIES_RE = recompile(r"^([a-z]\d+[a-z]?)-")


# Storage types a Cloud SQL tier can use, by the same tier name as above. The machine
# series decides the storage type, it is not a free choice.
# https://docs.cloud.google.com/sql/docs/postgres/machine-series-overview
# https://docs.cloud.google.com/sql/docs/postgres/instance-settings
_PG_TIER_STORAGE_IDS = {
    # Enterprise shared and dedicated core machines: SSD or HDD
    "f1-micro": ["cloudsql-ssd-standard", "cloudsql-hdd"],
    "g1-small": ["cloudsql-ssd-standard", "cloudsql-hdd"],
    # legacy Enterprise plans, not in the docs: assumed to be like the dedicated core
    "n1-standard": ["cloudsql-ssd-standard", "cloudsql-hdd"],
    "n1-highmem": ["cloudsql-ssd-standard", "cloudsql-hdd"],
    # Enterprise Plus: N2 has SSD only
    "perf-optimized-N": ["cloudsql-ssd"],
    # not in the PostgreSQL docs: assumed to be like the N2 based perf-optimized-N
    "memory-optimized-N": ["cloudsql-ssd"],
    # Enterprise Plus: C4 and C4A have Hyperdisk Balanced only
    "perf-optimized-C4": ["cloudsql-hyperdisk"],
    # not in the PostgreSQL docs: assumed to be like the C4 based perf-optimized-C4
    "perf-optimized-C4D": ["cloudsql-hyperdisk"],
    "c4a-highmem": ["cloudsql-hyperdisk"],
}


@cache
def _warn_unknown_tier_storage(family_slug: str) -> None:
    """Warn about a tier missing from `_PG_TIER_STORAGE_IDS`, once per tier and run."""
    logger.warning(
        f"Unknown Cloud SQL tier family of {family_slug} in the storage table, "
        "leaving compatible storage unknown."
    )


def _pg_tier_storage_ids(family_slug: str) -> Optional[list[str]]:
    """Look up the compatible storage ids of a Cloud SQL tier family.

    Returns None for tiers not listed above, so new tiers are not guessed.
    """
    if family_slug not in _PG_TIER_STORAGE_IDS:
        _warn_unknown_tier_storage(family_slug)
        return None
    return list(_PG_TIER_STORAGE_IDS[family_slug])


def _pg_tier_family_series(family_slug: str) -> tuple[Optional[str], Optional[str]]:
    """Look up the family category and series of a Cloud SQL tier family.

    Returns None for tiers not named after a known machine series, so new tiers are
    not mislabeled.
    """
    if family_slug in _PG_TIER_FAMILY_SERIES:
        return _PG_TIER_FAMILY_SERIES[family_slug]
    match = _PG_TIER_MACHINE_SERIES_RE.match(family_slug)
    family = _SERIES_TO_FAMILY.get(match.group(1)) if match else None
    if family is None:
        _warn_unknown_family("Cloud SQL tier", family_slug)
        return None, None
    return family, match.group(1)


def _pg_sku_family(tier_name: str) -> str:
    """Billing-index family for a SQL Admin tier, keys match `_pg_compute_sku_class`."""
    if tier_name in _PG_SHARED_TIERS:
        return "shared"
    if tier_name.startswith("db-c4a-"):
        return "enterprise_plus_c4a"
    if tier_name.startswith("db-perf-optimized-C4-"):
        return "enterprise_plus_c4"
    if tier_name.startswith("db-perf-optimized-C4D-"):
        return "enterprise_plus_c4d"
    if tier_name.startswith(_PG_PLUS_PREFIXES):
        return "enterprise_plus"
    return "enterprise"


def _pg_compute_sku_class(description: str) -> tuple[str, str] | None:
    """Map a Cloud SQL Postgres compute SKU description to (price_family, component)."""
    if (
        "for Postgre" not in description
        or "FDC Trial" in description
        # surcharge of the old PostgreSQL versions, not the instance price
        or "Extended support" in description
    ):
        return None
    if match := _PG_SHARED_INSTANCE_RE.search(description):
        return ("shared", match.group(1))
    if "vCPU in" in description:
        component = "vcpu"
    elif "RAM in" in description:
        component = "ram"
    else:
        return None

    if "C4A" in description:
        family = "enterprise_plus_c4a"
    elif "Enterprise Plus C4 " in description:
        family = "enterprise_plus_c4"
    elif "Enterprise Plus C4D " in description:
        family = "enterprise_plus_c4d"
    elif "Enterprise Plus" in description:
        family = "enterprise_plus"
    elif "Enterprise N4" in description:
        family = "enterprise_n4"
    else:
        family = "enterprise"
    return (family, component)


def _sku_unit_price(sku) -> float | None:
    if not sku.pricing_info:
        return None
    tiered = sku.pricing_info[0].pricing_expression.tiered_rates
    if not tiered:
        return None
    unit_price = tiered[0].unit_price
    return unit_price.units + unit_price.nanos / 1e9


def _pg_storage_id(description: str) -> str | None:
    if (
        "for Postgre" not in description
        or "FDC Trial" in description
        or ": Regional -" in description
        or (": Zonal -" not in description and ": Zonal-" not in description)
        or any(token in description for token in ("IOPS", "Throughput", "Cache"))
    ):
        return None
    for pattern, storage_id in _PG_STORAGE_METERS:
        if pattern.search(description):
            return storage_id
    return None


def _pg_billing_catalog() -> tuple[
    dict[tuple[str, str, str, str], object], frozenset[tuple[str, str]]
]:
    # Key: (region, price_family, component, availability) where availability is
    # "zonal" or "regional".
    compute_index: dict[tuple[str, str, str, str], object] = {}
    ha_families: set[tuple[str, str]] = set()
    for sku in _cloud_sql_skus():
        description = sku.description or ""
        if "Regional" in description:
            availability = "regional"
        elif "Zonal" in description:
            availability = "zonal"
        else:
            continue

        sku_class = _pg_compute_sku_class(description)
        if not sku_class:
            continue
        family, component = sku_class
        for region in sku.service_regions:
            if not region:
                continue
            compute_index.setdefault((region, family, component, availability), sku)
            # Regional SKUs are HA (same-region multi-zone standby).
            if availability == "regional" and (
                family == "shared" or component == "vcpu"
            ):
                ha_families.add((region, family))
    return compute_index, frozenset(ha_families)


def inventory_databases(vendor):
    """List all available GCP Cloud SQL for PostgreSQL database types via API calls."""
    vendor.progress_tracker.start_task(name="Fetching PostgreSQL tier(s)", total=None)
    meta = _pg_sqladmin_metadata()
    _, ha_families = _pg_billing_catalog()
    vendor.progress_tracker.hide_task()

    rows = []
    tiers = meta["tiers"]
    vendor.progress_tracker.start_task(name="Processing database(s)", total=len(tiers))
    for tier in tiers:
        tier_name = tier.get("tier")
        if not tier_name:
            vendor.progress_tracker.advance_task()
            continue
        # Skip custom shapes (db-custom-*), catalog predefined tiers only.
        # https://cloud.google.com/sql/docs/postgres/machine-series-overview
        if tier_name.startswith("db-custom-"):
            vendor.progress_tracker.advance_task()
            continue

        if match := _PG_NAMED_TIER_CPU_RE.search(tier_name):
            cpu_count = int(match.group(1))
        else:
            cpu_count = None

        ram_bytes = int(tier.get("RAM") or 0)
        memory_amount = int(ram_bytes / 1_048_576) if ram_bytes else None

        stripped = tier_name.removeprefix("db-")
        parts = stripped.split("-")
        family_slug = (
            "-".join(parts[:-1]) if parts and parts[-1].isdigit() else stripped
        )

        spec_parts: list[str] = []
        if cpu_count is not None:
            spec_parts.append(f"{cpu_count} vCPU{'s' if cpu_count != 1 else ''}")
        if memory_amount is not None:
            memory_gib = round(memory_amount / 1024, 1)
            gib_label = (
                f"{int(memory_gib)} GB RAM"
                if memory_gib == int(memory_gib)
                else f"{memory_gib:g} GB RAM"
            )
            spec_parts.append(gib_label)
        tier_family, tier_series = _pg_tier_family_series(family_slug)
        family_label = _PG_TIER_FAMILY_LABELS.get(
            family_slug, family_slug.replace("-", " ").title()
        )
        description = f"PostgreSQL Cloud SQL {family_label}"
        if spec_parts:
            description = f"{description} ({', '.join(spec_parts)})"
        server = next(
            (
                item
                for item in vendor.servers
                if item.api_reference == tier_name.removeprefix("db-")
            ),
            None,
        )
        server_id = server.server_id if server is not None else None
        status = server.status if server is not None else Status.ACTIVE
        retirement_date = server.retirement_date if server is not None else None
        raw_regions = tier.get("region")
        if isinstance(raw_regions, str):
            tier_regions = [raw_regions]
        elif isinstance(raw_regions, list):
            tier_regions = [region for region in raw_regions if isinstance(region, str)]
        else:
            tier_regions = []

        sku_family = _pg_sku_family(tier_name)
        is_enterprise_plus = sku_family.startswith("enterprise_plus")
        engine_versions = [
            version
            for version in meta["engine_versions"]
            if version in _PG_SUPPORTED_MAJOR_VERSIONS
        ]
        if is_enterprise_plus:
            plus_versions = _PG_ENTERPRISE_PLUS_MAJOR_VERSIONS
            if sku_family == "enterprise_plus_c4a":
                # PostgreSQL 12 is unsupported on C4A only, not on N2 / C4.
                # https://cloud.google.com/sql/docs/postgres/machine-series-overview
                plus_versions = plus_versions - {"12"}
            engine_versions = [
                version for version in engine_versions if version in plus_versions
            ]

        ha: list[DatabaseHaLevel] = []
        ha_strategy: list[DatabaseHaStrategy] = []
        has_regional_ha = False
        if tier_regions:
            # https://cloud.google.com/sql/docs/postgres/high-availability
            # Regional billing meters -> same-region multi-zone HA (standby).
            # Zonal billing meters -> non-HA.
            # Enterprise Plus Advanced DR -> cross-region replica promotion (not multi-region HA).
            has_regional_ha = any(
                (region, sku_family) in ha_families for region in tier_regions
            )
            if has_regional_ha:
                ha.append(DatabaseHaLevel.MULTI_ZONE)
                ha_strategy.append(DatabaseHaStrategy.PASSIVE_STANDBY)
        ha.append(DatabaseHaLevel.NONE)
        ha_strategy.append(DatabaseHaStrategy.NONE)

        disk_quota_bytes = int(tier.get("DiskQuota") or 0)
        storage_extra_max = (
            disk_quota_bytes // 1_000_000_000 if disk_quota_bytes else None
        )

        rows.append(
            {
                "vendor_id": vendor.vendor_id,
                "database_id": tier_name,
                "name": tier_name,
                "api_reference": tier_name,
                # https://www.pulumi.com/registry/packages/gcp/api-docs/sql/databaseinstance/
                # Machine size lives under settings (Pulumi DatabaseInstance.settings.tier).
                "api_reference_object": {"settings": {"tier": tier_name}},
                "display_name": tier_name,
                "description": description,
                # TODO: not clear which are the server instances for for perf-optimized and memory-optimized
                # db instances (like db-perf-optimized-N-2, db-memory-optimized-N-4, etc.)
                "server_id": server_id,
                "engine": DatabaseEngine.POSTGRESQL,
                "wire_protocol": DatabaseWireProtocol.POSTGRESQL,
                "engine_versions": engine_versions,
                "family": tier_family,
                "series": tier_series,
                "compatible_storage_ids": _pg_tier_storage_ids(family_slug),
                "vcpus": cpu_count,
                "memory_amount": memory_amount,
                "storage_size": None,
                "ha": DatabaseHaLevel.ordered(ha),
                "ha_strategy": DatabaseHaStrategy.ordered(ha_strategy),
                # https://cloud.google.com/sql/docs/postgres/configure-ip
                # https://cloud.google.com/sql/docs/postgres/private-ip
                # https://cloud.google.com/sql/docs/postgres/configure-private-service-connect
                # https://cloud.google.com/sql/docs/postgres/iam-authentication
                # https://cloud.google.com/sql/docs/postgres/configure-ssl-instance
                # https://cloud.google.com/sql/docs/postgres/cmek
                # https://cloud.google.com/sql/docs/postgres/pg-audit
                # Authorized networks, private IP (PSA tenant VPC), PSC, IAM DB auth,
                # sslMode (ENCRYPTED_ONLY / client certs), CMEK, pgaudit.
                "security_features": [
                    DatabaseSecurityFeature.IP_FILTERING,
                    DatabaseSecurityFeature.PRIVATE_NETWORK,
                    DatabaseSecurityFeature.NETWORK_PEERING,
                    DatabaseSecurityFeature.IDENTITY_BASED_AUTH,
                    DatabaseSecurityFeature.CLIENT_CERT_AUTH,
                    DatabaseSecurityFeature.ENFORCED_TLS,
                    DatabaseSecurityFeature.CUSTOMER_MANAGED_KEYS,
                    DatabaseSecurityFeature.AUDIT_LOGGING,
                ],
                # https://cloud.google.com/sql/docs/postgres/admin-api/rest/v1/instances
                # Minimum data disk size is 10 GB.
                "storage_extra_min": 10,
                "storage_extra_max": storage_extra_max,
                # https://cloud.google.com/sql/docs/postgres/instance-settings
                "storage_extra_autosize": True,
                # https://cloud.google.com/sql/docs/postgres/cmek
                "disk_encryption": True,
                # https://cloud.google.com/sql/docs/postgres/maintenance
                # Minor versions are applied via Cloud SQL maintenance updates.
                "auto_upgrade_versions": True,
                # https://cloud.google.com/sql/docs/postgres/backup-recovery/backups
                "scheduled_backups": True,
                # https://cloud.google.com/sql/docs/postgres/backup-recovery/configure-pitr
                # Max transactionLogRetentionDays for PITR by edition; not in tiers API.
                # Enterprise: 1-7 days; Enterprise Plus: 1-35 days.
                "continuous_backups": (35 if is_enterprise_plus else 7),
                "custom_config": meta["custom_config"],
                "custom_extensions": meta["custom_extensions"],
                # https://docs.cloud.google.com/sql/docs/postgres/replication
                # Up to 10 replicas per primary (cascading also allowed), also on shared-core tiers.
                "max_read_replicas": 10,
                # https://cloud.google.com/sql/docs/postgres/managed-connection-pooling
                "connection_pool": True,
                # https://cloud.google.com/sql/docs/postgres/monitor-instance
                "system_monitoring": True,
                # https://cloud.google.com/sql/docs/postgres/using-query-insights
                "database_monitoring": True,
                # https://cloud.google.com/sql/docs/postgres/use-index-advisor
                # Index advisor recommends CREATE INDEX (Enterprise Plus only); operator applies.
                "autotuning_advice": is_enterprise_plus,
                "autotuning_apply": False,
                # https://cloud.google.com/sql/sla
                # Enterprise Plus + HA: 99.99%; Enterprise + HA: 99.95%.
                # Shared-core and zonal (non-HA) instances are excluded from the SLA.
                "sla": (
                    99.99
                    if is_enterprise_plus and has_regional_ha
                    else (
                        99.95
                        if DatabaseHaLevel.MULTI_ZONE in ha
                        and tier_name not in _PG_SHARED_TIERS
                        else None
                    )
                ),
                "status": status,
                "retirement_date": retirement_date,
            }
        )
        vendor.progress_tracker.advance_task()
    vendor.progress_tracker.hide_task()
    return rows


def inventory_database_prices(vendor):
    """List all available GCP Cloud SQL for PostgreSQL on-demand prices in all regions."""
    vendor.progress_tracker.start_task(name="Fetching Cloud SQL SKU(s)", total=None)
    compute_index, _ = _pg_billing_catalog()
    tiers = _pg_sqladmin_metadata()["tiers"]
    vendor.progress_tracker.hide_task()

    items = []
    vendor.progress_tracker.start_task(
        name="Processing database_price(s)", total=len(tiers)
    )
    for tier in tiers:
        tier_name = tier.get("tier")
        if not tier_name:
            vendor.progress_tracker.advance_task()
            continue
        if tier_name.startswith("db-custom-"):
            vendor.progress_tracker.advance_task()
            continue

        if match := _PG_NAMED_TIER_CPU_RE.search(tier_name):
            cpu_count = int(match.group(1))
        else:
            cpu_count = None

        ram_bytes = int(tier.get("RAM") or 0)
        memory_gib = ram_bytes / (1024**3) if ram_bytes else None

        raw_regions = tier.get("region")
        if isinstance(raw_regions, str):
            tier_regions = {raw_regions}
        elif isinstance(raw_regions, list):
            tier_regions = {region for region in raw_regions if isinstance(region, str)}
        else:
            tier_regions = set()

        sku_family = _pg_sku_family(tier_name)
        availabilities = ("zonal", "regional")

        for region in vendor.regions:
            if tier_regions and region.api_reference not in tier_regions:
                continue

            for availability in availabilities:
                hourly = currency = None
                if sku_family == "shared":
                    component = _PG_SHARED_TIERS[tier_name]
                    instance_sku = compute_index.get(
                        (region.api_reference, "shared", component, availability)
                    )
                    if instance_sku is not None:
                        hourly = _sku_unit_price(instance_sku)
                        if hourly is not None:
                            tiered = instance_sku.pricing_info[
                                0
                            ].pricing_expression.tiered_rates
                            currency = tiered[0].unit_price.currency_code or "USD"
                elif cpu_count is not None and memory_gib is not None:
                    vcpu_sku = compute_index.get(
                        (region.api_reference, sku_family, "vcpu", availability)
                    )
                    ram_sku = compute_index.get(
                        (region.api_reference, sku_family, "ram", availability)
                    )
                    if vcpu_sku is not None and ram_sku is not None:
                        vcpu_hourly = _sku_unit_price(vcpu_sku)
                        ram_hourly = _sku_unit_price(ram_sku)
                        if vcpu_hourly is not None and ram_hourly is not None:
                            hourly = vcpu_hourly * cpu_count + ram_hourly * memory_gib
                            vcpu_tiered = vcpu_sku.pricing_info[
                                0
                            ].pricing_expression.tiered_rates
                            currency = vcpu_tiered[0].unit_price.currency_code or "USD"

                if hourly is None:
                    continue
                # https://cloud.google.com/sql/docs/postgres/high-availability
                # Zonal = standalone; Regional HA = multi-zone standby (exactly 2x on
                # the pricing page; we use Regional billing SKUs, not a multiplier).
                if availability == "regional":
                    ha = DatabaseHaLevel.MULTI_ZONE
                    ha_strategy = DatabaseHaStrategy.PASSIVE_STANDBY
                else:
                    ha = DatabaseHaLevel.NONE
                    ha_strategy = DatabaseHaStrategy.NONE
                items.append(
                    {
                        "vendor_id": vendor.vendor_id,
                        "region_id": region.region_id,
                        "database_id": tier_name,
                        "allocation": Allocation.ONDEMAND,
                        "ha": ha,
                        "ha_strategy": ha_strategy,
                        "unit": PriceUnit.HOUR,
                        "price": hourly,
                        "price_upfront": 0,
                        "price_tiered": [],
                        "currency": currency or "USD",
                    }
                )
        vendor.progress_tracker.advance_task()
    vendor.progress_tracker.hide_task()
    return items


def inventory_database_storages(vendor):
    """List all available GCP Cloud SQL for PostgreSQL storage options."""
    vendor.progress_tracker.start_task(name="Fetching Cloud SQL SKU(s)", total=None)
    found = {
        storage_id
        for sku in _cloud_sql_skus()
        if (storage_id := _pg_storage_id(sku.description or ""))
    }
    vendor.progress_tracker.hide_task()

    items = []
    vendor.progress_tracker.start_task(
        name="Processing database_storage(s)", total=len(found)
    )
    for storage_id in sorted(found):
        spec = _PG_STORAGE_SPECS[storage_id]
        items.append(
            {
                "vendor_id": vendor.vendor_id,
                "database_storage_id": storage_id,
                "name": spec["name"],
                "description": spec["description"],
                "scope": DatabaseStorageScope.DATA,
                "min_size": spec["min_size"],
                "max_size": spec["max_size"],
                "max_iops": spec["max_iops"],
                "max_throughput": spec["max_throughput"],
            }
        )
        vendor.progress_tracker.advance_task()
    vendor.progress_tracker.hide_task()
    return items


def inventory_database_storage_prices(vendor):
    """List all available GCP Cloud SQL for PostgreSQL storage prices in all regions."""
    vendor.progress_tracker.start_task(name="Fetching Cloud SQL SKU(s)", total=None)
    skus = _cloud_sql_skus()
    vendor.progress_tracker.hide_task()

    items = []
    seen: set[tuple[str, str]] = set()
    vendor.progress_tracker.start_task(
        name="Processing database_storage_price(s)", total=len(skus)
    )
    for sku in skus:
        storage_id = _pg_storage_id(sku.description or "")
        if not storage_id:
            vendor.progress_tracker.advance_task()
            continue

        unit_price = _sku_unit_price(sku)
        if unit_price is None:
            vendor.progress_tracker.advance_task()
            continue
        usage_unit = (
            sku.pricing_info[0].pricing_expression.usage_unit
            if sku.pricing_info
            else ""
        )
        if usage_unit == "GiBy.mo":
            monthly = unit_price
        elif usage_unit == "GiBy.h":
            monthly = unit_price * 730
        else:
            vendor.progress_tracker.advance_task()
            continue

        tiered = sku.pricing_info[0].pricing_expression.tiered_rates
        currency = tiered[0].unit_price.currency_code or "USD"
        for region in vendor.regions:
            if region.api_reference not in sku.service_regions:
                continue
            key = (region.region_id, storage_id)
            if key in seen:
                continue
            seen.add(key)
            items.append(
                {
                    "vendor_id": vendor.vendor_id,
                    "region_id": region.region_id,
                    "database_storage_id": storage_id,
                    "unit": PriceUnit.GB_MONTH,
                    "price": monthly,
                    "price_upfront": 0,
                    "price_tiered": [],
                    "currency": currency,
                }
            )
        vendor.progress_tracker.advance_task()
    vendor.progress_tracker.hide_task()
    return items
