"""Inventory of Amazon Web Services via `boto3`: servers, storages, traffic, IPv4 addresses and managed PostgreSQL (RDS), with their prices."""

import json
import re
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, timedelta
from functools import cache
from itertools import chain, repeat
from logging import DEBUG, WARN
from statistics import mode
from typing import Collection, List, Optional, Tuple

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError
from cachier import cachier

from ..inspector import _standardize_gpu_count
from ..logger import logger
from ..lookup import map_compliance_frameworks_to_vendor
from ..sentry import sentry_capture_or_raise
from ..table_fields import (
    Accelerator,
    AcceleratorType,
    Allocation,
    CpuAllocation,
    DatabaseEngine,
    DatabaseHaLevel,
    DatabaseHaStrategy,
    DatabaseSecurityFeature,
    DatabaseStorageScope,
    DatabaseWireProtocol,
    Disk,
    Hypervisor,
    PriceTier,
    PriceUnit,
    Status,
    StorageType,
    TrafficDirection,
)
from ..tables import (
    Region,
    Vendor,
)
from ..utils import (
    _GIB_TO_GB,
    _MIB_TO_MB,
    float_inf_to_str,
    jsoned_hash,
    scmodels_to_dict,
)
from ..vendor_helpers import (
    bootable_storage_ids,
    parallel_fetch_servers,
    preprocess_servers,
    retirement_date_from_rules,
    split_disk_speed,
)

# ##############################################################################
# Cached boto3 wrappers


@cachier(separate_files=True)
def _boto_describe_instance_types(region):
    ec2 = boto3.client("ec2", region_name=region)
    # example DescribeInstanceTypes response:
    # {
    #     'InstanceTypes': [
    #         {
    #             'InstanceType': 'r8in.xlarge',
    #             'CurrentGeneration': True,
    #             'FreeTierEligible': False,
    #             'SupportedUsageClasses': [
    #                 'on-demand',
    #                 'spot'
    #             ],
    #             'SupportedRootDeviceTypes': [
    #                 'ebs'
    #             ],
    #             'SupportedVirtualizationTypes': [
    #                 'hvm'
    #             ],
    #             'BareMetal': False,
    #             'Hypervisor': 'nitro',
    #             'ProcessorInfo': {
    #                 'SupportedArchitectures': [
    #                     'x86_64'
    #                 ],
    #                 'SustainedClockSpeedInGhz': 3.9,
    #                 'Manufacturer': 'Intel'
    #             },
    #             'VCpuInfo': {
    #                 'DefaultVCpus': 4,
    #                 'DefaultCores': 2,
    #                 'DefaultThreadsPerCore': 2,
    #                 'ValidCores': [
    #                     1,
    #                     2
    #                 ],
    #                 'ValidThreadsPerCore': [
    #                     1,
    #                     2
    #                 ]
    #             },
    #             'MemoryInfo': {
    #                 'SizeInMiB': 32768
    #             },
    #             'InstanceStorageSupported': False,
    #             'EbsInfo': {
    #                 'EbsOptimizedSupport': 'default',
    #                 'EncryptionSupport': 'supported',
    #                 'EbsOptimizedInfo': {
    #                     'BaselineBandwidthInMbps': 1250,
    #                     'BaselineThroughputInMBps': 156.25,
    #                     'BaselineIops': 6000,
    #                     'MaximumBandwidthInMbps': 10000,
    #                     'MaximumThroughputInMBps': 1250.0,
    #                     'MaximumIops': 40000
    #                 },
    #                 'NvmeSupport': 'required',
    #                 'MaximumEbsAttachments': 32,
    #                 'AttachmentLimitType': 'dedicated'
    #             },
    #             'NetworkInfo': {
    #                 'NetworkPerformance': 'Up to 30 Gigabit',
    #                 'MaximumNetworkInterfaces': 4,
    #                 'MaximumNetworkCards': 1,
    #                 'DefaultNetworkCardIndex': 0,
    #                 'NetworkCards': [
    #                     {
    #                         'NetworkCardIndex': 0,
    #                         'NetworkPerformance': 'Up to 30 Gigabit',
    #                         'MaximumNetworkInterfaces': 4,
    #                         'AdditionalFlexibleNetworkInterfaces': 0,
    #                         'BaselineBandwidthInGbps': 6.25,
    #                         'PeakBandwidthInGbps': 30.0,
    #                         'DefaultEnaQueueCountPerInterface': 4,
    #                         'MaximumEnaQueueCount': 16,
    #                         'MaximumEnaQueueCountPerInterface': 4,
    #                         'InterfaceTypes': [
    #                             'interface'
    #                         ]
    #                     }
    #                 ],
    #                 'Ipv4AddressesPerInterface': 30,
    #                 'Ipv6AddressesPerInterface': 30,
    #                 'Ipv6Supported': True,
    #                 'EnaSupport': 'required',
    #                 'EfaSupported': False,
    #                 'EncryptionInTransitSupported': True,
    #                 'EnaSrdSupported': False,
    #                 'FlexibleEnaQueuesSupport': 'supported',
    #                 'ConnectionTrackingConfiguration': {
    #                     'DefaultTcpEstablishedTimeout': 350,
    #                     'DefaultUdpTimeout': 30,
    #                     'DefaultUdpStreamTimeout': 180
    #                 },
    #                 'SecondaryNetworkSupported': False,
    #                 'Ipv4AddressesPerSecondaryInterface': 0
    #             },
    #             'PlacementGroupInfo': {
    #                 'SupportedStrategies': [
    #                     'cluster',
    #                     'partition',
    #                     'spread'
    #                 ]
    #             },
    #             'HibernationSupported': True,
    #             'BurstablePerformanceSupported': False,
    #             'DedicatedHostsSupported': True,
    #             'AutoRecoverySupported': True,
    #             'SupportedBootModes': [
    #                 'legacy-bios',
    #                 'uefi'
    #             ],
    #             'NitroEnclavesSupport': 'supported',
    #             'NitroTpmSupport': 'supported',
    #             'NitroTpmInfo': {
    #                 'SupportedVersions': [
    #                     '2.0'
    #                 ]
    #             },
    #             'PhcSupport': 'unsupported',
    #             'RebootMigrationSupport': 'supported',
    #             'SupportedInRegion': True
    #         },
    #         # ...
    #     ],
    #     'NextToken': 'AAIAAdQxZjPaDL1p27...'
    # }
    pages = ec2.get_paginator("describe_instance_types")
    pages = pages.paginate().build_full_result()
    return pages["InstanceTypes"]


@cachier()
def _boto_describe_regions():
    ec2 = boto3.client("ec2")
    # example DescribeRegions response:
    # {
    #     'Regions': [
    #         {
    #             'OptInStatus': 'opted-in',
    #             'Geography': [
    #                 {
    #                     'Name': 'India'
    #                 }
    #             ],
    #             'RegionName': 'ap-south-2',
    #             'Endpoint': 'ec2.ap-south-2.amazonaws.com'
    #         },
    #         {
    #             'OptInStatus': 'opt-in-not-required',
    #             'Geography': [
    #                 {
    #                     'Name': 'India'
    #                 }
    #             ],
    #             'RegionName': 'ap-south-1',
    #             'Endpoint': 'ec2.ap-south-1.amazonaws.com'
    #         },
    #         # ...
    #     ]
    # }
    return ec2.describe_regions().get("Regions", [])


@cachier()
def _boto_describe_availability_zones(region):
    ec2 = boto3.client(
        "ec2",
        region_name=region,
        config=Config(
            connect_timeout=5,
            read_timeout=10,
            retries={
                "max_attempts": 2,
            },
        ),
    )
    # example DescribeAvailabilityZones response:
    # {
    #     'AvailabilityZones': [
    #         {
    #             'OptInStatus': 'opt-in-not-required',
    #             'Messages': [],
    #             'RegionName': 'us-east-1',
    #             'ZoneName': 'us-east-1a',
    #             'ZoneId': 'use1-az2',
    #             'GroupName': 'us-east-1-zg-1',
    #             'NetworkBorderGroup': 'us-east-1',
    #             'ZoneType': 'availability-zone',
    #             'GroupLongName': 'US East (N. Virginia) 1',
    #             'Geography': [
    #                 {
    #                     'Name': 'United States of America'
    #                 }
    #             ],
    #             'SubGeography': [
    #                 {
    #                     'Name': 'Virginia'
    #                 }
    #             ],
    #             'State': 'available'
    #         },
    #         # ...
    #     ]
    # }
    zones = ec2.describe_availability_zones(
        Filters=[
            {"Name": "zone-type", "Values": ["availability-zone"]},
        ],
        AllAvailabilityZones=True,
    )["AvailabilityZones"]
    return zones


@cachier()
def _describe_instance_type_offerings_per_zone(region: str):
    """Lookup all instance types available in a region per zone.

    Args:
        region: AWS region id

    Returns:
        Dict of instance types as keys and list of zone ids as values.
    """
    client = boto3.client("ec2", region_name=region)
    # example DescribeInstanceTypeOfferings response:
    # {
    #     'InstanceTypeOfferings': [
    #         {
    #             'InstanceType': 'r8in.xlarge',
    #             'LocationType': 'availability-zone-id',
    #             'Location': 'use1-az5'
    #         },
    #         {
    #             'InstanceType': 'r8in.xlarge',
    #             'LocationType': 'availability-zone-id',
    #             'Location': 'use1-az1'
    #         },
    #         # ...
    #     ],
    #     'NextToken': 'AAIAAXmR4_JkjyYlHD...'
    # }
    paginator = client.get_paginator("describe_instance_type_offerings")
    instances = defaultdict(list)
    for page in paginator.paginate(LocationType="availability-zone-id"):
        for instance in page["InstanceTypeOfferings"]:
            instances[instance["InstanceType"]].append(instance["Location"])
    return instances


def _describe_instance_type_offerings_per_zone_with_progress(
    region: str, vendor: Vendor
) -> dict:
    zones = _describe_instance_type_offerings_per_zone(region)
    vendor.progress_tracker.advance_task()
    return zones


def _collect_regions_servers(vendor: Vendor) -> dict[str, dict[str, list[str]]]:
    """Map each ACTIVE region to instance types offered per zone."""
    active_region_ids = [
        region.api_reference
        for region in vendor.regions
        if region.status == Status.ACTIVE
    ]
    vendor.progress_tracker.start_task(
        name="Look up supported server types in all ACTIVE regions/zones",
        total=len(active_region_ids),
    )
    with ThreadPoolExecutor(max_workers=8) as executor:
        regions_servers = executor.map(
            _describe_instance_type_offerings_per_zone_with_progress,
            active_region_ids,
            repeat(vendor),
        )
    regions_servers = dict(zip(active_region_ids, regions_servers))
    vendor.progress_tracker.hide_task()
    return regions_servers


# spot prices not updated since are ignored for the server status
_SPOT_PRICE_MAX_AGE = timedelta(days=7)


def _price_list_server_ids() -> Tuple[set[str], set[str]]:
    """Instance types with on-demand prices, and those also with Reserved terms in any region."""
    priced, reserved = set(), set()
    for product in _get_server_products():
        instance_type = product["product"]["attributes"].get("instanceType")
        if instance_type is None:
            continue
        priced.add(instance_type)
        if product["terms"].get("Reserved"):
            reserved.add(instance_type)
    return priced, reserved


# End of sale dates of EC2 instance types (documented, except where a rule says
# otherwise), stored as the retirement date of the RETIRED ones only: the status
# comes from the EC2 offerings and the price list, not from these dates. There is
# no such field in the APIs, and the previous generation types are listed without
# dates:
# https://docs.aws.amazon.com/ec2/latest/instancetypes/pg.html
# Rule format: (compiled regex on the instance type, retirement date).
_AWS_EC2_RETIREMENT_RULES = (
    # https://docs.aws.amazon.com/ec2/latest/instancetypes/instance-types.html
    # https://docs.aws.amazon.com/ec2/latest/instancetypes/doc-history.html
    (re.compile(r"^u-(9|12|18|24)tb1\..*$"), date(2025, 6, 20)),
    # AWS notice quoted on re:Post: "We are retiring the P3 instances and you need
    # to migrate your usage by December 20, 2025":
    # https://repost.aws/questions/QU7NI7vi4-RGaHn33Mwrr_ig
    (re.compile(r"^p3\..*$"), date(2025, 12, 20)),
    # "We are retiring the F1 instances on December 20, 2025":
    # https://github.com/aws/aws-fpga/blob/8b9e1c61f12e55d8934821498b8bfdf5de666be2/README.md
    (re.compile(r"^f1\..*$"), date(2025, 12, 20)),
    # AWS end of life notice, "Amazon will retire EC2 G3 by October 31, 2025",
    # copied in https://github.com/SummitRoute/aws_breaking_changes/issues/114
    (re.compile(r"^g3s?\..*$"), date(2025, 10, 31)),
    # start of the launch restrictions, AWS support answer quoted on re:Post:
    # "G4ad instance family has indeed been marked for retirement. The launch
    # restrictions came into effect on Sep 1, 2026, and the final discontinuation
    # date is Aug 31, 2027": https://repost.aws/questions/QU-Y6iEgEMQce-s64i5vSbMg
    (re.compile(r"^g4ad\..*$"), date(2026, 9, 1)),
    # not documented by AWS: the last a1 price in the spot price history was on
    # 2026-12-06, and on 2026-12-14 no region offered a1 or had a spot price for
    # it (34 regions checked, me-south-1 did not answer)
    (re.compile(r"^a1\..*$"), date(2026, 12, 6)),
)

# Documented end of support dates of the RDS DB instance classes, or the start
# of the automatic upgrade of the existing instances for the db.m3/r3 classes
# without an end of support date, used as the retirement date of the RETIRED
# ones. Rows of PostgreSQL only:
# https://docs.aws.amazon.com/AmazonRDS/latest/UserGuide/Concepts.DBInstanceClass.Types.html
# Rule format: (compiled regex on the DB instance class, retirement date).
_AWS_RDS_RETIREMENT_RULES = (
    (re.compile(r"^db\.(m3|r3)\..*$"), date(2023, 2, 1)),
    (re.compile(r"^db\.(m4|r4|t2)\..*$"), date(2024, 12, 31)),
)


def _reconcile_server_status(
    vendor: Vendor, spot_server_ids: Collection[str] = ()
) -> None:
    """Update server status from EC2 offerings, spot availability and the price list.

    Offered in any ACTIVE region/zone or with recent spot prices -> ACTIVE.
    Otherwise RETIRED if it has on-demand prices but no Reserved terms in the
    price list (closed to new commitments), else INACTIVE (e.g. not offered to
    our account). New instance types often lack Reserved terms too, but they
    are offered or have spot prices. RETIRED servers get their retirement date
    from `_AWS_EC2_RETIREMENT_RULES`.
    """
    regions_servers = _collect_regions_servers(vendor)
    offered_server_ids = {
        server_id
        for zone_servers in regions_servers.values()
        for server_id in zone_servers
    }
    available_server_ids = offered_server_ids | set(spot_server_ids)
    priced_server_ids, reserved_server_ids = _price_list_server_ids()
    for server in vendor.servers:
        if server.server_id in available_server_ids:
            server.status = Status.ACTIVE
        elif (
            server.server_id in priced_server_ids
            and server.server_id not in reserved_server_ids
        ):
            server.status = Status.RETIRED
        else:
            server.status = Status.INACTIVE
        server.retirement_date = (
            retirement_date_from_rules(server.server_id, _AWS_EC2_RETIREMENT_RULES)
            if server.status == Status.RETIRED
            else None
        )
        # servers kept ACTIVE only by spot prices are not returned by
        # describe_instance_types, so might miss fields added since last crawled;
        # only GPU manufacturers prove a GPU, other accelerators stay None
        if (
            server.status == Status.ACTIVE
            and server.accelerator_count > 0
            and server.accelerator_type is None
            and server.accelerator_manufacturer in ("NVIDIA", "AMD")
        ):
            server.accelerator_type = AcceleratorType.GPU
        # rows last crawled before the series was filled (e.g. a1, which the API does
        # not return any more), whatever their status (filled for RETIRED and INACTIVE
        # rows too): their family is the old one (the series name),
        # the storage is unknown: all EBS volume types, as `_compatible_storage_ids`
        # gives for the types that can attach EBS (a1 is EBS-only). The API data
        # cannot confirm it for these. `_make_server_from_instance_type` always sets
        # the series, so it marks the rows still to be filled.
        if server.series is None:
            server.series = _instance_series(server.server_id)
            server.family = _instance_family(server.server_id)
            if server.compatible_storage_ids is None:
                server.compatible_storage_ids = list(storage_manual_data)
        # also rows the API stopped returning after their series was filled
        if server.bootable_storage_ids is None:
            server.bootable_storage_ids = bootable_storage_ids(
                server.compatible_storage_ids, _NOT_BOOTABLE_STORAGE_IDS
            )


# the Pricing API has a low request rate limit, and botocore 1.44.0 switched the
# default retry mode from legacy (5 attempts with exponential backoff) to standard
# (3 attempts), which is not enough to ride out throttling of the long paginated
# GetProducts calls, so use adaptive client-side rate limiting with more attempts;
# total_max_attempts includes the initial request, and unlike max_attempts, it is
# not rewritten by botocore in this shared dict when creating a client
_PRICING_CLIENT_CONFIG = Config(retries={"mode": "adaptive", "total_max_attempts": 10})


def _pricing_client():
    """Pricing API client with retries tuned for its low request rate limit."""
    # pricing API is only available in a few regions
    return boto3.client(
        "pricing", region_name="us-east-1", config=_PRICING_CLIENT_CONFIG
    )


@cachier()
def _boto_price_list(region):
    """Download published AWS price lists. Currently unused."""
    client = _pricing_client()
    # example ListPriceLists response:
    # {
    #     'PriceLists': [
    #         {
    #             'PriceListArn': 'arn:aws:pricing:::price-list/aws/AmazonEC2/USD/20260921194712/us-east-1',
    #             'RegionCode': 'us-east-1',
    #             'CurrencyCode': 'USD',
    #             'FileFormats': [
    #                 'json',
    #                 'csv'
    #             ]
    #         }
    #     ]
    # }
    price_lists = client.list_price_lists(
        ServiceCode="AmazonEC2",
        EffectiveDate=datetime.now(),
        CurrencyCode="USD",
        RegionCode=region,
    )
    # example GetPriceListFileUrl response:
    # {
    #     'Url': 'https://pricing.us-east-1.amazonaws.com/offers/v1.0/aws/AmazonEC2/20260921194712/us-east-1/index.json'
    # }
    price_list_url = client.get_price_list_file_url(
        PriceListArn=price_lists["PriceLists"][0]["PriceListArn"], FileFormat="json"
    )
    return price_list_url


@cachier(hash_func=jsoned_hash, separate_files=True)
def _boto_get_products(service_code: str, filters: dict):
    """Get products from AWS with auto-paging.

    Args:
        service_code: AWS ServiceCode, e.g. `AmazonEC2`
        filters: `dict` of key/value pairs for `TERM_MATCH` filters
    """
    client = _pricing_client()

    matched_filters = [
        {"Type": "TERM_MATCH", "Field": k, "Value": v} for k, v in filters.items()
    ]

    paginator = client.get_paginator("get_products")
    # return actual list instead of an iterator to be able to cache on disk
    products = []
    for page in paginator.paginate(ServiceCode=service_code, Filters=matched_filters):
        for product_json in page["PriceList"]:
            product = json.loads(product_json)
            products.append(product)

    logger.debug(f"Found {len(products)} {service_code} products")
    return products


@cachier(separate_files=True)
def _describe_spot_price_history(region):
    ec2 = boto3.client("ec2", region_name=region)
    # example DescribeSpotPriceHistory response:
    # {
    #     'NextToken': 'AAHcNbVWluvVeerM53...',
    #     'SpotPriceHistory': [
    #         {
    #             'AvailabilityZone': 'us-east-1b',
    #             'AvailabilityZoneId': 'use1-az4',
    #             'InstanceType': 'z1d.large',
    #             'ProductDescription': 'Linux/UNIX',
    #             'SpotPrice': '0.046700',
    #             'Timestamp': '2026-09-23T11:00:00+00:00'
    #         },
    #         # ...
    #     ]
    # }
    pager = ec2.get_paginator("describe_spot_price_history")
    pages = pager.paginate(
        # TODO ingests win/mac and others
        Filters=[{"Name": "product-description", "Values": ["Linux/UNIX"]}],
        StartTime=datetime.now(),
    ).build_full_result()
    return pages["SpotPriceHistory"]


# ##############################################################################
# Internal helpers

_instance_families = {
    "a": "AWS Graviton",
    "c": "Compute optimized",
    "d": "Dense storage",
    "dl": "Deep Learning",
    "f": "FPGA",
    "g": "Graphics intensive",
    # https://aws.amazon.com/ec2/instance-types/g6/
    "gr": "Graphics intensive with a one to eight ratio of vCPU to memory",
    "h": "Cost-effective storage optimized with HDD",
    "hpc": "High performance computing",
    "i": "Storage optimized",
    "im": "Storage optimized with a one to four ratio of vCPU to memory",
    "is": "Storage optimized with a one to six ratio of vCPU to memory",
    "inf": "AWS Inferentia",
    "m": "General purpose",
    "mac": "macOS",
    "p": "GPU accelerated",
    "r": "Memory optimized",
    "t": "Burstable performance",
    "trn": "AWS Trainium",
    "u": "High memory",
    "vt": "Video transcoding",
    "x": "Memory intensive",
    "z": "High frequency",
}

_instance_suffixes = {
    # Processor families
    "a": "AMD processors",
    "g": "AWS Graviton processors",
    "i": "Intel processors",
    # Additional capabilities
    "d": "Instance store volumes",
    "n": "Network and EBS optimized",
    "e": "Extra storage or memory",
    "z": "High performance",
    "q": "Qualcomm inference accelerators",
    "flex": "Flex instance",
}


def _annotate_instance_type(instance_type_id):
    """Resolve instance type coding to human-friendly description.

    Source: https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/instance-types.html#instance-type-names
    """  # noqa: E501
    kind = instance_type_id.split(".")[0]
    # drop X TB suffix after instance family
    if kind.startswith("u"):
        logger.warning(f"Removing X TB reference from instance family: {kind}")
        kind = re.sub(r"^u-([0-9]*)tb", "u", kind)
    # drop suffixes for now after the dash, e.g. "Mac2-m2", "Mac2-m2pro"
    if "-" in kind:
        logger.warning(f"Truncating instance type after the dash: {kind}")
        kind = kind.split("-")[0]
    family_extras = re.split(r"[0-9]", kind)
    family = family_extras[0]
    extras = family_extras[1] if len(family_extras) > 1 else ""
    generation = re.findall(r"[0-9]", kind)[0] if re.findall(r"[0-9]", kind) else ""
    size = instance_type_id.split(".")[1]

    try:
        text = _instance_families[family]
    except KeyError as exc:
        raise KeyError(
            "Unknown instance family: " + family + " (e.g. " + instance_type_id + ")"
        ) from exc
    for k, v in _instance_suffixes.items():
        if k in extras:
            text += " [" + v + "]"
    if generation:
        text += " Gen" + generation
    text += " " + size

    return text


def _supports_nvme(storage_info) -> bool:
    """Whether the instance store is NVMe: `NvmeSupport` is required, supported or unsupported."""
    return storage_info.get("NvmeSupport") in ("required", "supported")


def _get_storage_of_instance_type(instance_type, nvme=False):
    """Get overall storage size and type (tupple) from instance details."""
    if "InstanceStorageInfo" not in instance_type:
        return (0, None)
    info = instance_type["InstanceStorageInfo"]
    storage_size = info["TotalSizeInGB"]
    storage_type = info["Disks"][0].get("Type").lower()
    if storage_type == "ssd" and _supports_nvme(info):
        storage_type = "nvme ssd"
    return (storage_size, storage_type)


def _get_ebs_network_speed_gbps(
    instance_type,
) -> Tuple[Optional[float], Optional[float]]:
    """Get EBS (network-attached storage) bandwidth from describe_instance_types."""
    ebs_info = instance_type.get("EbsInfo") or {}
    optimized = ebs_info.get("EbsOptimizedInfo") or {}
    cards = ebs_info.get("EbsCards") or []

    baseline_mbps = optimized.get("BaselineBandwidthInMbps")
    maximum_mbps = optimized.get("MaximumBandwidthInMbps")

    if baseline_mbps is None and cards:
        baseline_mbps = sum(c.get("BaselineBandwidthInMbps", 0) for c in cards) or None
    if maximum_mbps is None and cards:
        maximum_mbps = sum(c.get("MaximumBandwidthInMbps", 0) for c in cards) or None

    return (
        baseline_mbps / 1000 if baseline_mbps is not None else None,
        maximum_mbps / 1000 if maximum_mbps is not None else None,
    )


def _get_network_speed_gbps(instance_type) -> Tuple[float, float]:
    """Get network baseline and peak bandwidth (Gbps) summed over all network cards.

    For multi-card instance types, the instance-level `NetworkPerformance` (e.g.
    "400 Gigabit" or "4x 100 Gigabit") is used as the peak and caps the baseline,
    as some report the instance total on each card (e.g. 2x 200 Gbps cards with
    200 Gbps total for `c6in.32xlarge`), others less than the total (e.g. 8x 200
    Gbps cards with 3200 Gbps total for `p6-b200.48xlarge`).
    """
    network_info = instance_type["NetworkInfo"]
    cards = network_info["NetworkCards"]
    baseline = sum(card["BaselineBandwidthInGbps"] for card in cards)
    peak = sum(card["PeakBandwidthInGbps"] for card in cards)
    if len(cards) > 1:
        match = re.search(
            r"(?:(\d+)x\s*)?(\d+(?:\.\d+)?)\s*Gigabit",
            network_info.get("NetworkPerformance", ""),
        )
        if match:
            total = int(match.group(1) or 1) * float(match.group(2))
            baseline, peak = min(baseline, total), total
    return (baseline, peak)


def _array_expand_by_count(array):
    """Expand an array with its items Count field."""
    array = [[a] * a["Count"] for a in array]
    return list(chain(*array))


def _get_storages_of_instance_type(instance_type, iops=(None, None)):
    """Get individual storages as an array.

    The documented (read, write) IOPS `iops` are totals over the identical
    volumes, so they are split evenly between the disks.
    """
    if "InstanceStorageInfo" not in instance_type:
        return []
    info = instance_type["InstanceStorageInfo"]
    # replicate number of disks
    disks = _array_expand_by_count(info["Disks"])
    read_iops = split_disk_speed(iops[0], len(disks))
    write_iops = split_disk_speed(iops[1], len(disks))

    def to_storage(disk, nvme=False):
        kind = disk.get("Type").lower()
        if kind == "ssd" and nvme:
            kind = "nvme ssd"
        return Disk(
            size=disk["SizeInGB"],
            storage_type=kind,
            read_iops_max=read_iops,
            write_iops_max=write_iops,
        )

    return [to_storage(disk, nvme=_supports_nvme(info)) for disk in disks]


# Instance store "100% random read IOPS / Write IOPS" (aggregated over the
# volumes, 4,096 byte blocks at queue depth saturation) from the "Instance store
# specifications" tables of the docs, by family and size. No throughput is listed.
# https://docs.aws.amazon.com/ec2/latest/instancetypes/gp.html#gp_instance-store
# https://docs.aws.amazon.com/ec2/latest/instancetypes/co.html#co_instance-store
# https://docs.aws.amazon.com/ec2/latest/instancetypes/mo.html#mo_instance-store
# https://docs.aws.amazon.com/ec2/latest/instancetypes/so.html#so_instance-store
# https://docs.aws.amazon.com/ec2/latest/instancetypes/ac.html#ac_instance-store
# https://docs.aws.amazon.com/ec2/latest/instancetypes/hpc.html#hpc_instance-store
# https://docs.aws.amazon.com/ec2/latest/instancetypes/pg.html#pg_instance-store
_INSTANCE_STORE_IOPS = {
    "c5ad": {
        "large": (16_283, 7_105),
        "xlarge": (32_566, 14_211),
        "2xlarge": (65_132, 28_421),
        "4xlarge": (130_262, 56_842),
        "8xlarge": (260_526, 113_684),
        "12xlarge": (412_500, 180_000),
        "16xlarge": (521_052, 227_368),
        "24xlarge": (825_000, 360_000),
    },
    "c5d": {
        "large": (20_000, 9_000),
        "xlarge": (40_000, 18_000),
        "2xlarge": (80_000, 37_000),
        "4xlarge": (175_000, 75_000),
        "9xlarge": (350_000, 170_000),
        "12xlarge": (700_000, 340_000),
        "18xlarge": (700_000, 340_000),
        "24xlarge": (1_400_000, 680_000),
        "metal": (1_400_000, 680_000),
    },
    "c6gd": {
        "medium": (13_438, 5_625),
        "large": (26_875, 11_250),
        "xlarge": (53_750, 22_500),
        "2xlarge": (107_500, 45_000),
        "4xlarge": (215_000, 90_000),
        "8xlarge": (430_000, 180_000),
        "12xlarge": (645_000, 270_000),
        "16xlarge": (860_000, 360_000),
        "metal": (860_000, 360_000),
    },
    "c6id": {
        "large": (33_542, 16_771),
        "xlarge": (67_083, 33_542),
        "2xlarge": (134_167, 67_084),
        "4xlarge": (268_333, 134_167),
        "8xlarge": (536_666, 268_334),
        "12xlarge": (804_998, 402_500),
        "16xlarge": (1_073_332, 536_668),
        "24xlarge": (1_609_996, 805_000),
        "32xlarge": (2_146_664, 1_073_336),
        "metal": (2_146_664, 1_073_336),
    },
    "c7gd": {
        "medium": (16_771, 8_385),
        "large": (33_542, 16_771),
        "xlarge": (67_083, 33_542),
        "2xlarge": (134_167, 67_084),
        "4xlarge": (268_333, 134_167),
        "8xlarge": (536_666, 268_334),
        "12xlarge": (804_998, 402_500),
        "16xlarge": (1_073_332, 536_668),
        "metal": (1_073_332, 536_668),
    },
    "c8gd": {
        "medium": (16_771, 8_385),
        "large": (33_542, 16_771),
        "xlarge": (67_083, 33_542),
        "2xlarge": (134_167, 67_084),
        "4xlarge": (268_333, 134_167),
        "8xlarge": (536_666, 268_334),
        "12xlarge": (804_999, 402_501),
        "16xlarge": (1_073_332, 536_668),
        "24xlarge": (1_609_998, 805_002),
        "48xlarge": (3_219_996, 1_610_004),
        "metal-24xl": (1_609_998, 805_002),
        "metal-48xl": (3_219_996, 1_610_004),
    },
    "c8id": {
        "large": (33_542, 16_771),
        "xlarge": (67_083, 33_542),
        "2xlarge": (134_167, 67_084),
        "4xlarge": (268_333, 134_167),
        "8xlarge": (536_666, 268_334),
        "12xlarge": (804_999, 402_501),
        "16xlarge": (1_073_332, 536_668),
        "24xlarge": (1_609_998, 805_002),
        "32xlarge": (2_146_664, 1_073_336),
        "48xlarge": (3_219_996, 1_610_004),
        "96xlarge": (6_439_992, 3_220_008),
        "metal-48xl": (3_219_996, 1_610_004),
        "metal-96xl": (6_439_992, 3_220_008),
    },
    "c9gd": {
        "medium": (21_802, 10_901),
        "large": (43_604, 21_802),
        "xlarge": (87_207, 43_604),
        "2xlarge": (174_417, 87_209),
        "4xlarge": (348_832, 174_417),
        "8xlarge": (697_665, 348_834),
        "12xlarge": (1_046_496, 523_251),
        "16xlarge": (1_395_331, 697_668),
        "24xlarge": (2_092_995, 1_046_502),
        "48xlarge": (4_185_993, 2_093_004),
        "metal-48xl": (4_185_993, 2_093_004),
    },
    "dl1": {"24xlarge": (1_000_000, 800_000)},
    "f2": {
        "6xlarge": (400_000, 125_000),
        "12xlarge": (800_000, 250_000),
        "48xlarge": (3_200_000, 1_000_000),
    },
    "g4ad": {
        "xlarge": (10_417, 8_333),
        "2xlarge": (20_833, 16_667),
        "4xlarge": (41_667, 33_333),
        "8xlarge": (83_333, 66_667),
        "16xlarge": (166_666, 133_332),
    },
    "g4dn": {
        "xlarge": (42_500, 32_500),
        "2xlarge": (42_500, 32_500),
        "4xlarge": (85_000, 65_000),
        "8xlarge": (250_000, 200_000),
        "12xlarge": (250_000, 200_000),
        "16xlarge": (250_000, 200_000),
        "metal": (500_000, 400_000),
    },
    "g5": {
        "xlarge": (40_625, 20_313),
        "2xlarge": (40_625, 20_313),
        "4xlarge": (125_000, 62_500),
        "8xlarge": (250_000, 125_000),
        "12xlarge": (312_500, 156_250),
        "16xlarge": (250_000, 125_000),
        "24xlarge": (312_500, 156_250),
        "48xlarge": (625_000, 312_500),
    },
    "g6": {
        "xlarge": (40_625, 20_000),
        "2xlarge": (40_625, 20_000),
        "4xlarge": (125_000, 40_000),
        "8xlarge": (250_000, 80_000),
        "12xlarge": (312_500, 125_000),
        "16xlarge": (250_000, 80_000),
        "24xlarge": (312_500, 156_248),
        "48xlarge": (625_000, 312_496),
    },
    "g6e": {
        "xlarge": (40_625, 20_000),
        "2xlarge": (40_625, 20_000),
        "4xlarge": (125_000, 40_000),
        "8xlarge": (250_000, 80_000),
        "12xlarge": (312_500, 125_000),
        "16xlarge": (250_000, 80_000),
        "24xlarge": (312_500, 156_250),
        "48xlarge": (625_000, 312_500),
    },
    "g6f": {
        "large": (16_250, 8_000),
        "xlarge": (27_100, 13_333),
        "2xlarge": (40_625, 20_000),
        "4xlarge": (125_000, 40_000),
    },
    "g7": {
        "2xlarge": (127_368, 98_421),
        "4xlarge": (253_375, 195_789),
        "8xlarge": (269_211, 208_026),
        "12xlarge": (550_000, 425_000),
        "24xlarge": (1_100_000, 850_000),
        "48xlarge": (2_200_000, 1_700_000),
    },
    "g7e": {
        "2xlarge": (275_000, 137_500),
        "4xlarge": (275_000, 137_500),
        "8xlarge": (275_000, 137_500),
        "12xlarge": (550_000, 275_000),
        "24xlarge": (1_100_000, 550_000),
        "48xlarge": (2_200_000, 1_100_000),
    },
    "gr6": {"4xlarge": (125_000, 40_000), "8xlarge": (250_000, 80_000)},
    "gr6f": {"4xlarge": (125_000, 40_000)},
    "hpc6id": {"32xlarge": (2_146_664, 1_073_336)},
    "i3": {
        "large": (103_125, 35_000),
        "xlarge": (206_250, 70_000),
        "2xlarge": (412_500, 180_000),
        "4xlarge": (825_000, 360_000),
        "8xlarge": (1_650_000, 720_000),
        "16xlarge": (3_300_000, 1_440_000),
        "metal": (3_300_000, 1_440_000),
    },
    "i3en": {
        "large": (42_500, 32_500),
        "xlarge": (85_000, 65_000),
        "2xlarge": (170_000, 130_000),
        "3xlarge": (250_000, 200_000),
        "6xlarge": (500_000, 400_000),
        "12xlarge": (1_000_000, 800_000),
        "24xlarge": (2_000_000, 1_600_000),
        "metal": (2_000_000, 1_600_000),
    },
    "i4g": {
        "large": (31_250, 25_000),
        "xlarge": (62_500, 50_000),
        "2xlarge": (125_000, 100_000),
        "4xlarge": (250_000, 200_000),
        "8xlarge": (500_000, 400_000),
        "16xlarge": (1_000_000, 800_000),
    },
    "i4i": {
        "large": (50_000, 27_500),
        "xlarge": (100_000, 55_000),
        "2xlarge": (200_000, 110_000),
        "4xlarge": (400_000, 220_000),
        "8xlarge": (800_000, 440_000),
        "12xlarge": (1_200_000, 660_000),
        "16xlarge": (1_600_000, 880_000),
        "24xlarge": (2_400_000, 1_320_000),
        "32xlarge": (3_200_000, 1_760_000),
        "metal": (3_200_000, 1_760_000),
    },
    "i7i": {
        "large": (75_000, 41_250),
        "xlarge": (150_000, 82_500),
        "2xlarge": (300_000, 165_000),
        "4xlarge": (600_000, 330_000),
        "8xlarge": (1_200_000, 660_000),
        "12xlarge": (1_800_000, 990_000),
        "16xlarge": (2_400_000, 1_320_000),
        "24xlarge": (3_600_000, 1_980_000),
        "48xlarge": (7_200_000, 3_960_000),
        "metal-24xl": (3_600_000, 1_980_000),
        "metal-48xl": (7_200_000, 3_960_000),
    },
    "i7ie": {
        "large": (54_166, 43_333),
        "xlarge": (108_333, 86_666),
        "2xlarge": (216_666, 173_332),
        "3xlarge": (325_000, 260_000),
        "6xlarge": (650_000, 520_000),
        "12xlarge": (1_300_000, 1_040_000),
        "18xlarge": (1_950_000, 1_560_000),
        "24xlarge": (2_600_000, 2_080_000),
        "48xlarge": (5_200_000, 4_160_000),
        "metal-24xl": (2_600_000, 2_080_000),
        "metal-48xl": (5_200_000, 4_160_000),
    },
    "i8g": {
        "large": (75_000, 41_250),
        "xlarge": (150_000, 82_500),
        "2xlarge": (300_000, 165_000),
        "4xlarge": (600_000, 330_000),
        "8xlarge": (1_200_000, 660_000),
        "12xlarge": (1_800_000, 990_000),
        "16xlarge": (2_400_000, 1_320_000),
        "24xlarge": (3_600_000, 1_980_000),
        "48xlarge": (7_200_000, 3_960_000),
        "metal-24xl": (3_600_000, 1_980_000),
        "metal-48xl": (7_200_000, 3_960_000),
    },
    "i8ge": {
        "large": (54_166, 43_333),
        "xlarge": (108_333, 86_666),
        "2xlarge": (216_666, 173_332),
        "3xlarge": (325_000, 260_000),
        "6xlarge": (650_000, 520_000),
        "12xlarge": (1_300_000, 1_040_000),
        "18xlarge": (1_950_000, 1_560_000),
        "24xlarge": (2_600_000, 2_080_000),
        "48xlarge": (5_200_000, 4_160_000),
        "metal-24xl": (2_600_000, 2_080_000),
        "metal-48xl": (5_200_000, 4_160_000),
    },
    "im4gn": {
        "large": (31_250, 25_000),
        "xlarge": (62_500, 50_000),
        "2xlarge": (125_000, 100_000),
        "4xlarge": (250_000, 200_000),
        "8xlarge": (500_000, 400_000),
        "16xlarge": (1_000_000, 800_000),
    },
    "is4gen": {
        "medium": (31_250, 25_000),
        "large": (62_500, 50_000),
        "xlarge": (125_000, 100_000),
        "2xlarge": (250_000, 200_000),
        "4xlarge": (500_000, 400_000),
        "8xlarge": (1_000_000, 800_000),
    },
    "m5ad": {
        "large": (30_000, 15_000),
        "xlarge": (59_000, 29_000),
        "2xlarge": (117_000, 57_000),
        "4xlarge": (234_000, 114_000),
        "8xlarge": (466_666, 233_334),
        "12xlarge": (700_000, 340_000),
        "16xlarge": (933_332, 466_668),
        "24xlarge": (1_400_000, 680_000),
    },
    "m5d": {
        "large": (30_000, 15_000),
        "xlarge": (59_000, 29_000),
        "2xlarge": (117_000, 57_000),
        "4xlarge": (234_000, 114_000),
        "8xlarge": (466_666, 233_334),
        "12xlarge": (700_000, 340_000),
        "16xlarge": (933_332, 466_668),
        "24xlarge": (1_400_000, 680_000),
        "metal": (1_400_000, 680_000),
    },
    "m5dn": {
        "large": (29_000, 14_500),
        "xlarge": (58_000, 29_000),
        "2xlarge": (116_000, 58_000),
        "4xlarge": (232_000, 116_000),
        "8xlarge": (464_000, 232_000),
        "12xlarge": (700_000, 350_000),
        "16xlarge": (930_000, 465_000),
        "24xlarge": (1_400_000, 700_000),
        "metal": (1_400_000, 700_000),
    },
    "m6gd": {
        "medium": (13_438, 5_625),
        "large": (26_875, 11_250),
        "xlarge": (53_750, 22_500),
        "2xlarge": (107_500, 45_000),
        "4xlarge": (215_000, 90_000),
        "8xlarge": (430_000, 180_000),
        "12xlarge": (645_000, 270_000),
        "16xlarge": (860_000, 360_000),
        "metal": (860_000, 360_000),
    },
    "m6id": {
        "large": (33_542, 16_771),
        "xlarge": (67_083, 33_542),
        "2xlarge": (134_167, 67_084),
        "4xlarge": (268_333, 134_167),
        "8xlarge": (536_666, 268_334),
        "12xlarge": (804_998, 402_500),
        "16xlarge": (1_073_332, 536_668),
        "24xlarge": (1_609_996, 805_000),
        "32xlarge": (2_146_664, 1_073_336),
        "metal": (2_146_664, 1_073_336),
    },
    "m6idn": {
        "large": (33_542, 16_771),
        "xlarge": (67_083, 33_542),
        "2xlarge": (134_167, 67_084),
        "4xlarge": (268_333, 134_167),
        "8xlarge": (536_666, 268_334),
        "12xlarge": (804_998, 402_500),
        "16xlarge": (1_073_332, 536_668),
        "24xlarge": (1_609_996, 805_000),
        "32xlarge": (2_146_664, 1_073_336),
        "metal": (2_146_664, 1_073_336),
    },
    "m7gd": {
        "medium": (16_771, 8_385),
        "large": (33_542, 16_771),
        "xlarge": (67_083, 33_542),
        "2xlarge": (134_167, 67_084),
        "4xlarge": (268_333, 134_167),
        "8xlarge": (536_666, 268_334),
        "12xlarge": (804_998, 402_500),
        "16xlarge": (1_073_332, 536_668),
        "metal": (1_073_332, 536_668),
    },
    "m8gd": {
        "medium": (16_771, 8_385),
        "large": (33_542, 16_771),
        "xlarge": (67_083, 33_542),
        "2xlarge": (134_167, 67_084),
        "4xlarge": (268_333, 134_167),
        "8xlarge": (536_666, 268_334),
        "12xlarge": (804_999, 402_501),
        "16xlarge": (1_073_332, 536_668),
        "24xlarge": (1_609_998, 805_002),
        "48xlarge": (3_219_996, 1_610_004),
        "metal-24xl": (1_609_998, 805_002),
        "metal-48xl": (3_219_996, 1_610_004),
    },
    "m8id": {
        "large": (33_542, 16_771),
        "xlarge": (67_083, 33_542),
        "2xlarge": (134_167, 67_084),
        "4xlarge": (268_333, 134_167),
        "8xlarge": (536_666, 268_334),
        "12xlarge": (804_999, 402_501),
        "16xlarge": (1_073_332, 536_668),
        "24xlarge": (1_609_998, 805_002),
        "32xlarge": (2_146_664, 1_073_336),
        "48xlarge": (3_219_996, 1_610_004),
        "96xlarge": (6_439_992, 3_220_008),
        "metal-48xl": (3_219_996, 1_610_004),
        "metal-96xl": (6_439_992, 3_220_008),
    },
    "m8idb": {
        "large": (33_542, 16_771),
        "xlarge": (67_083, 33_542),
        "2xlarge": (134_167, 67_084),
        "4xlarge": (268_333, 134_167),
        "8xlarge": (536_666, 268_334),
        "12xlarge": (804_999, 402_501),
        "16xlarge": (1_073_332, 536_668),
        "24xlarge": (1_609_998, 805_002),
        "32xlarge": (2_146_664, 1_073_336),
        "48xlarge": (3_219_996, 1_610_004),
        "96xlarge": (6_439_992, 3_220_008),
        "metal-48xl": (3_219_996, 1_610_004),
        "metal-96xl": (6_439_992, 3_220_008),
    },
    "m8idn": {
        "large": (33_542, 16_771),
        "xlarge": (67_083, 33_542),
        "2xlarge": (134_167, 67_084),
        "4xlarge": (268_333, 134_167),
        "8xlarge": (536_666, 268_334),
        "12xlarge": (804_999, 402_501),
        "16xlarge": (1_073_332, 536_668),
        "24xlarge": (1_609_998, 805_002),
        "32xlarge": (2_146_664, 1_073_336),
        "48xlarge": (3_219_996, 1_610_004),
        "96xlarge": (6_439_992, 3_220_008),
        "metal-48xl": (3_219_996, 1_610_004),
        "metal-96xl": (6_439_992, 3_220_008),
    },
    "m9gd": {
        "medium": (21_802, 10_901),
        "large": (43_604, 21_802),
        "xlarge": (87_207, 43_604),
        "2xlarge": (174_417, 87_209),
        "4xlarge": (348_832, 174_417),
        "8xlarge": (697_665, 348_834),
        "12xlarge": (1_046_496, 523_251),
        "16xlarge": (1_395_331, 697_668),
        "24xlarge": (2_092_995, 1_046_502),
        "48xlarge": (4_185_993, 2_093_004),
        "metal-48xl": (4_185_993, 2_093_004),
    },
    "mac-m4": {"metal": (550_000, 275_000)},
    "mac-m4pro": {"metal": (550_000, 275_000)},
    "p3dn": {"24xlarge": (700_000, 340_000)},
    "p4d": {"24xlarge": (2_000_000, 1_600_000)},
    "p4de": {"24xlarge": (2_000_000, 1_600_000)},
    "p5": {"4xlarge": (550_000, 275_000), "48xlarge": (4_400_000, 2_200_000)},
    "p5e": {"48xlarge": (4_400_000, 2_200_000)},
    "p5en": {"48xlarge": (4_400_000, 2_200_000)},
    "p6-b200": {"48xlarge": (4_400_000, 2_200_000)},
    "p6-b300": {"48xlarge": (4_400_000, 2_200_000)},
    "p6e-gb200": {"36xlarge": (2_550_000, 2_400_000)},
    "r5ad": {
        "large": (30_000, 15_000),
        "xlarge": (59_000, 29_000),
        "2xlarge": (117_000, 57_000),
        "4xlarge": (234_000, 114_000),
        "8xlarge": (466_666, 233_334),
        "12xlarge": (700_000, 340_000),
        "16xlarge": (933_332, 466_668),
        "24xlarge": (1_400_000, 680_000),
    },
    "r5d": {
        "large": (30_000, 15_000),
        "xlarge": (59_000, 29_000),
        "2xlarge": (117_000, 57_000),
        "4xlarge": (234_000, 114_000),
        "8xlarge": (466_666, 233_334),
        "12xlarge": (700_000, 340_000),
        "16xlarge": (933_332, 466_668),
        "24xlarge": (1_400_000, 680_000),
        "metal": (1_400_000, 680_000),
    },
    "r5dn": {
        "large": (29_000, 14_500),
        "xlarge": (58_000, 29_000),
        "2xlarge": (116_000, 58_000),
        "4xlarge": (232_000, 116_000),
        "8xlarge": (464_000, 232_000),
        "12xlarge": (700_000, 350_000),
        "16xlarge": (930_000, 465_000),
        "24xlarge": (1_400_000, 700_000),
        "metal": (1_400_000, 700_000),
    },
    "r6gd": {
        "medium": (13_438, 5_625),
        "large": (26_875, 11_250),
        "xlarge": (53_750, 22_500),
        "2xlarge": (107_500, 45_000),
        "4xlarge": (215_000, 90_000),
        "8xlarge": (430_000, 180_000),
        "12xlarge": (645_000, 270_000),
        "16xlarge": (860_000, 360_000),
        "metal": (860_000, 360_000),
    },
    "r6id": {
        "large": (33_542, 16_771),
        "xlarge": (67_083, 33_542),
        "2xlarge": (134_167, 67_084),
        "4xlarge": (268_333, 134_167),
        "8xlarge": (536_666, 268_334),
        "12xlarge": (804_998, 402_500),
        "16xlarge": (1_073_332, 536_668),
        "24xlarge": (1_609_996, 805_000),
        "32xlarge": (2_146_664, 1_073_336),
        "metal": (2_146_664, 1_073_336),
    },
    "r6idn": {
        "large": (33_542, 16_771),
        "xlarge": (67_083, 33_542),
        "2xlarge": (134_167, 67_084),
        "4xlarge": (268_333, 134_167),
        "8xlarge": (536_666, 268_334),
        "12xlarge": (804_998, 402_500),
        "16xlarge": (1_073_332, 536_668),
        "24xlarge": (1_609_996, 805_000),
        "32xlarge": (2_146_664, 1_073_336),
        "metal": (2_146_664, 1_073_336),
    },
    "r7gd": {
        "medium": (16_771, 8_385),
        "large": (33_542, 16_771),
        "xlarge": (67_083, 33_542),
        "2xlarge": (134_167, 67_084),
        "4xlarge": (268_333, 134_167),
        "8xlarge": (536_666, 268_334),
        "12xlarge": (804_998, 402_500),
        "16xlarge": (1_073_332, 536_668),
        "metal": (1_073_332, 536_668),
    },
    "r8gd": {
        "medium": (16_771, 8_385),
        "large": (33_542, 16_771),
        "xlarge": (67_083, 33_542),
        "2xlarge": (134_167, 67_084),
        "4xlarge": (268_333, 134_167),
        "8xlarge": (536_666, 268_334),
        "12xlarge": (804_999, 402_501),
        "16xlarge": (1_073_332, 536_668),
        "24xlarge": (1_609_998, 805_002),
        "48xlarge": (3_219_996, 1_610_004),
        "metal-24xl": (1_609_998, 805_002),
        "metal-48xl": (3_219_996, 1_610_004),
    },
    "r8id": {
        "large": (33_542, 16_771),
        "xlarge": (67_083, 33_542),
        "2xlarge": (134_167, 67_084),
        "4xlarge": (268_333, 134_167),
        "8xlarge": (536_666, 268_334),
        "12xlarge": (804_999, 402_501),
        "16xlarge": (1_073_332, 536_668),
        "24xlarge": (1_609_998, 805_002),
        "32xlarge": (2_146_664, 1_073_336),
        "48xlarge": (3_219_996, 1_610_004),
        "96xlarge": (6_439_992, 3_220_008),
        "metal-48xl": (3_219_996, 1_610_004),
        "metal-96xl": (6_439_992, 3_220_008),
    },
    "r8idb": {
        "large": (33_542, 16_771),
        "xlarge": (67_083, 33_542),
        "2xlarge": (134_167, 67_084),
        "4xlarge": (268_333, 134_167),
        "8xlarge": (536_666, 268_334),
        "12xlarge": (804_999, 402_501),
        "16xlarge": (1_073_332, 536_668),
        "24xlarge": (1_609_998, 805_002),
        "32xlarge": (2_146_664, 1_073_336),
        "48xlarge": (3_219_996, 1_610_004),
        "96xlarge": (6_439_992, 3_220_008),
        "metal-48xl": (3_219_996, 1_610_004),
        "metal-96xl": (6_439_992, 3_220_008),
    },
    "r8idn": {
        "large": (33_542, 16_771),
        "xlarge": (67_083, 33_542),
        "2xlarge": (134_167, 67_084),
        "4xlarge": (268_333, 134_167),
        "8xlarge": (536_666, 268_334),
        "12xlarge": (804_999, 402_501),
        "16xlarge": (1_073_332, 536_668),
        "24xlarge": (1_609_998, 805_002),
        "32xlarge": (2_146_664, 1_073_336),
        "48xlarge": (3_219_996, 1_610_004),
        "96xlarge": (6_439_992, 3_220_008),
        "metal-48xl": (3_219_996, 1_610_004),
        "metal-96xl": (6_439_992, 3_220_008),
    },
    "r9gd": {
        "medium": (21_802, 10_901),
        "large": (43_604, 21_802),
        "xlarge": (87_207, 43_604),
        "2xlarge": (174_417, 87_209),
        "4xlarge": (348_832, 174_417),
        "8xlarge": (697_665, 348_834),
        "12xlarge": (1_046_496, 523_251),
        "16xlarge": (1_395_331, 697_668),
        "24xlarge": (2_092_995, 1_046_502),
        "48xlarge": (4_185_993, 2_093_004),
        "metal-48xl": (4_185_993, 2_093_004),
    },
    "trn1": {"2xlarge": (107_500, 45_000), "32xlarge": (1_720_000, 720_000)},
    "trn1n": {"32xlarge": (1_720_000, 720_000)},
    "trn2": {"3xlarge": (107_500, 45_000), "48xlarge": (1_720_000, 720_000)},
    "trn2u": {"48xlarge": (1_720_000, 720_000)},
    "x2gd": {
        "medium": (13_438, 5_625),
        "large": (26_875, 11_250),
        "xlarge": (53_750, 22_500),
        "2xlarge": (107_500, 45_000),
        "4xlarge": (215_000, 90_000),
        "8xlarge": (430_000, 180_000),
        "12xlarge": (645_000, 270_000),
        "16xlarge": (860_000, 360_000),
        "metal": (860_000, 360_000),
    },
    "x2idn": {
        "16xlarge": (430_000, 180_000),
        "24xlarge": (645_000, 270_000),
        "32xlarge": (860_000, 360_000),
        "metal": (860_000, 360_000),
    },
    "x2iedn": {
        "xlarge": (26_875, 11_250),
        "2xlarge": (53_750, 22_500),
        "4xlarge": (107_500, 45_000),
        "8xlarge": (215_000, 90_000),
        "16xlarge": (430_000, 180_000),
        "24xlarge": (645_000, 270_000),
        "32xlarge": (860_000, 360_000),
        "metal": (860_000, 360_000),
    },
    "x8aedz": {
        "large": (44_722, 22_361),
        "xlarge": (89_444, 44_722),
        "3xlarge": (268_333, 134_167),
        "6xlarge": (536_666, 268_334),
        "12xlarge": (1_073_332, 536_668),
        "24xlarge": (2_146_664, 1_073_336),
        "metal-12xl": (1_073_332, 536_668),
        "metal-24xl": (2_146_664, 1_073_336),
    },
    "z1d": {
        "large": (30_000, 15_000),
        "xlarge": (59_000, 29_000),
        "2xlarge": (117_000, 57_000),
        "3xlarge": (175_000, 75_000),
        "6xlarge": (350_000, 170_000),
        "12xlarge": (700_000, 340_000),
        "metal": (700_000, 340_000),
    },
}
# families listed in the docs tables without IOPS (HDD or previous generation)
_INSTANCE_STORE_IOPS_NOT_PUBLISHED = {
    *("c1", "c3", "d2", "d3", "d3en", "h1", "i2"),
    *("m1", "m2", "m3", "r3", "x1", "x1e"),
}


@cache
def _warn_unknown_instance_store_iops(instance_type: str) -> None:
    """Warn about an instance type missing from the IOPS table, once per run."""
    logger.warning(
        f"Unknown AWS instance store IOPS of {instance_type}, leaving storage speed empty."
    )


def _get_instance_store_iops(instance_type) -> Tuple[Optional[int], Optional[int]]:
    """Documented (read IOPS, write IOPS) of the instance store volumes."""
    if "InstanceStorageInfo" not in instance_type:
        return (None, None)
    family, size = instance_type["InstanceType"].split(".", 1)
    iops = _INSTANCE_STORE_IOPS.get(family, {}).get(size)
    if iops is None:
        if family not in _INSTANCE_STORE_IOPS_NOT_PUBLISHED:
            _warn_unknown_instance_store_iops(instance_type["InstanceType"])
        return (None, None)
    return iops


# The API reports Trainium2 memory as 512 GiB per device (8 TiB in total on
# trn2.48xlarge), while the AWS docs list 1.5 TB HBM for the 16 chips (96 GiB each):
# https://aws.amazon.com/ec2/instance-types/trn2/
_DEVICE_MEMORY_OVERRIDES_MIB = {"Trainium2": 96 * 1024}

# DescribeInstanceTypes field of the accelerators: key of the device list, total
# memory and accelerator type.
_ACCELERATOR_INFOS = {
    "GpuInfo": ("Gpus", "TotalGpuMemoryInMiB", AcceleratorType.GPU),
    "NeuronInfo": (
        "NeuronDevices",
        "TotalNeuronDeviceMemoryInMiB",
        AcceleratorType.NPU,
    ),
    "InferenceAcceleratorInfo": (
        "Accelerators",
        "TotalInferenceMemoryInMiB",
        AcceleratorType.NPU,
    ),
    "FpgaInfo": ("Fpgas", "TotalFpgaMemoryInMiB", AcceleratorType.FPGA),
    "MediaAcceleratorInfo": (
        "Accelerators",
        "TotalMediaMemoryInMiB",
        AcceleratorType.VPU,
    ),
}


def _accelerators_of_instance_type(instance_type):
    """Get the accelerator type, devices (Count, Name, Manufacturer, Memory), and total memory."""
    for info_key, (devices_key, total_key, acc_type) in _ACCELERATOR_INFOS.items():
        if info_key not in instance_type:
            continue
        info = instance_type[info_key]
        devices = [
            {
                "Count": device["Count"],
                "Name": device["Name"],
                # AWS chips have no manufacturer in NeuronInfo, and are made by
                # Annapurna Labs (AWS) in GpuInfo; other unknown manufacturers stay None
                "Manufacturer": (
                    "AWS"
                    if info_key == "NeuronInfo"
                    or device.get("Manufacturer") == "Annapurna"
                    else device.get("Manufacturer")
                ),
                # unknown memory stays None (0 would mean no memory)
                "Memory": _DEVICE_MEMORY_OVERRIDES_MIB.get(
                    device["Name"],
                    (device.get("MemoryInfo") or {}).get("SizeInMiB"),
                ),
            }
            for device in info.get(devices_key) or []
        ]
        # Habana Gaudi (dl1) and Trainium3 (trn3) are listed among the GPUs
        if devices and any(
            chip in devices[0]["Name"] for chip in ("Gaudi", "Trainium")
        ):
            acc_type = AcceleratorType.NPU
        total = info.get(total_key)
        if any(device["Name"] in _DEVICE_MEMORY_OVERRIDES_MIB for device in devices):
            total = sum(device["Count"] * device["Memory"] for device in devices)
        return acc_type, devices, total
    return None, [], 0


def _get_gpu_of_instance_type(instance_type):
    """Get overall accelerator count, min and total memory, manufacturer, name, type."""
    acc_type, devices, memory_total = _accelerators_of_instance_type(instance_type)
    if not devices:
        return (0, 0, 0, None, None, None)
    memory_min = min(
        [device["Memory"] for device in devices if device["Memory"] is not None],
        default=None,
    )
    count = sum([device["Count"] for device in devices])
    # most common
    manufacturer = mode([device["Manufacturer"] for device in devices])
    model = mode([device["Name"] for device in devices])
    if not count:
        count = _standardize_gpu_count(model, count, memory_total)
    return (count, memory_min, memory_total, manufacturer, model, acc_type)


def _get_gpus_of_instance_type(instance_type):
    """Get individual accelerators as an array."""
    _, devices, _ = _accelerators_of_instance_type(instance_type)
    return [
        Accelerator(
            manufacturer=device["Manufacturer"],
            model=device["Name"],
            memory=device["Memory"],
        )
        for device in _array_expand_by_count(devices)
    ]


# Instance family categories of the instance type series that are not listed by the
# `instanceFamilyCategory` of the Pricing API (see `_server_series_categories`), which
# is the main source. As of 2026-10-30 these are the series missing from the Linux,
# shared tenancy, on-demand EC2 products (25,326 products in all regions): the Mac
# instances, which only run on Dedicated Hosts, and the p6e-gb200 UltraServer type
# (u7inh-32tb and trn2u are in the u7i and trn2 series, see `_instance_series`).
# Categories as on the docs page:
# https://docs.aws.amazon.com/ec2/latest/instancetypes/instance-types.html
_SERIES_FAMILY = {
    "General Purpose": (
        "mac-m3ultra mac-m4 mac-m4max mac-m4pro mac1 mac2 mac2-m1ultra mac2-m2 "
        "mac2-m2pro"
    ),
    "Accelerated Computing": "p6e-gb200",
}
_SERIES_TO_FAMILY = {
    series: family
    for family, series_list in _SERIES_FAMILY.items()
    for series in series_list.split()
}


def _instance_series(instance_type: str) -> str:
    """Instance type series, e.g. c5 for c5.large.

    The part before the dot, except for the types that AWS lists on the page of
    another series: the U7i high memory types (e.g. u7i-12tb.224xlarge,
    u7in-16tb.224xlarge and u7inh-32tb.480xlarge) are all u7i, the older High
    Memory (U-1) types (e.g. u-6tb1.112xlarge) are u-1, and the Trn2 UltraServer
    type trn2u.48xlarge is trn2.
    https://aws.amazon.com/ec2/instance-types/u7i/
    https://aws.amazon.com/ec2/instance-types/high-memory/
    https://aws.amazon.com/ec2/instance-types/trn2/
    """
    series = instance_type.split(".")[0]
    if series.startswith("u7i"):
        return "u7i"
    if series.startswith("u-"):
        return "u-1"
    if series == "trn2u":
        return "trn2"
    return series


@cache
def _server_series_categories() -> dict:
    """Category of the EC2 instance type series from the Pricing API.

    Maps the series (e.g. m5n) to the `instanceFamilyCategory` attribute of the
    products, e.g. General Purpose, Memory Optimized or Accelerated Computing. Not
    listed there are e.g. the Mac instances, see `_SERIES_FAMILY` for the fallback.
    Errors of the Pricing API are raised, `inventory_servers` handles them.
    """
    products = _get_server_products()
    categories = {}
    for product in products:
        attributes = product["product"]["attributes"]
        instance_type = attributes.get("instanceType")
        category = attributes.get("instanceFamilyCategory")
        if instance_type and category:
            categories.setdefault(_instance_series(instance_type), category)
    return categories


# Pricing API spellings changed to match the other vendors.
# Only the spellings that differ from the other vendors are listed. If more show up,
# this can be switched to a generic rule (hyphens to spaces, title case) with an
# explicit entry only for the HPC spelling.
_CATEGORY_SPELLING = {"High-Performance Computing": "High Performance Computing"}


def _series_family(series: str) -> Optional[str]:
    """Category of an instance type series: Pricing API first, then the docs dict."""
    category = _server_series_categories().get(series) or _SERIES_TO_FAMILY.get(series)
    return _CATEGORY_SPELLING.get(category, category)


@cache
def _warn_unknown_family(series: str) -> None:
    """Warn about a series without category, once per series and run."""
    logger.warning(f"Unknown AWS instance family of {series}, leaving family empty.")


def _instance_family(instance_type: str) -> Optional[str]:
    """Look up the family category (e.g. General Purpose) of an instance type.

    Returns None for series not listed by the Pricing API nor above, so new series
    are not mislabeled.
    """
    series = _instance_series(instance_type)
    family = _series_family(series)
    if family is None:
        _warn_unknown_family(series)
    return family


def _compatible_storage_ids(instance_type) -> Optional[list[str]]:
    """EBS volume types that can be attached to an instance type.

    All of them, if the instance type can attach EBS volumes (`MaximumEbsAttachments`
    of the API): no volume type is limited to specific instance types. io1 is available
    for all instance types, io2 can be attached to all of them (Nitro based ones support
    up to 256,000 IOPS, others up to 64,000), and st1/sc1 only cannot be boot volumes.
    https://docs.aws.amazon.com/ebs/latest/userguide/ebs-volume-types.html
    https://docs.aws.amazon.com/ebs/latest/userguide/provisioned-iops.html
    https://docs.aws.amazon.com/ebs/latest/userguide/hdd-vols.html
    """
    attachments = (instance_type.get("EbsInfo") or {}).get("MaximumEbsAttachments")
    if attachments is None:
        # not reported by the API: unknown, not "no EBS volume can be attached"
        return None
    if attachments > 0:
        return list(storage_manual_data)
    return []


def _make_server_from_instance_type(instance_type, vendor) -> dict:
    """Create a SQLModel Server-compatible dict from AWS raw API response."""
    it = instance_type["InstanceType"]
    series = _instance_series(it)
    allocation = CpuAllocation.DEDICATED
    # BurstablePerformanceSupported is False for t1 (still uses CPU credits) and
    # flex instances (baseline with scaling up to full CPU 95% of the time):
    # https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/burstable-performance-instances-standard-mode-concepts.html
    # https://aws.amazon.com/ec2/instance-types/r8i/
    if (
        instance_type.get("BurstablePerformanceSupported", False)
        or series == "t1"
        or series.endswith("-flex")
    ):
        allocation = CpuAllocation.BURSTABLE
    vcpu_info = instance_type["VCpuInfo"]
    cpu_info = instance_type["ProcessorInfo"]
    gpu_info = _get_gpu_of_instance_type(instance_type)
    storage_info = _get_storage_of_instance_type(instance_type)
    network_baseline_gbps, network_max_gbps = _get_network_speed_gbps(instance_type)
    ebs_baseline_gbps, ebs_max_gbps = _get_ebs_network_speed_gbps(instance_type)
    instance_store_iops = _get_instance_store_iops(instance_type)
    compatible_storage_ids = _compatible_storage_ids(instance_type)
    # Hypervisor is "nitro" or "xen", and missing for bare metal types:
    # https://docs.aws.amazon.com/AWSEC2/latest/APIReference/API_InstanceTypeInfo.html
    hypervisor = None
    if instance_type.get("BareMetal"):
        hypervisor = Hypervisor.BARE_METAL
    elif aws_hypervisor := instance_type.get("Hypervisor"):
        with sentry_capture_or_raise(vendor=vendor):
            try:
                hypervisor = Hypervisor[aws_hypervisor.upper()]
            except KeyError:
                raise ValueError(f"Unknown hypervisor {aws_hypervisor!r} for {it}")
    return {
        "server_id": it,
        "vendor_id": vendor.vendor_id,
        "name": it,
        "api_reference": it,
        # https://www.pulumi.com/registry/packages/aws/api-docs/ec2/instance/
        "api_reference_object": {"instance_type": it},
        "display_name": it,
        "description": _annotate_instance_type(it),
        "hypervisor": hypervisor,
        "family": _instance_family(it),
        "series": series,
        "compatible_storage_ids": compatible_storage_ids,
        "bootable_storage_ids": bootable_storage_ids(
            compatible_storage_ids, _NOT_BOOTABLE_STORAGE_IDS
        ),
        "vcpus": vcpu_info["DefaultVCpus"],
        "cpu_allocation": allocation,
        "cpu_cores": vcpu_info["DefaultCores"],
        "cpu_speed": cpu_info.get("SustainedClockSpeedInGhz", None),
        "cpu_architecture": cpu_info["SupportedArchitectures"][0],
        "cpu_manufacturer": cpu_info.get("Manufacturer", None),
        "memory_amount": instance_type["MemoryInfo"]["SizeInMiB"],
        "accelerator_count": gpu_info[0],
        "accelerator_memory_min": gpu_info[1],
        "accelerator_memory_total": gpu_info[2],
        "accelerator_type": gpu_info[5] if gpu_info[0] else None,
        "accelerator_manufacturer": gpu_info[3],
        "accelerator_model": gpu_info[4],
        "accelerators": _get_gpus_of_instance_type(instance_type),
        "storage_size": storage_info[0],
        "storage_type": storage_info[1],
        "storages": _get_storages_of_instance_type(instance_type, instance_store_iops),
        "storage_read_iops_max": instance_store_iops[0],
        "storage_write_iops_max": instance_store_iops[1],
        # throughput is not documented for instance store volumes
        "storage_read_throughput_max": None,
        "storage_write_throughput_max": None,
        "network_speed_baseline": network_baseline_gbps,
        "network_speed_max": network_max_gbps,
        "network_storage_speed_baseline": ebs_baseline_gbps,
        "network_storage_speed_max": ebs_max_gbps,
    }


def _list_instance_types_of_region(region, vendor):
    """List all available instance types of an AWS region."""
    logger.debug(f"Looking up instance types in region {region}")
    instance_types = _boto_describe_instance_types(region)
    return [
        _make_server_from_instance_type(instance_type, vendor)
        for instance_type in instance_types
    ]


def _extract_ondemand_price(terms) -> Tuple[float, str]:
    """Extract a single ondemand price and the currency from AWS Terms object.

    Returns:
        Tuple of a price and currency."""
    ondemand_term = list(terms["OnDemand"].values())[0]
    ondemand_pricing = list(ondemand_term["priceDimensions"].values())[0]
    ondemand_pricing = ondemand_pricing["pricePerUnit"]
    if "USD" in ondemand_pricing.keys():
        return (float(ondemand_pricing["USD"]), "USD")
    # get the first currency if USD not found
    return (float(list(ondemand_pricing.values())[0]), list(ondemand_pricing)[0])


def _extract_ondemand_prices(
    terms: dict, fix_1024: bool = False
) -> Tuple[List[dict], str]:
    """Extract ondemand tiered pricing and the currency from AWS Terms object.

    Args:
        terms: dictionary with `priceDimensions` in `Ondemand` prices
        fix_1024: AWS shows traffic prices in GB on the homepage, but returns GiB in the API?

    Returns:
        Tuple of a ordered list of tiered prices and currency."""
    ondemand_terms = list(terms["OnDemand"].values())[0]
    ondemand_terms = list(ondemand_terms["priceDimensions"].values())

    def float1024(num):
        num = float(num)
        return num / 1024 * 1000 if fix_1024 else num

    tiers = [
        {
            "lower": float1024(term.get("beginRange")),
            "upper": float_inf_to_str(float1024(term.get("endRange"))),
            "price": float(list(term.get("pricePerUnit").values())[0]),
        }
        for term in ondemand_terms
    ]
    tiers.sort(key=lambda x: x.get("lower"))
    currency = list(ondemand_terms[0].get("pricePerUnit"))[0]
    return (tiers, currency)


def _search_storage(
    volume_type: str, vendor: Optional[Vendor] = None, location: str = None
) -> List[dict]:
    """Search for storage types with optional progress bar updates and location filter."""
    filters = {"volumeType": volume_type}
    if location:
        filters["location"] = location
    # example GetProducts response:
    # {
    #     'FormatVersion': 'aws_v1',
    #     'PriceList': [
    #         {
    #             'product': {
    #                 'productFamily': 'Storage',
    #                 'attributes': {
    #                     'maxThroughputvolume': '250 MiB/s',
    #                     'volumeType': 'General Purpose',
    #                     'maxIopsvolume': '16000',
    #                     'usagetype': 'EBS:VolumeUsage.gp2',
    #                     'locationType': 'AWS Region',
    #                     'maxVolumeSize': '16 TiB',
    #                     'maxIopsBurstPerformance': '3000 for volumes <= 1 TiB',
    #                     'storageMedia': 'SSD-backed',
    #                     'ebsAzConfiguration': 'single-az',  # or 'multi-az-1'
    #                     'regionCode': 'us-east-1',
    #                     'servicecode': 'AmazonEC2',
    #                     'volumeApiName': 'gp2',
    #                     'location': 'US East (N. Virginia)',
    #                     'servicename': 'Amazon Elastic Compute Cloud',
    #                     'operation': ''
    #                 },
    #                 'sku': 'HY3BZPP2B6K8MSJF'
    #             },
    #             'serviceCode': 'AmazonEC2',
    #             'terms': {
    #                 'OnDemand': {
    #                     'HY3BZPP2B6K8MSJF.JRTCKXETXF': {
    #                         'priceDimensions': {
    #                             'HY3BZPP2B6K8MSJF.JRTCKXETXF.6YS6EN2CT7': {
    #                                 'unit': 'GB-Mo',
    #                                 'endRange': 'Inf',
    #                                 'description': '$0.10 per GB-month of General Purpose SSD (gp2) provisioned storage - US East (Northern Virginia)',
    #                                 'appliesTo': [],
    #                                 'rateCode': 'HY3BZPP2B6K8MSJF.JRTCKXETXF.6YS6EN2CT7',
    #                                 'beginRange': '0',
    #                                 'pricePerUnit': {
    #                                     'USD': '0.1000000000'
    #                                 }
    #                             }
    #                         },
    #                         'sku': 'HY3BZPP2B6K8MSJF',
    #                         'effectiveDate': '2026-09-01T00:00:00Z',
    #                         'offerTermCode': 'JRTCKXETXF',
    #                         'termAttributes': {}
    #                     }
    #                 }
    #             },
    #             'version': '20260921194712',
    #             'publicationDate': '2026-09-21T19:47:12Z'
    #         },
    #         # ...
    #     ],
    #     'NextToken': 'AAMA-EFRSURBSGhoR2...'
    # }
    volumes = _boto_get_products(
        service_code="AmazonEC2",
        filters=filters,
    )
    # Multi-AZ is a configuration of gp3 and io2 volumes with the same volumeApiName,
    # not a separate volume type: https://docs.aws.amazon.com/ebs/latest/userguide/ebs-multi-az-volumes.html
    # We explicitly filter them out now.
    volumes = [
        volume
        for volume in volumes
        if not volume["product"]["attributes"]
        .get("ebsAzConfiguration", "single-az")
        .startswith("multi-az")
    ]
    if vendor:
        vendor.progress_tracker.advance_task()
    return volumes


@cache
def _get_server_products() -> list:
    """Fetch on-demand Linux EC2 instance prices using the `GetProducts` API.

    Cached in memory, as the list is large and used by multiple inventory functions.
    """

    # example GetProducts response:
    # {
    #     'FormatVersion': 'aws_v1',
    #     'PriceList': [
    #         {
    #             'product': {
    #                 'productFamily': 'Compute Instance',
    #                 'attributes': {
    #                     'enhancedNetworkingSupported': 'Yes',
    #                     'intelTurboAvailable': 'Yes',
    #                     'memory': '16 GiB',
    #                     'dedicatedEbsThroughput': 'Up to 10 Gbps',
    #                     'vcpu': '2',
    #                     'classicnetworkingsupport': 'false',
    #                     'capacitystatus': 'Used',
    #                     'locationType': 'AWS Region',
    #                     'storage': '1 x 1250 NVMe SSD',
    #                     'instanceFamily': 'Storage optimized',
    #                     'operatingSystem': 'Linux',
    #                     'intelAvx2Available': 'Yes',
    #                     'instanceFamilyCategory': 'Storage Optimized',
    #                     'regionCode': 'ap-south-2',
    #                     'physicalProcessor': 'Intel Xeon Scalable (Emerald Rapids)',
    #                     'clockSpeed': '3.2 GHz',
    #                     'ecu': 'NA',
    #                     'networkPerformance': 'Up to 25 Gigabit',
    #                     'servicename': 'Amazon Elastic Compute Cloud',
    #                     'gpuMemory': 'NA',
    #                     'dedicatedEbsThroughputDescription': '625 Mbps',
    #                     'vpcnetworkingsupport': 'true',
    #                     'instanceType': 'i7ie.large',
    #                     'tenancy': 'Shared',
    #                     'usagetype': 'APS5-BoxUsage:i7ie.large',
    #                     'normalizationSizeFactor': '4',
    #                     'intelAvxAvailable': 'Yes',
    #                     'processorFeatures': 'Intel AMX; Intel AVX; Intel AVX2; Intel AVX512; Intel Turbo',
    #                     'servicecode': 'AmazonEC2',
    #                     'licenseModel': 'No License required',
    #                     'currentGeneration': 'Yes',
    #                     'preInstalledSw': 'NA',
    #                     'location': 'Asia Pacific (Hyderabad)',
    #                     'processorArchitecture': '64-bit',
    #                     'marketoption': 'OnDemand',
    #                     'operation': 'RunInstances',
    #                     'availabilityzone': 'NA'
    #                 },
    #                 'sku': '223YHU2VGH592NPJ'
    #             },
    #             'serviceCode': 'AmazonEC2',
    #             'terms': {
    #                 'OnDemand': {
    #                     '223YHU2VGH592NPJ.JRTCKXETXF': {
    #                         'priceDimensions': {
    #                             '223YHU2VGH592NPJ.JRTCKXETXF.6YS6EN2CT7': {
    #                                 'unit': 'Hrs',
    #                                 'endRange': 'Inf',
    #                                 'description': '$0.2956 per On Demand Linux i7ie.large Instance Hour',
    #                                 'appliesTo': [],
    #                                 'rateCode': '223YHU2VGH592NPJ.JRTCKXETXF.6YS6EN2CT7',
    #                                 'beginRange': '0',
    #                                 'pricePerUnit': {
    #                                     'USD': '0.2956000000'
    #                                 }
    #                             }
    #                         },
    #                         'sku': '223YHU2VGH592NPJ',
    #                         'effectiveDate': '2026-09-01T00:00:00Z',
    #                         'offerTermCode': 'JRTCKXETXF',
    #                         'termAttributes': {}
    #                     }
    #                 }
    #             },
    #             'version': '20260921194712',
    #             'publicationDate': '2026-09-21T19:47:12Z'
    #         },
    #         # ...
    #     ],
    #     'NextToken': 'AAMA-EFRSURBSGhoR2...'
    # }
    return _boto_get_products(
        service_code="AmazonEC2",
        filters={
            # TODO ingest win, mac etc others
            "operatingSystem": "Linux",
            "preInstalledSw": "NA",
            "licenseModel": "No License required",
            "locationType": "AWS Region",
            "capacitystatus": "Used",
            # TODO reserved pricing options - might decide not to, as not in scope?
            "marketoption": "OnDemand",
            # TODO dedicated options?
            "tenancy": "Shared",
        },
    )


def _get_traffic_products(direction: TrafficDirection) -> list:
    """Fetch traffic prices using the `GetProducts` API."""

    # example GetProducts response:
    # {
    #     'FormatVersion': 'aws_v1',
    #     'PriceList': [
    #         {
    #             'product': {
    #                 'productFamily': 'Data Transfer',
    #                 'attributes': {
    #                     'fromLocationType': 'AWS Local Zone',
    #                     'toRegionCode': '',
    #                     'servicecode': 'AWSDataTransfer',
    #                     'usagetype': 'CHI1-DataTransfer-Out-Bytes',
    #                     'fromRegionCode': 'us-east-1-chi-1',
    #                     'transferType': 'AWS Outbound',
    #                     'servicename': 'AWS Data Transfer',
    #                     'fromLocation': 'US East (Chicago)',
    #                     'toLocationType': 'Other',
    #                     'toLocation': 'External',
    #                     'operation': ''
    #                 },
    #                 'sku': '27T5YSJBHB3SGRQC'
    #             },
    #             'serviceCode': 'AWSDataTransfer',
    #             'terms': {
    #                 'OnDemand': {
    #                     '27T5YSJBHB3SGRQC.JRTCKXETXF': {
    #                         'priceDimensions': {
    #                             '27T5YSJBHB3SGRQC.JRTCKXETXF.GPHXDESFBB': {
    #                                 'unit': 'GB',
    #                                 'endRange': 'Inf',
    #                                 'description': 'USD0.05 per GB for DataTransfer-Out-Bytes in US East',
    #                                 'appliesTo': [],
    #                                 'rateCode': '27T5YSJBHB3SGRQC.JRTCKXETXF.GPHXDESFBB',
    #                                 'beginRange': '153600',
    #                                 'pricePerUnit': {
    #                                     'USD': '0.0500000000'
    #                                 }
    #                             },
    #                             '27T5YSJBHB3SGRQC.JRTCKXETXF.Q3Z75P77EN': {
    #                                 'unit': 'GB',
    #                                 'endRange': '10240',
    #                                 'description': 'USD0.09 per GB for DataTransfer-Out-Bytes in US East',
    #                                 'appliesTo': [],
    #                                 'rateCode': '27T5YSJBHB3SGRQC.JRTCKXETXF.Q3Z75P77EN',
    #                                 'beginRange': '0',
    #                                 'pricePerUnit': {
    #                                     'USD': '0.0900000000'
    #                                 }
    #                             },
    #                             '27T5YSJBHB3SGRQC.JRTCKXETXF.VF6T3GAUKQ': {
    #                                 'unit': 'GB',
    #                                 'endRange': '51200',
    #                                 'description': 'USD0.085 per GB for DataTransfer-Out-Bytes in US East',
    #                                 'appliesTo': [],
    #                                 'rateCode': '27T5YSJBHB3SGRQC.JRTCKXETXF.VF6T3GAUKQ',
    #                                 'beginRange': '10240',
    #                                 'pricePerUnit': {
    #                                     'USD': '0.0850000000'
    #                                 }
    #                             },
    #                             '27T5YSJBHB3SGRQC.JRTCKXETXF.N9EW5UVVPA': {
    #                                 'unit': 'GB',
    #                                 'endRange': '153600',
    #                                 'description': 'USD0.07 per GB for DataTransfer-Out-Bytes in US East',
    #                                 'appliesTo': [],
    #                                 'rateCode': '27T5YSJBHB3SGRQC.JRTCKXETXF.N9EW5UVVPA',
    #                                 'beginRange': '51200',
    #                                 'pricePerUnit': {
    #                                     'USD': '0.0700000000'
    #                                 }
    #                             }
    #                         },
    #                         'sku': '27T5YSJBHB3SGRQC',
    #                         'effectiveDate': '2026-06-01T00:00:00Z',
    #                         'offerTermCode': 'JRTCKXETXF',
    #                         'termAttributes': {}
    #                     }
    #                 }
    #             },
    #             'version': '20260916132208',
    #             'publicationDate': '2026-09-16T13:22:08Z'
    #         },
    #         # ...
    #     ],
    #     'NextToken': 'AAMA-EFRSURBSGhoR2...'
    # }
    return _boto_get_products(
        service_code="AWSDataTransfer",
        filters={
            "transferType": "AWS " + direction.value.title(),
        },
    )


def _get_ipv4_products() -> list:
    """Fetch public IPv4 address prices using the `GetProducts` API."""

    # example GetProducts response:
    # {
    #     'FormatVersion': 'aws_v1',
    #     'PriceList': [
    #         {
    #             'product': {
    #                 'attributes': {
    #                     'regionCode': 'us-west-2-phx-1',
    #                     'servicecode': 'AmazonVPC',
    #                     'groupDescription': 'Hourly charge for In-use Public IPv4 Addresses',
    #                     'usagetype': 'PHX1-PublicIPv4:InUseAddress',
    #                     'locationType': 'AWS Local Zone',
    #                     'location': 'US West (Phoenix)',
    #                     'servicename': 'Amazon Virtual Private Cloud',
    #                     'operation': '',
    #                     'group': 'VPCPublicIPv4Address'
    #                 },
    #                 'sku': '235FTT6JZG45DEW3'
    #             },
    #             'serviceCode': 'AmazonVPC',
    #             'terms': {
    #                 'OnDemand': {
    #                     '235FTT6JZG45DEW3.JRTCKXETXF': {
    #                         'priceDimensions': {
    #                             '235FTT6JZG45DEW3.JRTCKXETXF.6YS6EN2CT7': {
    #                                 'unit': 'Hrs',
    #                                 'endRange': 'Inf',
    #                                 'description': '$0.005 per In-use public IPv4 address per hour',
    #                                 'appliesTo': [],
    #                                 'rateCode': '235FTT6JZG45DEW3.JRTCKXETXF.6YS6EN2CT7',
    #                                 'beginRange': '0',
    #                                 'pricePerUnit': {
    #                                     'USD': '0.0050000000'
    #                                 }
    #                             }
    #                         },
    #                         'sku': '235FTT6JZG45DEW3',
    #                         'effectiveDate': '2026-09-01T00:00:00Z',
    #                         'offerTermCode': 'JRTCKXETXF',
    #                         'termAttributes': {}
    #                     }
    #                 }
    #             },
    #             'version': '20260917190528',
    #             'publicationDate': '2026-09-17T19:05:28Z'
    #         },
    #         # ...
    #     ],
    #     'NextToken': 'AAMA-EFRSURBSGhoR2...'
    # }
    return _boto_get_products(
        service_code="AmazonVPC",
        filters={
            "group": "VPCPublicIPv4Address",
            "groupDescription": "Hourly charge for In-use Public IPv4 Addresses",
        },
    )


# ##############################################################################
# Public methods to fetch data


def inventory_compliance_frameworks(vendor):
    """Manual list of compliance frameworks known for AWS.

    Resources: <https://aws.amazon.com/compliance/programs/>
    """
    return map_compliance_frameworks_to_vendor(
        vendor.vendor_id, ["hipaa", "soc2t2", "iso27001"]
    )


def inventory_regions(vendor):
    """List all available AWS regions via `boto3` calls.

    Some data sources are not available from APIs, and were collected manually:

    - launch date: <https://aws.amazon.com/about-aws/global-infrastructure/regions_az/>,
    - energy source: <https://sustainability.aboutamazon.com/products-services/the-cloud?energyType=true#renewable-energy> and <https://www.aboutamazon.com/news/sustainability/amazon-renewable-energy-goal>,
    - lon/lat coordinates: <https://gist.github.com/martinheidegger/88950cb51ee5bdeafd51bc55287b1092> and approximation based on the city when no more accurate data was available.
    """  # noqa: E501
    regions = [
        {
            "region_id": "af-south-1",
            "name": "Africa (Cape Town)",
            "vendor_id": vendor.vendor_id,
            "country_id": "ZA",
            "city": "Cape Town",
            "founding_year": 2020,
            "lat": -33.914651,
            "lon": 18.3758801,
        },
        {
            "region_id": "ap-east-1",
            "name": "Asia Pacific (Hong Kong)",
            "vendor_id": vendor.vendor_id,
            "country_id": "HK",
            "city": "Hong Kong",
            "founding_year": 2019,
            "lat": 22.2908475,
            "lon": 114.2723379,
        },
        {
            "region_id": "ap-east-2",
            "name": "Asia Pacific (Taipei)",
            "vendor_id": vendor.vendor_id,
            "country_id": "TW",
            "city": "Taipei",
            "founding_year": 2025,
            # approximation based on city
            "lat": 25.037518,
            "lon": 121.563667,
        },
        {
            "region_id": "ap-northeast-1",
            "name": "Asia Pacific (Tokyo)",
            "vendor_id": vendor.vendor_id,
            "country_id": "JP",
            "city": "Tokyo",
            "founding_year": 2011,
            "lat": 35.617436,
            "lon": 139.7459176,
        },
        {
            "region_id": "ap-northeast-2",
            "name": "Asia Pacific (Seoul)",
            "vendor_id": vendor.vendor_id,
            "country_id": "KR",
            "city": "Seoul",
            "founding_year": 2016,
            "lat": 37.5616592,
            "lon": 126.8736237,
        },
        {
            "region_id": "ap-northeast-3",
            "name": "Asia Pacific (Osaka)",
            "vendor_id": vendor.vendor_id,
            "country_id": "JP",
            "city": "Osaka",
            "founding_year": 2021,
            "lat": 34.693889,
            "lon": 135.502222,
        },
        {
            "region_id": "ap-south-1",
            "name": "Asia Pacific (Mumbai)",
            "vendor_id": vendor.vendor_id,
            "country_id": "IN",
            "city": "Mumbai",
            "founding_year": 2016,
            "lat": 19.2425503,
            "lon": 72.9667878,
        },
        {
            "region_id": "ap-south-2",
            "name": "Asia Pacific (Hyderabad)",
            "vendor_id": vendor.vendor_id,
            "country_id": "IN",
            "city": "Hyderabad",
            "founding_year": 2022,
            # approximation based on city location
            "lat": 17.412281,
            "lon": 78.243237,
        },
        {
            "region_id": "ap-southeast-1",
            "name": "Asia Pacific (Singapore)",
            "vendor_id": vendor.vendor_id,
            "country_id": "SG",
            "city": "Singapore",
            "founding_year": 2010,
            "lat": 1.3218269,
            "lon": 103.6930643,
        },
        {
            "region_id": "ap-southeast-2",
            "name": "Asia Pacific (Sydney)",
            "vendor_id": vendor.vendor_id,
            "country_id": "AU",
            "city": "Sydney",
            "founding_year": 2012,
            "lat": -33.9117717,
            "lon": 151.1907535,
        },
        {
            "region_id": "ap-southeast-3",
            "name": "Asia Pacific (Jakarta)",
            "vendor_id": vendor.vendor_id,
            "country_id": "ID",
            "city": "Jakarta",
            "founding_year": 2021,
            "lat": -6.2,
            "lon": 106.816667,
        },
        {
            "region_id": "ap-southeast-4",
            "name": "Asia Pacific (Melbourne)",
            "vendor_id": vendor.vendor_id,
            "country_id": "AU",
            "city": "Melbourne",
            "founding_year": 2023,
            # approximation based on city location
            "lat": -37.8038607,
            "lon": 144.7119569,
        },
        {
            "region_id": "ap-southeast-5",
            "name": "Asia Pacific (Malaysia)",
            "vendor_id": vendor.vendor_id,
            "country_id": "MY",
            "founding_year": 2024,
            # approximation based on country
            "lat": 4.1230237,
            "lon": 104.3228082,
        },
        {
            "region_id": "ap-southeast-6",
            "name": "Asia Pacific (New Zealand)",
            "vendor_id": vendor.vendor_id,
            "country_id": "NZ",
            "founding_year": 2025,
            # approximation based on country
            "lat": -40.900775,
            "lon": 174.802185,
        },
        {
            "region_id": "ap-southeast-7",
            "name": "Asia Pacific (Thailand)",
            "vendor_id": vendor.vendor_id,
            "country_id": "TH",
            "founding_year": 2022,
            # approximation based on country
            "lat": 15.870032,
            "lon": 100.992538,
        },
        {
            "region_id": "ca-central-1",
            "name": "Canada (Central)",
            "vendor_id": vendor.vendor_id,
            "country_id": "CA",
            "city": "Quebec",  # NOTE needs city name
            "founding_year": 2016,
            "lat": 45.5,
            "lon": -73.6,
        },
        {
            "region_id": "ca-west-1",
            "name": "Canada West (Calgary)",
            "vendor_id": vendor.vendor_id,
            "country_id": "CA",
            "city": "Calgary",
            "founding_year": 2023,
            # approximation based on city location
            "lat": 51.046574,
            "lon": -114.129024,
        },
        {
            "region_id": "cn-north-1",
            "name": "China (Beijing)",
            "vendor_id": vendor.vendor_id,
            "country_id": "CN",
            "city": "Beijing",
            "founding_year": 2016,
            "lat": 39.8094478,
            "lon": 116.5783234,
        },
        {
            "region_id": "cn-northwest-1",
            "name": "China (Ningxia)",
            "vendor_id": vendor.vendor_id,
            "country_id": "CN",
            "city": "Ningxia",  # NOTE needs city name
            "founding_year": 2017,
            "lat": 37.5024418,
            "lon": 105.1627193,
        },
        {
            "region_id": "eu-central-1",
            "name": "Europe (Frankfurt)",
            "aliases": ["EU (Frankfurt)"],
            "vendor_id": vendor.vendor_id,
            "country_id": "DE",
            "city": "Frankfurt",
            "founding_year": 2014,
            "lat": 50.0992094,
            "lon": 8.6303932,
        },
        {
            "region_id": "eu-central-2",
            "name": "Europe (Zurich)",
            "vendor_id": vendor.vendor_id,
            "country_id": "CH",
            "city": "Zurich",
            "founding_year": 2022,
            # approximation based on city location
            "lat": 47.3862924,
            "lon": 8.4448814,
        },
        {
            "region_id": "eu-north-1",
            "name": "Europe (Stockholm)",
            "aliases": ["EU (Stockholm)"],
            "vendor_id": vendor.vendor_id,
            "country_id": "SE",
            "city": "Stockholm",
            "founding_year": 2018,
            "lat": 59.326242,
            "lon": 17.8419717,
        },
        {
            "region_id": "eu-south-1",
            "name": "Europe (Milan)",
            "aliases": ["EU (Milan)"],
            "vendor_id": vendor.vendor_id,
            "country_id": "IT",
            "city": "Milan",
            "founding_year": 2020,
            "lat": 45.4628328,
            "lon": 9.1076927,
        },
        {
            "region_id": "eu-south-2",
            "name": "Europe (Spain)",
            "vendor_id": vendor.vendor_id,
            "country_id": "ES",
            "city": "Aragón",  # NOTE needs city name
            "founding_year": 2022,
            # approximation based on city location
            "lat": 41.7943702,
            "lon": -0.8516735,
        },
        {
            "region_id": "eu-west-1",
            "name": "Europe (Ireland)",
            "aliases": ["EU (Ireland)"],
            "vendor_id": vendor.vendor_id,
            "country_id": "IE",
            "city": "Dublin",
            "founding_year": 2007,
            "lat": 53.4056545,
            "lon": -6.224503,
        },
        {
            "region_id": "eu-west-2",
            "name": "Europe (London)",
            "aliases": ["EU (London)"],
            "vendor_id": vendor.vendor_id,
            "country_id": "GB",
            "city": "London",
            "founding_year": 2016,
            "lat": 51.5085036,
            "lon": -0.0609266,
        },
        {
            "region_id": "eu-west-3",
            "name": "Europe (Paris)",
            "aliases": ["EU (Paris)"],
            "vendor_id": vendor.vendor_id,
            "country_id": "FR",
            "city": "Paris",
            "founding_year": 2017,
            "lat": 48.6009709,
            "lon": 2.2976644,
        },
        {
            "region_id": "il-central-1",
            "name": "Israel (Tel Aviv)",
            "vendor_id": vendor.vendor_id,
            "country_id": "IL",
            "city": "Tel Aviv",
            "founding_year": 2023,
            # approximation based on city location
            "lat": 32.0491183,
            "lon": 34.7891105,
        },
        {
            "region_id": "me-central-1",
            "name": "Middle East (UAE)",
            "vendor_id": vendor.vendor_id,
            "country_id": "AE",
            # NOTE city and state unknown
            "display_name": "United Arab Emirates",
            "founding_year": 2022,
            # approximation based on country
            "lat": 25.0647937,
            "lon": 55.1363688,
        },
        {
            "region_id": "me-south-1",
            "name": "Middle East (Bahrain)",
            "vendor_id": vendor.vendor_id,
            "country_id": "BH",
            # NOTE city and stateunknown
            "display_name": "Bahrain",
            "founding_year": 2019,
            "lat": 25.941298,
            "lon": 50.3073907,
        },
        {
            "region_id": "mx-central-1",
            "name": "Mexico (Central)",
            "vendor_id": vendor.vendor_id,
            "country_id": "MX",
            "founding_year": 2025,
            # approximation based on country
            "lat": 20.5896,
            "lon": -100.3897,
        },
        {
            "region_id": "sa-east-1",
            "name": "South America (Sao Paulo)",
            "vendor_id": vendor.vendor_id,
            "country_id": "BR",
            "city": "Sao Paulo",
            "founding_year": 2011,
            "lat": -23.4925798,
            "lon": -46.8105593,
        },
        {
            "region_id": "us-east-1",
            "name": "US East (N. Virginia)",
            "vendor_id": vendor.vendor_id,
            "country_id": "US",
            "state": "Northern Virgina",
            # NOTE city unknown
            "founding_year": 2006,
            "lat": 38.9940541,
            "lon": -77.4524237,
        },
        {
            "region_id": "us-east-2",
            "name": "US East (Ohio)",
            "vendor_id": vendor.vendor_id,
            "country_id": "US",
            "state": "Ohio",
            # NOTE city unknown
            "founding_year": 2016,
            "lat": 40.0946354,
            "lon": -82.7541337,
        },
        {
            "region_id": "us-west-1",
            "name": "US West (N. California)",
            "vendor_id": vendor.vendor_id,
            "country_id": "US",
            "state": "California",
            # NOTE city unknown
            "founding_year": 2009,
            "lat": 37.443680,
            "lon": -122.153664,
        },
        {
            "region_id": "us-west-2",
            "name": "US West (Oregon)",
            "vendor_id": vendor.vendor_id,
            "country_id": "US",
            "state": "Oregon",
            # NOTE city unknown
            "founding_year": 2011,
            "lat": 45.9174667,
            "lon": -119.2684488,
        },
    ]

    # add API reference and display names
    for region in regions:
        region["api_reference"] = region["region_id"]
        if region.get("display_name") is None:
            display_name_prefix = region.get("city", region.get("state", ""))
            region["display_name"] = f"{display_name_prefix} ({region['country_id']})"

    # look for undocumented (new) regions in AWS
    supported_regions = [d["region_id"] for d in regions]
    available_regions = _boto_describe_regions()
    for available_region in available_regions:
        with sentry_capture_or_raise(vendor=vendor):
            region_name = available_region["RegionName"]
            if "gov" in region_name:
                continue
            if region_name not in supported_regions:
                raise NotImplementedError(f"Unsupported AWS region: {region_name}")

    # mark inactive regions
    active_regions = [region["RegionName"] for region in available_regions]
    for region in regions:
        if region["region_id"] in active_regions:
            region["status"] = "active"
        else:
            region["status"] = "inactive"

    # all regions are matched with 100% renewable energy
    # https://www.aboutamazon.com/news/sustainability/amazon-renewable-energy-goal
    for region in regions:
        region["green_energy"] = True

    return regions


def inventory_zones(vendor):
    """List all available AWS availability zones via `boto3` calls."""
    vendor.progress_tracker.start_task(
        name="Scanning region(s) for zone(s)", total=len(vendor.regions)
    )

    def get_zones(region: Region, vendor: Vendor) -> List[dict]:
        new = []
        if region.status == "active":

            def on_error():
                region.status = Status.INACTIVE
                vendor.log(
                    f"Marking region {region.region_id} as inactive due to error "
                    "while fetching availability zones.",
                    WARN,
                )

            with sentry_capture_or_raise(vendor=vendor, on_error=on_error):
                for zone in _boto_describe_availability_zones(region.region_id):
                    new.append(
                        {
                            "zone_id": zone["ZoneId"],
                            "name": zone["ZoneName"],
                            "api_reference": zone["ZoneName"],
                            "display_name": zone["ZoneName"],
                            "region_id": region.region_id,
                            "vendor_id": vendor.vendor_id,
                        }
                    )

        vendor.progress_tracker.advance_task()
        return new

    with ThreadPoolExecutor(max_workers=8) as executor:
        zones = executor.map(get_zones, vendor.regions, repeat(vendor))
    zones = list(chain.from_iterable(zones))
    vendor.progress_tracker.hide_task()
    return zones


def inventory_servers(vendor):
    """List all available AWS instance types in all regions via `boto3` calls.

    Lifecycle is reconciled after spot price collection via
    `_reconcile_server_status` (offerings + recent spot in ACTIVE regions ->
    ACTIVE, on-demand price without Reserved terms -> RETIRED, else INACTIVE).
    """
    # TODO consider dropping this in favor of pricing.get_products, as
    #      it has info e.g. on instanceFamily although other fields
    #      are messier (e.g. extract memory from string)
    # load the instance categories once, before processing the instance types
    vendor.progress_tracker.start_task(name="Fetching instance categories", total=None)
    with sentry_capture_or_raise(vendor=vendor):
        _server_series_categories()
    vendor.progress_tracker.hide_task()
    servers = parallel_fetch_servers(
        vendor, _boto_describe_instance_types, "InstanceType", "regions"
    )
    servers = preprocess_servers(servers, vendor, _make_server_from_instance_type)
    return servers


def inventory_server_prices(vendor):
    """List all on-demand instance prices in all regions via `boto3` calls."""
    vendor.progress_tracker.start_task(
        name="Searching for ondemand server_price(s)", total=None
    )
    products = _get_server_products()
    vendor.progress_tracker.hide_task()

    # lookup tables
    regions = scmodels_to_dict(vendor.regions, keys=["name", "aliases"])
    servers = scmodels_to_dict(vendor.servers, keys=["server_id"])

    regions_servers = _collect_regions_servers(vendor)

    server_prices = []
    vendor.progress_tracker.start_task(
        name="Preprocess ondemand server_price(s)", total=len(products)
    )
    for product in products:
        try:
            attributes = product["product"]["attributes"]
            # early drop Gov regions
            if "GovCloud" in attributes["location"]:
                continue
            server = servers[attributes["instanceType"]]
            region = regions[attributes["location"]]
            zones = regions_servers.get(region.api_reference, {}).get(
                server.server_id, []
            )
            status = Status.ACTIVE
            # not offered to our account (e.g. closed to new accounts or retired):
            # keep the price list price as INACTIVE in all zones of the region
            if not zones and region.api_reference in regions_servers:
                zones = [
                    zone.zone_id
                    for zone in region.zones
                    if zone.status == Status.ACTIVE
                ]
                status = Status.INACTIVE
            price = _extract_ondemand_price(product["terms"])
            for zone in zones:
                server_prices.append(
                    {
                        "vendor_id": vendor.vendor_id,
                        "region_id": region.region_id,
                        "zone_id": zone,
                        "server_id": server.server_id,
                        # TODO ingest other OSs
                        "operating_system": "Linux",
                        "allocation": Allocation.ONDEMAND,
                        "price": float(price[0]),
                        "currency": price[1],
                        "unit": PriceUnit.HOUR,
                        "status": status,
                    }
                )
        except KeyError as e:
            vendor.log(
                f"Cannot make ondemand server_price due to unknown {str(e)}: {str(attributes)}",
                DEBUG,
            )
        finally:
            vendor.progress_tracker.advance_task()
    vendor.progress_tracker.hide_task()

    return server_prices


def inventory_server_prices_spot(vendor):
    """List all spot instance prices in all availability zones via `boto3` calls."""
    vendor.progress_tracker.start_task(
        name="Scanning regions for spot server_price(s)",
        total=len(vendor.regions),
    )

    def get_spot_prices(region: Region, vendor: Vendor) -> List[dict]:
        new = []
        if region.status == "active":
            try:
                new = _describe_spot_price_history(region.region_id)
                vendor.log(
                    f"{len(new)} spot server_price(s) found in {region.region_id}."
                )
            except ClientError as e:
                vendor.log(
                    f"Cannot get spot server_price in {region.region_id}: {str(e)}"
                )
        vendor.progress_tracker.advance_task()
        return new

    with ThreadPoolExecutor(max_workers=8) as executor:
        products = executor.map(get_spot_prices, vendor.regions, repeat(vendor))
    products = list(chain.from_iterable(products))
    vendor.log(f"{len(products)} spot server_price(s) found.")
    vendor.progress_tracker.hide_task()

    # lookup tables
    zones = scmodels_to_dict(vendor.zones, keys=["name"])
    servers = scmodels_to_dict(vendor.servers, keys=["server_id"])

    server_prices = []
    vendor.progress_tracker.start_task(
        name="Preprocess spot server_price(s)", total=len(products)
    )
    for product in products:
        try:
            zone = zones[product["AvailabilityZone"]]
            server = servers[product["InstanceType"]]
        except KeyError as e:
            vendor.log(
                f"Cannot make ondemand server_price due to unknown {str(e)}: {str(product)}",
                DEBUG,
            )
            continue
        server_prices.append(
            {
                "vendor_id": vendor.vendor_id,
                "region_id": zone.region.region_id,
                "zone_id": zone.zone_id,
                "server_id": server.server_id,
                # TODO ingest other OSs
                "operating_system": "Linux",
                "allocation": Allocation.SPOT,
                "price": float(product["SpotPrice"]),
                "currency": "USD",
                "unit": PriceUnit.HOUR,
                # use reported time instead of current timestamp
                "observed_at": product["Timestamp"],
            }
        )
        vendor.progress_tracker.advance_task()
    vendor.progress_tracker.hide_task()
    # the latest spot price is returned even if it was last updated long ago,
    # e.g. after the instance type was closed to new accounts
    spot_since = datetime.now(UTC) - _SPOT_PRICE_MAX_AGE
    _reconcile_server_status(
        vendor,
        {
            product["InstanceType"]
            for product in products
            if product["Timestamp"] >= spot_since
        },
    )
    # the last known spot price of a server no longer available, or in a zone
    # no longer available, is not orderable
    server_statuses = {server.server_id: server.status for server in vendor.servers}
    zone_statuses = {zone.zone_id: zone.status for zone in vendor.zones}
    for server_price in server_prices:
        server_price["status"] = (
            Status.ACTIVE
            if server_statuses[server_price["server_id"]] == Status.ACTIVE
            and zone_statuses[server_price["zone_id"]] == Status.ACTIVE
            else Status.INACTIVE
        )
    return server_prices


storage_types = [
    # previous generation
    "Magnetic",
    # current generation with free IOPS and Throughput tier
    "Cold HDD",
    "Throughput Optimized HDD",
    "General Purpose",
    # current generation with dedicated IOPS
    "Provisioned IOPS",
]

# EBS volume types that cannot be boot volumes, all others can ("Boot volume" row):
# https://docs.aws.amazon.com/ebs/latest/userguide/ebs-volume-types.html
# "Bootable `st1` volumes are not supported." (same for sc1)
# https://docs.aws.amazon.com/ebs/latest/userguide/hdd-vols.html
_NOT_BOOTABLE_STORAGE_IDS = {"st1", "sc1"}

# https://docs.aws.amazon.com/ebs/latest/userguide/ebs-volume-types.html
storage_manual_data = {
    "standard": {
        "maxIopsvolume": 200,
        "maxThroughputvolume": 90,
        "minVolumeSize": 1,
        "maxVolumeSize": 1,
    },
    "gp2": {
        "maxIopsvolume": 16_000,
        "maxThroughputvolume": 250,
        "minVolumeSize": 1,
        "maxVolumeSize": 16,
    },
    "gp3": {
        "maxIopsvolume": 80_000,
        "maxThroughputvolume": 2_000,
        "minVolumeSize": 1,
        "maxVolumeSize": 64,
    },
    "gp3a": {
        "maxIopsvolume": 80_000,
        "maxThroughputvolume": 2_000,
        "minVolumeSize": 1,
        "maxVolumeSize": 64,
    },
    "st1": {
        "maxIopsvolume": 500,
        "maxThroughputvolume": 500,
        "minVolumeSize": 125,
        "maxVolumeSize": 16,
    },
    "sc1": {
        "maxIopsvolume": 250,
        "maxThroughputvolume": 250,
        "minVolumeSize": 125,
        "maxVolumeSize": 16,
    },
    "io1": {
        "maxIopsvolume": 64_000,
        "maxThroughputvolume": 1_000,
        "minVolumeSize": 4,
        "maxVolumeSize": 16,
    },
    "io2": {
        "maxIopsvolume": 256_000,
        "maxThroughputvolume": 4_000,
        "minVolumeSize": 4,
        "maxVolumeSize": 64,
    },
    "io2a": {
        "maxIopsvolume": 256_000,
        "maxThroughputvolume": 4_000,
        "minVolumeSize": 4,
        "maxVolumeSize": 64,
    },
}


def inventory_storages(vendor):
    """List all storage types via `boto3` calls."""
    vendor.progress_tracker.start_task(
        name="Searching for storages", total=len(storage_types)
    )

    # look up all volume types in us-east-1
    with ThreadPoolExecutor(max_workers=8) as executor:
        products = executor.map(
            _search_storage,
            storage_types,
            repeat(vendor),
            repeat("US East (N. Virginia)"),
        )
    products = list(chain.from_iterable(products))
    vendor.progress_tracker.hide_task()

    storages = []

    for product in products:
        attributes = product["product"]["attributes"]
        product_id = attributes["volumeApiName"]

        def get_attr(key: str, multiplier: int = 1) -> Optional[int]:
            raw = str(attributes.get(key, storage_manual_data[product_id][key]))
            if raw == "40 - 200":
                raw = "200"
            elif raw == "250 - based on 1 MiB I/O size":
                raw = "250"
            elif raw == "500 - based on 1 MiB I/O size":
                raw = "500"
            elif raw == "40 - 90 MB/sec":
                raw = str(round(90 / _MIB_TO_MB))
            raw = raw.removesuffix(" MiB/s").removesuffix(" TiB")
            parsed = None
            with sentry_capture_or_raise(vendor=vendor):
                parsed = round(int(raw) * multiplier)
            return parsed

        storage_type = (
            StorageType.HDD if "HDD" in attributes["storageMedia"] else StorageType.SSD
        )

        storages.append(
            {
                "storage_id": product_id,
                "vendor_id": vendor.vendor_id,
                "name": attributes["volumeType"],
                "description": attributes["storageMedia"],
                "storage_type": storage_type,
                "max_iops": get_attr("maxIopsvolume"),
                "max_throughput": get_attr("maxThroughputvolume", _MIB_TO_MB),
                "min_size": get_attr("minVolumeSize", _GIB_TO_GB),
                "max_size": get_attr("maxVolumeSize", 1024 * _GIB_TO_GB),
            }
        )

    return storages


def inventory_storage_prices(vendor):
    """List all storage prices in all regions via `boto3` calls."""
    vendor.progress_tracker.start_task(
        name="Searching for storage_price(s)", total=len(storage_types)
    )
    with ThreadPoolExecutor(max_workers=8) as executor:
        products = executor.map(
            _search_storage,
            storage_types,
            repeat(vendor),
        )
    products = list(chain.from_iterable(products))
    vendor.progress_tracker.hide_task()
    vendor.log(f"Found {len(products)} storage_price(s).")

    # lookup tables
    regions = scmodels_to_dict(vendor.regions, keys=["name", "aliases"])

    vendor.progress_tracker.start_task(
        name="Preprocessing storage_price(s)", total=len(products)
    )
    # adaptive volumes (gp3a, io2a) are billed for the used storage in two tiers
    # (above 500 GiB per volume), returned as separate products:
    # https://docs.aws.amazon.com/ebs/latest/userguide/general-purpose.html
    tier_limit = round(500 * _GIB_TO_GB)
    prices = {}
    for product in products:
        try:
            attributes = product["product"]["attributes"]
            region = regions[attributes["location"]]
            price, currency = _extract_ondemand_price(product["terms"])
            item = prices.setdefault(
                (region.region_id, attributes["volumeApiName"]),
                {
                    "vendor_id": vendor.vendor_id,
                    "region_id": region.region_id,
                    "storage_id": attributes["volumeApiName"],
                    "unit": PriceUnit.GB_MONTH,
                    "price_tiered": [],
                },
            )
            item["currency"] = currency
            if "VolumeConsumedUsage" in attributes["usagetype"]:
                if attributes["usagetype"].endswith(".tier2"):
                    tier = {"lower": tier_limit, "upper": float("inf"), "price": price}
                else:
                    tier = {"lower": 0, "upper": tier_limit, "price": price}
                item["price_tiered"].append(tier)
                item["price"] = max(item.get("price", price), price)
            else:
                item["price"] = price
        except KeyError:
            continue
        finally:
            vendor.progress_tracker.advance_task()

    storage_prices = []
    for item in prices.values():
        if item["price_tiered"]:
            item["price_tiered"].sort(key=lambda tier: tier["lower"])
            if [tier["lower"] for tier in item["price_tiered"]] != [0, tier_limit]:
                vendor.log(
                    f"Skipping {item['storage_id']} price in {item['region_id']} "
                    "with incomplete price tiers.",
                    WARN,
                )
                continue
        storage_prices.append(item)

    vendor.progress_tracker.hide_task()
    return storage_prices


def inventory_traffic_prices(vendor):
    """List all inbound and outbound traffic prices in all regions via `boto3` calls."""
    regions = scmodels_to_dict(vendor.regions, keys=["name", "aliases"])
    items = []
    for direction in list(TrafficDirection):
        loc_dir = "toLocation" if direction == TrafficDirection.IN else "fromLocation"
        vendor.progress_tracker.start_task(
            name=f"Searching for {direction.value} traffic_price(s)", total=None
        )
        products = _get_traffic_products(direction)
        vendor.log(f"Found {len(products)} {direction.value} traffic_price(s).")
        vendor.progress_tracker.update_task(
            description=f"Syncing {direction.value} traffic_price(s)",
            total=len(products),
        )
        for product in products:
            try:
                region = regions[product["product"]["attributes"][loc_dir]]
                prices = _extract_ondemand_prices(product["terms"], fix_1024=True)
                price = [PriceTier.model_validate(p).model_dump() for p in prices[0]]
                items.append(
                    {
                        "vendor_id": vendor.vendor_id,
                        "region_id": region.region_id,
                        "price": max([float(t["price"]) for t in prices[0]]),
                        "price_tiered": price,
                        "currency": prices[1],
                        "unit": PriceUnit.GB_MONTH,
                        "direction": direction,
                    }
                )
            except KeyError:
                continue
            finally:
                vendor.progress_tracker.advance_task()
        vendor.progress_tracker.hide_task()
    return items


def inventory_ipv4_prices(vendor):
    """List IPV4 prices in all regions via `boto3` calls."""
    vendor.progress_tracker.start_task(name="Searching for ipv4_price(s)", total=None)
    products = _get_ipv4_products()
    vendor.log(f"Found {len(products)} ipv4_price(s).")
    vendor.progress_tracker.update_task(
        description="Syncing ipv4_price(s)", total=len(products)
    )
    # lookup tables
    regions = scmodels_to_dict(vendor.regions, keys=["name", "aliases"])
    items = []
    for product in products:
        try:
            region = regions[product["product"]["attributes"]["location"]]
        except KeyError as e:
            vendor.log("region not found: %s" % str(e), DEBUG)
            continue
        price = _extract_ondemand_price(product["terms"])
        items.append(
            {
                "vendor_id": vendor.vendor_id,
                "region_id": region.region_id,
                "price": float(price[0]),
                "currency": price[1],
                "unit": PriceUnit.HOUR,
            }
        )
        vendor.progress_tracker.advance_task()
    vendor.progress_tracker.hide_task()
    return items


# ##############################################################################
# PostgreSQL RDS support


@cachier(hash_func=jsoned_hash, separate_files=True)
def _boto_describe_orderable_db_instance_options(
    region: str,
    db_instance_class: str,
) -> list:
    rds = boto3.client(
        "rds",
        region_name=region,
        config=Config(
            connect_timeout=5,
            read_timeout=10,
            retries={
                "max_attempts": 2,
            },
        ),
    )
    # example DescribeOrderableDBInstanceOptions response:
    # {
    #     'OrderableDBInstanceOptions': [
    #         {
    #             'Engine': 'postgres',
    #             'EngineVersion': '11.22-rds.20241121',
    #             'DBInstanceClass': 'db.t3.micro',
    #             'LicenseModel': 'postgresql-license',
    #             'AvailabilityZones': [
    #                 {
    #                     'Name': 'us-east-1a'
    #                 },
    #                 {
    #                     'Name': 'us-east-1b'
    #                 },
    #                 # ...
    #             ],
    #             'MultiAZCapable': True,
    #             'ReadReplicaCapable': True,
    #             'Vpc': True,
    #             'SupportsStorageEncryption': True,
    #             'StorageType': 'gp2',
    #             'SupportsIops': False,
    #             'SupportsStorageThroughput': False,
    #             'SupportsEnhancedMonitoring': True,
    #             'SupportsIAMDatabaseAuthentication': True,
    #             'SupportsPerformanceInsights': True,
    #             'MinStorageSize': 5,
    #             'MaxStorageSize': 6144,
    #             'AvailableProcessorFeatures': [],
    #             'SupportsStorageAutoscaling': True,
    #             'SupportsKerberosAuthentication': True,
    #             'OutpostCapable': False,
    #             'SupportedActivityStreamModes': [],
    #             'SupportsGlobalDatabases': False,
    #             'SupportedNetworkTypes': [
    #                 'IPV4',
    #                 'DUAL'
    #             ],
    #             'SupportsClusters': False,
    #             'SupportsDedicatedLogVolume': False,
    #             'SupportsAdditionalStorageVolumes': False,
    #             'SupportsHttpEndpoint': False
    #         },
    #         # ...
    #     ],
    #     'Marker': 'ZGIudDMubWljcm8KcG9z...'
    # }
    paginator = rds.get_paginator("describe_orderable_db_instance_options")
    options = []
    for page in paginator.paginate(
        Engine="postgres",
        DBInstanceClass=db_instance_class,
        PaginationConfig={"MaxItems": 10},
    ):
        options.extend(page.get("OrderableDBInstanceOptions", []))
    if options:
        first_engine_version = options[0].get("EngineVersion")
        options = [
            option
            for option in options
            if option.get("EngineVersion") == first_engine_version
        ]
    return options


@cache
def _boto_describe_db_major_engine_versions(region: str) -> list[str]:
    rds = boto3.client("rds", region_name=region)
    # example DescribeDBMajorEngineVersions response:
    # {
    #     'DBMajorEngineVersions': [
    #         {
    #             'Engine': 'postgres',
    #             'MajorEngineVersion': '11',
    #             'SupportedEngineLifecycles': [
    #                 {
    #                     'LifecycleSupportName': 'open-source-rds-standard-support',
    #                     'LifecycleSupportStartDate': '2019-03-13T00:00:00+00:00',
    #                     'LifecycleSupportEndDate': '2024-02-29T23:59:59.999000+00:00'
    #                 },
    #                 {
    #                     'LifecycleSupportName': 'open-source-rds-extended-support',
    #                     'LifecycleSupportStartDate': '2024-03-01T00:00:00+00:00',
    #                     'LifecycleSupportEndDate': '2027-03-31T23:59:59.999000+00:00'
    #                 }
    #             ]
    #         },
    #         # ...
    #     ]
    # }
    paginator = rds.get_paginator("describe_db_major_engine_versions")
    versions: set[str] = set()
    for page in paginator.paginate(Engine="postgres"):
        for item in page.get("DBMajorEngineVersions", []):
            version = item.get("MajorEngineVersion")
            if version:
                versions.add(version)
    return sorted(versions)


def _boto_get_rds_products() -> list:
    # example GetProducts response:
    # {
    #     'FormatVersion': 'aws_v1',
    #     'PriceList': [
    #         {
    #             'product': {
    #                 'productFamily': 'Database Instance',
    #                 'attributes': {
    #                     'engineCode': '14',
    #                     'enhancedNetworkingSupported': 'Yes',
    #                     'memory': '512 GiB',
    #                     'vcpu': '64',
    #                     'locationType': 'AWS Region',
    #                     'storage': 'EBS Only',
    #                     'instanceFamily': 'Memory optimized',
    #                     'regionCode': 'us-west-1',
    #                     'physicalProcessor': 'Intel Xeon Platinum 8175',
    #                     'clockSpeed': 'Up to 3.1 GHz',
    #                     'networkPerformance': '20 Gigabit',
    #                     'deploymentOption': 'Multi-AZ',
    #                     'servicename': 'Amazon Relational Database Service',
    #                     'instanceTypeFamily': 'R5',
    #                     'instanceType': 'db.r5.16xlarge',
    #                     'unbundledLicensing': 'FALSE',
    #                     'usagetype': 'USW1-Multi-AZUsage:db.r5.16xl',
    #                     'normalizationSizeFactor': '256',
    #                     'databaseEngine': 'PostgreSQL',
    #                     'servicecode': 'AmazonRDS',
    #                     'licenseModel': 'No license required',
    #                     'currentGeneration': 'Yes',
    #                     'location': 'US West (N. California)',
    #                     'processorArchitecture': '64-bit',
    #                     'operation': 'CreateDBInstance:0014'
    #                 },
    #                 'sku': '222M85BZEW5V3EBH'
    #             },
    #             'serviceCode': 'AmazonRDS',
    #             'terms': {
    #                 'OnDemand': {
    #                     '222M85BZEW5V3EBH.JRTCKXETXF': {
    #                         'priceDimensions': {
    #                             '222M85BZEW5V3EBH.JRTCKXETXF.6YS6EN2CT7': {
    #                                 'unit': 'Hrs',
    #                                 'endRange': 'Inf',
    #                                 'description': '$17.920 per RDS db.r5.16xlarge Multi-AZ instance hour (or partial hour) running PostgreSQL',
    #                                 'appliesTo': [],
    #                                 'rateCode': '222M85BZEW5V3EBH.JRTCKXETXF.6YS6EN2CT7',
    #                                 'beginRange': '0',
    #                                 'pricePerUnit': {
    #                                     'USD': '17.9200000000'
    #                                 }
    #                             }
    #                         },
    #                         'sku': '222M85BZEW5V3EBH',
    #                         'effectiveDate': '2026-09-01T00:00:00Z',
    #                         'offerTermCode': 'JRTCKXETXF',
    #                         'termAttributes': {}
    #                     }
    #                 },
    #                 'Reserved': {
    #                     '222M85BZEW5V3EBH.4NA7Y494T4': {
    #                         'priceDimensions': {
    #                             '222M85BZEW5V3EBH.4NA7Y494T4.6YS6EN2CT7': {
    #                                 'unit': 'Hrs',
    #                                 'endRange': 'Inf',
    #                                 'description': 'PostgreSQL, db.r5.16xl reserved instance applied',
    #                                 'appliesTo': [],
    #                                 'rateCode': '222M85BZEW5V3EBH.4NA7Y494T4.6YS6EN2CT7',
    #                                 'beginRange': '0',
    #                                 'pricePerUnit': {
    #                                     'USD': '12.0422000000'
    #                                 }
    #                             }
    #                         },
    #                         'sku': '222M85BZEW5V3EBH',
    #                         'effectiveDate': '2026-09-22T19:32:48Z',
    #                         'offerTermCode': '4NA7Y494T4',
    #                         'termAttributes': {
    #                             'LeaseContractLength': '1yr',
    #                             'OfferingClass': 'standard',
    #                             'PurchaseOption': 'No Upfront'
    #                         }
    #                     },
    #                     # ...
    #                 }
    #             },
    #             'version': '20260922193130',
    #             'publicationDate': '2026-09-22T19:31:30Z'
    #         },
    #         {
    #             'product': {
    #                 'productFamily': 'Database Storage',
    #                 'attributes': {
    #                     'volumeType': 'Provisioned IOPS',
    #                     'engineCode': '14',
    #                     'usagetype': 'EUC2-RDS:Multi-AZCluster-PIOPS-Storage',
    #                     'locationType': 'AWS Region',
    #                     'maxVolumeSize': '16 TB',
    #                     'databaseEngine': 'PostgreSQL',
    #                     'storageMedia': 'SSD',
    #                     'regionCode': 'eu-central-2',
    #                     'servicecode': 'AmazonRDS',
    #                     'deploymentOption': 'Multi-AZ (readable standbys)',
    #                     'location': 'Europe (Zurich)',
    #                     'servicename': 'Amazon Relational Database Service',
    #                     'operation': 'CreateDBInstance:0014',
    #                     'minVolumeSize': '100 GB'
    #                 },
    #                 'sku': '22FG6WQCUERVA5XM'
    #             },
    #             'serviceCode': 'AmazonRDS',
    #             'terms': {
    #                 'OnDemand': {
    #                     '22FG6WQCUERVA5XM.JRTCKXETXF': {
    #                         'priceDimensions': {
    #                             '22FG6WQCUERVA5XM.JRTCKXETXF.6YS6EN2CT7': {
    #                                 'unit': 'GB-Mo',
    #                                 'endRange': 'Inf',
    #                                 'description': '$0.4917 per GB-month of provisioned io1 storage for Multi-AZ (readable standbys) on PostgreSQL',
    #                                 'appliesTo': [],
    #                                 'rateCode': '22FG6WQCUERVA5XM.JRTCKXETXF.6YS6EN2CT7',
    #                                 'beginRange': '0',
    #                                 'pricePerUnit': {
    #                                     'USD': '0.4917000000'
    #                                 }
    #                             }
    #                         },
    #                         'sku': '22FG6WQCUERVA5XM',
    #                         'effectiveDate': '2026-09-01T00:00:00Z',
    #                         'offerTermCode': 'JRTCKXETXF',
    #                         'termAttributes': {}
    #                     }
    #                 }
    #             },
    #             'version': '20260922193130',
    #             'publicationDate': '2026-09-22T19:31:30Z'
    #         },
    #         # ...
    #     ],
    #     'NextToken': 'AAMA-EFRSURBSGhoR2...'
    # }
    products = _boto_get_products(
        service_code="AmazonRDS",
        filters={"databaseEngine": "PostgreSQL"},
    )
    # UnusedBox meters (e.g. usagetype "SAE1-UnusedBox:db.r8g.4xl") are tagged
    # Single-AZ, but have no instanceFamily/vcpu/memory, and duplicate the
    # InstanceUsage on-demand prices
    return [
        product
        for product in products
        if "UnusedBox" not in product["product"]["attributes"].get("usagetype", "")
    ]


def _active_region_ids(vendor: Vendor, only_priority: bool = False) -> list[str]:
    active = {
        region.region_id for region in vendor.regions if region.status == Status.ACTIVE
    }
    priority = [r for r in ("us-east-1", "eu-west-1", "eu-central-1") if r in active]
    if only_priority:
        return priority
    rest = sorted(active - set(priority))
    return priority + rest


def _boto_describe_db_major_engine_versions_first(regions: list[str]) -> list[str]:
    for region in regions:
        versions = _boto_describe_db_major_engine_versions(region)
        if versions:
            return versions
    return []


def _describe_orderable_db_instance_options_for_class_with_progress(
    regions: list[str],
    db_instance_class: str,
    vendor: Vendor,
) -> list:
    for region in regions:
        with sentry_capture_or_raise(vendor=vendor):
            options = _boto_describe_orderable_db_instance_options(
                region, db_instance_class
            )
            if options:
                vendor.progress_tracker.advance_task()
                return options
    vendor.progress_tracker.advance_task()
    return []


def _lookup_orderable_db_instance_options(
    vendor: Vendor,
    prices_by_region: dict[str, dict[str, dict]],
) -> dict[str, list]:
    regions = _active_region_ids(vendor, only_priority=True)
    database_ids = sorted(
        {
            database_id
            for region_classes in prices_by_region.values()
            for database_id in region_classes
        }
    )
    vendor.progress_tracker.start_task(
        name="Look up orderable DB instance option(s)",
        total=len(database_ids),
    )
    with ThreadPoolExecutor(max_workers=8) as executor:
        results = list(
            executor.map(
                _describe_orderable_db_instance_options_for_class_with_progress,
                repeat(regions),
                database_ids,
                repeat(vendor),
            )
        )
    vendor.progress_tracker.hide_task()
    return dict(zip(database_ids, results, strict=True))


def _get_storage_bounds_from_orderable_options(
    options_by_database: dict[str, list],
) -> dict[str, dict]:
    storage_bounds: dict[str, dict] = {}
    for options in options_by_database.values():
        for opt in options:
            storage_type = (opt.get("StorageType") or "").lower()
            if not storage_type:
                continue
            bounds = storage_bounds.setdefault(
                storage_type,
                {
                    "min_size": None,
                    "max_size": None,
                    "max_iops": None,
                    "max_throughput": None,
                },
            )
            min_size = opt.get("MinStorageSize")
            max_size = opt.get("MaxStorageSize")
            max_iops = opt.get("MaxIopsPerDbInstance")
            max_throughput = opt.get("MaxStorageThroughputPerDbInstance")
            # Orderable Min/MaxStorageSize are GiB
            if min_size is not None:
                min_size = round(min_size * _GIB_TO_GB)
                bounds["min_size"] = min(
                    s for s in (bounds["min_size"], min_size) if s is not None
                )
            if max_size is not None:
                max_size = round(max_size * _GIB_TO_GB)
                bounds["max_size"] = max(
                    s for s in (bounds["max_size"], max_size) if s is not None
                )
            if max_iops is not None:
                bounds["max_iops"] = max(
                    s for s in (bounds["max_iops"], max_iops) if s is not None
                )
            if max_throughput is not None:
                bounds["max_throughput"] = max(
                    s
                    for s in (bounds["max_throughput"], max_throughput)
                    if s is not None
                )
    return storage_bounds


def _extract_rds_bundled_storage_size(storage: str | None) -> int | None:
    if not storage or storage.strip().lower() == "ebs only":
        return None
    match = re.fullmatch(
        r"\s*(\d+)\s*[xX]\s*(\d+)(?:\s+.*)?\s*",
        storage,
    )
    if not match:
        return None
    # Pricing attribute sizes are GB like the EC2 instance store sizes (e.g. 118 GB
    # on r6gd.large, measured as 118,000,000,000 bytes), even if the RDS docs say GiB
    return int(match.group(1)) * int(match.group(2))


@cachier(separate_files=True)
def _get_rds_instance_products_by_region() -> tuple[
    dict[str, dict[str, dict]], dict[str, frozenset[str]]
]:
    by_region: dict[str, dict[str, dict]] = {}
    deployment_options_by_database: dict[str, set[str]] = {}
    for product in _boto_get_rds_products():
        if product["product"].get("productFamily") != "Database Instance":
            continue
        attrs = product["product"]["attributes"]
        instance_type = attrs.get("instanceType")
        if not instance_type:
            continue
        deployment_option = attrs.get("deploymentOption")
        if deployment_option:
            deployment_options_by_database.setdefault(instance_type, set()).add(
                deployment_option
            )
        region_id = attrs["regionCode"]
        region_map = by_region.setdefault(region_id, {})
        existing = region_map.get(instance_type)
        # Prefer Single-AZ attrs for catalog; otherwise keep the first seen row
        # (e.g. readable-standbys-only classes that have no Single-AZ meter).
        if existing is None or deployment_option == "Single-AZ":
            region_map[instance_type] = attrs
    return by_region, {
        database_id: frozenset(options)
        for database_id, options in deployment_options_by_database.items()
    }


def _database_compatible_storage_ids(options: list) -> Optional[list[str]]:
    """Storage types of an RDS instance class from its orderable options.

    The `StorageType` of `DescribeOrderableDBInstanceOptions` is the id of the database
    storage (gp2, gp3, io1, io2). Storage types not in the mapping are ignored.
    https://docs.aws.amazon.com/AmazonRDS/latest/APIReference/API_OrderableDBInstanceOption.html
    """
    if not options:
        # no orderable options: unknown, not "no storage"
        return None
    storage_types = {(option.get("StorageType") or "").lower() for option in options}
    return [
        storage_id
        for storage_id in _DATABASE_STORAGE_MAPPING
        if storage_id in storage_types
    ]


def _database_family(database_id: str, pricing_family: str) -> str:
    """Family category of an RDS instance class, same as of its EC2 instance type.

    The RDS pricing products have no `instanceFamilyCategory` (only `instanceFamily`),
    so the category of the EC2 series is used. Falls back to the category of the RDS
    pricing API for series that are not EC2 instance types (e.g. db.x2g), in Title
    Case like the EC2 categories.
    """
    series = _instance_series(database_id.removeprefix("db."))
    return _series_family(series) or pricing_family.title()


def inventory_databases(vendor):
    """List all available AWS RDS PostgreSQL instance types via `boto3` calls.

    Lifecycle (`DescribeOrderableDBInstanceOptions`): no orderable options ->
    RETIRED, with the retirement date from `_AWS_RDS_RETIREMENT_RULES`;
    otherwise ACTIVE.
    """
    vendor.progress_tracker.start_task(name="Searching for database(s)", total=None)
    prices_by_region, deployment_options_by_database = (
        _get_rds_instance_products_by_region()
    )
    vendor.progress_tracker.hide_task()

    regions = _active_region_ids(vendor)
    major_versions = _boto_describe_db_major_engine_versions_first(regions)
    options_by_database = _lookup_orderable_db_instance_options(
        vendor, prices_by_region
    )

    seen_database_ids = set()
    rows = []
    vendor.progress_tracker.start_task(
        name="Preprocessing database(s)", total=len(regions)
    )
    for region_id in regions:
        for database_id, product in prices_by_region.get(region_id, {}).items():
            if database_id in seen_database_ids:
                continue
            seen_database_ids.add(database_id)
            db_instance_options = options_by_database.get(database_id, [])
            if not db_instance_options:
                status = Status.RETIRED
            else:
                status = Status.ACTIVE
            deployment_options = deployment_options_by_database.get(
                database_id, frozenset()
            )
            min_storage = [
                opt["MinStorageSize"]
                for opt in db_instance_options
                if opt.get("MinStorageSize") is not None
            ]
            max_storage = [
                opt["MaxStorageSize"]
                for opt in db_instance_options
                if opt.get("MaxStorageSize") is not None
            ]
            # https://docs.aws.amazon.com/AmazonRDS/latest/APIReference/API_OrderableDBInstanceOption.html
            # SupportsGlobalDatabases is Aurora Global Database only (not RDS postgres).
            multi_az = any(
                opt.get("MultiAZCapable") for opt in db_instance_options
            ) or ("Multi-AZ" in deployment_options)
            readable = "Multi-AZ (readable standbys)" in deployment_options
            ha = []
            ha_strategy = []
            if readable or multi_az:
                ha.append(DatabaseHaLevel.MULTI_ZONE)
            if "Single-AZ" in deployment_options:
                ha.append(DatabaseHaLevel.NONE)
            if not ha:
                raise ValueError(
                    f"Unknown deployment option for database {database_id}: {product}"
                )
            if readable:
                # https://docs.aws.amazon.com/AmazonRDS/latest/UserGuide/multi-az-db-clusters-concepts.html
                ha_strategy.append(DatabaseHaStrategy.READABLE_CLUSTER)
            if multi_az:
                # https://docs.aws.amazon.com/AmazonRDS/latest/UserGuide/Concepts.MultiAZSingleStandby.html
                ha_strategy.append(DatabaseHaStrategy.PASSIVE_STANDBY)
            if DatabaseHaLevel.NONE in ha:
                ha_strategy.append(DatabaseHaStrategy.NONE)
            storage_extra_autosize = any(
                opt.get("SupportsStorageAutoscaling") for opt in db_instance_options
            )
            # Orderable Min/MaxStorageSize are GiB
            storage_extra_min = (
                round(min(min_storage) * _GIB_TO_GB) if min_storage else None
            )
            storage_extra_max = (
                round(max(max_storage) * _GIB_TO_GB) if max_storage else None
            )
            disk_encryption = any(
                opt.get("SupportsStorageEncryption") for opt in db_instance_options
            )
            system_monitoring = any(
                opt.get("SupportsEnhancedMonitoring") for opt in db_instance_options
            )
            database_monitoring = any(
                opt.get("SupportsPerformanceInsights") for opt in db_instance_options
            )
            max_read_replicas = (
                15
                if any(opt.get("ReadReplicaCapable") for opt in db_instance_options)
                else 0
            )
            server = next(
                (
                    server
                    for server in vendor.servers
                    if server.api_reference == database_id.removeprefix("db.")
                ),
                None,
            )
            server_id = server.server_id if server is not None else None
            family = product["instanceFamily"]
            vcpus = product["vcpu"]
            # the RDS Price List memory and storage are wrong for some classes (e.g.
            # 256 GiB memory on db.m8g.12xlarge, 192 GiB in the RDS docs, or 118 GB
            # storage on db.m8gd.24xlarge, 3 x 1900 GB in the RDS docs), so use the
            # values of the EC2 instance type when there is one (needs the servers in
            # vendor.servers, e.g. from the same pull or the database, else the Price
            # List values are kept). RDS docs:
            # https://docs.aws.amazon.com/AmazonRDS/latest/UserGuide/Concepts.DBInstanceClass.Summary.html
            memory_amount_mib = (
                server.memory_amount
                if server is not None
                else int(float(product["memory"].removesuffix(" GiB")) * 1024)
            )
            memory_amount_gib = round(memory_amount_mib / 1024, 2)
            storage_size = _extract_rds_bundled_storage_size(product.get("storage"))
            # only for classes with bundled storage, as RDS doesn't use the instance store otherwise
            if storage_size and server is not None and server.storage_size:
                storage_size = server.storage_size
            description = (
                f"{family} ({vcpus} vCPU, {memory_amount_gib} GiB RAM, {storage_size} GB NVMe SSD)"
                if storage_size
                else f"{family} ({vcpus} vCPU, {memory_amount_gib} GiB RAM)"
            )
            rows.append(
                {
                    "vendor_id": vendor.vendor_id,
                    "database_id": database_id,
                    "name": database_id,
                    "api_reference": database_id,
                    # https://www.pulumi.com/registry/packages/aws/api-docs/rds/instance/
                    "api_reference_object": {"instance_class": database_id},
                    "display_name": database_id,
                    "engine": DatabaseEngine.POSTGRESQL,
                    "wire_protocol": DatabaseWireProtocol.POSTGRESQL,
                    "engine_versions": major_versions,
                    "family": _database_family(database_id, product["instanceFamily"]),
                    "series": _instance_series(database_id.removeprefix("db.")),
                    "compatible_storage_ids": _database_compatible_storage_ids(
                        db_instance_options
                    ),
                    "description": description,
                    "server_id": server_id,
                    "vcpus": product["vcpu"],
                    "memory_amount": memory_amount_mib,
                    "storage_size": storage_size,
                    "ha": DatabaseHaLevel.ordered(ha),
                    "ha_strategy": DatabaseHaStrategy.ordered(ha_strategy),
                    # https://docs.aws.amazon.com/AmazonRDS/latest/UserGuide/Overview.RDSSecurityGroups.html
                    # https://docs.aws.amazon.com/AmazonRDS/latest/UserGuide/USER_VPC.html
                    # https://docs.aws.amazon.com/AmazonRDS/latest/UserGuide/USER_VPC.pc.html
                    # https://docs.aws.amazon.com/AmazonRDS/latest/UserGuide/UsingWithRDS.IAMDBAuth.html
                    # https://docs.aws.amazon.com/AmazonRDS/latest/UserGuide/UsingWithRDS.SSL.html
                    # https://docs.aws.amazon.com/AmazonRDS/latest/UserGuide/Overview.Encryption.Keys.html
                    # https://docs.aws.amazon.com/AmazonRDS/latest/UserGuide/Appendix.PostgreSQL.CommonDBATasks.pgaudit.html
                    # Security groups (IP filtering), VPC placement, PrivateLink, IAM DB auth,
                    # rds.force_ssl, KMS CMK, pgaudit. Server certs only (no client-cert auth).
                    "security_features": [
                        DatabaseSecurityFeature.IP_FILTERING,
                        DatabaseSecurityFeature.PRIVATE_NETWORK,
                        DatabaseSecurityFeature.NETWORK_PEERING,
                        DatabaseSecurityFeature.IDENTITY_BASED_AUTH,
                        DatabaseSecurityFeature.ENFORCED_TLS,
                        DatabaseSecurityFeature.CUSTOMER_MANAGED_KEYS,
                        DatabaseSecurityFeature.AUDIT_LOGGING,
                    ],
                    "storage_extra_autosize": storage_extra_autosize,
                    "storage_extra_min": storage_extra_min,
                    "storage_extra_max": storage_extra_max,
                    "disk_encryption": disk_encryption,
                    "system_monitoring": system_monitoring,
                    "database_monitoring": database_monitoring,
                    # https://docs.aws.amazon.com/AmazonRDS/latest/UserGuide/USER_PostgreSQL.Replication.ReadReplicas.Configuration.html
                    # https://docs.aws.amazon.com/AmazonRDS/latest/UserGuide/CHAP_Limits.html
                    # Up to 15 read replicas per primary when the instance class supports replicas.
                    "max_read_replicas": max_read_replicas,
                    # https://docs.aws.amazon.com/AmazonRDS/latest/UserGuide/USER_UpgradeDBInstance.PostgreSQL.Minor.html
                    # Auto minor version upgrade is a supported instance option for RDS PostgreSQL.
                    "auto_upgrade_versions": True,
                    # https://docs.aws.amazon.com/AmazonRDS/latest/UserGuide/USER_WorkingWithAutomatedBackups.html
                    # Managed RDS includes automated backups; not per-class in orderable API.
                    "scheduled_backups": True,
                    # https://docs.aws.amazon.com/AmazonRDS/latest/UserGuide/USER_WorkingWithAutomatedBackups.BackupRetention.html
                    # Product max backup / PITR retention (days); not per SKU in orderable API.
                    "continuous_backups": 35,
                    # https://docs.aws.amazon.com/AmazonRDS/latest/UserGuide/USER_WorkingWithParamGroups.html
                    # DB parameter groups are supported for all RDS PostgreSQL instances.
                    "custom_config": True,
                    # https://docs.aws.amazon.com/AmazonRDS/latest/UserGuide/PostgreSQL.Concepts.General.FeatureSupport.Extensions.html
                    # Supported PostgreSQL extensions can be installed on the instance.
                    "custom_extensions": True,
                    # https://docs.aws.amazon.com/AmazonRDS/latest/UserGuide/rds-proxy.html
                    # RDS Proxy provides managed connection pooling for PostgreSQL.
                    "connection_pool": True,
                    # https://docs.aws.amazon.com/AmazonRDS/latest/UserGuide/devops-guru-for-rds.html
                    # DevOps Guru for RDS analyzes Performance Insights and recommends actions.
                    "autotuning_advice": True,
                    # https://docs.aws.amazon.com/AmazonRDS/latest/UserGuide/devops-guru-for-rds.html
                    # Recommendations require operator action; the service does not auto-apply fixes.
                    "autotuning_apply": False,
                    # https://aws.amazon.com/rds/sla/
                    # Multi-AZ SLO 99.95%; Single-AZ SLO 99.5% (credit tables).
                    "sla": 99.95 if multi_az or readable else 99.5,
                    "status": status,
                    "retirement_date": (
                        retirement_date_from_rules(
                            database_id, _AWS_RDS_RETIREMENT_RULES
                        )
                        if status in (Status.PLANNED_FOR_RETIREMENT, Status.RETIRED)
                        else None
                    ),
                }
            )
        vendor.progress_tracker.advance_task()
    vendor.progress_tracker.hide_task()
    return rows


def inventory_database_prices(vendor):
    """List all on-demand AWS RDS PostgreSQL prices in all regions via `boto3` calls."""
    vendor.progress_tracker.start_task(
        name="Searching for database_price(s)", total=None
    )
    products = _boto_get_rds_products()
    vendor.progress_tracker.hide_task()

    region_ids = _active_region_ids(vendor)
    databases = {database.database_id for database in vendor.databases}
    items = []
    vendor.progress_tracker.start_task(
        name="Preprocessing database_price(s)", total=len(products)
    )
    for product in products:
        try:
            if product["product"].get("productFamily") != "Database Instance":
                continue
            attrs = product["product"]["attributes"]
            region_id = attrs["regionCode"]
            if region_id not in region_ids:
                continue
            if attrs.get("deploymentOption") == "Single-AZ":
                ha = DatabaseHaLevel.SINGLE_ZONE
                ha_strategy = DatabaseHaStrategy.NONE
            elif attrs.get("deploymentOption") == "Multi-AZ (readable standbys)":
                ha = DatabaseHaLevel.MULTI_ZONE
                ha_strategy = DatabaseHaStrategy.READABLE_CLUSTER
            elif attrs.get("deploymentOption") == "Multi-AZ":
                ha = DatabaseHaLevel.MULTI_ZONE
                ha_strategy = DatabaseHaStrategy.PASSIVE_STANDBY
            else:
                continue
            database_id = attrs.get("instanceType")
            if database_id not in databases:
                continue
            price = _extract_ondemand_price(product["terms"])
            items.append(
                {
                    "vendor_id": vendor.vendor_id,
                    "region_id": region_id,
                    "database_id": database_id,
                    "allocation": Allocation.ONDEMAND,
                    "ha": ha,
                    "ha_strategy": ha_strategy,
                    "unit": PriceUnit.HOUR,
                    "price": float(price[0]),
                    "price_upfront": 0,
                    "price_tiered": [],
                    "currency": price[1],
                }
            )
        except KeyError:
            continue
        finally:
            vendor.progress_tracker.advance_task()
    vendor.progress_tracker.hide_task()
    return items


_DATABASE_STORAGE_MAPPING = {
    "standard": "Magnetic",
    "gp2": "General Purpose",
    "gp3": "General Purpose-GP3",
    "io1": "Provisioned IOPS",
    "io2": "Provisioned IOPS-IO2",
}


def inventory_database_storages(vendor):
    """List all AWS RDS PostgreSQL storage types via `boto3` calls."""
    vendor.progress_tracker.start_task(
        name="Searching for database_storage(s)", total=None
    )
    prices_by_region, _ = _get_rds_instance_products_by_region()
    vendor.progress_tracker.hide_task()

    options_by_database = _lookup_orderable_db_instance_options(
        vendor, prices_by_region
    )
    storage_bounds = _get_storage_bounds_from_orderable_options(options_by_database)

    items = []
    vendor.progress_tracker.start_task(
        name="Preprocessing database_storage(s)", total=len(storage_bounds)
    )
    for storage_id, bounds in storage_bounds.items():
        description = "HDD-backed" if storage_id == "standard" else "SSD-backed"
        with sentry_capture_or_raise(vendor=vendor):
            items.append(
                {
                    "vendor_id": vendor.vendor_id,
                    "database_storage_id": storage_id,
                    "name": _DATABASE_STORAGE_MAPPING[storage_id],
                    "description": description,
                    "scope": DatabaseStorageScope.DATA,
                    "min_size": bounds.get("min_size"),
                    "max_size": bounds.get("max_size"),
                    "max_iops": bounds.get("max_iops"),
                    "max_throughput": bounds.get("max_throughput"),
                }
            )
        vendor.progress_tracker.advance_task()
    vendor.progress_tracker.hide_task()
    return items


def inventory_database_storage_prices(vendor):
    """List all AWS RDS PostgreSQL storage prices in all regions via `boto3` calls."""
    vendor.progress_tracker.start_task(
        name="Searching for database_storage_price(s)", total=None
    )
    products = _boto_get_rds_products()
    vendor.progress_tracker.hide_task()

    region_ids = _active_region_ids(vendor)
    items = []
    database_storage_ids = [s.database_storage_id for s in vendor.database_storages]
    vendor.progress_tracker.start_task(
        name="Preprocessing database_storage_price(s)", total=len(products)
    )
    for product in products:
        try:
            if product["product"].get("productFamily") != "Database Storage":
                continue
            attrs = product["product"]["attributes"]
            region_id = attrs["regionCode"]
            if region_id not in region_ids:
                continue
            if attrs.get("deploymentOption") != "Single-AZ":
                continue
            storage_id = next(
                (
                    k
                    for k, v in _DATABASE_STORAGE_MAPPING.items()
                    if v == attrs.get("volumeType")
                ),
                None,
            )
            # Skip storage options that are not available in orderable API anymore
            if not storage_id or storage_id not in database_storage_ids:
                continue
            price = _extract_ondemand_price(product["terms"])
            items.append(
                {
                    "vendor_id": vendor.vendor_id,
                    "region_id": region_id,
                    "database_storage_id": storage_id,
                    "unit": PriceUnit.GB_MONTH,
                    "price": float(price[0]),
                    "price_upfront": 0,
                    "price_tiered": [],
                    "currency": price[1],
                }
            )
        except KeyError:
            continue
        finally:
            vendor.progress_tracker.advance_task()
    vendor.progress_tracker.hide_task()
    return items
