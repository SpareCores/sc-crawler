"""Inventory of Alibaba Cloud via its APIs: servers, storages, traffic and IPv4 addresses, with their prices."""

from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from functools import cache
from itertools import chain
from logging import CRITICAL, INFO, WARN, getLogger
from os import environ
from random import shuffle
from re import compile as recompile
from re import sub
from time import sleep, time
from typing import List, Optional

from alibabacloud_bssopenapi20171214.client import Client as BssClient
from alibabacloud_bssopenapi20171214.models import QuerySkuPriceListRequest
from alibabacloud_credentials.client import Client as CredClient
from alibabacloud_ecs20140526.client import Client as EcsClient
from alibabacloud_ecs20140526.models import (
    DescribeAvailableResourceRequest,
    DescribeInstanceTypesRequest,
    DescribePriceRequest,
    DescribePriceRequestDataDisk,
    DescribePriceRequestSystemDisk,
    DescribePriceResponseBody,
    DescribeRegionsRequest,
    DescribeSpotAdviceRequest,
    DescribeZonesRequest,
)
from alibabacloud_tea_openapi.models import Config
from alibabacloud_tea_util.models import RuntimeOptions
from cachier import cachier
from Tea.exceptions import TeaException

from ..inspector import (
    _extract_family,
    _extract_manufacturer,
    _standardize_cpu_model,
    _standardize_gpu_count,
    _standardize_gpu_model,
)
from ..logger import logger
from ..lookup import map_compliance_frameworks_to_vendor
from ..sentry import sentry_capture_or_raise
from ..table_fields import (
    AcceleratorType,
    Allocation,
    CpuAllocation,
    CpuArchitecture,
    Disk,
    Hypervisor,
    PriceUnit,
    Status,
    StorageType,
    TrafficDirection,
)
from ..tables import ServerPrice, Vendor
from ..utils import _GIB_TO_GB, _HOURS_PER_MONTH, jsoned_hash
from ..vendor_helpers import (
    get_region_by_id,
    retirement_date_from_rules,
    server_status_from_availability_categories,
    split_disk_speed,
)

# StatusCategory values:
# *   WithStock: The resources are available and can be continuously
#     replenished.
# *   ClosedWithStock: Inventory is available, but resources will not be
#     replenished. The ability to guarantee the supply of inventory is low.
#     We recommend selecting a product specification in the WithStock state.
# *   WithoutStock: The resource is out of stock and will be replenished.
#     We recommend using other resources that are in stock.
# *   ClosedWithoutStock: The resource is out of stock and will no longer
#     be replenished. We recommend using other resources that are in stock.
_ALICLOUD_STATUS_CATEGORY_TO_SERVER_STATUS = {
    "WithStock": Status.ACTIVE,
    "ClosedWithStock": Status.PLANNED_FOR_RETIREMENT,
    "WithoutStock": Status.INACTIVE,
    "ClosedWithoutStock": Status.RETIRED,
}
# Server status over all zones: out of stock instance types are still offered
# (stock is replenished), only their per-zone prices are INACTIVE.
_ALICLOUD_STATUS_CATEGORY_TO_SERVER_LIFECYCLE = {
    **_ALICLOUD_STATUS_CATEGORY_TO_SERVER_STATUS,
    "WithoutStock": Status.ACTIVE,
}

# ##############################################################################
# Internal helpers


def _alibabacloud_config(region_id: str) -> Config:
    """Build SDK config with direct credentials, avoiding DefaultCredentialsProvider with unnecessary background scheduler."""
    timeout_kwargs = {"connect_timeout": 5_000, "read_timeout": 10_000}
    access_key_id = environ.get("ALIBABA_CLOUD_ACCESS_KEY_ID")
    access_key_secret = environ.get("ALIBABA_CLOUD_ACCESS_KEY_SECRET")
    if access_key_id and access_key_secret:
        config = Config(
            access_key_id=access_key_id,
            access_key_secret=access_key_secret,
            region_id=region_id,
            **timeout_kwargs,
        )
        security_token = environ.get("ALIBABA_CLOUD_SECURITY_TOKEN")
        if security_token:
            config.security_token = security_token
        return config
    # SDK logs a full traceback per credential provider, caller reports the failure once.
    getLogger("credentials").setLevel(CRITICAL)
    return Config(credential=CredClient(), region_id=region_id, **timeout_kwargs)


@cache
def _ecs_client(
    region_id: str = environ.get("ALIBABA_CLOUD_REGION_ID", "eu-central-1"),
) -> EcsClient:
    """Create an Alibaba Cloud client using the default credentials chain.

    Args:
        region_id: The region ID to use, defaults to the `ALIBABA_CLOUD_REGION_ID` env var with a fallback of `eu-central-1`.

    Environment variables required:
    - `ALIBABA_CLOUD_ACCESS_KEY_ID`: The Alibaba Cloud access key ID.
    - `ALIBABA_CLOUD_ACCESS_KEY_SECRET`: The Alibaba Cloud access key secret.
    """
    return EcsClient(_alibabacloud_config(region_id))


def _ecs_clients(vendor: Vendor) -> dict[str, EcsClient]:
    """Create a dictionary of clients for all regions in the vendor.

    This needs to be called in the main thread before threading,
    as the client sets up signal handlers during client initialization,
    and throws the "signal only works in main thread of the main interpreter"
    `RuntimeError` if called in a thread.

    Args:
        vendor: The vendor to create clients for.

    Returns:
        A dictionary of clients for all regions in the vendor.
    """
    return {
        region.region_id: _ecs_client(region_id=region.region_id)
        for region in vendor.regions
    }


@cache
def _bss_client(
    region_id: str = environ.get("ALIBABA_CLOUD_REGION_ID", "eu-central-1"),
) -> BssClient:
    """Create an Alibaba Cloud BSS client using the default credentials chain."""
    return BssClient(_alibabacloud_config(region_id))


def _get_sku_prices(
    sku_type: str,
    extra_request_params: Optional[dict] = None,
    vendor: Optional[Vendor] = None,
) -> list[dict]:
    """Fetch SKU prices using the `QuerySkuPriceListRequest` API endpoint.

    Args:
        sku_type: The type of SKU to fetch prices for.
        extra_request_params: Extra parameters to pass to the API request.
        vendor: The Vendor object used for interacting with the progress tracker and logging.

    Returns:
        A list of SKU prices.
    """
    client = _bss_client()
    if extra_request_params is None:
        extra_request_params = {}
    request = QuerySkuPriceListRequest(
        commodity_code="ecs_intl",
        page_size=50,
        lang="en",
        **extra_request_params,
    )
    runtime = RuntimeOptions()
    response = client.query_sku_price_list_with_options(request, runtime)
    if not response.body.data:
        print(f"No data in response: {response.to_map()}")
    skus = [
        sku_price.to_map()
        for sku_price in response.body.data.sku_price_page.sku_price_list
    ]
    pages = response.body.data.sku_price_page.total_count // 50
    if vendor:
        vendor.progress_tracker.start_task(
            name=f"Fetching {sku_type} price pages", total=pages
        )
    while response.body.data.sku_price_page.next_page_token:
        request.next_page_token = response.body.data.sku_price_page.next_page_token
        response = client.query_sku_price_list_with_options(request, runtime)
        if response.body.data:
            skus.extend(
                [
                    sku_price.to_map()
                    for sku_price in response.body.data.sku_price_page.sku_price_list
                ]
            )
        if vendor:
            vendor.progress_tracker.advance_task()
        if not response.body.data:
            break
    if vendor:
        vendor.progress_tracker.hide_task()
    return skus


def _get_server_sku_prices(vendor: Vendor) -> list[dict]:
    """Fetch server SKU prices using the `QuerySkuPriceList` API endpoint."""

    # example QuerySkuPriceList response:
    # {
    #     'Code': 'Success',
    #     'Data': {
    #         'SkuPricePage': {
    #             'NextPageToken': '2',
    #             'SkuPriceList': [
    #                 {
    #                     'CskuPriceList': [
    #                         {
    #                             'CskuCode': '63523368f2665ac9bdf26535c6410b65',
    #                             'Currency': 'USD',
    #                             'Price': '0.015',
    #                             'PriceMode': 'NORMAL_PRICE',
    #                             'PriceType': 'hourPrice',
    #                             'PriceUnit': 'USD',
    #                             'RangeList': [],
    #                             'UsageUnit': 'Set'
    #                         }
    #                     ],
    #                     'SkuCode': 'fd06adca15836eefceb723a91219f0a4',
    #                     'SkuFactorMap': {
    #                         'vm_region_no': 'us-west-ot7-a01',
    #                         'iooptimized': 'optimized',
    #                         'vm_os_kind': 'linux',
    #                         'instance_type': 'ecs.xn4.small'
    #                     }
    #                 }
    #             ],
    #             'TotalCount': 9491
    #         }
    #     },
    #     'Message': 'Successful!',
    #     'RequestId': '01A0CDD0-742A-3D9D-9618-207DDF19E404',
    #     'Success': True
    # }
    return _get_sku_prices(
        sku_type="server",
        extra_request_params={
            "price_entity_code": "instance_type",
            # filter for Linux prices only for now
            "price_factor_condition_map": {"vm_os_kind": ["linux"]},
        },
        vendor=vendor,
    )


def _get_storage_sku_prices(vendor: Vendor) -> list[dict]:
    """Fetch disk SKU prices using the `QuerySkuPriceList` API endpoint."""

    # example QuerySkuPriceList response:
    # {
    #     'Code': 'Success',
    #     'Data': {
    #         'SkuPricePage': {
    #             'NextPageToken': '2',
    #             'SkuPriceList': [
    #                 {
    #                     'CskuPriceList': [
    #                         {
    #                             'CskuCode': '8a4e8d6c9a94d3301d16d0210fae3dae',
    #                             'Currency': 'USD',
    #                             'Price': '0.0002',
    #                             'PriceMode': 'NORMAL_PRICE',
    #                             'PriceType': 'hourPrice',
    #                             'PriceUnit': 'USD/GB',
    #                             'RangeList': [],
    #                             'UsageUnit': 'GB'
    #                         }
    #                     ],
    #                     'SkuCode': 'aacf8bc78944707f354af04fba62badb',
    #                     'SkuFactorMap': {
    #                         'datadisk_category': 'cloud_ssd',
    #                         'vm_region_no': 'us-west-ot7-a01',
    #                         'datadisk_performance_level': 'NOT_EXIST'
    #                     }
    #                 }
    #             ],
    #             'TotalCount': 2800
    #         }
    #     },
    #     'Message': 'Successful!',
    #     'RequestId': '01A0CDD0-758B-3221-A830-0600CA3A1222',
    #     'Success': True
    # }
    return _get_sku_prices(
        sku_type="storage",
        extra_request_params={"price_entity_code": "datadisk"},
        vendor=vendor,
    )


def _get_traffic_sku_prices(vendor: Vendor) -> list[dict]:
    """Fetch traffic SKU prices using the `QuerySkuPriceList` API endpoint."""

    # example QuerySkuPriceList response:
    # {
    #     'Code': 'Success',
    #     'Data': {
    #         'SkuPricePage': {
    #             'NextPageToken': '2',
    #             'SkuPriceList': [
    #                 {
    #                     'CskuPriceList': [
    #                         {
    #                             'CskuCode': '4138936ae510f76ff504ff7d35d2d3dd',
    #                             'Currency': 'USD',
    #                             'Price': '0.123',
    #                             'PriceMode': 'STEP_ARRIVE',
    #                             'PriceType': 'usagePrice',
    #                             'PriceUnit': 'USD/GB',
    #                             'RangeList': [],
    #                             'UsageUnit': 'GB'
    #                         },
    #                         {
    #                             'CskuCode': '9bc498b33492f9ff7793b63f385a9de8',
    #                             'Currency': 'USD',
    #                             'Price': '0',
    #                             'PriceMode': 'STEP_ARRIVE',
    #                             'PriceType': 'hourPrice',
    #                             'PriceUnit': 'USD/GB',
    #                             'RangeList': [],
    #                             'UsageUnit': 'GB'
    #                         }
    #                     ],
    #                     'SkuCode': '75081341965736dd4a2b8b6782a3d195',
    #                     'SkuFactorMap': {
    #                         'vm_region_no': 'NOT_EXIST',
    #                         'isp_type': 'NOT_EXIST'
    #                     }
    #                 }
    #             ],
    #             'TotalCount': 63
    #         }
    #     },
    #     'Message': 'Successful!',
    #     'RequestId': '01A0CDD0-769E-30E2-A32E-096FB0867351',
    #     'Success': True
    # }
    return _get_sku_prices(
        sku_type="traffic",
        extra_request_params={"price_entity_code": "vm_flow_out"},
        vendor=vendor,
    )


def _get_region_availability_info(
    vendor: Vendor,
    instance_charge_type: str = "PostPaid",
    destination_resource: str = "InstanceType",
    resource_type: str = "instance",
    extra_request_params: Optional[dict] = None,
) -> dict[str, list[dict]]:
    """Fetch resource availability information using the `DescribeAvailableResource` API endpoint across all supported regions.

    Args:
        vendor: The Vendor object used for get region list and interacting with the progress tracker.
        instance_charge_type: The instance charge type, defaults to "PostPaid".
        destination_resource: The destination resource type, defaults to "InstanceType".
        resource_type: The resource type, defaults to "Instance".
        extra_request_params: Extra parameters to pass to the API request.

    Returns:
        A list of available resource info.
    """
    if extra_request_params is None:
        extra_request_params = {}
    region_availability_info: dict[str, list[dict]] = {}
    ecs_clients: dict[str, EcsClient] = _ecs_clients(vendor)

    @cachier(hash_func=jsoned_hash, separate_files=True)
    def fetch_region_availability(
        region_id: str,
        instance_charge_type: str,
        destination_resource: str,
        resource_type: str,
        extra_request_params: dict,
    ) -> tuple[str, list[dict]]:
        try:
            client = ecs_clients[region_id]
            resources = []
            request = DescribeAvailableResourceRequest(
                region_id=region_id,
                instance_charge_type=instance_charge_type,
                destination_resource=destination_resource,
                resource_type=resource_type,
                **extra_request_params,
            )
            runtime = RuntimeOptions()
            response = client.describe_available_resource_with_options(request, runtime)
            available_zones = response.body.available_zones
            if available_zones and available_zones.available_zone:
                # example DescribeAvailableResource response:
                # {
                #     'AvailableZones': {
                #         'AvailableZone': [
                #             {
                #                 'AvailableResources': {
                #                     'AvailableResource': [
                #                         {
                #                             'SupportedResources': {
                #                                 'SupportedResource': [
                #                                     {
                #                                         'Status': 'Available',
                #                                         'StatusCategory': 'WithStock',
                #                                         'Value': 'ecs.hfc9i.6xlarge'
                #                                     },
                #                                     # ...
                #                                 ]
                #                             },
                #                             'Type': 'InstanceType'
                #                         }
                #                     ]
                #                 },
                #                 'RegionId': 'eu-central-1',
                #                 'Status': 'Available',
                #                 'StatusCategory': 'WithStock',
                #                 'ZoneId': 'eu-central-1c'
                #             },
                #             # ...
                #         ]
                #     },
                #     'RequestId': '01A0CDD0-6AAD-34DA-8B8A-50E07069C1D5'
                # }
                resources = [
                    resource.to_map()
                    for resource in response.body.available_zones.available_zone
                ]
            return region_id, resources
        except Exception as e:
            logger.error(f"Failed to get availability info for region {region_id}: {e}")
            return region_id, []

    vendor.progress_tracker.start_task(
        name="Fetching server availability info", total=len(vendor.regions)
    )
    with ThreadPoolExecutor(max_workers=8) as executor:
        results = executor.map(
            lambda region_id: fetch_region_availability(
                region_id,
                instance_charge_type,
                destination_resource,
                resource_type,
                extra_request_params,
            ),
            [r.region_id for r in vendor.regions],
        )
        for region_id, resources in results:
            region_availability_info[region_id] = resources
            vendor.progress_tracker.advance_task()
    vendor.progress_tracker.hide_task()

    return region_availability_info


# Non-GPU accelerators reported in GPUSpec (standardized model name, lowercase),
# based on the GPUSpec values returned by DescribeInstanceTypes as of 2026-11
_NON_GPU_ACCELERATORS = {
    "vu9p": AcceleratorType.FPGA,
    "arria 10 gx 1150": AcceleratorType.FPGA,
    "agf027": AcceleratorType.FPGA,
    "t408": AcceleratorType.VPU,
    "alinpu 800": AcceleratorType.NPU,
    "ppu 810": AcceleratorType.NPU,
    "a910e": AcceleratorType.NPU,
    "a910x": AcceleratorType.NPU,
    "a910z": AcceleratorType.NPU,
}


def _accelerator_type(gpu_model: Optional[str], gpu_count: float):
    """Map the GPUSpec model to AcceleratorType.

    Defaults to GPU, as the API reports all accelerators in the GPU fields
    (GPUAmount, GPUSpec) and almost all of them are GPUs, so only the known
    non-GPU chips are listed in `_NON_GPU_ACCELERATORS`. New GPU models are
    covered without changes, while a new non-GPU chip needs to be added there.
    """
    if not gpu_count:
        return None
    return _NON_GPU_ACCELERATORS.get((gpu_model or "").lower(), AcceleratorType.GPU)


def _gpu_manufacturer_of_family(family: Optional[str]) -> Optional[str]:
    """Get the GPU manufacturer from the instance family name, if it tells.

    The "gn" families (and their "ebmgn" bare metal variants) are "compute
    optimized instances equipped with NVIDIA GPUs":
    https://help.aliyun.com/zh/ecs/user-guide/instance-specification-naming-and-classification
    """
    if (family or "").removeprefix("ecs.").startswith(("gn", "ebmgn")):
        return "NVIDIA"
    return None


def _get_resource_status_category(
    region_availability_info: dict[str, list[dict]],
    region_id: str,
    zone_id: str,
    server_id: str,
    resource_type: str = "InstanceType",
) -> Optional[str]:
    """Return AliCloud StatusCategory for a resource in a region/zone, if listed."""
    if not region_availability_info:
        return None

    zone_availability_info = next(
        (
            r
            for r in region_availability_info.get(region_id, [])
            if r.get("ZoneId") == zone_id
        ),
        None,
    )
    if not zone_availability_info:
        return None

    available_resource: list[dict] = zone_availability_info.get(
        "AvailableResources", {}
    ).get("AvailableResource", [])

    supported_resource: list[dict] = (
        next(
            (r for r in available_resource if r.get("Type") == resource_type),
            {},
        )
        .get("SupportedResources", {})
        .get("SupportedResource", [])
    )

    server_info = next(
        (r for r in supported_resource if r.get("Value") == server_id),
        None,
    )
    if not server_info:
        return None

    return server_info.get("StatusCategory")


def _get_spot_advices(
    vendor: Vendor, extra_request_params: Optional[dict] = None
) -> dict[str, list[dict]]:
    """Fetch spot advice information using the `DescribeSpotAdvice` API endpoint across all supported regions.
    Currently not used, keeping for possible future use.
    """
    if extra_request_params is None:
        extra_request_params = {}
    spot_advices: dict[str, list[dict]] = {}
    ecs_clients: dict[str, EcsClient] = _ecs_clients(vendor)

    def fetch_region_spot_advice(
        region_id: str, client: EcsClient
    ) -> tuple[str, list[dict]]:
        try:
            resources = []
            request = DescribeSpotAdviceRequest(
                region_id=region_id,
                **extra_request_params,
            )
            runtime = RuntimeOptions()
            response = client.describe_spot_advice_with_options(request, runtime)
            if response.body:
                spot_zones = response.body.available_spot_zones
                if spot_zones and spot_zones.available_spot_zone:
                    # example DescribeSpotAdvice response:
                    # {
                    #     'AvailableSpotZones': {
                    #         'AvailableSpotZone': [
                    #             {
                    #                 'AvailableSpotResources': {
                    #                     'AvailableSpotResource': [
                    #                         {
                    #                             'AverageSpotDiscount': 19,
                    #                             'InstanceType': 'ecs.g7.large',
                    #                             'InterruptRateDesc': '3-5%',
                    #                             'InterruptionRate': 3.61
                    #                         }
                    #                     ]
                    #                 },
                    #                 'ZoneId': 'eu-central-1a'
                    #             },
                    #             {
                    #                 'AvailableSpotResources': {
                    #                     'AvailableSpotResource': [
                    #                         {
                    #                             'AverageSpotDiscount': 19,
                    #                             'InstanceType': 'ecs.g7.large',
                    #                             'InterruptRateDesc': '0-3%',
                    #                             'InterruptionRate': 1
                    #                         }
                    #                     ]
                    #                 },
                    #                 'ZoneId': 'eu-central-1c'
                    #             }
                    #         ]
                    #     },
                    #     'RegionId': 'eu-central-1',
                    #     'RequestId': '01A0CDD0-6B65-3724-93F5-EF03BA926EB4'
                    # }
                    resources = [
                        spot_zone.to_map()
                        for spot_zone in spot_zones.available_spot_zone
                    ]
            return region_id, resources
        except Exception as e:
            logger.error(f"Failed to get spot info for region {region_id}: {e}")
            return region_id, []
        finally:
            vendor.progress_tracker.advance_task()

    vendor.progress_tracker.start_task(
        name="Fetching spot zone info", total=len(vendor.regions)
    )
    with ThreadPoolExecutor(max_workers=8) as executor:
        results = executor.map(
            lambda args: fetch_region_spot_advice(*args),
            [(r.region_id, ecs_clients[r.region_id]) for r in vendor.regions],
        )
        for region_id, resources in results:
            spot_advices[region_id] = resources
    vendor.progress_tracker.hide_task()

    return spot_advices


def _get_instance_price(
    client: EcsClient,
    region_id: str,
    zone_id: str,
    instance_type: str,
    spot_strategy: str,
    resource_type: str = "instance",
) -> Optional[DescribePriceResponseBody]:
    """Fetch the price of a specific instance type in a specific region and zone.

    Args:
        client: The ECS client to use.
        region_id: The region ID.
        zone_id: The zone ID.
        instance_type: The instance type.
        spot_strategy: The spot strategy.
        resource_type: The resource type, defaults to "instance".
    Returns:
        The price response body.
    """

    # example DescribePrice response:
    # {
    #     'PriceInfo': {
    #         'Price': {
    #             'Currency': 'USD',
    #             'DetailInfos': {
    #                 'DetailInfo': [
    #                     {
    #                         'DiscountPrice': 0.0,
    #                         'OriginalPrice': 0.0,
    #                         'Resource': 'image',
    #                         'TradePrice': 0.0
    #                     },
    #                     {
    #                         'DiscountPrice': 0.0,
    #                         'OriginalPrice': 0.0,
    #                         'Resource': 'bandwidth',
    #                         'TradePrice': 0.0
    #                     },
    #                     {
    #                         'DiscountPrice': 0.0,
    #                         'OriginalPrice': 0.005024,
    #                         'Resource': 'systemDisk',
    #                         'TradePrice': 0.005024
    #                     },
    #                     {
    #                         'DiscountPrice': 0.08424,
    #                         'OriginalPrice': 0.104,
    #                         'Resource': 'instanceType',
    #                         'TradePrice': 0.01976
    #                     }
    #                 ]
    #             },
    #             'DiscountPrice': 0.08424,
    #             'OriginalPrice': 0.109024,
    #             'ReservedInstanceHourPrice': 0.0,
    #             'TradePrice': 0.024784
    #         },
    #         'Rules': {
    #             'Rule': [
    #                 {
    #                     'Description': 'Preemptible Instance discount',
    #                     'RuleId': 2
    #                 }
    #             ]
    #         }
    #     },
    #     'RequestId': '01A0CDD0-6D81-3C8C-AE07-A297D396D994'
    # }
    request = DescribePriceRequest(
        region_id=region_id,
        zone_id=zone_id,
        instance_type=instance_type,
        resource_type=resource_type,
        spot_strategy=spot_strategy,
    )
    runtime = RuntimeOptions()
    tried_system_disk = False
    tried_data_disk = False
    while True:
        try:
            response = client.describe_price_with_options(request, runtime)
            return response.body
        except Exception as e:
            if "InvalidSystemDiskCategory.ValueNotSupported" in str(e):
                if tried_system_disk:
                    return None
                request.system_disk = DescribePriceRequestSystemDisk(
                    category="cloud_essd"
                )
                tried_system_disk = True
                continue
            elif "InvalidDataDiskCategory.ValueNotSupported" in str(e):
                if tried_data_disk:
                    return None
                request.data_disks = [
                    DescribePriceRequestDataDisk(
                        category="cloud_essd",
                    )
                ]
                tried_data_disk = True
                continue
            elif "InvalidInstanceType.ValueNotSupported" in str(e):
                return None
            else:
                logger.warning(
                    f"Failed to get price for {instance_type} in {region_id}/{zone_id}: {e}"
                )
                return None


def _get_regions() -> list[dict]:
    """Fetch regions using the `DescribeRegions` API endpoint."""

    # example DescribeRegions response:
    # {
    #     'Regions': {
    #         'Region': [
    #             {
    #                 'LocalName': 'China (Qingdao)',
    #                 'RegionEndpoint': 'ecs.cn-qingdao.aliyuncs.com',
    #                 'RegionId': 'cn-qingdao'
    #             },
    #             # ...
    #         ]
    #     },
    #     'RequestId': '01A0CDD0-6911-30C1-9447-5E0405C4955B'
    # }
    request = DescribeRegionsRequest(accept_language="en-US")
    response = _ecs_client().describe_regions(request)
    return [region.to_map() for region in response.body.regions.region]


def _get_zones(client: EcsClient, region_id: str) -> list[dict]:
    """Fetch availability zones for a region using the `DescribeZones` API endpoint."""

    # example DescribeZones response:
    # {
    #     'RequestId': '01A0CDD0-6999-3D2B-B8EF-15E114D778BC',
    #     'Zones': {
    #         'Zone': [
    #             {
    #                 'AvailableDedicatedHostTypes': {
    #                     'DedicatedHostType': [
    #                         'ddh.ebmr6-inc',
    #                         # ...
    #                     ]
    #                 },
    #                 'AvailableDiskCategories': {
    #                     'DiskCategories': [
    #                         'cloud_efficiency',
    #                         # ...
    #                     ]
    #                 },
    #                 'AvailableInstanceTypes': {
    #                     'InstanceTypes': [
    #                         'ecs.c5-prio.16xlarge',
    #                         # ...
    #                     ]
    #                 },
    #                 'AvailableResourceCreation': {
    #                     'ResourceTypes': [
    #                         'VSwitch',
    #                         # ...
    #                     ]
    #                 },
    #                 'AvailableResources': {
    #                     'ResourcesInfo': [
    #                         {
    #                             'DataDiskCategories': {
    #                                 'supportedDataDiskCategory': [
    #                                     'cloud_efficiency',
    #                                     # ...
    #                                 ]
    #                             },
    #                             'InstanceGenerations': {
    #                                 'supportedInstanceGeneration': [
    #                                     'ecs-5',
    #                                     # ...
    #                                 ]
    #                             },
    #                             'InstanceTypeFamilies': {
    #                                 'supportedInstanceTypeFamily': [
    #                                     'ecs.i5e',
    #                                     # ...
    #                                 ]
    #                             },
    #                             'InstanceTypes': {
    #                                 'supportedInstanceType': [
    #                                     'ecs.u2i-c1m8.2xlarge',
    #                                     # ...
    #                                 ]
    #                             },
    #                             'IoOptimized': True,
    #                             'NetworkTypes': {
    #                                 'supportedNetworkCategory': [
    #                                     'vpc'
    #                                 ]
    #                             },
    #                             'SystemDiskCategories': {
    #                                 'supportedSystemDiskCategory': [
    #                                     'cloud_efficiency',
    #                                     # ...
    #                                 ]
    #                             }
    #                         }
    #                     ]
    #                 },
    #                 'AvailableVolumeCategories': {
    #                     'VolumeCategories': []
    #                 },
    #                 'DedicatedHostGenerations': {
    #                     'DedicatedHostGeneration': [
    #                         'ddh-5',
    #                         # ...
    #                     ]
    #                 },
    #                 'LocalName': 'Frankfurt Zone A',
    #                 'ZoneId': 'eu-central-1a',
    #                 'ZoneType': 'AvailabilityZone'
    #             },
    #             # ...
    #         ]
    #     }
    # }
    request = DescribeZonesRequest(region_id=region_id, accept_language="en-US")
    response = client.describe_zones(request)
    return response.body.to_map()["Zones"]["Zone"]


# Data disk categories of the API mapped to our storage ids (see
# inventory_storages). The API only knows cloud_essd, not its performance levels
# (PL0-PL3): all four are assumed to be available. Neither the ESSD page nor the
# instance family overview restricts a PL by instance family: they only say that
# the instance type can cap the performance (e.g. PL1-PL3 cannot reach their peak on
# the economy e and the burstable t5/t6 families).
# Categories left out on purpose:
# - ephemeral_ssd: local disk, not a block storage option in our schema;
# - elastic_ephemeral_disk_standard/premium: temporary data disks ("can be detached
#   but cannot be reattached to another instance"), not a system disk;
#   https://www.alibabacloud.com/help/en/ecs/user-guide/elastic-ephemeral-disks
# - cloud_xssd, cloud_plx: not documented, no price in any region (2026-11-25);
# - cloud_agentic_disk: "can only be created in disk pool", no price (2026-11-25).
# https://www.alibabacloud.com/help/en/ecs/user-guide/essds
# https://www.alibabacloud.com/help/en/ecs/user-guide/overview-of-instance-families
_IGNORED_DISK_CATEGORIES = {
    "ephemeral_ssd",
    "elastic_ephemeral_disk_standard",
    "elastic_ephemeral_disk_premium",
    "cloud_xssd",
    "cloud_plx",
    "cloud_agentic_disk",
}
_DISK_CATEGORY_TO_STORAGE_IDS = {
    "cloud_essd": [
        "cloud_essd-pl0",
        "cloud_essd-pl1",
        "cloud_essd-pl2",
        "cloud_essd-pl3",
    ],
    "cloud_auto": ["cloud_auto"],
    "cloud_essd_entry": ["cloud_essd_entry"],
    "cloud_ssd": ["cloud_ssd"],
    "cloud_efficiency": ["cloud_efficiency"],
    "cloud": ["cloud"],
}

# Data disk categories from the docs, for instance types the API cannot answer for
# (sold out in every zone, see _get_instance_type_disk_categories). Keyed by
# instance type or series (the type wins). Docs wording: "standard SSD" / "SSD
# cloud disk" = cloud_ssd, "ultra disk" = cloud_efficiency, "basic disk" = cloud,
# "ESSD AutoPL" = cloud_auto; Regional ESSD and elastic ephemeral disks are not
# modelled. Checked 2026-11-27.
_DOCS_DISK_CATEGORIES = {
    # "Supported cloud disk types: standard SSDs and ultra disks."
    # https://www.alibabacloud.com/help/en/ecs/user-guide/retired-instance-types
    "ecs.d1": ["cloud_efficiency", "cloud_ssd"],
    # "Supported cloud disk types: SSD cloud disks and Ultra Disks." (same page)
    "ecs.gn5": ["cloud_efficiency", "cloud_ssd"],
    # Series I, ecs.s2.small is only in the non-I/O optimized table: "Non-I/O
    # optimized instance types support only basic disk." (same page)
    "ecs.s2.small": ["cloud"],
    # "Supported cloud disk types: elastic ephemeral disk, ESSD, ESSD AutoPL disks,
    # and Regional ESSD."
    # https://www.alibabacloud.com/help/en/ecs/user-guide/gpu-accelerated-compute-optimized-and-vgpu-accelerated-instance-families-1
    "ecs.gn8v": ["cloud_auto", "cloud_essd"],
    # "Supported cloud disks: ESSDs, ESSD AutoPL disks, Regional ESSDs, standard SSDs,
    # and ultra disks."
    # https://www.alibabacloud.com/help/en/ecs/user-guide/overview-of-instance-families
    "ecs.r6a": ["cloud_auto", "cloud_efficiency", "cloud_essd", "cloud_ssd"],
}


# the per instance type DataDisk call only answers for these
_IN_STOCK = {"WithStock", "ClosedWithStock"}


def _supported_resources(zones: list[dict], resource_type: str) -> list[dict]:
    """List the supported resources of one type in `DescribeAvailableResource` zones.

    Flattens zone -> AvailableResources.AvailableResource (filtered by `Type`) ->
    SupportedResources.SupportedResource, e.g. resource_type="DataDisk" returns
    items like `{"Value": "cloud_essd", "StatusCategory": "WithStock", ...}`.
    """
    supported = []
    for zone in zones:
        for resource in zone.get("AvailableResources", {}).get("AvailableResource", []):
            if resource.get("Type") != resource_type:
                continue
            supported.extend(
                resource.get("SupportedResources", {}).get("SupportedResource", [])
            )
    return supported


def _call_with_retry(call):
    """Run an API call, retrying it on throttling with exponential backoff.

    Other API errors (`TeaException`) and the last throttling error are raised.
    """
    for attempt in range(4):
        try:
            return call()
        except TeaException as e:
            if "Throttling" in str(e.code) and attempt < 3:
                sleep(2**attempt)
                continue
            raise


def _get_instance_type_disk_categories(
    vendor: Vendor,
    region_availability_info: dict[str, list[dict]],
    destination: str = "DataDisk",
) -> dict[str, list[str]]:
    """Fetch the data (or system) disk categories of each instance type across all regions.

    Uses the `DescribeAvailableResource` API endpoint with
    `DestinationResource=DataDisk` (or `SystemDisk` for the boot disk) and the
    instance type, one call per region where the instance type is in stock
    (`_IN_STOCK`), and returns the union over zones and regions.

    `DescribeZones` is not used: it lists the data disk categories of a zone,
    the same list for every instance type in it (checked 2026-11-27: e.g. ESSD for
    n4, ESSD Entry for t6, both wrong per the per type calls and the docs). The per
    type call only answers where the instance type is in stock, so types sold out
    everywhere are left out (unknown), as are types whose calls all failed.
    """
    ecs_clients: dict[str, EcsClient] = _ecs_clients(vendor)
    # regions where the instance type is in stock in any zone
    pairs = sorted(
        {
            (region_id, supported["Value"])
            for region_id, zones in region_availability_info.items()
            if region_id in ecs_clients
            for supported in _supported_resources(zones, "InstanceType")
            if supported.get("StatusCategory") in _IN_STOCK
        }
    )

    # None (failed call) is not cached by cachier, so it is retried on the next run
    @cachier(hash_func=jsoned_hash, separate_files=True)
    def fetch_disk_categories(
        region_id: str, instance_type: str, destination: str
    ) -> Optional[list]:
        request = DescribeAvailableResourceRequest(
            region_id=region_id,
            instance_charge_type="PostPaid",
            destination_resource=destination,
            resource_type="instance",
            instance_type=instance_type,
        )
        try:
            response = _call_with_retry(
                lambda: ecs_clients[region_id].describe_available_resource_with_options(
                    request, RuntimeOptions()
                )
            )
        except TeaException as e:
            # API errors only: anything else (e.g. a changed SDK) is raised
            logger.debug(
                f"Failed to get {destination} of {instance_type} in {region_id}: {e}"
            )
            return None
        # union over the zones of the region
        zones = (
            response.body.to_map().get("AvailableZones", {}).get("AvailableZone", [])
        )
        return sorted(
            {
                supported["Value"]
                for supported in _supported_resources(zones, destination)
                if supported.get("Value")
            }
        )

    vendor.progress_tracker.start_task(
        name=f"Fetching server {destination} categories", total=len(pairs)
    )
    merged: dict[str, set[str]] = defaultdict(set)
    failed = 0
    with ThreadPoolExecutor(max_workers=8) as executor:
        for (_, instance_type), categories in zip(
            pairs,
            executor.map(lambda p: fetch_disk_categories(*p, destination), pairs),
        ):
            if categories is None:
                failed += 1
            else:
                merged[instance_type].update(categories)
            vendor.progress_tracker.advance_task()
    vendor.progress_tracker.hide_task()
    if failed:
        vendor.log(
            f"Failed to get {destination} categories in {failed} of {len(pairs)} region and "
            "instance type pairs.",
            level=WARN,
        )
    # no category in any region: unknown, not "no compatible storage"
    return {k: sorted(v) for k, v in merged.items() if v}


@cache
def _warn_unknown_disk_category(category: str) -> None:
    """Warn about a disk category we do not know, once per category and run."""
    logger.warning(
        f"Unknown Alibaba Cloud disk category {category}, left out of the storage IDs."
    )


def _compatible_storage_ids(disk_categories: list[str]) -> list[str]:
    """Map the disk categories of an instance type to our storage ids."""
    for category in disk_categories:
        if (
            category not in _DISK_CATEGORY_TO_STORAGE_IDS
            and category not in _IGNORED_DISK_CATEGORIES
        ):
            _warn_unknown_disk_category(category)
    return [
        storage_id
        for category, storage_ids in _DISK_CATEGORY_TO_STORAGE_IDS.items()
        if category in disk_categories
        for storage_id in storage_ids
    ]


def _get_instance_types() -> list[dict]:
    """Fetch instance types using the `DescribeInstanceTypes` API endpoint."""

    # example DescribeInstanceTypes response:
    # {
    #     'InstanceTypes': {
    #         'InstanceType': [
    #             {
    #                 'Attributes': {
    #                     'Attribute': []
    #                 },
    #                 'Clock': {},
    #                 'CpuArchitecture': 'X86',
    #                 'CpuCoreCount': 4,
    #                 'CpuOptions': {},
    #                 'CpuSpeedFrequency': 0.0,
    #                 'CpuTurboFrequency': 0.0,
    #                 'DiskQuantity': 17,
    #                 'EnhancedNetwork': {},
    #                 'EniIpv6AddressQuantity': 0,
    #                 'EniPrivateIpAddressQuantity': 10,
    #                 'EniQuantity': 3,
    #                 'EniTotalQuantity': 3,
    #                 'EniTrunkSupported': False,
    #                 'EriQuantity': 0,
    #                 'GPUAmount': 1,
    #                 'GPUMemorySize': 16,
    #                 'GPUSpec': 'NVIDIA P100',
    #                 'InstanceBandwidthRx': 3072000,
    #                 'InstanceBandwidthTx': 3072000,
    #                 'InstanceCategory': 'Compute-optimized with GPU',
    #                 'InstanceFamilyLevel': 'EnterpriseLevel',
    #                 'InstancePpsRx': 300000,
    #                 'InstancePpsTx': 300000,
    #                 'InstanceTypeFamily': 'ecs.gn5',
    #                 'InstanceTypeId': 'ecs.gn5-c4g1.xlarge',
    #                 'JumboFrameSupport': False,
    #                 'LocalStorageAmount': 1,
    #                 'LocalStorageCapacity': 440,
    #                 'LocalStorageCategory': 'local_ssd_pro',
    #                 'MemorySize': 30.0,
    #                 'NetworkEncryptionSupport': False,
    #                 'NetworkInfo': {
    #                     'BandwidthWeighting': {}
    #                 },
    #                 'NvmeSupport': 'unsupported',
    #                 'PhysicalProcessorModel': '',
    #                 'PrimaryEniQueueNumber': 1,
    #                 'SecondaryEniQueueNumber': 1,
    #                 'SecurityOptions': {},
    #                 'SupportedBootModes': {
    #                     'SupportedBootMode': [
    #                         'BIOS'
    #                     ]
    #                 },
    #                 'TotalEniQueueQuantity': 3
    #             },
    #             {
    #                 'Attributes': {
    #                     'Attribute': []
    #                 },
    #                 'Clock': {},
    #                 'CpuArchitecture': 'ARM',
    #                 'CpuCoreCount': 32,
    #                 'CpuOptions': {
    #                     'Core': 32,
    #                     'CoreFactor': 2,
    #                     'ThreadsPerCore': 1
    #                 },
    #                 'CpuSpeedFrequency': 2.75,
    #                 'CpuTurboFrequency': 2.75,
    #                 'DiskQuantity': 17,
    #                 'EnhancedNetwork': {},
    #                 'EniIpv6AddressQuantity': 30,
    #                 'EniPrivateIpAddressQuantity': 30,
    #                 'EniQuantity': 8,
    #                 'EniTotalQuantity': 40,
    #                 'EniTrunkSupported': True,
    #                 'EriQuantity': 1,
    #                 'GPUAmount': 0,
    #                 'GPUSpec': '',
    #                 'InstanceBandwidthRx': 16384000,
    #                 'InstanceBandwidthTx': 16384000,
    #                 'InstanceCategory': 'General-purpose',
    #                 'InstanceFamilyLevel': 'EnterpriseLevel',
    #                 'InstancePpsRx': 5000000,
    #                 'InstancePpsTx': 5000000,
    #                 'InstanceTypeFamily': 'ecs.g8y',
    #                 'InstanceTypeId': 'ecs.g8yse.8xlarge',
    #                 'JumboFrameSupport': True,
    #                 'LocalStorageCategory': '',
    #                 'MaximumQueueNumberPerEni': 32,
    #                 'MemorySize': 128.0,
    #                 'NetworkEncryptionSupport': False,
    #                 'NetworkInfo': {
    #                     'BandwidthWeighting': {
    #                         'WeightingInfos': {
    #                             'WeightingInfo': [
    #                                 {
    #                                     'EbsBandwidth': 1500000,
    #                                     'Name': 'Default',
    #                                     'VpcBandwidth': 16384000,
    #                                     'VpcBurstBandwidth': 32768000
    #                                 },
    #                                 {
    #                                     'EbsBandwidth': 2500000,
    #                                     'Name': 'Ebs-L1',
    #                                     'VpcBandwidth': 8192000,
    #                                     'VpcBurstBandwidth': 24576000
    #                                 }
    #                             ]
    #                         }
    #                     }
    #                 },
    #                 'NvmeSupport': 'required',
    #                 'PhysicalProcessorModel': 'YiTian710',
    #                 'PrimaryEniQueueNumber': 32,
    #                 'QueuePairNumber': 15,
    #                 'SecondaryEniQueueNumber': 32,
    #                 'SecurityOptions': {},
    #                 'SupportedBootModes': {
    #                     'SupportedBootMode': [
    #                         'UEFI'
    #                     ]
    #                 },
    #                 'TotalEniQueueQuantity': 256
    #             }
    #         ]
    #     },
    #     'NextToken': '',
    #     'RequestId': '01A0CDD2-422C-39F2-80F0-DA15E54EE980'
    # }
    client = _ecs_client()
    additional_attributes = ["NetworkInfo.BandwidthWeighting"]
    request = DescribeInstanceTypesRequest(
        max_results=1000, additional_attributes=additional_attributes
    )
    response = client.describe_instance_types(request)
    instance_types = [
        instance_type.to_map()
        for instance_type in response.body.instance_types.instance_type
    ]
    while response.body.next_token:
        request = DescribeInstanceTypesRequest(
            max_results=1000,
            additional_attributes=additional_attributes,
            next_token=response.body.next_token,
        )
        response = client.describe_instance_types(request)
        for instance_type in response.body.instance_types.instance_type:
            instance_types.append(instance_type.to_map())
    return instance_types


@cache
def _warn_unknown_category(instance_type_id: str) -> None:
    """Warn about an instance type without category, once per type and run."""
    logger.warning(
        f"Missing Alibaba Cloud InstanceCategory of {instance_type_id}, "
        "leaving family empty."
    )


# Maximum speed of the local disks bundled with an instance type as
# (read IOPS, write IOPS, read MB/s, write MB/s), from the "Local disks" section
# (GB/s x 1000) of https://www.alibabacloud.com/help/en/ecs/user-guide/block-storage-performance
# Most families publish read IOPS only. Instance types missing from the docs are
# left empty: the speed does not scale with the number of disks (e.g. the 8-disk
# ecs.i2.16xlarge has 1.5M read IOPS, not 8 x 300k), and variants with the same
# disks as a listed type (e.g. ecs.i4-inc.32xlarge) can have different speeds.
_LOCAL_DISK_SPEED = {
    "ecs.i5e.2xlarge": (1_400_000, None, 7_000, 4_500),
    "ecs.i5e.4xlarge": (2_900_000, None, 14_000, 9_000),
    "ecs.i5e.8xlarge": (5_800_000, None, 28_000, 18_000),
    "ecs.i5e.12xlarge": (8_700_000, None, 42_000, 27_000),
    "ecs.i5e.16xlarge": (11_600_000, None, 56_000, 36_000),
    "ecs.i5e.32xlarge": (23_200_000, None, 112_000, 72_000),
    "ecs.i5.xlarge": (700_000, None, 3_500, 2_000),
    "ecs.i5.2xlarge": (1_400_000, None, 7_000, 4_000),
    "ecs.i5.4xlarge": (2_900_000, None, 14_000, 8_000),
    "ecs.i5.8xlarge": (5_800_000, None, 28_000, 16_000),
    "ecs.i5.12xlarge": (8_700_000, None, 42_000, 24_000),
    "ecs.i5.16xlarge": (11_800_000, None, 56_000, 32_000),
    "ecs.i5g.8xlarge": (1_400_000, None, 7_000, 4_000),
    "ecs.i5g.16xlarge": (2_900_000, None, 14_000, 8_000),
    "ecs.i5ge.3xlarge": (1_400_000, None, 7_000, 4_000),
    "ecs.i5ge.6xlarge": (2_900_000, None, 14_000, 8_000),
    "ecs.i5ge.12xlarge": (5_800_000, None, 28_000, 16_000),
    "ecs.i5ge.24xlarge": (11_800_000, None, 56_000, 32_000),
    "ecs.i4.large": (112_500, None, 750, 375),
    "ecs.i4.xlarge": (225_000, None, 1_500, 750),
    "ecs.i4.2xlarge": (450_000, None, 3_000, 1_500),
    "ecs.i4.4xlarge": (900_000, None, 6_000, 3_000),
    "ecs.i4.8xlarge": (1_800_000, None, 12_000, 6_000),
    "ecs.i4.16xlarge": (3_600_000, None, 24_000, 12_000),
    "ecs.i4.32xlarge": (7_200_000, None, 48_000, 24_000),
    **{
        f"ecs.{family}.{size}": speed
        for family in ("i4g", "i4r")
        for size, speed in {
            "4xlarge": (250_000, None, 1_500, 1_000),
            "8xlarge": (500_000, None, 3_000, 2_000),
            "16xlarge": (1_000_000, None, 6_000, 4_000),
            "32xlarge": (2_000_000, None, 12_000, 8_000),
        }.items()
    },
    "ecs.i3.xlarge": (250_000, None, 1_500, 1_000),
    "ecs.i3.2xlarge": (500_000, None, 3_000, 2_000),
    "ecs.i3.4xlarge": (1_000_000, None, 6_000, 4_000),
    "ecs.i3.8xlarge": (2_000_000, None, 12_000, 8_000),
    "ecs.i3.13xlarge": (3_000_000, None, 18_000, 12_000),
    "ecs.i3.26xlarge": (6_000_000, None, 36_000, 24_000),
    "ecs.i3g.2xlarge": (125_000, None, 750, 500),
    "ecs.i3g.4xlarge": (250_000, None, 1_500, 1_000),
    "ecs.i3g.8xlarge": (500_000, None, 3_000, 2_000),
    "ecs.i3g.13xlarge": (750_000, None, 4_500, 3_000),
    "ecs.i3g.26xlarge": (1_500_000, None, 9_000, 6_000),
    # i2ne and i2gne share one table, with i2gne one size up
    "ecs.i2ne.xlarge": (250_000, None, 1_500, 1_000),
    "ecs.i2gne.2xlarge": (250_000, None, 1_500, 1_000),
    "ecs.i2ne.2xlarge": (500_000, None, 3_000, 2_000),
    "ecs.i2gne.4xlarge": (500_000, None, 3_000, 2_000),
    "ecs.i2ne.4xlarge": (1_000_000, None, 6_000, 4_000),
    "ecs.i2gne.8xlarge": (1_000_000, None, 6_000, 4_000),
    "ecs.i2ne.8xlarge": (2_000_000, None, 12_000, 8_000),
    "ecs.i2gne.16xlarge": (2_000_000, None, 12_000, 8_000),
    "ecs.i2ne.16xlarge": (4_000_000, None, 24_000, 16_000),
    # i2 and i2g: per disk (894 GiB: 150k IOPS, 1 / 0.5 GB/s; 1,788 GiB: 300k,
    # 2 / 1 GB/s), and the overall speed of ecs.i2.16xlarge only. With more
    # disks, throughput adds up per disk, but IOPS is not published.
    "ecs.i2.xlarge": (150_000, None, 1_000, 500),
    "ecs.i2g.2xlarge": (150_000, None, 1_000, 500),
    "ecs.i2.2xlarge": (300_000, None, 2_000, 1_000),
    "ecs.i2g.4xlarge": (300_000, None, 2_000, 1_000),
    "ecs.i2.4xlarge": (None, None, 4_000, 2_000),
    "ecs.i2g.8xlarge": (None, None, 4_000, 2_000),
    "ecs.i2.8xlarge": (None, None, 8_000, 4_000),
    "ecs.i2g.16xlarge": (None, None, 8_000, 4_000),
    "ecs.i2.16xlarge": (1_500_000, None, 16_000, 8_000),
    "ecs.d3c.3xlarge": (100_000, None, 4_000, 2_000),
    "ecs.d3c.7xlarge": (200_000, None, 8_000, 4_000),
    "ecs.d3c.14xlarge": (400_000, None, 16_000, 8_000),
}
# i2 and i2g per disk speed by disk capacity (GiB), from the same docs table:
# used for the disk entries instead of splitting the instance totals
_LOCAL_DISK_SPEED_PER_DISK = {
    "ecs.i2": {
        894: (150_000, None, 1_000, 500),
        1788: (300_000, None, 2_000, 1_000),
    },
}
_LOCAL_DISK_SPEED_PER_DISK["ecs.i2g"] = _LOCAL_DISK_SPEED_PER_DISK["ecs.i2"]
# SATA HDD families publish one throughput figure per disk (no read/write
# split, stored as read), the overall figures are the same x number of disks
_LOCAL_HDD_READ_MBPS_PER_DISK = {
    "ecs.d1": 190,
    "ecs.d1ne": 190,
    "ecs.d2c": 190,
    "ecs.d2s": 190,
    "ecs.d3s": 260,
}


@cache
def _warn_unknown_local_disk_speed(instance_type_id: str) -> None:
    """Warn about an instance type without documented local disk speed, once per run."""
    logger.warning(
        f"Unknown Alibaba Cloud local disk speed of {instance_type_id}, "
        "leaving storage speed empty."
    )


def _local_disk_speed(instance_type: dict) -> tuple:
    """(read IOPS, write IOPS, read MB/s, write MB/s) of the bundled local disks."""
    disks = instance_type.get("LocalStorageAmount", 0)
    if not disks:
        return (None, None, None, None)
    type_id = instance_type["InstanceTypeId"]
    family = instance_type.get("InstanceTypeFamily")
    if type_id in _LOCAL_DISK_SPEED:
        return _LOCAL_DISK_SPEED[type_id]
    if family in _LOCAL_HDD_READ_MBPS_PER_DISK:
        return (None, None, _LOCAL_HDD_READ_MBPS_PER_DISK[family] * disks, None)
    if family == "ecs.i1":
        # per disk formula of the docs, by capacity (GiB)
        gib = instance_type.get("LocalStorageCapacity", 0)
        if not gib:
            _warn_unknown_local_disk_speed(type_id)
            return (None, None, None, None)
        iops = min(165 * gib, 240_000) * disks
        return (
            iops,
            iops,
            round(min(1.4 * gib, 2_000) * disks),
            round(min(0.85 * gib, 1_200) * disks),
        )
    _warn_unknown_local_disk_speed(type_id)
    return (None, None, None, None)


def _local_disks(instance_type: dict, storage_type, speed: tuple) -> List[Disk]:
    """One entry per identical local disk.

    Speed from the documented per-disk figures if any, else the instance totals
    split evenly.
    """
    disks = instance_type.get("LocalStorageAmount", 0)
    if not disks or not storage_type:
        return []
    # LocalStorageCapacity is GiB per disk
    gib = instance_type.get("LocalStorageCapacity", 0)
    size = round(gib * _GIB_TO_GB)
    per_disk = _LOCAL_DISK_SPEED_PER_DISK.get(
        instance_type.get("InstanceTypeFamily"), {}
    ).get(gib)
    read_iops, write_iops, read_mbps, write_mbps = per_disk or (
        split_disk_speed(total, disks) for total in speed
    )
    return [
        Disk(
            size=size,
            storage_type=storage_type,
            read_iops_max=read_iops,
            write_iops_max=write_iops,
            read_throughput_max=read_mbps,
            write_throughput_max=write_mbps,
        )
        for _ in range(disks)
    ]


# `InstanceCategory` spelling of the API changed to match the other vendors: hyphens
# are replaced by a space and the word after is capitalized (General-purpose ->
# General Purpose, Compute-optimized with GPU -> Compute Optimized with GPU), plus the
# HPC spelling.
_CATEGORY_SPELLING = {
    "High Performance Compute": "High Performance Computing",
}


def _category_spelling(category: str) -> str:
    if category in _CATEGORY_SPELLING:
        return _CATEGORY_SPELLING[category]
    return sub(r"-(\w)", lambda match: " " + match.group(1).upper(), category)


# Documented end of service dates of instance types, used as the retirement date
# of the PLANNED_FOR_RETIREMENT and RETIRED ones (the APIs return no dates). The
# retired families of the docs have no dates, and the 2023-10-30 end of sale of
# the s6, n4, mn4, xn4 and e4 families applies only to the China regions
# (https://www.alibabacloud.com/notice/ecs20230927), so these are not listed.
# https://www.alibabacloud.com/help/en/ecs/user-guide/retired-instance-types
# Rule format: (compiled regex on the instance type, retirement date).
_ALICLOUD_RETIREMENT_RULES = (
    # https://www.alibabacloud.com/en/notice/product_change_notification_of_termination_and_migration_of_some_gpu_cloud_server_specifications_6e0
    (
        recompile(
            r"^ecs\.(ga1|gn4|vgn5i|gn5t|ebmgi6s|sgn6ia|vgn6ia|sgn6i-vws|vgn6i|vgn6i-vws)\..*$"
        ),
        date(2026, 10, 1),
    ),
    # https://www.alibabacloud.com/en/notice/product_changeinstance_offline_announcement_for_ecsebmc48xlarge_and_ecsebmhfg52xlarge_6cc
    (recompile(r"^ecs\.(ebmc4\.8xlarge|ebmhfg5\.2xlarge)$"), date(2026, 9, 15)),
)

# The API returns no `InstanceCategory` for these retired families, so the category
# comes from the docs, written as the API does for the current families (`Shared` for
# the shared n4, mn4, e4 etc., `High Clock Speed` for the hfc/hfg/hfr families, and the
# category of the sn1ne / sn2ne). The old "Series I" families (t1, s1, s2, s3, m1, m2,
# c1, c2) and u0 are not categorized in the docs, so they are left empty.
# https://www.alibabacloud.com/help/en/ecs/user-guide/retired-instance-types
# https://www.alibabacloud.com/help/en/ecs/user-guide/shared-instance-families
_RETIRED_FAMILY_CATEGORY = {
    "ecs.sn1": "Compute Optimized",
    "ecs.sn2": "General Purpose",
    "ecs.c4": "High Clock Speed",
    "ecs.ce4": "High Clock Speed",
    "ecs.cm4": "High Clock Speed",
    "ecs.n1": "Shared",
    "ecs.n2": "Shared",
    "ecs.e3": "Shared",
}


def _instance_category(instance_type: dict) -> Optional[str]:
    """Family of an instance type: the `InstanceCategory` as returned by the API.

    E.g. General Purpose, Memory Optimized, Compute Optimized with GPU. Documented at
    <https://www.alibabacloud.com/help/en/ecs/developer-reference/api-ecs-2014-05-26-describeinstancetypes>.
    Only the spelling is unified with the other vendors (no hyphens, and High
    Performance Computing), see `_category_spelling`. A few retired families without
    category in the API use the one of the docs, see `_RETIRED_FAMILY_CATEGORY`.
    Returns None if missing, so no family is guessed.
    """
    if category := instance_type.get("InstanceCategory"):
        return _category_spelling(category)
    if category := _RETIRED_FAMILY_CATEGORY.get(
        instance_type.get("InstanceTypeFamily")
    ):
        return category
    _warn_unknown_category(instance_type.get("InstanceTypeId"))
    return None


def _gpu_memory_by_spec(instance_types: list[dict]) -> dict[str, float]:
    """Per-GPU memory (GiB) by `GPUSpec`, where all instance types reporting it agree.

    Some instance types miss `GPUMemorySize` (e.g. `ecs.gn7s` with NVIDIA A30),
    while others with the same GPU report it. Fractional GPUs have their own
    `GPUSpec` (e.g. "NVIDIA A10*1/2"), so they do not mix with whole GPUs.
    """
    sizes = defaultdict(set)
    for instance_type in instance_types:
        if instance_type.get("GPUMemorySize") and instance_type.get("GPUSpec"):
            sizes[instance_type["GPUSpec"]].add(float(instance_type["GPUMemorySize"]))
    return {spec: size.pop() for spec, size in sizes.items() if len(size) == 1}


def _determine_cpu_allocation_type(instance_type: dict) -> CpuAllocation:
    """Determine the CPU allocation type based on the instance type properties.

    Args:
        instance_type: The instance type dictionary.

    Returns:
        The CPU allocation type.
    """
    instance_category = instance_type.get("InstanceCategory", "")
    baseline_credit = instance_type.get("BaselineCredit", 0)
    if baseline_credit > 0:
        return CpuAllocation.BURSTABLE
    if instance_category == "Shared":
        return CpuAllocation.SHARED
    return CpuAllocation.DEDICATED


# ##############################################################################
# Manual data/mapping

locations = {
    # TODO unknown region ids returned by QuerySkuPriceListRequest:
    #  - ap-south-in73-a01 - India (Mumbai) Closed Down
    #  - ap-southeast-au49-a01 - no data found on this at all
    # -------- Mainland China --------
    "cn-qingdao": {
        "alias": ["cn-qingdao-cm5-a01"],
        "city": "Qingdao",
        "lat": 36.0671,
        "lon": 120.3826,
        "country_id": "CN",
        "founding_year": 2012,
    },
    "cn-beijing": {
        "alias": ["cn-beijing-btc-a01"],
        "city": "Beijing",
        "lat": 39.9042,
        "lon": 116.4074,
        "country_id": "CN",
        "founding_year": 2013,
    },
    "cn-zhangjiakou": {
        "alias": ["cn-zhangjiakou-na62-a01"],
        "city": "Zhangjiakou",
        "lat": 40.8244,
        "lon": 114.8875,
        "country_id": "CN",
        "founding_year": 2014,
    },
    "cn-huhehaote": {
        "alias": ["cn-huhehaote-nt12-a01"],
        "city": "Hohhot",
        "lat": 40.8426,
        "lon": 111.7490,
        "country_id": "CN",
        "founding_year": 2017,
    },
    "cn-wulanchabu": {
        "alias": ["cn-wulanchabu-na130-a01"],
        "city": "Ulanqab",
        "lat": 41.0350,
        "lon": 113.1343,
        "country_id": "CN",
        "founding_year": 2020,
    },
    "cn-hangzhou": {
        "alias": ["cn-hangzhou-dg-a01"],
        "city": "Hangzhou",
        "lat": 30.2741,
        "lon": 120.1551,
        "country_id": "CN",
        "founding_year": 2011,
    },
    "cn-hangzhou-acdr-ut-3": {
        "city": "Hangzhou",
        "lat": 30.2741,
        "lon": 120.1551,
        "country_id": "CN",
        "founding_year": 2026,
    },
    "cn-shanghai": {
        "alias": ["cn-shanghai-eu13-a01"],
        "city": "Shanghai",
        "lat": 31.2304,
        "lon": 121.4737,
        "country_id": "CN",
        "founding_year": 2015,
    },
    "cn-nanjing": {
        # local region and closing
        "alias": ["cn-nanjing-lnj1-a01"],
        "city": "Nanjing",
        "lat": 32.0603,
        "lon": 118.7969,
        "country_id": "CN",
        "founding_year": 2021,
    },
    "cn-shenzhen": {
        "alias": ["cn-shenzhen-st3-a01"],
        "city": "Shenzhen",
        "lat": 22.5431,
        "lon": 114.0579,
        "country_id": "CN",
        "founding_year": 2014,
    },
    "cn-heyuan": {
        "alias": ["cn-heyuan-sa127-a01"],
        "city": "Heyuan",
        "lat": 23.7405,
        "lon": 114.7003,
        "country_id": "CN",
        "founding_year": 2020,
    },
    "cn-guangzhou": {
        "alias": ["cn-guangzhou-so157-a01"],
        "city": "Guangzhou",
        "lat": 23.1291,
        "lon": 113.2644,
        "country_id": "CN",
        "founding_year": 2020,
    },
    "cn-fuzhou": {
        # local region and closing
        "city": "Fuzhou",
        "lat": 26.0745,
        "lon": 119.2965,
        "country_id": "CN",
        "founding_year": 2022,
    },
    "cn-wuhan-lr": {
        # local region
        "city": "Wuhan",
        "lat": 30.5928,
        "lon": 114.3055,
        "country_id": "CN",
        "founding_year": 2023,
    },
    "cn-chengdu": {
        "alias": ["cn-chengdu-wt97-a01"],
        "city": "Chengdu",
        "lat": 30.5728,
        "lon": 104.0668,
        "country_id": "CN",
        "founding_year": 2020,
    },
    "cn-zhongwei": {
        "city": "Zhongwei",
        "lat": 37.5000,
        "lon": 105.1929,
        "country_id": "CN",
        "founding_year": 2026,
    },
    # -------- Hong Kong --------
    "cn-hongkong": {
        "alias": ["cn-hongkong-am4-c04"],
        "city": "Hong Kong",
        "lat": 22.3193,
        "lon": 114.1694,
        "country_id": "HK",
        "founding_year": 2014,
    },
    # -------- Asia Pacific --------
    "ap-northeast-1": {
        "alias": ["ap-northeast-jp59-a01"],
        "city": "Tokyo",
        "lat": 35.6895,
        "lon": 139.6917,
        "country_id": "JP",
        "founding_year": 2016,
    },
    "ap-northeast-2": {
        "city": "Seoul",
        "lat": 37.5665,
        "lon": 126.9780,
        "country_id": "KR",
        "founding_year": 2022,
    },
    "ap-southeast-1": {
        "alias": ["ap-southeast-os30-a01"],
        "city": "Singapore",
        "lat": 1.3521,
        "lon": 103.8198,
        "country_id": "SG",
        "founding_year": 2015,
    },
    "ap-southeast-3": {
        "alias": ["ap-southeast-my88-a01"],
        "city": "Kuala Lumpur",
        "lat": 3.1390,
        "lon": 101.6869,
        "country_id": "MY",
        "founding_year": 2017,
    },
    "ap-southeast-6": {
        "city": "Manila",
        "lat": 14.5995,
        "lon": 120.9842,
        "country_id": "PH",
        "founding_year": 2021,
    },
    "ap-southeast-5": {
        "alias": ["ap-southeast-id35-a01"],
        "city": "Jakarta",
        "lat": 6.2088,
        "lon": 106.8456,
        "country_id": "ID",
        "founding_year": 2018,
    },
    "ap-southeast-7": {
        "city": "Bangkok",
        "lat": 13.7563,
        "lon": 100.5018,
        "country_id": "TH",
        "founding_year": 2022,
    },
    "ap-southeast-8": {
        "city": "Johor",
        "lat": 1.4927,
        "lon": 103.7414,
        "country_id": "MY",
        "founding_year": 2025,
    },
    # -------- United States --------
    "us-east-1": {
        "alias": ["us-east-us44-a01"],
        "city": "Virginia",
        "lat": 38.0293,
        "lon": -78.4767,
        "country_id": "US",
        "founding_year": 2015,
    },
    "us-west-1": {
        "alias": ["us-west-ot7-a01"],
        "city": "Silicon Valley",
        "lat": 37.3875,
        "lon": -122.0575,
        "country_id": "US",
        "founding_year": 2014,
    },
    # -------- North America --------
    "na-south-1": {
        "city": "Mexico City",
        "lat": 19.4326,
        "lon": -99.1332,
        "country_id": "MX",
        "founding_year": 2025,
    },
    # -------- South America --------
    "sa-east-1": {
        "city": "Sao Paulo",
        "lat": -23.5505,
        "lon": -46.6333,
        "country_id": "BR",
        "founding_year": 2026,
    },
    # -------- Europe --------
    "eu-west-1": {
        "alias": ["eu-west-1-gb33-a01"],
        "city": "London",
        "lat": 51.5074,
        "lon": -0.1278,
        "country_id": "GB",
        "founding_year": 2018,
    },
    "eu-west-2": {
        "city": "Paris",
        "lat": 48.8566,
        "lon": 2.3522,
        "country_id": "FR",
        "founding_year": 2026,
    },
    "eu-central-1": {
        "alias": ["eu-central-de46-a01"],
        "city": "Frankfurt",
        "lat": 50.1109,
        "lon": 8.6821,
        "country_id": "DE",
        "founding_year": 2016,
    },
    # -------- Middle East --------
    "me-east-1": {
        "alias": ["me-east-db47-a01"],
        "city": "Dubai",
        "lat": 25.2048,
        "lon": 55.2708,
        "country_id": "AE",
        "founding_year": 2016,
    },
    "me-central-1": {
        # partner region
        "city": "Riyadh",
        "lat": 24.7136,
        "lon": 46.6753,
        "country_id": "SA",
        "founding_year": 2022,
    },
}


# ##############################################################################
# Public methods to fetch data


def inventory_compliance_frameworks(vendor):
    """Manual list of compliance frameworks known for Alibaba Cloud.

    Resources: <https://www.alibabacloud.com/en/trust-center/compliance>
    """
    return map_compliance_frameworks_to_vendor(
        vendor.vendor_id, ["hipaa", "soc2t2", "iso27001"]
    )


def inventory_regions(vendor):
    """
    List all available Alibaba Cloud regions.

    Data sources:

    - <https://api.alibabacloud.com/document/Ecs/2014-05-26/DescribeRegions>
    - Foundation year collected from <https://www.alibabacloud.com/en/global-locations?_p_lc=1>
    - Aliases (old region names) collected from <https://help.aliyun.com/zh/user-center/product-overview/regional-name-change-announcement>
    """
    regions = _get_regions()

    items = []
    for region in regions:
        with sentry_capture_or_raise(vendor=vendor):
            location = locations[region.get("RegionId")]
            items.append(
                {
                    "vendor_id": vendor.vendor_id,
                    "region_id": region.get("RegionId"),
                    "name": region.get("LocalName"),
                    "api_reference": region.get("RegionId"),
                    "display_name": f"{location['city']} ({location['country_id']})",
                    "aliases": location.get("alias", []),
                    "country_id": location.get("country_id"),
                    "state": None,  # not available
                    "city": location.get("city"),
                    "address_line": None,  # not available
                    "zip_code": None,  # not available
                    "lon": location.get("lon"),
                    "lat": location.get("lat"),
                    "founding_year": location.get("founding_year"),
                    # "Clean electricity accounted for 56.0% of the total electricity consumption at Alibaba Cloud's self-built data centers"
                    # https://www.alibabagroup.com/en-US/esg?spm=a3c0i.28208492.4078276800.1.3ee123b78lagGT
                    "green_energy": None,
                }
            )
    return items


def inventory_zones(vendor):
    """List all availability zones."""
    vendor.progress_tracker.start_task(
        name="Scanning region(s) for zone(s)", total=len(vendor.regions)
    )
    clients = _ecs_clients(vendor)

    @cachier(hash_func=jsoned_hash, separate_files=True)
    def fetch_zones_for_region(region_id):
        """Worker function to fetch zones for a single region."""
        zone_items = []

        def on_error():
            region_to_set_inactive = get_region_by_id(region_id, vendor)
            if region_to_set_inactive:
                region_to_set_inactive.status = Status.INACTIVE
                vendor.log(
                    f"Marking region {region_id} as inactive due to error "
                    "while fetching availability zones.",
                    WARN,
                )

        with sentry_capture_or_raise(vendor=vendor, on_error=on_error):
            for zone in _get_zones(clients[region_id], region_id):
                zone_items.append(
                    {
                        "vendor_id": vendor.vendor_id,
                        "region_id": region_id,
                        "zone_id": zone.get("ZoneId"),
                        "name": zone.get("LocalName"),
                        "api_reference": zone.get("ZoneId"),
                        "display_name": zone.get("LocalName"),
                    }
                )
        vendor.progress_tracker.advance_task()
        return zone_items

    with ThreadPoolExecutor(max_workers=8) as executor:
        items = executor.map(
            fetch_zones_for_region, [r.region_id for r in vendor.regions]
        )
    items = list(chain.from_iterable(items))
    vendor.progress_tracker.hide_task()
    return items


def inventory_servers(vendor):
    """List all server types at Alibaba Cloud using the `DescribeInstanceTypes` API endpoint.

    Lifecycle (`DescribeAvailableResource` `StatusCategory`): WithStock and
    WithoutStock (out of stock, but replenished) -> ACTIVE,
    ClosedWithStock -> PLANNED_FOR_RETIREMENT, ClosedWithoutStock -> RETIRED;
    missing in availability response -> INACTIVE. The retirement date of the
    PLANNED_FOR_RETIREMENT and RETIRED ones is from `_ALICLOUD_RETIREMENT_RULES`.
    """
    instance_types = _get_instance_types()
    gpu_memory_by_spec = _gpu_memory_by_spec(instance_types)

    region_availability_info: dict[str, list[dict]] = _get_region_availability_info(
        vendor
    )
    disk_categories = _get_instance_type_disk_categories(
        vendor, region_availability_info
    )
    system_disk_categories = _get_instance_type_disk_categories(
        vendor, region_availability_info, "SystemDisk"
    )
    no_storage_ids: list[str] = []

    CPU_ARCH_MAP = {"X86": CpuArchitecture.X86_64, "ARM": CpuArchitecture.ARM64}
    STORAGE_CATEGORY_MAP = {
        "": None,
        "local_ssd_pro": StorageType.SSD,
        "local_hdd_pro": StorageType.HDD,
    }

    def drop_zero_value(x):
        return None if x == 0 else x

    items = []

    def _parse_network_fields(instance_type: dict) -> dict:
        network_fields = {
            "network_speed_baseline": drop_zero_value(
                instance_type.get("InstanceBandwidthRx", 0) / 1024 / 1000
            ),
            "network_speed_max": None,
            "network_storage_speed_baseline": None,
            "network_storage_speed_max": None,
        }
        if not instance_type.get("NetworkInfo", {}).get("BandwidthWeighting"):
            return network_fields
        weighting_infos = (
            instance_type.get("NetworkInfo", {})
            .get("BandwidthWeighting", {})
            .get("WeightingInfos", {})
            .get("WeightingInfo", [])
        )
        network_speeds = []
        network_storage_speeds = []
        for weighting_info in weighting_infos:
            if weighting_info.get("VpcBandwidth"):
                network_speeds.append(weighting_info.get("VpcBandwidth") / 1024 / 1000)
            if weighting_info.get("VpcBurstBandwidth"):
                network_speeds.append(
                    weighting_info.get("VpcBurstBandwidth") / 1024 / 1000
                )
            if weighting_info.get("EbsBandwidth"):
                network_storage_speeds.append(
                    round(
                        weighting_info.get("EbsBandwidth") * 8 / 1_000_000
                    )  # Bps -> Gbps
                )
            if weighting_info.get("EbsBurstBandwidth"):
                network_storage_speeds.append(
                    round(
                        weighting_info.get("EbsBurstBandwidth") * 8 / 1_000_000
                    )  # Bps -> Gbps
                )
        network_fields["network_speed_max"] = (
            max(network_speeds) if network_speeds else None
        )
        network_fields["network_storage_speed_baseline"] = (
            min(network_storage_speeds) if network_storage_speeds else None
        )
        network_fields["network_storage_speed_max"] = (
            max(network_storage_speeds) if network_storage_speeds else None
        )
        return network_fields

    for instance_type in instance_types:
        # e.g. ecs.g7, the instance family called series in our schema
        series = instance_type.get("InstanceTypeFamily")
        family = _instance_category(instance_type)
        vcpus = instance_type.get("CpuCoreCount")
        cpu_model = instance_type.get("PhysicalProcessorModel")
        memory_size_mb = int((instance_type.get("MemorySize") * 1024))
        memory_size_gb = (
            memory_size_mb // 1024
            if memory_size_mb >= 1024
            else round(memory_size_mb / 1024, 2)
        )
        storage_size = int(
            instance_type.get("LocalStorageAmount", 0)
            * instance_type.get("LocalStorageCapacity", 0)
            # convert GiB to GB
            * 1024**3
            / 1000**3
        )
        storage_type = STORAGE_CATEGORY_MAP[instance_type["LocalStorageCategory"]]
        # no speed without known local disks (the storages list stays empty)
        disk_speed = _local_disk_speed(instance_type) if storage_type else (None,) * 4
        read_iops, write_iops, read_mbps, write_mbps = disk_speed
        gpu_count = _standardize_gpu_count(
            instance_type["GPUSpec"], instance_type.get("GPUAmount", 0)
        )
        # GPUMemorySize contains total memory for fractional or single GPUs, but per-GPU memory for multiple GPUs
        gpu_memory_gib = instance_type.get("GPUMemorySize") or (
            gpu_memory_by_spec.get(instance_type["GPUSpec"]) if gpu_count else 0
        )
        if gpu_memory_gib is None:
            # unknown: leave it to the inspector instead of storing 0
            gpu_memory_per_gpu = gpu_memory_total = None
        else:
            gpu_memory_per_gpu = gpu_memory_gib * 1024  # GiB -> MiB
            gpu_memory_total = (
                gpu_count * gpu_memory_per_gpu if gpu_count >= 1 else gpu_memory_per_gpu
            )
        gpu_model = _standardize_gpu_model(instance_type["GPUSpec"])
        gpu_family = None
        gpu_manufacturer = None
        if gpu_model:
            # AliCloud uses some internal GPU model names in GPUSpec (e.g. G49/G49E, GPU H/H-e, L20N).
            # https://help.aliyun.com/zh/functioncompute/fc/support/some-gpu-card-types-do-not-provide-sla-commitment-statement
            if gpu_model.startswith("G49"):
                gpu_model = None
                gpu_family = "Ada Lovelace"
                gpu_manufacturer = "NVIDIA"
            # these instances maybe use Hopper GPUs, but we have no proof yet
            elif gpu_model.startswith("GPU H"):
                gpu_model = None
            elif gpu_model == "L20":
                gpu_family = "Ada Lovelace"
                gpu_manufacturer = "NVIDIA"
            # https://www.alibabacloud.com/help/en/ecs/user-guide/elastic-bare-metal-server-overview
            elif gpu_model == "L20N":
                gpu_model = None
                gpu_family = "Blackwell"
                gpu_manufacturer = "NVIDIA"
            # https://www.alibabacloud.com/help/en/ecs/user-guide/gpu-accelerated-compute-optimized-and-vgpu-accelerated-instance-families-1
            elif gpu_model == "vGPU8":
                gpu_model = None
                gpu_family = "Ada Lovelace"
                gpu_manufacturer = "NVIDIA"
            # the GPU architecture instead of the model
            elif gpu_model == "Lovelace":
                gpu_model = None
                gpu_family = "Ada Lovelace"
                gpu_manufacturer = "NVIDIA"
            # "Blackwell series: NVIDIA G59" in the above SLA statement
            elif gpu_model == "G59":
                gpu_family = "Blackwell"
                gpu_manufacturer = "NVIDIA"
        if gpu_count and not gpu_manufacturer:
            gpu_manufacturer = _gpu_manufacturer_of_family(family)
        description_parts = [
            f"{vcpus} vCPUs",
            f"{memory_size_gb} GiB RAM",
            f"{storage_size} GB {storage_type.value if storage_type else ''} storage",
            (
                f"{gpu_count}x{gpu_model}"
                + (f" {gpu_memory_gib:g} GiB VRAM" if gpu_memory_gib else "")
                if gpu_count and gpu_model
                else None
            ),
        ]
        server_id = instance_type.get("InstanceTypeId")
        # no answer from the API nor the docs: unknown (None), not "no compatible
        # storage" ([])
        # docs: the instance type wins over its series
        categories = (
            disk_categories.get(server_id)
            or _DOCS_DISK_CATEGORIES.get(server_id)
            or _DOCS_DISK_CATEGORIES.get(series)
        )
        if categories:
            compatible_storage_ids = _compatible_storage_ids(categories)
        else:
            compatible_storage_ids = None
            no_storage_ids.append(server_id)
        # boot disks: only from the API (the docs do not split system and data
        # disks), kept within the compatible ones
        system_categories = system_disk_categories.get(server_id)
        if system_categories and compatible_storage_ids is not None:
            bootable_storage_ids = [
                storage_id
                for storage_id in _compatible_storage_ids(system_categories)
                if storage_id in compatible_storage_ids
            ]
        else:
            bootable_storage_ids = None
        description = f"{series} family ({', '.join(filter(None, description_parts))})"
        status_categories = {
            category
            for region_id, zones in region_availability_info.items()
            for zone_info in zones
            if (
                category := _get_resource_status_category(
                    region_availability_info,
                    region_id,
                    zone_info.get("ZoneId"),
                    server_id,
                )
            )
        }
        status = server_status_from_availability_categories(
            status_categories,
            _ALICLOUD_STATUS_CATEGORY_TO_SERVER_LIFECYCLE,
        )

        items.append(
            {
                "vendor_id": vendor.vendor_id,
                "server_id": server_id,
                "name": server_id,
                "api_reference": server_id,
                # https://www.pulumi.com/registry/packages/alicloud/api-docs/ecs/instance/
                "api_reference_object": {"instance_type": server_id},
                "display_name": server_id,
                "description": description,
                "family": family,
                "series": series,
                "vcpus": vcpus,
                # ECS Bare Metal (ebm) and the Super Computing Cluster (scc) families,
                # which are built on ECS Bare Metal Instances, run without a hypervisor:
                # https://www.alibabacloud.com/help/en/ecs/user-guide/elastic-bare-metal-server-overview
                # https://www.alibabacloud.com/help/en/ecs/user-guide/overview-40
                # others run on the KVM-based X-Dragon hypervisor (reported as KVM by lscpu)
                "hypervisor": (
                    Hypervisor.BARE_METAL
                    if server_id.startswith(("ecs.ebm", "ecs.scc"))
                    else Hypervisor.KVM
                ),
                "cpu_allocation": _determine_cpu_allocation_type(instance_type),
                "cpu_speed": drop_zero_value(instance_type.get("CpuSpeedFrequency")),
                "cpu_architecture": CPU_ARCH_MAP[instance_type.get("CpuArchitecture")],
                "cpu_manufacturer": _extract_manufacturer(cpu_model),
                "cpu_family": _extract_family(cpu_model),
                "cpu_model": _standardize_cpu_model(cpu_model),
                "cpu_flags": [],
                "cpus": [],
                "memory_amount": memory_size_mb,
                "memory_generation": None,
                "memory_speed": None,
                "memory_ecc": None,
                "accelerator_count": gpu_count,
                "accelerator_memory_min": gpu_memory_per_gpu,
                "accelerator_memory_total": gpu_memory_total,
                "accelerator_type": _accelerator_type(gpu_model, gpu_count),
                # TODO fill in from GPUSpec? or just let the inspector fill it in?
                "accelerator_manufacturer": gpu_manufacturer,
                "accelerator_family": gpu_family,
                "accelerator_model": gpu_model,
                "accelerators": [],
                "storage_size": storage_size,
                "storage_type": storage_type,
                "storages": _local_disks(instance_type, storage_type, disk_speed),
                "storage_read_iops_max": read_iops,
                "storage_write_iops_max": write_iops,
                "storage_read_throughput_max": read_mbps,
                "storage_write_throughput_max": write_mbps,
                "compatible_storage_ids": compatible_storage_ids,
                "bootable_storage_ids": bootable_storage_ids,
                # TODO: have to implement manual mapping here too, no detailed
                # network info available for every instance type in API response
                **_parse_network_fields(instance_type),
                "inbound_traffic": 0,
                "outbound_traffic": 0,
                "ipv4": 0,
                "status": status,
                "retirement_date": (
                    retirement_date_from_rules(server_id, _ALICLOUD_RETIREMENT_RULES)
                    if status in (Status.PLANNED_FOR_RETIREMENT, Status.RETIRED)
                    else None
                ),
            }
        )

    if no_storage_ids:
        vendor.log(
            f"No known block storage for {len(no_storage_ids)} instance types "
            f"(e.g. {', '.join(no_storage_ids[:5])}), leaving compatible storage unknown.",
            level=WARN,
        )
    return items


def inventory_server_prices(vendor):
    """Fetch server pricing and regional availability using the `QuerySkuPriceListRequest` API endpoint.

    Alternative approach could be looking at <https://g.alicdn.com/aliyun/ecs-price-info-intl/2.0.375/price/download/instancePrice.json>.
    """
    skus = _get_server_sku_prices(vendor)

    items = []
    unsupported_regions = set()
    region_availability_info: dict[str, list[dict]] = _get_region_availability_info(
        vendor
    )

    for sku in skus:
        sku_region_id = sku["SkuFactorMap"]["vm_region_no"]
        region = get_region_by_id(sku_region_id, vendor)
        if not region:
            unsupported_regions.add(sku_region_id)
            continue
        for zone in region.zones:
            server_id = sku.get("SkuFactorMap", {}).get("instance_type")
            category = _get_resource_status_category(
                region_availability_info,
                region.region_id,
                zone.zone_id,
                server_id,
            )
            mapped = _ALICLOUD_STATUS_CATEGORY_TO_SERVER_STATUS.get(
                category or "", Status.INACTIVE
            )
            status = Status.ACTIVE if mapped.is_orderable else Status.INACTIVE

            items.append(
                {
                    "vendor_id": vendor.vendor_id,
                    "region_id": region.region_id,
                    "zone_id": zone.zone_id,
                    "server_id": server_id,
                    "operating_system": sku.get("SkuFactorMap").get("vm_os_kind"),
                    "allocation": Allocation.ONDEMAND,
                    "unit": PriceUnit.HOUR,
                    "price": float(sku.get("CskuPriceList")[0].get("Price")),
                    "price_upfront": 0,
                    "price_tiered": [],
                    "currency": sku.get("CskuPriceList")[0].get("Currency"),
                    "status": status,
                }
            )
    for unsupported_region in unsupported_regions:
        vendor.log(f"Found non-supported region: {unsupported_region}", level=WARN)
    overall = Counter()
    status_by_region: dict[str, Counter] = defaultdict(Counter)
    for item in items:
        status = item["status"]
        status_by_region[item["region_id"]][status] += 1
        overall[status] += 1
    for region_id in sorted(status_by_region):
        counts = status_by_region[region_id]
        vendor.log(
            f"{region_id}: Found {counts[Status.ACTIVE]} ACTIVE and "
            f"{counts[Status.INACTIVE]} INACTIVE on-demand server prices",
            level=INFO,
        )
    vendor.log(
        f"OVERALL: Found {overall[Status.ACTIVE]} ACTIVE and "
        f"{overall[Status.INACTIVE]} INACTIVE on-demand server prices",
        level=INFO,
    )
    return items


def inventory_server_prices_spot(vendor):
    """Fetch spot instance pricing by time-based sampling of on-demand instances per region.

    Each region worker fetches spot prices for a random sample of instances within sample_time,
    adapting to different response times, parallelized across regions.
    """
    sample_time = 120  # seconds

    ecs_clients: dict[str, EcsClient] = _ecs_clients(vendor)

    ondemand_instances = defaultdict(list)
    for server_price in vendor.server_prices:
        if (
            server_price.allocation == Allocation.ONDEMAND
            and server_price.status == Status.ACTIVE
        ):
            ondemand_instances[server_price.region_id].append(
                (server_price.zone_id, server_price.server_id)
            )

    if not ondemand_instances:
        logger.error("No active ondemand instances found")
        return []

    for region_id in ondemand_instances:
        shuffle(ondemand_instances[region_id])

    def fetch_spot_instance_price(
        region_id: str, zone_instance_list: list[tuple[str, str]], client: EcsClient
    ):
        spot_instances = []
        start_time = time()

        for zone_id, instance_type in zone_instance_list:
            try:
                # Check if time limit exceeded
                elapsed = time() - start_time
                if elapsed >= sample_time:
                    break

                price_response_body: DescribePriceResponseBody = _get_instance_price(
                    region_id=region_id,
                    zone_id=zone_id,
                    instance_type=instance_type,
                    client=client,
                    spot_strategy="SpotAsPriceGo",
                )

                if not price_response_body:
                    continue

                if not next(
                    (
                        r
                        for r in price_response_body.price_info.rules.rule
                        if r.description == "Preemptible Instance discount"
                    ),
                    None,
                ):
                    continue

                trade_price = next(
                    (
                        p.trade_price
                        for p in price_response_body.price_info.price.detail_infos.detail_info
                        if p.resource == "instanceType"
                    ),
                    None,
                )

                if not trade_price:
                    continue

                spot_instances.append(
                    {
                        "vendor_id": vendor.vendor_id,
                        "region_id": region_id,
                        "zone_id": zone_id,
                        "server_id": instance_type,
                        "operating_system": "linux",
                        "allocation": Allocation.SPOT,
                        "unit": PriceUnit.HOUR,
                        "price": float(trade_price),
                        "price_upfront": 0,
                        "price_tiered": [],
                        "currency": price_response_body.price_info.price.currency,
                        "status": Status.ACTIVE,
                    }
                )
            except AttributeError:
                continue
            except Exception as e:
                logger.error(
                    f"Failed to get spot price for {instance_type} in {region_id}/{zone_id}: {e}"
                )
                continue
            finally:
                vendor.progress_tracker.advance_task()

        if not spot_instances:
            logger.info(f"No spot prices found in region {region_id}")

        return spot_instances

    vendor.progress_tracker.start_task(
        name=f"Fetching spot instance prices for {sample_time} second(s)",
        total=sum(len(zil) for zil in ondemand_instances.values()),
    )

    with ThreadPoolExecutor(max_workers=len(ondemand_instances)) as executor:
        items = executor.map(
            lambda args: fetch_spot_instance_price(*args),
            [
                (region_id, zone_instance_list, ecs_clients[region_id])
                for region_id, zone_instance_list in ondemand_instances.items()
            ],
        )
    items = list(chain.from_iterable(items))

    vendor.progress_tracker.hide_task()

    vendor.set_table_rows_active(
        ServerPrice,
        ServerPrice.allocation == Allocation.SPOT,
        ServerPrice.observed_at >= datetime.now() - timedelta(days=30),
    )

    return items


def inventory_storages(vendor):
    """List all block storage offerings.

    Data sources:

    - <https://www.alibabacloud.com/help/en/ecs/user-guide/essds>
    - <https://www.alibabacloud.com/help/en/ecs/user-guide/essd-autopl-disks>
    - <https://www.alibabacloud.com/help/en/ecs/developer-reference/api-ecs-2014-05-26-createdisk>
    - <https://www.alibabacloud.com/help/en/ecs/user-guide/block-storage-performance>

    Capacity ranges are specified in GiB in the Alibaba Cloud documentation and are
    converted to GB here. Throughput values are in MB/s as per the documentation.

    Storage IDs are the `DiskCategory` values of the ECS API, except for ESSDs:
    the API has a single `cloud_essd` category with a separate `PerformanceLevel`
    (`PL0` to `PL3`), which are listed here as four storages, so e.g.
    `cloud_essd-pl1` means `DiskCategory=cloud_essd` and `PerformanceLevel=PL1`
    when creating a disk.
    """
    disk_info = [
        # NOTE there's only a single `cloud_essd` ID at Alibaba Cloud,
        # but we suffix with the performance level (PL0, PL1, PL2, PL3)
        # to differentiate them as these are products with very different characteristics
        {
            "name": "cloud_essd-pl0",
            "min_size": 1,
            "max_size": 65536,
            "max_iops": 10000,
            "max_tp": 180,
            "info": "Enterprise SSD with performance level 0 (API: DiskCategory cloud_essd, PerformanceLevel PL0).",
        },
        {
            "name": "cloud_essd-pl1",
            "min_size": 20,
            "max_size": 65536,
            "max_iops": 50000,
            "max_tp": 350,
            "info": "Enterprise SSD with performance level 1 (API: DiskCategory cloud_essd, PerformanceLevel PL1).",
        },
        {
            "name": "cloud_essd-pl2",
            "min_size": 461,
            "max_size": 65536,
            "max_iops": 100000,
            "max_tp": 750,
            "info": "Enterprise SSD with performance level 2 (API: DiskCategory cloud_essd, PerformanceLevel PL2).",
        },
        {
            "name": "cloud_essd-pl3",
            "min_size": 1261,
            "max_size": 65536,
            "max_iops": 1000000,
            "max_tp": 4000,
            "info": "Enterprise SSD with performance level 3 (API: DiskCategory cloud_essd, PerformanceLevel PL3).",
        },
        # ESSD AutoPL: capacity 1 to 65,536 GiB, baseline "same baseline performance
        # as a PL1 ESSD" (max 50,000 IOPS, 350 MB/s); provisioned performance and
        # bursts (up to 1,000,000 IOPS, 4,096 MB/s) are billed extra, not modelled
        # https://www.alibabacloud.com/help/en/ecs/user-guide/essd-autopl-disks
        {
            "name": "cloud_auto",
            "min_size": 1,
            "max_size": 65536,
            "max_iops": 50000,
            "max_tp": 350,
            "info": (
                "ESSD AutoPL disk, baseline performance of a PL1 ESSD; provisioned "
                "performance and bursts (up to 1,000,000 IOPS and 4,096 MB/s) are "
                "billed extra and not included in the price."
            ),
        },
        # ESSD Entry: 10 to 32,768 GiB, 6,000 IOPS, 150 MB/s; "can be attached only
        # to universal instance families (U instances) and the e, economy instance
        # family"
        # https://www.alibabacloud.com/help/en/ecs/user-guide/block-storage-performance
        # https://www.alibabacloud.com/help/en/ecs/user-guide/elastic-block-storage-devices
        {
            "name": "cloud_essd_entry",
            "min_size": 10,
            "max_size": 32768,
            "max_iops": 6000,
            "max_tp": 150,
            "info": "ESSD Entry disk, for the universal (u) and economy (e) families.",
        },
        {
            "name": "cloud_ssd",
            "min_size": 20,
            "max_size": 32768,
            "max_iops": 25000,
            "max_tp": 300,
            "info": "Standard SSD.",
        },
        {
            "name": "cloud_efficiency",
            "min_size": 20,
            "max_size": 32768,
            "max_iops": 5000,
            "max_tp": 140,
            "info": "Ultra Disk, older generation.",
        },
        {
            "name": "cloud",
            "min_size": 5,
            "max_size": 2000,
            "max_iops": 300,
            "max_tp": 40,
            "info": "Lowest cost HDD.",
        },
    ]

    items = []
    for disk in disk_info:
        items.append(
            {
                "storage_id": disk.get("name"),
                "vendor_id": vendor.vendor_id,
                "name": disk.get("name"),
                "description": disk.get("info"),
                "storage_type": (
                    StorageType.HDD if disk.get("name") == "cloud" else StorageType.SSD
                ),
                "max_iops": disk.get("max_iops"),
                "max_throughput": disk.get("max_tp"),
                "min_size": round(disk["min_size"] * _GIB_TO_GB),
                "max_size": round(disk["max_size"] * _GIB_TO_GB),
            }
        )
    return items


# Disk categories without a `QuerySkuPriceList` price (only cloud, cloud_efficiency,
# cloud_essd and cloud_ssd are listed there), priced with `DescribePrice` instead,
# one disk of this size (GiB) per region. The price is linear in size (checked on
# 40, 200 and 1000 GB, 2026-11-25), and the same call gives the QuerySkuPriceList
# prices for cloud_essd PL1 and cloud_ssd.
_DESCRIBE_PRICE_DISK_CATEGORIES = ["cloud_auto", "cloud_essd_entry"]
_DESCRIBE_PRICE_DISK_SIZE = 100
# DescribePrice error codes of disks not sold in a region (seen 2026-11-25)
_NOT_SOLD_PRICE_ERRORS = {"PriceNotFound", "RegionUnauthorized", "RegionDiscontinued"}


def inventory_storage_prices(vendor):
    """Fetch storage prices using the `QuerySkuPriceList` API endpoint.

    Disk categories missing there are priced with `DescribePrice`, see
    `_DESCRIBE_PRICE_DISK_CATEGORIES`.
    """
    skus = _get_storage_sku_prices(vendor)

    items = []
    unsupported_regions = set()
    for sku in skus:
        storage_id = sku["SkuFactorMap"]["datadisk_category"]
        pl = sku["SkuFactorMap"]["datadisk_performance_level"]
        if storage_id in ["cloud", "cloud_ssd", "cloud_efficiency"]:
            # no diff in performance levels, pick one
            if pl != "PL1":
                continue
        else:
            # keep the 4 performance levels
            if pl not in ["PL0", "PL1", "PL2", "PL3"]:
                continue
            storage_id = storage_id + "-" + pl.lower()
        region_id = sku["SkuFactorMap"]["vm_region_no"]
        region = get_region_by_id(region_id, vendor)
        if not region:
            unsupported_regions.add(region_id)
            continue
        storage_price = float(sku["CskuPriceList"][0]["Price"])
        price_type = sku["CskuPriceList"][0]["PriceType"]
        if price_type == "hourPrice":
            storage_price = storage_price * _HOURS_PER_MONTH
        # per GiB despite the "USD/GB" unit (the docs list disk prices per GiB, as
        # the sizes): per GB, as the sizes in inventory_storages
        storage_price = storage_price / _GIB_TO_GB
        items.append(
            {
                "vendor_id": vendor.vendor_id,
                "region_id": region.region_id,
                "storage_id": storage_id,
                "unit": PriceUnit.GB_MONTH,
                "price": storage_price,
                "currency": sku["CskuPriceList"][0]["Currency"],
            }
        )
    for unsupported_region in unsupported_regions:
        vendor.log(f"Found non-supported region: {unsupported_region}", level=WARN)

    # DescribePrice for the categories QuerySkuPriceList does not list
    ecs_clients: dict[str, EcsClient] = _ecs_clients(vendor)
    pairs = [
        (region_id, category)
        for region_id in ecs_clients
        for category in _DESCRIBE_PRICE_DISK_CATEGORIES
    ]

    # None (no price) is not cached by cachier, so it is retried on the next run
    @cachier(hash_func=jsoned_hash, separate_files=True)
    def fetch_price(region_id: str, category: str) -> Optional[dict]:
        """Pay-as-you-go price of a disk category per GB and month in a region."""
        request = DescribePriceRequest(
            region_id=region_id,
            resource_type="disk",
            price_unit="Hour",
            data_disk=[
                DescribePriceRequestDataDisk(
                    category=category, size=_DESCRIBE_PRICE_DISK_SIZE
                )
            ],
        )
        try:
            response = _call_with_retry(
                lambda: ecs_clients[region_id].describe_price_with_options(
                    request, RuntimeOptions()
                )
            )
        except TeaException as e:
            if e.code in _NOT_SOLD_PRICE_ERRORS:
                logger.debug(f"No {category} price in {region_id}: {e.code}")
            else:
                logger.warning(
                    f"Failed to get the {category} price in {region_id}: {e}"
                )
            return None
        price_info = response.body.price_info
        price = price_info.price if price_info else None
        if price is None or price.original_price is None:
            logger.warning(
                f"No price in the {category} DescribePrice answer of {region_id}"
            )
            return None
        return {
            # the size is in GiB: per GB, as the sizes in inventory_storages
            "price": price.original_price
            / _DESCRIBE_PRICE_DISK_SIZE
            * _HOURS_PER_MONTH
            / _GIB_TO_GB,
            "currency": price.currency,
        }

    missing = []
    with ThreadPoolExecutor(max_workers=8) as executor:
        for (region_id, category), price in zip(
            pairs, executor.map(lambda p: fetch_price(*p), pairs)
        ):
            if price is None:
                missing.append(f"{category} in {region_id}")
                continue
            items.append(
                {
                    "vendor_id": vendor.vendor_id,
                    "region_id": region_id,
                    "storage_id": category,
                    "unit": PriceUnit.GB_MONTH,
                    "price": price["price"],
                    "currency": price["currency"],
                }
            )
    if missing:
        vendor.log(
            f"No storage price for {len(missing)} region and disk pairs "
            f"(e.g. {', '.join(missing[:5])}).",
            level=INFO,
        )
    return items


def inventory_traffic_prices(vendor):
    """Collect inbound and outbound traffic prices of Alibaba Cloud regions.

    Inbound is free as per <https://www.alibabacloud.com/help/en/ecs/public-bandwidth>.
    Outbound traffic pricing collected from the `QuerySkuPriceListRequest` API endpoint.

    Account level tiering information can be found at <https://www.alibabacloud.com/help/en/cdt/internet-data-transfers/#4a98c9ee8eemn>.
    """
    items = []
    skus = _get_traffic_sku_prices(vendor)
    unsupported_regions = set()
    for sku in skus:
        region_id = sku["SkuFactorMap"]["vm_region_no"]
        region = get_region_by_id(region_id, vendor)
        if not region:
            unsupported_regions.add(region_id)
            continue
        price = next(p for p in sku["CskuPriceList"] if float(p["Price"]) > 0)
        items.append(
            {
                "vendor_id": vendor.vendor_id,
                "region_id": region.region_id,
                "price": float(price["Price"]),
                "price_tiered": [],
                "currency": price["Currency"],
                "unit": PriceUnit.GB_MONTH,
                "direction": TrafficDirection.OUT,
            }
        )
        # incoming traffic is free
        items.append(
            {
                "vendor_id": vendor.vendor_id,
                "region_id": region.region_id,
                "price": 0,
                "price_tiered": [],
                "currency": price["Currency"],
                "unit": PriceUnit.GB_MONTH,
                "direction": TrafficDirection.IN,
            }
        )
    for unsupported_region in unsupported_regions:
        vendor.log(f"Found non-supported region: {unsupported_region}", level=WARN)
    return items


def inventory_ipv4_prices(vendor):
    """Static IPv4 pricing of Alibaba Cloud regions.

    Static (not Elastic) IP addresses are free, you only pay for bandwidth or traffic
    as per <https://www.alibabacloud.com/help/en/ecs/user-guide/public-ip-address?spm=a2c63.p38356.0.i1#52c0fa8bbcee6>.
    """
    items = []
    for region in vendor.regions:
        items.append(
            {
                "vendor_id": vendor.vendor_id,
                "region_id": region.region_id,
                "price": 0,
                "currency": "USD",
                "unit": PriceUnit.MONTH,
            }
        )
    return items


# TODO: Implement database collectors


def inventory_databases(vendor):
    return []


def inventory_database_prices(vendor):
    return []


def inventory_database_storages(vendor):
    return []


def inventory_database_storage_prices(vendor):
    return []
