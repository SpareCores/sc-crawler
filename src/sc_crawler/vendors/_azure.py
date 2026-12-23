"""Inventory of Microsoft Azure via its APIs: servers, storages, traffic, IPv4 addresses and managed PostgreSQL (Flexible Server), with their prices."""

import logging
from collections import defaultdict
from datetime import UTC, date, datetime
from functools import cache
from os import environ
from re import IGNORECASE
from re import compile as recompile
from time import sleep
from types import SimpleNamespace
from typing import List, Optional

from azure.core.exceptions import HttpResponseError
from azure.identity import DefaultAzureCredential
from azure.mgmt.compute import ComputeManagementClient
from azure.mgmt.postgresqlflexibleservers import PostgreSQLManagementClient
from azure.mgmt.resource.resources import ResourceManagementClient
from azure.mgmt.resource.subscriptions import SubscriptionClient
from cachier import cachier
from requests import Session as request_session

from ..logger import logger
from ..lookup import map_compliance_frameworks_to_vendor
from ..sentry import sentry_capture_or_raise
from ..table_fields import (
    DISK_SPEED_FIELDS,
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
    Disk,
    Hypervisor,
    PriceTier,
    PriceUnit,
    Status,
    StorageType,
    TrafficDirection,
)
from ..tables import Vendor
from ..utils import (
    _GIB_TO_GB,
    _HOURS_PER_MONTH,
    list_search,
    scmodels_to_dict,
)
from ..vendor_helpers import (
    RetirementRule,
    bootable_storage_ids,
    preprocess_servers,
    retirement_date_from_rules,
    split_disk_speed,
    status_from_retirement_date,
)

credential = DefaultAzureCredential()


# ##############################################################################
# Cached Azure client wrappers


@cache
def _subscription_client() -> SubscriptionClient:
    return SubscriptionClient(credential)


@cache
def _subscription_id() -> str:
    """Get Subscription ID.

    Read from the `AZURE_SUBSCRIPTION_ID` environment variable,
    otherwise use first subcription found in the account.
    """
    return environ.get(
        "AZURE_SUBSCRIPTION_ID",
        default=next(_subscription_client().subscriptions.list()).subscription_id,
    )


@cache
def _resource_client() -> ResourceManagementClient:
    return ResourceManagementClient(credential, _subscription_id())


@cache
def _compute_client() -> ComputeManagementClient:
    return ComputeManagementClient(credential, _subscription_id())


@cachier()
def _regions() -> List[dict]:
    # example Subscriptions - List Locations response:
    # {
    #     'value': [
    #         {
    #             'id': '/subscriptions/00000000-0000-0000-0000-000000000000/locations/eastus',
    #             'name': 'eastus',
    #             'type': 'Region',
    #             'displayName': 'East US',
    #             'regionalDisplayName': '(US) East US',
    #             'metadata': {
    #                 'regionType': 'Physical',
    #                 'regionCategory': 'Recommended',
    #                 'geography': 'United States',
    #                 'geographyGroup': 'US',
    #                 'longitude': '-79.8164',
    #                 'latitude': '37.3719',
    #                 'physicalLocation': 'Virginia',
    #                 'pairedRegion': [
    #                     {
    #                         'name': 'westus',
    #                         'id': '/subscriptions/00000000-0000-0000-0000-000000000000/locations/westus'
    #                     }
    #                 ]
    #             },
    #             'availabilityZoneMappings': [
    #                 {
    #                     'logicalZone': '1',
    #                     'physicalZone': 'eastus-az2'
    #                 },
    #                 {
    #                     'logicalZone': '2',
    #                     'physicalZone': 'eastus-az3'
    #                 },
    #                 {
    #                     'logicalZone': '3',
    #                     'physicalZone': 'eastus-az1'
    #                 }
    #             ]
    #         },
    #         # ...
    #     ]
    # }
    locations = []
    for location in _subscription_client().subscriptions.list_locations(
        _subscription_id()
    ):
        locations.append(location.as_dict())
    return locations


@cachier()
def _resources(namespace: str) -> List[dict]:
    # example Providers - Get response:
    # {
    #     'id': '/subscriptions/00000000-0000-0000-0000-000000000000/providers/Microsoft.Compute',
    #     'namespace': 'Microsoft.Compute',
    #     'authorizations': [
    #         {
    #             'applicationId': '45164d96-544d-4a64-a1ca-3fb4bbb6eb18',
    #             'roleDefinitionId': '2206ff6f-2860-49b8-9b29-f54b9bc675ed'
    #         },
    #         # ...
    #     ],
    #     'resourceTypes': [
    #         {
    #             'resourceType': 'virtualMachines',
    #             'locations': [
    #                 'East US',
    #                 'East US 2',
    #                 'West US',
    #                 # ...
    #             ],
    #             'apiVersions': [
    #                 '2026-04-01',
    #                 '2026-03-01',
    #                 '2025-11-01',
    #                 # ...
    #             ],
    #             'defaultApiVersion': '2023-09-01',
    #             'apiProfiles': [
    #                 {
    #                     'profileVersion': '2017-03-09-profile',
    #                     'apiVersion': '2016-03-30'
    #                 },
    #                 {
    #                     'profileVersion': '2018-03-01-hybrid',
    #                     'apiVersion': '2017-03-30'
    #                 },
    #                 {
    #                     'profileVersion': '2018-06-01-profile',
    #                     'apiVersion': '2017-12-01'
    #                 },
    #                 {
    #                     'profileVersion': '2019-03-01-hybrid',
    #                     'apiVersion': '2017-12-01'
    #                 },
    #                 {
    #                     'profileVersion': '2020-09-01-hybrid',
    #                     'apiVersion': '2020-06-01'
    #                 }
    #             ],
    #             'zoneMappings': [
    #                 {
    #                     'location': 'Australia East',
    #                     'zones': [
    #                         '3',
    #                         '1',
    #                         '2'
    #                     ]
    #                 },
    #                 # ...
    #             ],
    #             'capabilities': 'CrossResourceGroupResourceMove, CrossSubscriptionResourceMove, SystemAssignedResourceIdentity, SupportsTags, SupportsLocation'
    #         },
    #         # ...
    #     ],
    #     'registrationState': 'Registered',
    #     'registrationPolicy': 'RegistrationRequired'
    # }
    resources = []
    for resource in _resource_client().providers.get(namespace).resource_types:
        resources.append(resource.as_dict())
    return resources


@cachier()
def _compute_resources() -> List[dict]:
    # example Resource Skus - List response:
    # {
    #     'value': [
    #         {
    #             'resourceType': 'virtualMachines',
    #             'name': 'Standard_E80is_v4',
    #             'tier': 'Standard',
    #             'size': 'E80is_v4',
    #             'family': 'standardXEISv4Family',
    #             'locations': ['WestUS3'],
    #             'locationInfo': [
    #                 {
    #                     'location': 'WestUS3',
    #                     'zones': ['3', '1', '2'],
    #                     'zoneDetails': [
    #                         {
    #                             'Name': ['3', '1', '2'],
    #                             'capabilities': [
    #                                 {'name': 'UltraSSDAvailable', 'value': 'True'}
    #                             ]
    #                         }
    #                     ]
    #                 }
    #             ],
    #             'capabilities': [
    #                 {'name': 'MaxResourceVolumeMB', 'value': '0'},
    #                 {'name': 'OSVhdSizeMB', 'value': '1047552'},
    #                 {'name': 'vCPUs', 'value': '80'},
    #                 {'name': 'MemoryPreservingMaintenanceSupported', 'value': 'True'},
    #                 {'name': 'HyperVGenerations', 'value': 'V1,V2'},
    #                 {'name': 'MemoryGB', 'value': '504'},
    #                 {'name': 'MaxDataDiskCount', 'value': '64'},
    #                 {'name': 'CpuArchitectureType', 'value': 'x64'},
    #                 {'name': 'LowPriorityCapable', 'value': 'True'},
    #                 {'name': 'PremiumIO', 'value': 'True'},
    #                 {'name': 'VMDeploymentTypes', 'value': 'IaaS,PaaS'},
    #                 {'name': 'vCPUsConstraintsAllowed', 'value': '1, 2, 4, 6, 8, 10, 12, 15, 16, 18, 20, 24, 28, 30, 32, 36, 40, 44, 45, 48, 60, 64, 72, 80'},
    #                 {'name': 'vCPUsAvailable', 'value': '80'},
    #                 {'name': 'vCPUsPerCore', 'value': '2'},
    #                 {'name': 'CombinedTempDiskAndCachedIOPS', 'value': '2000000'},
    #                 {'name': 'CombinedTempDiskAndCachedReadBytesPerSecond', 'value': '4194304000'},
    #                 {'name': 'CombinedTempDiskAndCachedWriteBytesPerSecond', 'value': '4194304000'},
    #                 {'name': 'CachedDiskBytes', 'value': '1717986918400'},
    #                 {'name': 'UncachedDiskIOPS', 'value': '80000'},
    #                 {'name': 'UncachedDiskBytesPerSecond', 'value': '1500000000'},
    #                 {'name': 'EphemeralOSDiskSupported', 'value': 'False'},
    #                 {'name': 'EncryptionAtHostSupported', 'value': 'True'},
    #                 {'name': 'CapacityReservationSupported', 'value': 'False'},
    #                 {'name': 'AcceleratedNetworkingEnabled', 'value': 'True'},
    #                 {'name': 'RdmaEnabled', 'value': 'False'},
    #                 {'name': 'MaxNetworkInterfaces', 'value': '8'}
    #             ],
    #             'restrictions': [
    #                 {
    #                     'type': 'Location',
    #                     'values': ['WestUS3'],
    #                     'restrictionInfo': {'locations': ['WestUS3']},
    #                     'reasonCode': 'NotAvailableForSubscription'
    #                 },
    #                 {
    #                     'type': 'Zone',
    #                     'values': ['WestUS3'],
    #                     'restrictionInfo': {
    #                         'locations': ['WestUS3'],
    #                         'zones': ['3', '1']
    #                     },
    #                     'reasonCode': 'NotAvailableForSubscription'
    #                 }
    #             ]
    #         },
    #         # ...
    #     ]
    # }
    resources = []
    for resource in _compute_client().resource_skus.list():
        resources.append(resource.as_dict())
    return resources


@cachier()
def _servers() -> List[dict]:
    servers = [
        s for s in _compute_resources() if s["resourceType"] == "virtualMachines"
    ]
    # dedupe same servers in different regions
    servers = {s["name"]: s for s in servers}
    servers = list(servers.values())
    return servers


@cache
def _server_locations() -> dict[str, set[str]]:
    """Lowercase locations where each VM size is offered, from the Compute resource SKUs.

    The subscription-specific `restrictions` are ignored on purpose.
    """
    locations = defaultdict(set)
    for resource in _compute_resources():
        if resource["resourceType"] == "virtualMachines":
            locations[resource["name"]].update(
                location.lower() for location in resource["locations"]
            )
    return dict(locations)


@cache
def _prices(url_params: Optional[str] = None) -> List[dict]:
    ratelimit_reached = 0
    session = request_session()
    data = []
    next_url = "https://prices.azure.com/api/retail/prices"
    if url_params:
        next_url += "?" + url_params
    while next_url:
        response = session.get(next_url)
        # handle rate limiting
        headers = response.headers
        remaining = headers.get("x-ms-ratelimit-remaining-retailPrices-requests", 0)
        if response.status_code == 429 or int(remaining) == 0:
            ratelimit_reached += 1
            if ratelimit_reached > 5:
                raise HttpResponseError(
                    "Retail Prices API rate limit reached 5 times, giving up."
                )
            logger.info("Retail Prices API rate limit reached, sleep for 60 seconds.")
            sleep(60 + 5)
        # go to next page
        elif response.status_code == 200:
            json = response.json()
            next_url = json.get("NextPageLink")
            data += json["Items"]
        else:
            raise HttpResponseError(response.content)
    return data


def _get_server_retail_prices() -> List[dict]:
    """Fetch server prices using the Azure Retail Prices API."""

    # example Azure Retail Prices response:
    # {
    #     'BillingCurrency': 'USD',
    #     'CustomerEntityId': 'Default',
    #     'CustomerEntityType': 'Retail',
    #     'Items': [
    #         {
    #             'currencyCode': 'USD',
    #             'tierMinimumUnits': 0.0,
    #             'retailPrice': 0.547888,
    #             'unitPrice': 0.547888,
    #             'armRegionName': 'southindia',
    #             'location': 'IN South',
    #             'effectiveStartDate': '2026-09-01T00:00:00Z',
    #             'effectiveEndDate': '2026-09-30T23:59:00Z',
    #             'meterId': '000009d0-057f-5f2b-b7e9-9e26add324a8',
    #             'meterName': 'D14/DS14 Spot',
    #             'productId': 'DZH318Z0BPVW',
    #             'skuId': 'DZH318Z0BPVW/00QZ',
    #             'productName': 'Virtual Machines D Series Windows',
    #             'skuName': 'D14 Spot',
    #             'serviceName': 'Virtual Machines',
    #             'serviceId': 'DZH313Z7MMC8',
    #             'serviceFamily': 'Compute',
    #             'unitOfMeasure': '1 Hour',
    #             'type': 'Consumption',
    #             'isPrimaryMeterRegion': True,
    #             'armSkuName': 'Standard_D14'
    #         },
    #         # ...
    #     ],
    #     'NextPageLink': 'https://prices.azure.com:443/api/retail/prices?$filter=serviceName%20eq%20%27Virtual%20Machines%27%20and%20priceType%20eq%20%27Consumption%27&$skip=1000',
    #     'Count': 1000
    # }
    return _prices(
        "$filter=serviceName eq 'Virtual Machines' and priceType eq 'Consumption'"
    )


def _get_storage_retail_prices() -> List[dict]:
    """Fetch storage prices using the Azure Retail Prices API."""

    # example Azure Retail Prices response:
    # {
    #     'BillingCurrency': 'USD',
    #     'CustomerEntityId': 'Default',
    #     'CustomerEntityType': 'Retail',
    #     'Items': [
    #         {
    #             'currencyCode': 'USD',
    #             'tierMinimumUnits': 0.0,
    #             'retailPrice': 0.0,
    #             'unitPrice': 0.0,
    #             'armRegionName': 'westus2',
    #             'location': 'US West 2',
    #             'effectiveStartDate': '2018-03-01T00:00:00Z',
    #             'meterId': 'b377a40a-afdd-4b7c-9ec8-af53e2b0c314',
    #             'meterName': 'Archive Data Write',
    #             'productId': 'DZH318Z0BNZJ',
    #             'skuId': 'DZH318Z0BNZJ/0044',
    #             'productName': 'Blob Storage',
    #             'skuName': 'Archive GRS',
    #             'serviceName': 'Storage',
    #             'serviceId': 'DZH317F1HKN0',
    #             'serviceFamily': 'Storage',
    #             'unitOfMeasure': '1 GB',
    #             'type': 'Consumption',
    #             'isPrimaryMeterRegion': False,
    #             'armSkuName': ''
    #         },
    #         # ...
    #     ],
    #     'NextPageLink': 'https://prices.azure.com:443/api/retail/prices?$filter=serviceName%20eq%20%27Storage%27&$skip=1000',
    #     'Count': 1000
    # }
    return _prices("$filter=serviceName eq 'Storage'")


def _get_inbound_traffic_retail_prices() -> List[dict]:
    """Fetch inbound traffic prices using the Azure Retail Prices API."""

    # example Azure Retail Prices response:
    # {
    #     'BillingCurrency': 'USD',
    #     'CustomerEntityId': 'Default',
    #     'CustomerEntityType': 'Retail',
    #     'Items': [
    #         {
    #             'currencyCode': 'USD',
    #             'tierMinimumUnits': 0.0,
    #             'retailPrice': 0.0,
    #             'unitPrice': 0.0,
    #             'armRegionName': 'norwaywest',
    #             'location': 'NO West',
    #             'effectiveStartDate': '2015-07-01T00:00:00Z',
    #             'meterId': '32c3ebec-1646-49e3-8127-2cafbd3a04d8',
    #             'meterName': 'Standard Data Transfer In',
    #             'productId': 'DZH318Z0BNVX',
    #             'skuId': 'DZH318Z0BNVX/002J',
    #             'productName': 'Rtn Preference: MGN',
    #             'skuName': 'Standard',
    #             'serviceName': 'Bandwidth',
    #             'serviceId': 'DZH318FHKQ5W',
    #             'serviceFamily': 'Networking',
    #             'unitOfMeasure': '1 GB',
    #             'type': 'Consumption',
    #             'isPrimaryMeterRegion': False,
    #             'armSkuName': ''
    #         },
    #         # ...
    #     ],
    #     'NextPageLink': None,
    #     'Count': 84
    # }
    return _prices(
        "$filter=serviceFamily eq 'Networking' and meterName eq 'Standard Data Transfer In'"
    )


def _get_outbound_traffic_retail_prices() -> List[dict]:
    """Fetch outbound traffic prices using the Azure Retail Prices API."""

    # example Azure Retail Prices response:
    # {
    #     'BillingCurrency': 'USD',
    #     'CustomerEntityId': 'Default',
    #     'CustomerEntityType': 'Retail',
    #     'Items': [
    #         {
    #             'currencyCode': 'USD',
    #             'tierMinimumUnits': 0.0,
    #             'retailPrice': 0.0,
    #             'unitPrice': 0.0,
    #             'armRegionName': 'switzerlandnorth',
    #             'location': 'CH North',
    #             'effectiveStartDate': '2022-03-01T00:00:00Z',
    #             'meterId': '6bd64e8e-5cb9-49d3-893d-800c9b28dca3',
    #             'meterName': 'Standard Data Transfer Out',
    #             'productId': 'DZH318Z0C8ZQ',
    #             'skuId': 'DZH318Z0C8ZQ/001F',
    #             'productName': 'Bandwidth - Routing Preference: Internet',
    #             'skuName': 'Standard',
    #             'serviceName': 'Bandwidth',
    #             'serviceId': 'DZH318FHKQ5W',
    #             'serviceFamily': 'Networking',
    #             'unitOfMeasure': '1 GB',
    #             'type': 'Consumption',
    #             'isPrimaryMeterRegion': False,
    #             'armSkuName': ''
    #         },
    #         # ...
    #     ],
    #     'NextPageLink': None,
    #     'Count': 315
    # }
    return _prices(
        "$filter=serviceFamily eq 'Networking' and "
        "meterName eq 'Standard Data Transfer Out' and "
        "productName eq 'Bandwidth - Routing Preference: Internet'"
    )


def _get_ipv4_retail_prices() -> List[dict]:
    """Fetch public IPv4 address prices using the Azure Retail Prices API."""

    # example Azure Retail Prices response:
    # {
    #     'BillingCurrency': 'USD',
    #     'CustomerEntityId': 'Default',
    #     'CustomerEntityType': 'Retail',
    #     'Items': [
    #         {
    #             'currencyCode': 'USD',
    #             'tierMinimumUnits': 0.0,
    #             'retailPrice': 0.004,
    #             'unitPrice': 0.004,
    #             'armRegionName': 'francecentral',
    #             'location': 'FR Central',
    #             'effectiveStartDate': '2014-12-01T00:00:00Z',
    #             'meterId': 'f114cb19-ea64-40b5-bcd7-aee474b62853',
    #             'meterName': 'Basic IPv4 Dynamic Public IP',
    #             'productId': 'DZH318Z0BNXN',
    #             'skuId': 'DZH318Z0BNXN/001N',
    #             'productName': 'IP Addresses',
    #             'skuName': 'Basic',
    #             'serviceName': 'Virtual Network',
    #             'serviceId': 'DZH314HC0WV9',
    #             'serviceFamily': 'Networking',
    #             'unitOfMeasure': '1 Hour',
    #             'type': 'Consumption',
    #             'isPrimaryMeterRegion': False,
    #             'armSkuName': ''
    #         },
    #         # ...
    #     ],
    #     'NextPageLink': None,
    #     'Count': 69
    # }
    return _prices(
        "$filter=serviceFamily eq 'Networking' and "
        "meterName eq 'Basic IPv4 Dynamic Public IP' and "
        "type eq 'Consumption'"
    )


# ##############################################################################
# Internal helpers


SERVER_FEATURES = {
    # a = AMD-based processor
    # b = Block Storage performance
    # d = diskful (that is, a local temp disk is present)
    # i = isolated size
    # l = low memory; a lower amount of memory than the memory intensive size
    # m = memory intensive; the most amount of memory in a particular size
    # p = ARM Cpu
    # t = tiny memory; the smallest amount of memory in a particular size
    # s = Premium Storage capable, including possible use of Ultra SSD
    "a": "AMD processor",
    "p": "ARM processor",
    "b": "Block Storage performance",
    "d": "Local Disk",
    "i": "Isolated",
    "l": "Low Memory",
    "m": "Memory Intensive",
    "n": "Network Optimized",
    "t": "Tiny Memory",
    "s": "Premium Storage capable",
    # not part of the official docs, searched at random places
    "r": "RDMA capable",
    "e": "Memory Optimized",  # Standard_DC2es_v5
    "x": "Unmatched Memory Capacity",  # TODO confirm
    "o": "o",  # TODO no information on this flag, e.g. Standard_L12aos_v4
}
"""Map lowercase chars from the server name to features."""

ARCHITECTURE_MAPPING = {
    "x64": CpuArchitecture.X86_64,
    "Arm64": CpuArchitecture.ARM64,
}

# The managed disk price meters (e.g. "P10 LRS Disk") with the disk SKU and the disk
# size in GiB are derived from the disk resource SKUs, see `_storage_meter_mapping`.
#
# The following meter categories are intentionally **not** mapped:
#
# - ``* Disk Mount`` — the extra monthly fee charged per VM when a disk is attached to
#   more than one VM simultaneously (Azure Shared Disks feature).  This is an access/
#   attach charge, not a storage-capacity charge.
# - ``Confidential Compute Encryption * Provisioned Capacity`` — surcharge for
#   customer-managed key (CMK) encryption on confidential VMs.
# - ``LRS/ZRS Burst Enablement`` — monthly fee to permanently enable burst IOPS on
#   Premium SSD disks.
# - ``* Disk - Free`` / ``SAP Special *`` — zero-price promotional entries.
# - ``Instant Access Snapshots`` — snapshot restore-access fee.
# - Standard HDD ZRS is not offered as per-disk pricing (only as per-GiB/month).

STORAGE_PRICE_UNIT_MAPPING: dict[str, float | None] = {
    "1/Month": None,  # per whole disk — handled separately via _storage_meter_mapping
    "1 GiB/Month": 1 / _GIB_TO_GB,
    "1 GB/Month": 1.0,
    "1 GiB/Hour": _HOURS_PER_MONTH / _GIB_TO_GB,
    "1 GB/Hour": _HOURS_PER_MONTH,
}
"""Storage capacity units → multiplier to convert the raw API price to $/GB/month."""

# VM size series lifecycle. Previous-gen without a retirement date stays ACTIVE
# (Ev4/Esv4, Eav4/Easv4, Edv4/Edsv4, Preview DC).
# https://learn.microsoft.com/en-us/azure/virtual-machines/sizes/lifecycle/retirements-and-capacity-restrictions
# https://learn.microsoft.com/en-us/azure/virtual-machines/sizes/lifecycle/end-of-life-sizes-list
# https://learn.microsoft.com/en-us/azure/virtual-machines/sizes/lifecycle/previous-gen-sizes-list
# https://learn.microsoft.com/en-us/azure/virtual-machines/sizes/lifecycle/retirement/av1-series-retirement
# https://learn.microsoft.com/en-us/azure/virtual-machines/sizes/lifecycle/retirement/n-series-migration
# https://learn.microsoft.com/en-us/azure/virtual-machines/sizes/lifecycle/retirement/ncv3-retirement
# https://learn.microsoft.com/en-us/azure/virtual-machines/sizes/lifecycle/retirement/dcsv2-series-retirement
# https://learn.microsoft.com/en-us/azure/virtual-machines/sizes/retirement/dcsv3-series-retirement
# https://learn.microsoft.com/en-us/azure/virtual-machines/sizes/lifecycle/retirement/dcccv5-series-retirement
# https://learn.microsoft.com/en-us/azure/virtual-machines/sizes/lifecycle/retirement/ecccv5-series-retirement
# https://learn.microsoft.com/en-us/azure/virtual-machines/sizes/lifecycle/retirement/d-ds-dv2-dsv2-ls-series-migration-guide
# https://learn.microsoft.com/en-us/azure/virtual-machines/sizes/lifecycle/retirement/nvv3-series-retirement
# https://learn.microsoft.com/en-us/azure/virtual-machines/sizes/lifecycle/retirement/nvv4-retirement
# https://learn.microsoft.com/en-us/azure/virtual-machines/sizes/lifecycle/retirement/np-series-retirement
# https://learn.microsoft.com/en-us/azure/virtual-machines/sizes/lifecycle/retirement/hc-series-retirement
# https://learn.microsoft.com/en-us/azure/virtual-machines/sizes/lifecycle/retirement/hbv2-series-retirement
# https://learn.microsoft.com/en-us/azure/virtual-machines/sizes/lifecycle/retirement/msv2-mdsv2-retirement
# Fallback of the retirement dates of the API (`_vm_retirement_dates`), for the sizes
# without date there.
# Rule format: RetirementRule(compiled regex on the size name, retirement date).
_AZURE_RETIREMENT_RULES = (
    RetirementRule(recompile(r"^A\d+$", IGNORECASE), date(2024, 8, 31)),  # noqa: E501  # Av1-series (Basic/Standard)
    RetirementRule(recompile(r"^NC\d+r?$", IGNORECASE), date(2023, 8, 31)),  # noqa: E501  # NC v1-series
    RetirementRule(recompile(r"^NC\d+r?s_v2$", IGNORECASE), date(2023, 8, 31)),  # noqa: E501  # NCv2-series
    RetirementRule(recompile(r"^ND\d+r?s?$", IGNORECASE), date(2023, 8, 31)),  # noqa: E501  # ND v1-series
    RetirementRule(recompile(r"^DC\d+s?_v2$", IGNORECASE), date(2026, 6, 30)),  # noqa: E501  # DCsv2-series
    RetirementRule(recompile(r"^DC\d+d?s_v3$", IGNORECASE), date(2029, 10, 31)),  # noqa: E501  # DCsv3/DCdsv3-series
    RetirementRule(recompile(r"^DC\d+a[d]?s_cc_v5$", IGNORECASE), date(2026, 9, 1)),  # noqa: E501  # DCas/DCads_cc_v5
    RetirementRule(recompile(r"^EC\d+a[d]?s_cc_v5$", IGNORECASE), date(2026, 9, 1)),  # noqa: E501  # ECas/ECads_cc_v5
    # NCv3-series
    RetirementRule(
        recompile(r"^NC(?:6s|12s|24s|24rs)_v3$", IGNORECASE), date(2025, 9, 30)
    ),
    RetirementRule(recompile(r"^D\d+(-\d+)?$", IGNORECASE), date(2028, 5, 1)),  # noqa: E501  # D-series
    RetirementRule(recompile(r"^DS\d+(-\d+)?$", IGNORECASE), date(2028, 5, 1)),  # noqa: E501  # Ds-series
    RetirementRule(recompile(r"^D\d+(-\d+)?_v2$", IGNORECASE), date(2028, 5, 1)),  # noqa: E501  # Dv2-series (incl. memory D11-D15)
    RetirementRule(recompile(r"^DS\d+(-\d+)?_v2$", IGNORECASE), date(2028, 5, 1)),  # noqa: E501  # Dsv2-series (incl. memory DS11-DS15)
    RetirementRule(recompile(r"^L\d+s$", IGNORECASE), date(2028, 5, 1)),  # Ls-series
    RetirementRule(recompile(r"^A\d+_v2$", IGNORECASE), date(2028, 11, 15)),  # noqa: E501  # Av2-series
    RetirementRule(recompile(r"^A\d+m_v2$", IGNORECASE), date(2028, 11, 15)),  # noqa: E501  # Amv2-series
    RetirementRule(recompile(r"^B\d+[a-z]*$", IGNORECASE), date(2028, 11, 15)),  # noqa: E501  # Bv1-series, not Bv2
    RetirementRule(recompile(r"^F\d+$", IGNORECASE), date(2028, 11, 15)),  # F-series
    RetirementRule(recompile(r"^F\d+s$", IGNORECASE), date(2028, 11, 15)),  # Fs-series
    RetirementRule(recompile(r"^F\d+s_v2$", IGNORECASE), date(2028, 11, 15)),  # noqa: E501  # Fsv2-series
    RetirementRule(recompile(r"^G\d+$", IGNORECASE), date(2028, 11, 15)),  # G-series
    RetirementRule(recompile(r"^GS\d+(-\d+)?$", IGNORECASE), date(2028, 11, 15)),  # noqa: E501  # Gs-series
    RetirementRule(recompile(r"^L\d+s_v2$", IGNORECASE), date(2028, 11, 15)),  # noqa: E501  # Lsv2-series
    # Dv3/Dsv3/Ev3/Esv3-series
    RetirementRule(
        recompile(r"^[DE]\d+(-\d+)?i?s?_v3$", IGNORECASE), date(2029, 11, 15)
    ),
    RetirementRule(recompile(r"^NV\d+s_v3$", IGNORECASE), date(2026, 9, 30)),  # noqa: E501  # NVv3-series (M60), not NCasT4_v3
    RetirementRule(recompile(r"^NV\d+a[h]?s_v4$", IGNORECASE), date(2026, 9, 30)),  # noqa: E501  # NVv4-series
    RetirementRule(recompile(r"^NP\d+s$", IGNORECASE), date(2027, 5, 31)),  # NP-series
    RetirementRule(recompile(r"^HC44(-\d+)?rs$", IGNORECASE), date(2027, 5, 31)),  # noqa: E501  # HC-series
    RetirementRule(recompile(r"^HB120(-\d+)?rs_v2$", IGNORECASE), date(2027, 5, 31)),  # noqa: E501  # HBv2-series
    RetirementRule(recompile(r"^M192i(?:dm?|m)?s_v2$", IGNORECASE), date(2027, 3, 31)),  # noqa: E501  # Msv2/Mdsv2 isolated
)


@cache
def _vm_retirement_dates() -> dict[str, date]:
    """Retirement date of the VM sizes from the Compute resource SKUs.

    Read from the `RetirementDateUtc` capability (`MM/DD/YYYY`). The `9999-01-01`
    placeholder, meaning no retirement date, is skipped, as are the sizes without date.

    Sizes without an announced retirement can have a date as well, so the dates are
    kept only if the `LifecycleState` capability is `End of Life` in all locations
    where it is set (not `Current` or `Extended`):
    <https://learn.microsoft.com/en-us/azure/virtual-machines/sizes/lifecycle/lifecycle-overview>
    """
    dates = {}
    states = defaultdict(set)
    for resource in _compute_resources():
        if resource["resourceType"] != "virtualMachines":
            continue
        size = resource["name"]
        capabilities = {
            capability["name"]: capability["value"]
            for capability in resource.get("capabilities") or []
        }
        if capabilities.get("LifecycleState"):
            states[size].add(capabilities["LifecycleState"])
        try:
            retired_on = datetime.strptime(
                capabilities.get("RetirementDateUtc"), "%m/%d/%Y"
            ).date()
        except (TypeError, ValueError):
            continue
        if retired_on.year < 9999:
            dates[size] = retired_on
    return {
        size: retired_on
        for size, retired_on in dates.items()
        if states[size] <= {"End of Life"}
    }


def _azure_sku_retirement_date(sku_name: str) -> date | None:
    """Retirement date of an Azure VM size, or `None` if not retiring.

    The retirement date of the API (see `_vm_retirement_dates`) is used if there is one,
    the `_AZURE_RETIREMENT_RULES` of the docs are the fallback for the other sizes.
    """
    api_retired_on = _vm_retirement_dates().get(sku_name)
    if api_retired_on:
        return api_retired_on
    size = sku_name.removeprefix("Standard_").removeprefix("Basic_")
    return retirement_date_from_rules(size, _AZURE_RETIREMENT_RULES)


# GPU sizes by series: (size regex, model, GPU memory in GiB, GPUs by vCPUs).
# GPU counts not listed come from the Resource SKUs API (`GPUs` capability),
# which reports partial GPUs as 1 and misses some series (e.g. GB200, V710).
# https://learn.microsoft.com/en-us/azure/virtual-machines/sizes/gpu-accelerated/nc-family
# https://learn.microsoft.com/en-us/azure/virtual-machines/sizes/gpu-accelerated/nd-family
# https://learn.microsoft.com/en-us/azure/virtual-machines/sizes/gpu-accelerated/ng-family
# https://learn.microsoft.com/en-us/azure/virtual-machines/sizes/gpu-accelerated/nv-family
_AZURE_GPU_SERIES = (
    (r"^NC\d+as_T4_v3$", "T4", 16, None),
    (r"^NC\d+r?s_v3$", "V100", 16, None),
    (r"^NC\d+ads_A10_v4$", "A10", 24, None),
    (r"^NC\d+ads_A100_v4$", "A100", 80, None),
    (r"^NCC?\d+adi?s_H100_v5$", "H100", 94, None),
    (
        r"^NC\d+l?ds_xl_RTXPRO6000BSE_v6$",
        "RTX PRO 6000",
        96,
        {24: 1 / 4, 36: 1 / 4, 72: 1 / 2, 144: 1, 288: 2},
    ),
    (r"^ND40rs_v2$", "V100", 32, None),
    (r"^ND96asr_v4$", "A100", 40, None),
    (r"^ND96amsr_A100_v4$", "A100", 80, None),
    (r"^ND96isr?_H100_v5$", "H100", 80, {96: 8}),
    (r"^ND96isr?_H200_v5$", "H200", 141, {96: 8}),
    (r"^ND96isr?_MI300X_v5$", "MI300X", 192, {96: 8}),
    (r"^ND128isr_NDR_GB200_v6$", "GB200", 192, {128: 4}),
    (r"^ND128isr_GB300_v6$", "GB300", 288, {128: 4}),
    (r"^NG\d+adm?s_V620_v1$", "V620", 32, {8: 1 / 4, 16: 1 / 2, 32: 1}),
    (r"^NV\d+s_v[23]$", "M60", 8, None),
    (r"^NV\d+as_v4$", "MI25", 16, {4: 1 / 8, 8: 1 / 4, 16: 1 / 2, 32: 1}),
    (
        r"^NV\d+adm?s_A10_v5$",
        "A10",
        24,
        {6: 1 / 6, 12: 1 / 3, 18: 1 / 2, 36: 1, 72: 2},
    ),
    (
        r"^NV\d+adm?s_V710_v5$",
        "V710",
        24,
        {4: 1 / 6, 8: 1 / 3, 12: 1 / 2, 24: 1, 28: 1},
    ),
    # FPGAs (reported as GPUs by the API):
    # https://learn.microsoft.com/en-us/azure/virtual-machines/sizes/retirement/np-series-retirement
    (r"^NP\d+s$", "Alveo U250", 64, None),
)
_AZURE_GPU_SERIES = tuple(
    (recompile(pattern), model, memory, counts)
    for pattern, model, memory, counts in _AZURE_GPU_SERIES
)


def _gpu_spec(name: str, api_gpus: str | None) -> tuple[float, str | None, int | None]:
    """GPU count, model and memory (MiB per full GPU) of a VM size."""
    size = name.removeprefix("Standard_")
    for pattern, model, memory, counts in _AZURE_GPU_SERIES:
        if pattern.match(size):
            vcpus = int(recompile(r"^[A-Z]+(\d+)").match(size)[1])
            gpus = (counts or {}).get(vcpus) or float(api_gpus or 0)
            return gpus, model, memory * 1024
    if size.startswith(("NC", "ND", "NG", "NV")):
        return float(api_gpus or 0), None, None
    return 0, None, None


# NVMe speed of sizes without NvmeMax* capabilities in the Resource SKUs API,
# as (read IOPS, write IOPS, read MB/s, write MB/s), per vCPU count or for all sizes.
# A single figure without read/write split is stored as read.
# L-series: one IOPS and one throughput (MBps = 10^6 bytes/s) figure:
# https://learn.microsoft.com/en-us/azure/virtual-machines/sizes/storage-optimized/lsv2-series
# https://learn.microsoft.com/en-us/azure/virtual-machines/sizes/storage-optimized/lsv3-series
# https://learn.microsoft.com/en-us/azure/virtual-machines/sizes/storage-optimized/lasv3-series
# HPC: NVMe disks in a striped array, "Temporary storage" in the series overviews:
# https://learn.microsoft.com/en-us/azure/virtual-machines/hbv3-series-overview
# https://learn.microsoft.com/en-us/azure/virtual-machines/hbv4-series-overview
# https://learn.microsoft.com/en-us/azure/virtual-machines/hx-series-overview
_AZURE_NVME_SPEED_SERIES = (
    (
        r"^L\d+a?s_v[23]$",
        {
            8: (400_000, None, 2_000, None),
            16: (800_000, None, 4_000, None),
            32: (1_500_000, None, 8_000, None),
            48: (2_200_000, None, 14_000, None),
            64: (2_900_000, None, 16_000, None),
            80: (3_800_000, None, 20_000, None),
        },
    ),
    (r"^HB120(-\d+)?rs_v3$", (186_000, 201_000, 7_000, 3_000)),
    (r"^HB176(-\d+)?rs_v4$", (186_000, 201_000, 12_000, 7_000)),
    (r"^HX176(-\d+)?rs$", (186_000, 201_000, 12_000, 7_000)),
)
_AZURE_NVME_SPEED_SERIES = tuple(
    (recompile(pattern), speeds) for pattern, speeds in _AZURE_NVME_SPEED_SERIES
)


_VCPUS_IN_SIZE = recompile(r"^[A-Z]+(\d+)")


def _nvme_speed(name: str) -> tuple:
    """Documented NVMe (read IOPS, write IOPS, read MB/s, write MB/s) of a VM size."""
    size = name.removeprefix("Standard_")
    for pattern, speeds in _AZURE_NVME_SPEED_SERIES:
        if pattern.match(size):
            if isinstance(speeds, dict):
                vcpus = int(_VCPUS_IN_SIZE.match(size)[1])
                return speeds.get(vcpus, (None, None, None, None))
            return speeds
    return (None, None, None, None)


def _parse_server_name(name):
    """Extract information from the server name/size.

    References:

    - <https://learn.microsoft.com/en-us/azure/virtual-machines/vm-naming-conventions>
    - <https://learn.microsoft.com/en-us/azure/virtual-machines/sizes/overview>
    """

    # NOTE this is a best effort to fill in the database with initial data until inspector runs
    # and it comes with already known undocumented bugs, such as E64-16s_v3 reporting 64 vCPUs instead of 16
    name_pattern = recompile(
        # there is a constant prefix (Standard_), and there used to be Basic_
        # servers as well, but the latter were deprecated in Aug 2024
        r"((?P<prefix>[A-Za-z]+)_)"
        # first ALLCAPS chars are the family name (we don't care about the subfamily for now)
        # TODO recently some server (sub)families include digits as well, e.g. E16 or M128
        r"(?P<family>[A-Z]+)"
        r"(?P<vcpus>[0-9]+)"
        r"(-(?P<constrained_vcpus>\d+))?"
        r"(?P<features>[a-z]*)"
        # spacers are odd .. not only accelerators, but e.g. `Standard_M416s_8_v2`
        r"(_(?P<spacers>[_A-Za-z0-9]*?))?"
        r"(?:v(?P<version>\d+))?"
        r"(_(?P<suffix>([A-Za-z0-9]*)))?$"
    )
    name_match = name_pattern.match(name)
    if not name_match:
        raise ValueError(f"Server name '{name}' does not match the expected format.")
    data = name_match.groupdict()

    # a = AMD-based processor
    # b = Block Storage performance
    # d = diskful (that is, a local temp disk is present)
    # i = isolated size
    # l = low memory; a lower amount of memory than the memory intensive size
    # m = memory intensive; the most amount of memory in a particular size
    # p = ARM Cpu
    # t = tiny memory; the smallest amount of memory in a particular size
    # s = Premium Storage capable, including possible use of Ultra SSD
    features = [char for char in data["features"]] if data["features"] else []

    return (data["family"], features)


# VM size family categories by the leading letters of the size names.
# https://learn.microsoft.com/en-us/azure/virtual-machines/sizes/overview
_VM_FAMILY_CATEGORIES = {
    "General Purpose": (
        # DS is the previous generation D family with Premium Storage support
        # https://learn.microsoft.com/en-us/azure/virtual-machines/sizes/lifecycle/previous-gen-sizes-list
        "A B D DC DS"
    ),
    "Compute Optimized": "F FX",
    "Memory Optimized": (
        "E EC M "
        # previous generation, listed as memory optimized
        # https://learn.microsoft.com/en-us/azure/virtual-machines/sizes/lifecycle/previous-gen-sizes-list
        "G GS"
    ),
    "Storage Optimized": "L",
    "GPU Accelerated": "NC NCC ND NG NV",
    "FPGA Accelerated": (
        "NP "
        # Azure ML FPGA VM with Intel Arria 10 FPGAs. The size overview does not list
        # it, so the class comes from these (retired) Microsoft pages
        # https://learn.microsoft.com/en-us/azure/machine-learning/how-to-deploy-fpga-web-service?view=azureml-api-1
        # https://learn.microsoft.com/en-us/python/api/azureml-core/azureml.core.compute.aks.akscompute
        "PB"
    ),
    "High Performance Computing": (
        "HB HC HX "
        # retired in 2022, described as HPC virtual machines (H8 ... H16mr)
        # https://learn.microsoft.com/en-us/previous-versions/azure/virtual-machines/articles/virtual-machines/h-series-retirement
        "H"
    ),
}
_VM_FAMILY_TO_CATEGORY = {
    family: category
    for category, families in _VM_FAMILY_CATEGORIES.items()
    for family in families.split()
}
# D11-D15 and DS11-DS15 (and their v2 versions) are memory optimized sizes,
# unlike the rest of the D family
# https://learn.microsoft.com/en-us/azure/virtual-machines/sizes/memory-optimized/dv2-dsv2-series-memory
_MEMORY_OPTIMIZED_D_SIZES = recompile(r"^DS?1[1-5](-\d+)?(_v2)?$")


def _vm_family_category(server_name: str) -> Optional[str]:
    """Look up the family category (e.g. General Purpose) of a VM size.

    Returns None for families not listed above, so new families are not mislabeled.
    """
    size = recompile(r"^(?:Standard|Basic)_").sub("", server_name)
    if _MEMORY_OPTIMIZED_D_SIZES.match(size):
        return "Memory Optimized"
    # A8-A11 were compute intensive sizes, but there is no Microsoft documentation
    # listing them anywhere else than the A family, which is general purpose
    letters = recompile(r"^[A-Z]+").match(size)
    return _VM_FAMILY_TO_CATEGORY.get(letters.group(0)) if letters else None


# Managed disk types that cannot be OS disks ("Usable as OS Disk?" No), all others can:
# "Ultra Disks can't be used as an OS disk", same for Premium SSD v2
# https://learn.microsoft.com/en-us/azure/virtual-machines/disks-types
_NOT_BOOTABLE_STORAGE_IDS = {"PremiumV2_LRS", "UltraSSD_LRS"}

# Requirement of a VM size for each managed disk type. Standard HDD and Standard SSD
# have no VM size restriction in the docs (the NVMe FAQ lists them as usable with NVMe
# sizes). Premium SSD and Premium SSD v2 need a premium storage capable size
# (`PremiumIO`): the deploy guide attaches Premium SSD v2 to a VM size "that supports
# Premium Storage". Ultra Disk needs a size with `UltraSSDAvailable` in a region or zone.
# https://learn.microsoft.com/en-us/azure/virtual-machines/disks-types
# https://learn.microsoft.com/en-us/azure/virtual-machines/disks-enable-ultra-ssd
# https://learn.microsoft.com/en-us/azure/virtual-machines/disks-deploy-premium-v2
# https://learn.microsoft.com/en-us/azure/virtual-machines/enable-nvme-remote-faqs
_DISK_VM_REQUIREMENTS = {
    "Standard_LRS": None,
    "StandardSSD_LRS": None,
    "StandardSSD_ZRS": None,
    "PremiumV2_LRS": "premium",
    "Premium_LRS": "premium",
    "Premium_ZRS": "premium",
    # Ultra Disk is available on the premium storage capable sizes
    "UltraSSD_LRS": "ultra",
}


@cache
def _disk_sku_names() -> list[str]:
    """Names of the managed disk types, from the disk resource SKUs."""
    return sorted(
        {r["name"] for r in _compute_resources() if r["resourceType"] == "disks"}
    )


@cache
def _ultra_disk_vm_sizes() -> frozenset[str]:
    """VM sizes that support Ultra disks in at least one region or zone.

    Read from the `UltraSSDAvailable` capability of the resource SKUs, set on the size or
    on its zones, over all regions.
    """

    def available(capabilities) -> bool:
        return any(
            c["name"] == "UltraSSDAvailable" and c["value"] == "True"
            for c in capabilities or []
        )

    sizes = set()
    for resource in _compute_resources():
        if resource["resourceType"] != "virtualMachines":
            continue
        if available(resource.get("capabilities")) or any(
            available(zone.get("capabilities"))
            for location in resource.get("locationInfo") or []
            for zone in location.get("zoneDetails") or []
        ):
            sizes.add(resource["name"])
    return frozenset(sizes)


@cache
def _warn_unknown_disk(disk: str) -> None:
    """Warn about a disk type without known VM requirement, once per disk and run."""
    logger.warning(f"Unknown Azure disk type {disk}, not added to compatible storages.")


def _compatible_storage_ids(server: dict) -> list[str]:
    """Managed disk types that can be attached to a VM size, see `_DISK_VM_REQUIREMENTS`.

    Premium SSD needs the `PremiumIO` capability, Ultra Disk also needs
    `UltraSSDAvailable` in any region or zone (the sizes listed as Ultra compatible are
    premium storage capable, but the API also has `UltraSSDAvailable` for a few sizes
    without `PremiumIO`).
    """
    premium = any(
        c["name"] == "PremiumIO" and c["value"] == "True"
        for c in server.get("capabilities") or []
    )
    ultra = premium and server["name"] in _ultra_disk_vm_sizes()
    allowed = {None: True, "premium": premium, "ultra": ultra}
    storage_ids = []
    for disk in _disk_sku_names():
        if disk not in _DISK_VM_REQUIREMENTS:
            _warn_unknown_disk(disk)
        elif allowed[_DISK_VM_REQUIREMENTS[disk]]:
            storage_ids.append(disk)
    return storage_ids


# The docs list Standard_DC8_v2 in the DCsv2 series, although its name has no s.
# https://learn.microsoft.com/en-us/azure/virtual-machines/sizes/general-purpose/dcsv2-series
_VM_DCSV2_RE = recompile(r"(?i)^Standard_DC\d+_v2$")
# Some M sizes have an extra number before the version (Standard_M48ds_1_v3), it is not
# part of the series.
_VM_SIZE_SUFFIX_RE = recompile(r"(?i)_\d+(?=_v\d*$)")
# The docs list these M series by memory class, e.g. "Msv2 Medium Memory". The class is
# in the SKU family of the API (MSMediumMemoryv2, MDSHighMemoryv3, ...), the size names
# do not show it. The SKU family MSv2 is the high memory one.
# https://learn.microsoft.com/en-us/azure/virtual-machines/sizes/memory-optimized/msv2-mm-series
# https://learn.microsoft.com/en-us/azure/virtual-machines/sizes/memory-optimized/mv2-series
# https://learn.microsoft.com/en-us/azure/virtual-machines/sizes/memory-optimized/mdsv3-mm-series
# https://learn.microsoft.com/en-us/azure/virtual-machines/sizes/memory-optimized/mdsv3-hm-series
# https://learn.microsoft.com/en-us/azure/virtual-machines/sizes/memory-optimized/mdsv3-vhm-series
_VM_MEMORY_CLASS_SERIES = frozenset({"Msv2", "Mdsv2", "Msv3", "Mdsv3", "Msv4", "Mdsv4"})
_VM_MEMORY_CLASS_RE = recompile(r"(Very)?(High|Medium)Memory")
# Series of the sizes that the parser does not know: the SKU family of the API (as
# `_standardize_server` spells it) -> the name of the series in the docs. Names with
# spaces in the docs are written with hyphens, as for the other GPU series (ND-H100-v5).
# Each name is the series name on the per-series page, listed on the sizes overview:
# https://learn.microsoft.com/en-us/azure/virtual-machines/sizes/overview
# https://learn.microsoft.com/en-us/azure/virtual-machines/sizes/gpu-accelerated/ndh100v5-series
# https://learn.microsoft.com/en-us/azure/virtual-machines/sizes/gpu-accelerated/ndv2-series
_VM_SERIES_BY_SKU_FAMILY = {
    "DSv2": "Dsv2",
    "DCACCV5": "DCas_cc_v5",
    "DCADCCV5": "DCads_cc_v5",
    "ECACCV5": "ECas_cc_v5",
    "ECADCCV5": "ECads_cc_v5",
    "FXMDVS": "FX",
    "HBrsv2": "HBv2",
    "HCS": "HC",
    "NCSv3": "NCv3",
    "NCASv3_T4": "NCasT4_v3",
    "NCADSA100v4": "NC_A100_v4",
    "NCadsH100v5": "NCads_H100_v5",
    "NCCads2023": "NCCads_H100_v5",
    "NCdsRTXPRO6000BSEv6XL": "NC-RTXPRO6000-BSE-v6",
    "NDSv2": "NDv2",
    "NDASv4_A100": "NDasrA100_v4",
    "NDAMSv4_A100": "NDm_A100_v4",
    "NDSH100v5": "ND-H100-v5",
    "NDISRH200V5": "ND-H200-v5",
    "NDISv5MI300X": "ND-MI300X-v5",
    "NDISRGB200V6NDR": "ND-GB200-v6",
    "NDISRGB300V6": "ND-GB300-v6",
    "NGADSV620v1": "NGads_V620",
    "NPS": "NP",
    "NVSv3": "NVv3",
    "NVSv4": "NVv4",
    "NVADSA10v5": "NVadsA10_v5",
    "NVadsV710v5": "NVads-V710-v5",
}


def _vm_series(size_name: str, sku_family: Optional[str]) -> Optional[str]:
    """Series of a VM size, named as in the Microsoft docs.

    The series of the sizes that follow the naming convention come from
    `_parse_database_name`, the function of the PostgreSQL databases, e.g.
    Standard_D2ds_v5 -> Ddsv5. That drops the isolated i and the m/t memory shape
    letters (and l for B and M), but keeps the l of the D and F families and the m of
    the F family, as the low memory Standard_D2lds_v5 is in the Dldsv5 series, not in
    Ddsv5. On top of that, the M sizes get the memory class of the docs (Msv2 Medium
    Memory), the original M series has no letters, and the original B series is Bv1.
    The databases take the series of their server (`inventory_databases`), only the
    price lookup uses the parsed series (e.g. Bs for B1ms).
    Sizes the parser does not know (GPU, HPC, confidential computing, other odd shapes)
    are named by `_VM_SERIES_BY_SKU_FAMILY`, and keep the SKU family of the API if not
    listed there.
    """
    if _VM_DCSV2_RE.match(size_name):
        return "DCsv2"
    try:
        series, family, _, version = _parse_database_name(
            _VM_SIZE_SUFFIX_RE.sub("", size_name)
        )
    except ValueError:
        return _VM_SERIES_BY_SKU_FAMILY.get(sku_family, sku_family)
    if not version:
        # the original M series has no letters (M8ms, M32ls and M64 are all in M)
        if family == "M":
            return "M"
        # the original B series is Bv1 in the docs (the PostgreSQL series stays Bs)
        if family == "B":
            return "Bv1"
    if family == "M":
        # the x of the very high memory sizes (M896ixds_32_v3) is not in the series
        series = series.replace("x", "")
        if series in _VM_MEMORY_CLASS_SERIES:
            if match := _VM_MEMORY_CLASS_RE.search(sku_family or ""):
                memory_class = f"{'Very ' if match[1] else ''}{match[2]} Memory"
                series = f"{series} {memory_class}"
            elif sku_family == "MSv2":
                series = f"{series} High Memory"
    return series


def _standardize_server(server: dict, vendor) -> dict:
    """Create a Server-compatible dict from an Azure Resource SKU."""
    # example Resource Skus - List response moved to _compute_resources
    family, features = _parse_server_name(server["name"])
    retirement_date = _azure_sku_retirement_date(server["name"])
    # override family from SKU listing
    family = recompile(r"(?i)family$").sub(
        "", recompile(r"(?i)^standard").sub("", server["family"])
    )

    def capability(name: str, default=None) -> str:
        try:
            return list_search(server["capabilities"], "name", name)["value"]
        except Exception:
            return default

    def capability_int(name: str, divisor: int = 1) -> Optional[int]:
        value = capability(name)
        # "0" means not reported, same as a missing capability
        return (round(float(value) / divisor) or None) if value else None

    architecture = ARCHITECTURE_MAPPING[capability("CpuArchitectureType")]
    gpus, gpu_model, gpu_memory = _gpu_spec(server["name"], capability("GPUs"))
    # construct a server description as Azure doesn't provide one
    description = family + " family"
    description_extras = [SERVER_FEATURES[f] for f in features]
    if not set(["a", "p"]).intersection(features):
        description_extras.append("Intel processor")
    for description_extra in description_extras:
        description = description + " [" + description_extra + "]"
    description = description + " " + capability("vCPUs") + " vCPU"
    if int(capability("vCPUs")) > 1:
        description = description + "s"
    # Bundled local disks only. OS disk is a managed disk chosen at deploy time.
    # SKUs without a temp disk report MaxResourceVolumeMB "0" (truthy string).
    # one entry for the temp disk and one per NVMe disk
    storages = []
    # NVMe disks are explicitely reported in base 2 unit
    nvme_mib = capability("NvmeDiskSizeInMiB")
    nvme_disks = []
    if nvme_mib and float(nvme_mib) > 0:
        # e.g. L80as_v3: 10 disks of 1,831,054 MiB (1.92 TB)
        # missing or "0" per disk size: a single disk
        per_disk_mib = float(capability("NvmeSizePerDiskInMiB") or 0) or float(nvme_mib)
        count = max(1, round(float(nvme_mib) / per_disk_mib))
        # Resource SKUs API speed, documented speed for sizes not in the API;
        # totals over the NVMe disks, split evenly
        docs = _nvme_speed(server["name"])
        nvme_speed = (
            capability_int("NvmeMaxReadIops") or docs[0],
            capability_int("NvmeMaxWriteIops") or docs[1],
            capability_int("NvmeMaxReadBytesPerSecond", 1_000_000) or docs[2],
            capability_int("NvmeMaxWriteBytesPerSecond", 1_000_000) or docs[3],
        )
        read_iops, write_iops, read_mbps, write_mbps = (
            split_disk_speed(total, count) for total in nvme_speed
        )
        nvme_disks = [
            Disk(
                size=round(per_disk_mib * 1024**2 / 1e9),
                storage_type=StorageType.NVME_SSD,
                read_iops_max=read_iops,
                write_iops_max=write_iops,
                read_throughput_max=read_mbps,
                write_throughput_max=write_mbps,
            )
            for _ in range(count)
        ]
    else:
        nvme_speed = (None, None, None, None)
    temp_speed = (None, None, None, None)
    temp_mb = capability("MaxResourceVolumeMB")
    # MaxResourceVolumeMB is MiB, e.g. DC1s_v2 reports 51200 and shows 50 GiB in docs
    if temp_mb and float(temp_mb) > 0:
        # single IOPS number (no read/write split) stored as read
        temp_speed = (
            capability_int("CombinedTempDiskAndCachedIOPS"),
            None,
            capability_int("CombinedTempDiskAndCachedReadBytesPerSecond", 1_000_000),
            capability_int("CombinedTempDiskAndCachedWriteBytesPerSecond", 1_000_000),
        )
        # the API figure is the combined temp disk and host cache limit: above the
        # NVMe speed of the same size (HBv3: 10,308 vs 7,000 MB/s read) it is not
        # the speed of the temp disk, so leave it empty
        if any(
            temp and nvme and temp > nvme for temp, nvme in zip(temp_speed, nvme_speed)
        ):
            temp_speed = (None, None, None, None)
        storages.append(
            Disk(
                size=round(float(temp_mb) * 1024**2 / 1e9),
                storage_type=StorageType.SSD,
                description="temp disk",
                read_iops_max=temp_speed[0],
                write_iops_max=temp_speed[1],
                read_throughput_max=temp_speed[2],
                write_throughput_max=temp_speed[3],
            )
        )
    storages.extend(nvme_disks)
    if any(disk.storage_type == StorageType.NVME_SSD for disk in storages):
        storage_type = StorageType.NVME_SSD
    elif storages:
        storage_type = StorageType.SSD
    else:
        storage_type = None
    compatible_storage_ids = _compatible_storage_ids(server)
    return {
        "vendor_id": vendor.vendor_id,
        "server_id": server["name"],
        "name": server["name"].removeprefix("Standard_"),
        "description": description,
        "api_reference": server["name"],
        # https://www.pulumi.com/registry/packages/azure-native/api-docs/compute/virtualmachine/
        "api_reference_object": {
            "hardware_profile": {"vm_size": server["name"]},
        },
        "display_name": server["name"].removeprefix("Standard_"),
        "family": _vm_family_category(server["name"]),
        "series": _vm_series(server["name"], family.strip()),
        "vcpus": int(capability("vCPUsAvailable")),
        # all VM sizes run on Hyper-V (bare metal is a separate resource type, not crawled):
        # https://learn.microsoft.com/en-us/azure/templates/microsoft.baremetalinfrastructure/baremetalinstances
        "hypervisor": Hypervisor.HYPER_V,
        "cpu_allocation": (
            CpuAllocation.BURSTABLE
            if family.startswith("B")
            else CpuAllocation.DEDICATED
        ),
        "cpu_architecture": (
            CpuArchitecture.ARM64 if architecture == "arm64" else CpuArchitecture.X86_64
        ),
        "memory_amount": float(capability("MemoryGB")) * 1024,  # MiB
        "accelerator_count": round(gpus, 4),
        "accelerator_type": (
            None
            if not gpus
            else AcceleratorType.FPGA
            if gpu_model == "Alveo U250"
            else AcceleratorType.GPU
        ),
        "accelerator_model": gpu_model,
        "accelerator_memory_min": (
            0
            if not (gpus and gpu_memory)
            else int(gpu_memory * gpus)
            if gpus <= 1
            else int(gpu_memory)
        ),
        "accelerator_memory_total": (
            int(gpu_memory * gpus) if gpus and gpu_memory else 0
        ),
        "storage_size": round(sum([s.size for s in storages])),  # int GB
        "storage_type": storage_type,
        "storages": storages,
        # sum over the bundled disks with a known value, None if none is known
        # sum of the group totals (temp disk, NVMe) with a known value: the API
        # totals, not the sum of the rounded per-disk shares
        **{
            f"storage_{field}": sum(v for v in values if v) or None
            for field, values in zip(
                DISK_SPEED_FIELDS, zip(temp_speed, nvme_speed), strict=True
            )
        },
        "compatible_storage_ids": compatible_storage_ids,
        "bootable_storage_ids": bootable_storage_ids(
            compatible_storage_ids, _NOT_BOOTABLE_STORAGE_IDS
        ),
        # TODO: have to implement manual mapping for network_speed related fields
        "network_speed_baseline": None,
        "network_speed_max": None,
        "network_storage_speed_baseline": None,
        "network_storage_speed_max": None,
        "inbound_traffic": 0,
        "outbound_traffic": 0,
        "ipv4": 0,
        "retirement_date": retirement_date,
        "status": status_from_retirement_date(retirement_date),
    }


def _inventory_server_prices(vendor: Vendor, allocation: Allocation) -> List[dict]:
    # https://learn.microsoft.com/en-us/rest/api/cost-management/retail-prices/azure-retail-prices
    vendor.progress_tracker.start_task(
        name="Fetching server_price(s) from the Azure API", total=None
    )
    # need to fetch ~200k items as filtering doesn't allow a combination of
    # not() and contains()/endswith(), so filtering on the client side below
    #   - not(contains(meterName, 'Low Priority'))
    #   - not(endswith(productName, 'Windows'))
    #   - not(endswith(productName, 'CloudServices'))
    retail_prices = []
    with sentry_capture_or_raise(vendor=vendor):
        retail_prices = _get_server_retail_prices()
    vendor.progress_tracker.hide_task()

    if not retail_prices:
        return []

    vendor.progress_tracker.start_task(
        name="Preprocess ondemand server_price(s)", total=len(retail_prices)
    )

    server_ids = [n.api_reference for n in vendor.servers]
    region_ids = [n.api_reference for n in vendor.regions]
    regions = scmodels_to_dict(vendor.regions, keys=["api_reference"])
    server_locations = _server_locations()
    # region -> sizes with a retail price but not offered there
    not_offered = defaultdict(set)
    # sizes with a retail price but missing from the resource SKUs
    unknown_locations = set()

    prices = []
    for retail_price in retail_prices:
        # we don't track Low Priority pricing (using Spot instead)
        if "Low Priority" in retail_price["meterName"]:
            continue
        # don't track Windows pricing, or the Azure Cloud Services pricing either
        if retail_price["productName"].endswith(
            ("Windows", "Win", "CloudServices", "Cloud Services")
        ):
            continue
        # drop records related to unknown server types and/or regions
        if retail_price["armSkuName"] not in server_ids:
            continue
        if retail_price["armRegionName"] not in region_ids:
            continue
        if refdate := retail_price.get("effectiveEndDate"):
            if datetime.fromisoformat(refdate) < datetime.now(UTC):
                continue
        if refdate := retail_price.get("effectiveStartDate"):
            if datetime.fromisoformat(refdate) > datetime.now(UTC):
                continue
        # filter for ondemand or spot prict
        is_spot = "Spot" in retail_price["skuName"]
        if (allocation == Allocation.ONDEMAND and is_spot) or (
            allocation == Allocation.SPOT and not is_spot
        ):
            continue
        # sometimes Azure reports zero price for a server, skip it
        if retail_price["retailPrice"] == 0:
            continue
        # the Retail Prices API has meters in regions where the size is not offered,
        # but keep the prices of sizes without location data
        locations = server_locations.get(retail_price["armSkuName"])
        if not locations:
            unknown_locations.add(retail_price["armSkuName"])
        elif retail_price["armRegionName"] not in locations:
            not_offered[retail_price["armRegionName"]].add(retail_price["armSkuName"])
            continue
        region = regions.get(retail_price["armRegionName"])
        for zone in region.zones:
            if zone.status != Status.ACTIVE:
                continue
            prices.append(
                {
                    "vendor_id": vendor.vendor_id,
                    "region_id": region.region_id,
                    "zone_id": zone.zone_id,
                    "server_id": retail_price["armSkuName"],
                    "operating_system": "Linux",
                    "allocation": allocation,
                    "unit": PriceUnit.HOUR,
                    "price": float(retail_price["retailPrice"]),
                    "price_upfront": 0,
                    "price_tiered": [],
                    "currency": retail_price["currencyCode"],
                }
            )
        vendor.progress_tracker.advance_task()
    vendor.progress_tracker.hide_task()
    for region_id, server_ids in sorted(not_offered.items()):
        vendor.log(
            f"Skipped {allocation.value} prices of {len(server_ids)} size(s) "
            f"not offered in {region_id}",
            logging.DEBUG,
        )
    if not_offered:
        vendor.log(
            f"Skipped {allocation.value} prices of "
            f"{sum(len(server_ids) for server_ids in not_offered.values())} "
            f"size(s) in {len(not_offered)} region(s) where not offered"
        )
    if unknown_locations:
        vendor.log(
            f"Kept {allocation.value} prices of {len(unknown_locations)} size(s) "
            f"without locations in the resource SKUs: {sorted(unknown_locations)}",
            logging.WARNING,
        )
    return prices


# ##############################################################################
# Public methods to fetch data


def inventory_compliance_frameworks(vendor):
    """Manual list of known compliance frameworks at Azure.

    Data collected from <https://learn.microsoft.com/en-us/azure/compliance/>.
    """
    return map_compliance_frameworks_to_vendor(
        vendor.vendor_id, ["hipaa", "soc2t2", "iso27001"]
    )


def inventory_regions(vendor):
    """List all regions via API call.

    Location (country and state) and founding year
    were collected manually from
    <https://datacenters.microsoft.com/globe/explore/>
    and its underlying JSON at
    <https://datacenters.microsoft.com/globe/data/geo/regions.json>.

    City and the energy source information was collected from
    the sustainability fact sheets referenced in the above page and JSON.

    Coordinates were provided by the Microsoft API, which doesn't seem
    to be very reliable.

    Some regions are restricted to specific customer scenarios, such as
    disaster recovery within a geography (e.g. `australiacentral2`,
    `brazilsoutheast`, `germanynorth`, `norwaywest`, `southafricawest`,
    `uaecentral`, `swedensouth`), see
    <https://learn.microsoft.com/en-us/azure/reliability/regions-list>.
    These are listed if visible to the subscription, but services and SKUs
    are usually not available there without a region access request:
    <https://learn.microsoft.com/en-us/troubleshoot/azure/general/region-access-request-process>.
    """

    manual_datas = {
        # Canada
        "canadaeast": {
            "country_id": "CA",
            "state": "Quebec",
            "city": "Quebec City",
            "founding_year": 2016,
            # unknown as no sustainability fact sheet found
            "green_energy": False,
        },
        "canadacentral": {
            "country_id": "CA",
            "city": "Toronto",
            "founding_year": 2016,
            # unknown as no sustainability fact sheet found
            "green_energy": False,
        },
        # United States
        "centralus": {
            "country_id": "US",
            "state": "Iowa",
            "founding_year": 2014,
            "green_energy": True,
        },
        "centraluseuap": {
            "country_id": "US",
            "state": "Iowa",
            "green_energy": True,
        },
        "eastus": {
            "country_id": "US",
            "city": "Boydton",
            "state": "Virginia",
            # official site says 2014 with a dead link, but it was 2012 as per
            # https://web.archive.org/web/20120530115120/http:/blogs.msdn.com/b/windowsazure/archive/2012/04/05/announcing-new-datacenter-options-for-windows-azure.aspx
            "founding_year": 2012,
            "green_energy": False,
        },
        "eastusstg": {
            "country_id": "US",
            "state": "Virginia",
            "green_energy": False,
        },
        "eastus2": {
            "country_id": "US",
            "city": "Boydton",
            "state": "Virginia",
            # official site says 2012 with a dead link, but it was 2014 as per
            # https://azure.microsoft.com/en-us/updates/general-availability-microsoft-azure-us-central-and-us-east-2-regions/
            "founding_year": 2014,
            "green_energy": False,
        },
        "eastus2euap": {
            "country_id": "US",
            "state": "Virginia",
            "green_energy": False,
        },
        "northcentralus": {
            "country_id": "US",
            "city": "Chicago",
            "state": "Illinois",
            "founding_year": 2009,
            "green_energy": False,
        },
        "southcentralus": {
            "country_id": "US",
            "state": "Texas",
            "city": "San Antonio",
            "founding_year": 2008,
            "green_energy": True,
        },
        "southcentralusstg": {
            "country_id": "US",
            "state": "Texas",
            "city": "San Antonio",
        },
        "westcentralus": {
            "country_id": "US",
            "state": "Wyoming",
            "city": "Cheyenne",
            "founding_year": 2016,
            "green_energy": False,
        },
        "westus": {
            "country_id": "US",
            "state": "California",
            "founding_year": 2012,
            # unknown as no sustainability fact sheet found
            "green_energy": False,
        },
        "westus2": {
            "country_id": "US",
            "state": "Washington",
            "founding_year": 2007,
            "green_energy": False,
        },
        "westus3": {
            "country_id": "US",
            "state": "Arizona",
            "city": "Phoenix",
            "founding_year": 2021,
            "green_energy": False,
        },
        # Mexico
        "mexicocentral": {
            "country_id": "ZA",
            "state": "Querétaro",
            "founding_year": 2024,
            # unknown as no sustainability fact sheet found
            "green_energy": False,
        },
        # South America
        "brazilsouth": {
            "country_id": "BR",
            "state": "Campinas",
            "founding_year": 2014,
            "green_energy": False,
        },
        "brazilsoutheast": {
            "country_id": "US",
            "city": "Rio de Janeiro",
            # unknown as no sustainability fact sheet found
            "green_energy": False,
        },
        "chilecentral": {
            "country_id": "CL",
            "city": "Santiago",
            # coming soon
            "founding_year": 2025,
            # unknown as no sustainability fact sheet found
            "green_energy": False,
        },
        # not production region?
        # https://github.com/Azure/azure-dev/issues/2165#issuecomment-1542948509
        "brazilus": {
            "country_id": "BR",
        },
        # Asia Pacific
        "australiacentral": {
            "country_id": "AU",
            "city": "Canberra",
            "founding_year": 2018,
            # unknown as no sustainability fact sheet found
            "green_energy": False,
        },
        "australiacentral2": {
            "country_id": "AU",
            "city": "Canberra",
            "founding_year": 2018,
            # unknown as no sustainability fact sheet found
            "green_energy": False,
        },
        "australiaeast": {
            "country_id": "AU",
            "city": "Sydney",
            "state": "New South Wales",
            "founding_year": 2014,
            "green_energy": False,
        },
        "australiasoutheast": {
            "country_id": "AU",
            "city": "Melbourne",
            "state": "Victoria",
            "founding_year": 2014,
            "green_energy": False,
        },
        "eastasia": {
            "country_id": "HK",
            "founding_year": 2010,
            "green_energy": False,
        },
        "southeastasia": {
            "country_id": "SG",
            "city": "Singapore",
            "founding_year": 2010,
            "green_energy": False,
        },
        # second Malaysian region (paired with malaysiawest), still rolling out
        "southeastasia3": {
            "country_id": "MY",
            "city": "Johor Bahru",
            "state": "Johor",
            # unknown as no sustainability fact sheet found
            "green_energy": False,
        },
        # city as per the Azure regions list, exact site not disclosed by Microsoft
        "taiwannorth": {
            "country_id": "TW",
            "city": "Taipei",
            # unknown as no sustainability fact sheet found
            "green_energy": False,
        },
        "japaneast": {
            "country_id": "JP",
            "city": "Tokyo",
            "founding_year": 2014,
            # unknown as no sustainability fact sheet found
            "green_energy": False,
        },
        "japanwest": {
            "country_id": "JP",
            "city": "Osaka",
            "founding_year": 2014,
            # unknown as no sustainability fact sheet found
            "green_energy": False,
        },
        "jioindiacentral": {
            "country_id": "IN",
            "city": "Nagpur",
            # unknown as no sustainability fact sheet found
            "green_energy": False,
        },
        "jioindiawest": {
            "country_id": "IN",
            "city": "Jamnagar",
            # unknown as no sustainability fact sheet found
            "green_energy": False,
        },
        "centralindia": {
            "country_id": "IN",
            "state": "Pune",
            "founding_year": 2015,
            # unknown as no sustainability fact sheet found
            "green_energy": False,
        },
        "southindia": {
            "country_id": "IN",
            "state": "Chennai",
            "founding_year": 2015,
            # unknown as no sustainability fact sheet found
            "green_energy": False,
        },
        "indiasouthcentral": {
            "country_id": "IN",
            "state": "Telangana",
            "city": "Hyderabad",
            # coming soon; targeted mid-2026 (Microsoft Source Asia, Dec 2025)
            "founding_year": 2026,
            # no region-specific sustainability fact sheet yet
            "green_energy": False,
        },
        "westindia": {
            "country_id": "IN",
            "state": "Mumbai",
            # unknown as no sustainability fact sheet found
            "green_energy": False,
        },
        "koreacentral": {
            "country_id": "KR",
            "city": "Seoul",
            "founding_year": 2017,
            # unknown as no sustainability fact sheet found
            "green_energy": False,
        },
        "koreasouth": {
            "country_id": "KR",
            "city": "Busan",
            # unknown as no sustainability fact sheet found
            "green_energy": False,
        },
        "newzealandnorth": {
            "country_id": "NZ",
            "city": "Auckland",
            "founding_year": 2024,
            "green_energy": False,
        },
        "indonesiacentral": {
            "country_id": "ID",
            "city": "Jakarta",
            # coming soon
            "founding_year": 2025,
            # unknown as no sustainability fact sheet found
            "green_energy": False,
        },
        "malaysiawest": {
            "country_id": "MY",
            "city": "Kuala Lumpur",
            # coming soon
            "founding_year": 2025,
            # unknown as no sustainability fact sheet found
            "green_energy": False,
        },
        # Europe
        "denmarkeast": {
            "country_id": "DK",
            "city": "Copenhagen",
            "founding_year": 2026,
            # https://news.microsoft.com/source/emea/features/accelerating-europes-digital-future-microsoft-announces-plans-for-a-new-datacenter-region-in-west-denmark
            "green_energy": True,
        },
        "francecentral": {
            "country_id": "FR",
            "city": "Paris",
            "founding_year": 2018,
            # unknown as no sustainability fact sheet found
            "green_energy": False,
        },
        "francesouth": {
            "country_id": "FR",
            "city": "Marseille",
            # unknown as no sustainability fact sheet found
            "green_energy": False,
        },
        "germanynorth": {
            "country_id": "DE",
            "city": "Berlin",
            # unknown as no sustainability fact sheet found
            "green_energy": False,
        },
        "germanywestcentral": {
            "country_id": "DE",
            "city": "Frankfurt",
            "founding_year": 2019,
            # unknown as no sustainability fact sheet found
            "green_energy": False,
        },
        "italynorth": {
            "country_id": "IT",
            "city": "Milan",
            "founding_year": 2023,
            "green_energy": False,
        },
        "northeurope": {
            "country_id": "IE",
            "city": "Dublin",
            "founding_year": 2009,
            "green_energy": False,
        },
        "norwayeast": {
            "country_id": "NO",
            "city": "Oslo",
            "founding_year": 2019,
            # unknown as no sustainability fact sheet found
            "green_energy": False,
        },
        "norwaywest": {
            "country_id": "NO",
        },
        "polandcentral": {
            "country_id": "PL",
            "city": "Warsaw",
            "founding_year": 2023,
            "green_energy": False,
        },
        "spaincentral": {
            "country_id": "ES",
            "city": "Madrid",
            "founding_year": 2024,
            "green_energy": False,
        },
        "swedencentral": {
            "country_id": "SE",
            "city": "Gävle and Sandviken",
            "founding_year": 2021,
            "green_energy": False,
        },
        "switzerlandnorth": {
            "country_id": "CH",
            "city": "Zürich",
            "founding_year": 2019,
            # unknown as no sustainability fact sheet found
            "green_energy": False,
        },
        "switzerlandwest": {
            "country_id": "CH",
            "city": "Geneva",
            # unknown as no sustainability fact sheet found
            "green_energy": False,
        },
        "uksouth": {
            "country_id": "GB",
            "city": "London",
            "founding_year": 2016,
            # unknown as no sustainability fact sheet found
            "green_energy": False,
        },
        "ukwest": {
            "country_id": "GB",
            "city": "Cardiff",
            "founding_year": 2017,
            # unknown as no sustainability fact sheet found
            "green_energy": False,
        },
        "westeurope": {
            "country_id": "NL",
            "founding_year": 2010,
            "green_energy": False,
        },
        "belgiumcentral": {
            "country_id": "BE",
            "founding_year": 2025,
            # unknown as no sustainability fact sheet found
            "green_energy": False,
        },
        # Middle East
        "israelcentral": {
            "country_id": "IL",
            "founding_year": 2023,
            # unknown as no sustainability fact sheet found
            "green_energy": False,
        },
        "qatarcentral": {
            "country_id": "QA",
            "city": "Doha",
            "founding_year": 2022,
            # unknown as no sustainability fact sheet found
            "green_energy": False,
        },
        "uaecentral": {
            "country_id": "AE",
            "city": "Abu Dhabi",
        },
        "uaenorth": {
            "country_id": "AE",
            "city": "Dubai",
            "founding_year": 2019,
            # unknown as no sustainability fact sheet found
            "green_energy": False,
        },
        "austriaeast": {
            "country_id": "AT",
            "city": "Vienna",
            "founding_year": 2025,
            # unknown as no sustainability fact sheet found
            "green_energy": False,
        },
        # Africa
        "southafricanorth": {
            "country_id": "ZA",
            "city": "Johannesburg",
            "founding_year": 2019,
            # unknown as no sustainability fact sheet found
            "green_energy": False,
        },
        "southafricawest": {
            "country_id": "ZA",
            "city": "Cape Town",
            # unknown as no sustainability fact sheet found
            "green_energy": False,
        },
        # China TODO enable
    }

    items = []
    for region in _regions():
        with sentry_capture_or_raise(vendor=vendor):
            # TODO drop this once the metadata field doesn't show up randomly anymore
            # as the non-metadata responses do not seem to have these logical regions anymore
            metadata = region.get("metadata", {})
            region_type = metadata.get("regionType") or metadata.get(
                "region_type", "Physical"
            )
            if region_type != "Physical":
                continue
            # no idea what are these
            if region["name"].endswith("stg"):
                continue
            if region["name"].endswith("stage"):
                continue
            # not production region?
            # https://github.com/Azure/azure-dev/issues/2165#issuecomment-1542948509
            if region["name"] == "brazilus":
                continue
            manual_data = manual_datas.get(region["name"])
            if not manual_data:
                raise KeyError(f"No manual data found for {region['name']}.")
            # azure-mgmt-resource 25+ as_dict() uses camelCase keys (displayName)
            region_name = next(
                (region[k] for k in ("display_name", "displayName") if region.get(k)),
                region["name"],
            )
            display_name = region.get("displayName") or region.get("display_name")
            items.append(
                {
                    "vendor_id": vendor.vendor_id,
                    "region_id": region["name"],
                    "name": region_name,
                    "api_reference": region["name"],
                    "display_name": (
                        region_name + " (" + manual_data["country_id"] + ")"
                    ),
                    "aliases": [display_name] if display_name else [],
                    "country_id": manual_data["country_id"],
                    "state": manual_data.get("state"),
                    "city": manual_data.get("city"),
                    "address_line": None,
                    "zip_code": None,
                    # sometimes the API passes "metadata" and the lat/long nested, sometimes it's not
                    # TODO revisit after a few days passed since this change:
                    # https://github.com/Azure/azure-sdk-for-python/blob/azure-mgmt-resource_25.0.0/sdk/resources/azure-mgmt-resource/CHANGELOG.md#2500-2026-02-04
                    "lat": region.get("metadata", {}).get(
                        "latitude", region.get("latitude")
                    ),
                    "lon": region.get("metadata", {}).get(
                        "longitude", region.get("longitude")
                    ),
                    "founding_year": manual_data.get("founding_year"),
                    "green_energy": manual_data.get("green_energy"),
                }
            )
    return items


def inventory_zones(vendor):
    """List all availability zones.

    API call to list existing availability zones ("1", "2", and "3")
    for each region, and creating a dummy "0" zone for the regions
    without availability zones.
    """
    items = []
    resources = _resources("Microsoft.Compute")
    locations = next(
        (
            i
            for i in resources
            if i.get("resource_type") == "virtualMachines"
            or i.get("resourceType") == "virtualMachines"
        ),
        {},
    )
    zone_mappings = locations.get("zone_mappings", locations.get("zoneMappings", []))
    locations = {item["location"]: item["zones"] for item in zone_mappings}
    for region in vendor.regions:
        # default to zone with 0 ID if there are no real availability zones
        region_zones = locations.get(region.name, ["0"])
        for zone in region_zones:
            items.append(
                {
                    "vendor_id": vendor.vendor_id,
                    "region_id": region.region_id,
                    "zone_id": zone,
                    "name": zone,
                    "api_reference": zone,
                    "display_name": region.region_id + "-" + zone,
                }
            )
    return items


def inventory_servers(vendor):
    """List all available instance types in all regions.

    Lifecycle: the retirement date of `_azure_sku_retirement_date` (API, then
    `_AZURE_RETIREMENT_RULES`) is stored in `retirement_date` — RETIRED if
    it has passed, PLANNED_FOR_RETIREMENT if not yet, otherwise ACTIVE.
    """
    servers = _servers()
    for i in range(len(servers) - 1, -1, -1):
        name = servers[i].get("name")
        # drop Basic servers as to be deprecated by Aug 2024
        if name.startswith("Basic"):
            vendor.log(f"Excluding deprecated: {name}")
            servers.pop(i)
        # servers that are likely to be not available, with zero pricing
        if name.endswith("Promo"):
            vendor.log(f"Excluding nonsense pricing: {name}")
            servers.pop(i)
        # servers probably not intended for our eyes
        if "Internal" in name:
            vendor.log(f"Excluding internal server: {name}")
            servers.pop(i)
        # servers randomly switching between active/inactive status
        # TODO review from time to time
        if name in ["Standard_M896ixds_32_v3", "Standard_M64-32bds_1_v3"]:
            vendor.log(f"Excluding server with questionable availability: {name}")
            servers.pop(i)
    servers = preprocess_servers(servers, vendor, _standardize_server)
    return servers


def inventory_server_prices(vendor):
    """List all known server ondemand prices in all regions using the Azure Retail Pricing API.

    More information: <https://learn.microsoft.com/en-us/rest/api/cost-management/retail-prices/azure-retail-prices>.
    """
    return _inventory_server_prices(vendor, Allocation.ONDEMAND)


def inventory_server_prices_spot(vendor):
    """List all known server spot prices in all regions using the Azure Retail Pricing API.

    See details at [inventory_server_prices][sc_crawler.vendors._azure.inventory_server_prices].
    """
    return _inventory_server_prices(vendor, Allocation.SPOT)


@cache
def _storage_meter_mapping() -> dict[str, tuple[str, int]]:
    """Map the managed disk price meter names to the disk SKU and the disk size in GiB.

    Derived from the disk resource SKUs of the Compute API, no hardcoded table:

    - Disks with size tiers (Premium SSD, Standard SSD, Standard HDD) are priced per
      whole disk: the meter is the tier (`size`, e.g. P10) with the redundancy, e.g.
      "P10 LRS Disk", and the disk size is the `MaxSizeGiB` of the tier.
    - Disks without size tiers (Premium SSD v2, Ultra) are priced per provisioned GiB,
      e.g. "Ultra LRS Provisioned Capacity", so the size to divide with is 1.

    Disk sizes: <https://azure.microsoft.com/en-us/pricing/details/managed-disks/>
    Meter names: <https://learn.microsoft.com/en-us/rest/api/cost-management/retail-prices/azure-retail-prices>
    """
    mapping = {}
    for resource in _compute_resources():
        if resource["resourceType"] != "disks":
            continue
        sku = resource["name"]
        size = resource.get("size") or ""
        # redundancy: LRS or ZRS, e.g. Premium_LRS
        redundancy = sku.rpartition("_")[2]
        capabilities = {
            c["name"]: c["value"] for c in resource.get("capabilities") or []
        }
        if recompile(r"[A-Z]\d+").fullmatch(size):
            max_size = capabilities.get("MaxSizeGiB")
            if max_size:
                mapping[f"{size} {redundancy} Disk"] = (sku, int(max_size))
        else:
            mapping[f"{resource['tier']} {redundancy} Provisioned Capacity"] = (sku, 1)
    return mapping


def inventory_storages(vendor):
    """List all storage options via the Compute resource manager client.

    For more information, see <https://learn.microsoft.com/en-us/azure/virtual-machines/disks-types>.
    """
    vendor.progress_tracker.start_task(
        name="Fetching list of compute resources", total=None
    )

    disks = []
    for resource in _compute_resources():
        if resource["resourceType"] == "disks":
            disks.append(resource)

    disks = list({d["name"]: d for d in disks}.values())
    vendor.progress_tracker.hide_task()

    items = []
    for disk in disks:

        def _search(values):
            return list_search(disk["capabilities"], "name", values)["value"]

        storage_type = (
            StorageType.HDD
            if "Standard" in disk["name"] and "SSD" not in disk["name"]
            else StorageType.SSD
        )
        redundancy_type = (
            "Locally Redundant Storage"
            if "LRS" in disk["name"]
            else "Zone-Redundant Storage"
        )
        description = f"{disk['tier']} tier {storage_type.name} ({redundancy_type})"
        storage_sizes = [
            storage[1]
            for storage in _storage_meter_mapping().values()
            if storage[0] == disk["name"]
        ]
        min_size = (
            min(storage_sizes) if len(storage_sizes) > 1 else _search("MinSizeGiB")
        )
        max_size = (
            max(storage_sizes) if len(storage_sizes) > 1 else _search("MaxSizeGiB")
        )

        items.append(
            {
                "storage_id": disk["name"],
                "vendor_id": vendor.vendor_id,
                "name": disk["name"],
                "description": description,
                "storage_type": storage_type,
                "max_iops": _search(["MaxIOpsReadWrite", "MaxIOps"]),
                "max_throughput": _search(
                    ["MaxBandwidthMBpsReadWrite", "MaxBandwidthMBps"]
                ),
                "min_size": round(int(min_size) * _GIB_TO_GB),
                "max_size": round(int(max_size) * _GIB_TO_GB),
            }
        )
    return items


def inventory_storage_prices(vendor):
    """Look up Storage prices via the Azure Retail Prices API.

    For more information, see <https://learn.microsoft.com/en-us/rest/api/cost-management/retail-prices/azure-retail-prices>.
    """
    vendor.progress_tracker.start_task(
        name="Fetching list of storage resources", total=None
    )
    retail_prices = []
    with sentry_capture_or_raise(vendor=vendor):
        retail_prices = _get_storage_retail_prices()
    vendor.progress_tracker.hide_task()

    if not retail_prices:
        return []

    regions = scmodels_to_dict(vendor.regions, keys=["region_id"])
    storages = scmodels_to_dict(vendor.storages, keys=["storage_id"])
    storage_meters = _storage_meter_mapping()

    prices = defaultdict(list)
    for p in retail_prices:
        mapping = storage_meters.get(p["meterName"])
        if not (
            mapping
            and mapping[0] in storages.keys()
            and p["armRegionName"] in regions.keys()
        ):
            continue

        unit = p.get("unitOfMeasure")
        if unit == "1/Month":
            # mapping[1] is disk size in GiB, convert to $/GB/month.
            price = p["retailPrice"] / mapping[1] / _GIB_TO_GB
            prices[
                (
                    vendor.vendor_id,
                    p["armRegionName"],
                    mapping[0],
                    PriceUnit.GB_MONTH,
                    p["currencyCode"],
                )
            ].append(
                PriceTier(
                    lower=0,
                    upper=round(mapping[1] * _GIB_TO_GB, 4),
                    price=round(price, 4),
                )
            )
        else:
            multiplier = STORAGE_PRICE_UNIT_MAPPING.get(unit)
            if multiplier is None:
                continue  # not a storage capacity unit
            price = p["retailPrice"] * multiplier
            prices[
                (
                    vendor.vendor_id,
                    p["armRegionName"],
                    mapping[0],
                    PriceUnit.GB_MONTH,
                    p["currencyCode"],
                )
            ].append(PriceTier(lower=0, upper=float("inf"), price=round(price, 4)))

    items = []
    for key, price_tiered in prices.items():
        vendor_id, region_id, storage_id, unit, currency = key
        if len(price_tiered) == 1:
            price = price_tiered[0].price
            price_tiered = []
        else:
            price_tiered.sort(key=lambda x: x.upper)
            lower = 0
            for price_tier in price_tiered:
                price_tier.lower = lower
                lower = price_tier.upper
            price = price_tiered[0].price  # use the price of the lowest tier

        items.append(
            {
                "vendor_id": vendor_id,
                "region_id": region_id,
                "storage_id": storage_id,
                "unit": unit,
                "price": price,
                "price_tiered": price_tiered,
                "currency": currency,
            }
        )

    return items


def inventory_traffic_prices(vendor):
    """Look up Internet Egress/Ingress prices via the Azure Retail Prices API.

    For more information, see <https://learn.microsoft.com/en-us/rest/api/cost-management/retail-prices/azure-retail-prices>.
    """

    def get_tiers(prices: List[dict]) -> List[dict]:
        def prep_tiers(d: dict) -> dict:
            return {
                "lower": d.get("tierMinimumUnits", 0),
                "price": d["retailPrice"],
            }

        tiers = [prep_tiers(p) for p in prices]
        tiers.sort(key=lambda x: x.get("lower"))
        for i in range(len(tiers)):
            if i == len(tiers) - 1:
                tiers[i]["upper"] = "Infinity"
            else:
                tiers[i]["upper"] = tiers[i + 1]["lower"]
        return tiers

    def by_region(prices: List[dict], region: str) -> List[dict]:
        return [p for p in prices if p["armRegionName"] == region]

    vendor.progress_tracker.start_task(
        name="Fetching list of traffic prices", total=None
    )
    inbound_prices = []
    outbound_prices = []
    with sentry_capture_or_raise(vendor=vendor):
        inbound_prices = _get_inbound_traffic_retail_prices()
        outbound_prices = _get_outbound_traffic_retail_prices()
    vendor.progress_tracker.hide_task()

    if not inbound_prices and not outbound_prices:
        return []

    items = []
    regions = scmodels_to_dict(vendor.regions, keys=["api_reference"])
    for region in regions.values():
        for direction in ["inbound", "outbound"]:
            prices = inbound_prices if direction == "inbound" else outbound_prices
            tiers = get_tiers(by_region(prices, region.api_reference))
            if tiers:
                items.append(
                    {
                        "vendor_id": vendor.vendor_id,
                        "region_id": region.region_id,
                        "price": max([float(t["price"]) for t in tiers]),
                        "price_tiered": tiers,
                        "currency": prices[0].get("currencyCode", "USD"),
                        "unit": PriceUnit.GB_MONTH,
                        "direction": (
                            TrafficDirection.IN
                            if direction == "inbound"
                            else TrafficDirection.OUT
                        ),
                    }
                )
    return items


def inventory_ipv4_prices(vendor):
    """Look up Internet Egress/Ingress prices via the Azure Retail Prices API.

    For more information, see <https://learn.microsoft.com/en-us/rest/api/cost-management/retail-prices/azure-retail-prices>.
    """

    vendor.progress_tracker.start_task(
        name="Fetching list of traffic prices", total=None
    )
    prices = []
    with sentry_capture_or_raise(vendor=vendor):
        prices = _get_ipv4_retail_prices()
    vendor.progress_tracker.hide_task()

    if not prices:
        return []

    items = []
    regions = scmodels_to_dict(vendor.regions, keys=["api_reference"])
    for region in regions.values():
        price = list_search(prices, "armRegionName", region.api_reference)
        if price:
            items.append(
                {
                    "vendor_id": vendor.vendor_id,
                    "region_id": region.region_id,
                    "price": float(price["retailPrice"]),
                    "currency": price.get("currencyCode", "USD"),
                    "unit": PriceUnit.HOUR,
                }
            )
    return items


# PostgreSQL Flexible Server support


@cache
def _postgresql_client() -> PostgreSQLManagementClient:
    return PostgreSQLManagementClient(credential, _subscription_id())


def _pg_database_regions(vendor):
    resources = _resources("Microsoft.DBforPostgreSQL")
    resource = next(
        (
            item
            for item in resources
            if (item.get("resource_type") or item.get("resourceType"))
            == "locations/capabilities"
        ),
        None,
    )
    regions = list(vendor.regions)
    if not resource:
        return regions

    display_names = set(resource.get("locations") or [])
    supported = [
        region
        for region in regions
        if region.aliases and region.aliases[0] in display_names
    ]
    return supported or regions


@cachier(separate_files=True)
def _pg_capabilities_by_location(location: str) -> list[dict]:
    # example Capabilities - List By Location response:
    # {
    #     'value': [
    #         {
    #             'name': 'FlexibleServerCapabilities',
    #             'supportedServerEditions': [
    #                 {
    #                     'supportedServerSkus': [
    #                         {
    #                             'supportedFeatures': [],
    #                             'name': 'Standard_B1ms',
    #                             'vCores': 1,
    #                             'supportedIops': 640,
    #                             'supportedMemoryPerVcoreMb': 2048,
    #                             'supportedZones': ['1', '2', '3'],
    #                             'supportedHaMode': ['SameZone', 'ZoneRedundant']
    #                         },
    #                         # ...
    #                     ],
    #                     'name': 'Burstable',
    #                     'defaultSkuName': 'Standard_B2s',
    #                     'supportedStorageEditions': [
    #                         {
    #                             'name': 'ManagedDisk',
    #                             'defaultStorageSizeMb': 32768,
    #                             'supportedStorageMb': [
    #                                 {
    #                                     'supportedIops': 120,
    #                                     'storageSizeMb': 32768,
    #                                     'defaultIopsTier': 'P4',
    #                                     'supportedIopsTiers': [
    #                                         {'name': 'P4', 'iops': 120},
    #                                         {'name': 'P6', 'iops': 240},
    #                                         # ...
    #                                     ]
    #                                 },
    #                                 # ...
    #                             ]
    #                         },
    #                         # ...
    #                     ]
    #                 },
    #                 # ...
    #             ],
    #             'supportedServerVersions': [
    #                 {
    #                     'supportedFeatures': [],
    #                     'name': '11',
    #                     'supportedVersionsToUpgrade': [
    #                         '12',
    #                         '13',
    #                         '14',
    #                         '15',
    #                         '16',
    #                         '17',
    #                         '18'
    #                     ]
    #                 },
    #                 # ...
    #             ],
    #             'supportedFastProvisioningEditions': [],
    #             'supportedFeatures': [
    #                 {'name': 'FastProvisioning', 'status': 'Disabled'},
    #                 {'name': 'ZoneRedundantHa', 'status': 'Enabled'},
    #                 {'name': 'GeoBackup', 'status': 'Enabled'},
    #                 {'name': 'ZoneRedundantHaAndGeoBackup', 'status': 'Enabled'},
    #                 {'name': 'StorageAutoGrowth', 'status': 'Enabled'},
    #                 {'name': 'OnlineResize', 'status': 'Enabled'},
    #                 {'name': 'OfferRestricted', 'status': 'Disabled'},
    #                 {'name': 'IndexTuning', 'status': 'Enabled'},
    #                 {'name': 'Clusters', 'status': 'Enabled'},
    #                 {'name': 'AdaptiveAutoVacuumAutoApply', 'status': 'Enabled'},
    #                 {'name': 'ConfigTuning', 'status': 'Disabled'}
    #             ],
    #             'fastProvisioningSupported': 'Disabled',
    #             'geoBackupSupported': 'Enabled',
    #             'zoneRedundantHaSupported': 'Enabled',
    #             'zoneRedundantHaAndGeoBackupSupported': 'Enabled',
    #             'storageAutoGrowthSupported': 'Enabled',
    #             'onlineResizeSupported': 'Enabled',
    #             'indexTuningSupported': 'Enabled'
    #         }
    #     ]
    # }
    capabilities = []
    for capability in _postgresql_client().capabilities_by_location.list(
        location_name=location
    ):
        capabilities.append(capability.as_dict())
    return capabilities


def _pg_capabilities(location: str) -> list[SimpleNamespace]:
    def as_namespace(data):
        if isinstance(data, dict):
            return SimpleNamespace(
                **{key: as_namespace(value) for key, value in data.items()}
            )
        if isinstance(data, list):
            return [as_namespace(value) for value in data]
        return data

    return [as_namespace(item) for item in _pg_capabilities_by_location(location)]


def _pg_check_capabilities_parsed(vendor, capabilities_seen: int, parsed: int, what):
    """Fail loudly when capabilities were returned but nothing could be parsed.

    Some regions legitimately list no editions (e.g. OfferRestricted), but all
    regions doing so means the response shape changed (e.g. the 3.0.0 SDK
    switched `as_dict()` keys from snake_case to camelCase), which would
    otherwise silently sync 0 rows.
    """
    if capabilities_seen and not parsed:
        with sentry_capture_or_raise(vendor=vendor):
            raise ValueError(
                f"Got {capabilities_seen} PostgreSQL capabilities record(s), "
                f"but parsed no {what} from them. Did the API/SDK response format change?"
            )


def _pg_retail_prices(location: str) -> list[dict]:
    # example Azure Retail Prices response:
    # {
    #     'BillingCurrency': 'USD',
    #     'CustomerEntityId': 'Default',
    #     'CustomerEntityType': 'Retail',
    #     'Items': [
    #         {
    #             'currencyCode': 'USD',
    #             'tierMinimumUnits': 0.0,
    #             'retailPrice': 0.09,
    #             'unitPrice': 0.09,
    #             'armRegionName': 'eastus',
    #             'location': 'US East',
    #             'effectiveStartDate': '2026-08-01T00:00:00Z',
    #             'meterId': '0011f5c1-c6ee-50c2-9990-2d73251cf1c2',
    #             'meterName': 'Ultra Disk IOPS Provisioned IOPS',
    #             'productId': 'DZH318Z0DCRX',
    #             'skuId': 'DZH318Z0DCRX/00R2',
    #             'productName': 'Azure Database for PostgreSQL Flex Server Storage',
    #             'skuName': 'Ultra Disk IOPS',
    #             'serviceName': 'Azure Database for PostgreSQL',
    #             'serviceId': 'DZH3199QPQTD',
    #             'serviceFamily': 'Databases',
    #             'unitOfMeasure': '1/Month',
    #             'type': 'Consumption',
    #             'isPrimaryMeterRegion': True,
    #             'armSkuName': 'Ultra Disk IOPS'
    #         },
    #         # ...
    #     ],
    #     'NextPageLink': None,
    #     'Count': 140
    # }
    return _prices(
        "$filter=serviceName eq 'Azure Database for PostgreSQL' "
        f"and armRegionName eq '{location}' "
        "and priceType eq 'Consumption'"
    )


# Size-variant letters are not part of the retail series name (i isolated, m/t memory shape).
_PG_SERIES_SKIP_FEATURES = frozenset("imt")
# The l (low memory) is part of the series name in the D and F families (Dldsv5 is not
# Ddsv5), but not in the B and M families (B1ls is in Bs, M32ls in Ms). The m (memory
# intensive) is part of the series name in the F family (Famsv6 is not Fasv6).
_PG_SERIES_SKIP_LOW_MEMORY_FAMILIES = frozenset("BM")
_PG_SERIES_KEEP_MEMORY_FAMILIES = frozenset("F")
_PG_DATABASE_NAME_RE = recompile(
    r"(?i)^(?:Standard_|Basic_)?"
    r"(?P<family>DC|EC|[A-Z])"
    r"(?P<vcpus>\d+)"
    r"(?:-\d+)?"
    r"(?P<features>[a-z]*)"
    r"(?:_v(?P<version>\d*))?$"
)
_PG_FLAT_COMPUTE_SKUS = frozenset({"B1MS", "B2S"})
# Edition and vendor tokens are optional: e.g. "Flexible Server Mdsv2 Series Compute"
# and "General Purpose AMD Dadsv5 Series Compute".
_PG_PRODUCT_SERIES_RE = recompile(
    r"(?i)(?:(?:Confidential Compute|General Purpose|Memory Optimized|Memory Purpose|Burstable)\s+)?"
    r"(?:AMD\s+)?(?P<series>[A-Za-z0-9]+)\s+Series"
)
_PG_EDITION_PRODUCT_TOKENS = {
    "GeneralPurpose": ("general purpose",),
    "MemoryOptimized": ("memory optimized", "memory purpose"),
    "Burstable": ("burstable",),
}


def _pg_edition_family(edition_name: str | None) -> str | None:
    """Family of a PostgreSQL flexible server edition: the words of its API name.

    The capabilities API names the pricing tiers in CamelCase, e.g. Burstable,
    GeneralPurpose or MemoryOptimized, which are the pricing tiers of Azure Database
    for PostgreSQL flexible server:
    https://learn.microsoft.com/en-us/azure/postgresql/compute-storage/concepts-compute
    """
    if not edition_name:
        return None
    return recompile(r"(?<=[a-z])(?=[A-Z])").sub(" ", edition_name)


_PG_SKU_NAME_PREFIX = {
    "Burstable": "B",
    "GeneralPurpose": "GP",
    "MemoryOptimized": "MO",
}
_PG_STORAGE_RETAIL_TO_ID = {
    "storage data stored": "ManagedDisk",
    "premium ssd v2 storage data stored": "ManagedDiskV2",
    "ultra disk storage data stored": "UltraDisk",
    "backup storage lrs data stored": "BackupStorageLRS",
}
_PG_STORAGE_RETAIL_PRODUCTS = frozenset(
    {
        "azure database for postgresql flex server storage",
        "az db for postgresql flexible server storage",
        "azure database for postgresql flexible server backup storage",
    }
)
_PG_STORAGE_DESCRIPTIONS = {
    "ManagedDisk": "Premium SSD managed disk",
    "ManagedDiskV2": "Premium SSD v2 managed disk",
    "UltraDisk": "Ultra disk managed storage",
}
_PG_BACKUP_STORAGE_ID = "BackupStorageLRS"
_PG_UNSUPPORTED_STORAGE_REASON = (
    "Specified Storage Edition not supported in this region."
)
# Confidential Flexible Server SKUs carry securityProfile=ConfidentialVM in
# capabilities. ACC regions (West Europe, UAE North) are from:
# https://learn.microsoft.com/en-us/azure/postgresql/security/security-confidential-computing
# Other regions (e.g. Korea Central) still list DCadsv6/ECadsv6 with the same
# profile and null status.
_PG_CONFIDENTIAL_CAPABILITY_REGIONS = frozenset({"westeurope", "uaenorth"})
_PG_CAPABILITY_DISABLED_STATUSES = frozenset(
    {"disabled", "unavailable", "notavailable", "notavailablefordeployment"}
)


def _pg_supported_storage_ids(location: str) -> frozenset[str]:
    ids: set[str] = set()
    for capability in _pg_capabilities(location):
        for edition in getattr(capability, "supportedServerEditions", None) or []:
            for storage_edition in (
                getattr(edition, "supportedStorageEditions", None) or []
            ):
                if (
                    getattr(storage_edition, "reason", None)
                    == _PG_UNSUPPORTED_STORAGE_REASON
                ):
                    continue
                storage_id = storage_edition.name
                if storage_id:
                    ids.add(storage_id)
    return frozenset(ids)


def _pg_supported_storage_editions(edition) -> list:
    """Storage editions of a flexible server edition that can be used in one location.

    Storage editions marked as not supported in the location are skipped. Premium SSD v2
    is for the General Purpose and Memory Optimized editions only, although the API
    lists it for Burstable as well:
    https://learn.microsoft.com/en-us/azure/postgresql/compute-storage/concepts-storage-premium-ssd-v2
    """
    return [
        storage_edition
        for storage_edition in getattr(edition, "supportedStorageEditions", None) or []
        if getattr(storage_edition, "reason", None) != _PG_UNSUPPORTED_STORAGE_REASON
        and not (
            edition.name == "Burstable" and storage_edition.name == "ManagedDiskV2"
        )
    ]


def _pg_edition_storage_ids(edition) -> set[str]:
    """Data storage types of a flexible server edition in one location."""
    return {
        storage_edition.name
        for storage_edition in _pg_supported_storage_editions(edition)
        if storage_edition.name
    }


_PG_ARM_SERIES_RE = recompile(
    r"(?:General_Purpose|Memory_Optimized|Memory_Purpose|Confidential_Compute)_"
    r"([A-Za-z0-9]+?)(?:_Series_Compute|Series_Compute)"
)


def _parse_database_name(name: str) -> tuple[str, str, int, str | None]:
    """Parse a Flexible Server SKU into (series, family, vcpus, version).

    Series matches Retail product names: ``Standard_D16ds_v6`` → ``Ddsv6``,
    ``Standard_B1ms`` → ``Bs``, ``Standard_E192ids_v6`` → ``Edsv6``, the low memory
    ``Standard_D16lds_v5`` → ``Dldsv5`` (not ``Ddsv5``).
    https://learn.microsoft.com/en-us/azure/virtual-machines/vm-naming-conventions
    """
    match = _PG_DATABASE_NAME_RE.match(name)
    if match is None:
        raise ValueError(f"Database name '{name}' does not match the expected format.")
    family = match.group("family").upper()
    features = (match.group("features") or "").lower()
    skipped = _PG_SERIES_SKIP_FEATURES
    if family in _PG_SERIES_SKIP_LOW_MEMORY_FAMILIES:
        skipped = skipped | {"l"}
    if family in _PG_SERIES_KEEP_MEMORY_FAMILIES:
        skipped = skipped - {"m"}
    series_features = "".join(char for char in features if char not in skipped)
    version = match.group("version")
    series = f"{family}{series_features}"
    if version:
        series = f"{series}v{version}"
    return series, family, int(match.group("vcpus")), version


def _pg_lookup_retail_price(
    *,
    vendor,
    database_id: str,
    edition_name: str | None,
    prices_by_arm: dict[str, list[dict]],
) -> dict | None:
    parsed = None
    with sentry_capture_or_raise(vendor=vendor):
        parsed = _parse_database_name(database_id)

    # The public pricing page bills vCore series as the "1 vCore" meter x vCores.
    # Sized Standard_* meters are sometimes stale (e.g. australiacentral 96 vCore
    # kept 2023 prices, ~2x) or copy-pasted from another size (D8ds_v5 == D16ds_v5
    # in westcentralus), and the "vCore" series meter can lag behind as well.
    if parsed is not None and parsed[3]:
        series_re = recompile(rf"(?i)(?<![a-z0-9]){parsed[0]} Series Compute")
        for rows in prices_by_arm.values():
            for item in rows:
                if item.get("skuName") == "1 vCore" and series_re.search(
                    item.get("productName") or ""
                ):
                    return item

    if database_id in prices_by_arm:
        return prices_by_arm[database_id][0]

    alias = database_id.removeprefix("Standard_")
    if alias in prices_by_arm:
        return prices_by_arm[alias][0]
    if alias.upper() in prices_by_arm:
        return prices_by_arm[alias.upper()][0]

    if parsed is None:
        return None
    series, family, cores, version = parsed
    if not version:
        return None
    target_series = series.lower()
    edition_tokens = _PG_EDITION_PRODUCT_TOKENS.get(
        edition_name or "",
        ((edition_name or "").replace("_", " ").lower(),),
    )

    def edition_matches(product_name: str) -> bool:
        if not edition_name:
            return True
        product = product_name.lower()
        return any(token in product for token in edition_tokens)

    fixed_needle = f"_{cores}_vCore"
    for arm, rows in prices_by_arm.items():
        if fixed_needle not in arm or family.lower() not in arm.lower():
            continue
        if edition_matches(rows[0].get("productName") or ""):
            return rows[0]

    for arm, rows in prices_by_arm.items():
        if "Series_Compute" not in arm:
            continue
        series_match = _PG_ARM_SERIES_RE.search(arm)
        if series_match is None:
            continue
        arm_series = series_match.group(1).replace("_", "").lower()
        # Exact match only: substring would let dsv6 match ddsv6 / dasv6.
        if arm_series != target_series:
            continue
        if not edition_matches(rows[0].get("productName") or ""):
            continue
        for candidate in rows:
            if candidate.get("skuName") in ("1 vCore", "vCore"):
                return candidate
        return rows[0]

    # No full-instance SKU. Some series (e.g. DCadsv6) only publish a "1 vCore" meter.
    series_re = recompile(rf"(?i)(?<![a-z0-9]){target_series}(?![a-z0-9])")
    for rows in prices_by_arm.values():
        for item in rows:
            if item.get("meterName") != "1 vCore":
                continue
            product = item.get("productName") or ""
            if series_re.search(product) is None:
                continue
            if edition_name in _PG_EDITION_PRODUCT_TOKENS and not edition_matches(
                product
            ):
                continue
            return item

    return None


def _pg_hourly_compute_price(
    item: dict, vcpus: int | None, *, database_id: str | None = None
) -> float:
    price = float(item["retailPrice"])
    meter = item.get("meterName") or ""
    sku_name = item.get("skuName") or ""
    arm = item.get("armSkuName") or ""

    # Standard_B12ms meterName is "B12ms vCore", but retailPrice is already the
    # full instance hour. A sized arm `_Compute_16_vCore` is also the full hour.
    # `_Series_Compute_1_vCore` is still a per-vCore rate.
    if (
        arm.startswith("Standard_")
        or arm.upper() in _PG_FLAT_COMPUTE_SKUS
        or meter.upper() in _PG_FLAT_COMPUTE_SKUS
    ):
        return price
    sized_arm = recompile(r"_Compute_(\d+)_vCore$").search(arm)
    if sized_arm and sized_arm.group(1) != "1":
        return price
    if recompile(r"^\d+ vCore$").fullmatch(sku_name) and sku_name != "1 vCore":
        return price
    if (
        meter == "1 vCore"
        or meter == "vCore"
        or sku_name in ("1 vCore", "vCore")
        or "Series_Compute" in arm
    ):
        return price * (vcpus or 1)
    if database_id and database_id in (arm, database_id.removeprefix("Standard_")):
        return price
    return price


def _pg_engine_versions(capability) -> list[str]:
    versions = []
    for version in getattr(capability, "supportedServerVersions", None) or []:
        name = version.name
        if not name or getattr(version, "status", None) == "Disabled":
            continue
        versions.append(str(name))
    return versions


def inventory_databases(vendor):
    """List Azure Database for PostgreSQL Flexible Server types in all regions.

    Existence comes from Flexible Server capabilities (``supportedServerSkus``)
    plus concrete Retail ``Standard_*`` meters only for series already seen in
    capabilities (quota-hidden sizes within a real family). Per-vCore series
    meters are pricing-only and must not invent VM catalog sizes (e.g. ``DCasv5``
    / ``Dsv6`` vs deployable ``DCadsv5`` / ``Ddsv6``).

    SKUs with ``securityProfile`` ConfidentialVM are kept only when capabilities
    list them in an ACC region (West Europe / UAE North): other regions can
    advertise the same profile for non-startable shapes (e.g. Korea Central
    ``DCadsv6``) with no ``status``/``reason`` distinguishing them. SKUs with an
    explicit disabled capability status are skipped. When ``database_id`` is in
    capabilities, those supply vCPUs, memory, HA, engine versions, storage
    bounds, and autotuning; otherwise edition defaults apply and vCPUs/memory
    come from the matching VM.
    """
    # database_id -> fields that actually come from capabilities.
    caps_by_id: dict[str, dict] = {}
    caps_locations: dict[str, set[str]] = defaultdict(set)
    edition_caps: dict[str, dict] = {}
    # edition -> storage types available in any of the regions
    storage_ids_by_edition: dict[str, set[str]] = defaultdict(set)
    retail_concrete: dict[str, str] = {}
    servers_by_id = {}
    for server in vendor.servers:
        name = server.api_reference
        if not name or "-" in name:
            continue
        servers_by_id[name] = server

    capabilities_seen = 0
    regions = _pg_database_regions(vendor)
    vendor.progress_tracker.start_task(
        name="Scanning region(s) for database(s)", total=len(regions)
    )
    for region in regions:
        location = region.api_reference
        with sentry_capture_or_raise(vendor=vendor):
            for capability in _pg_capabilities(location):
                capabilities_seen += 1
                features = {
                    getattr(feature, "name", None): getattr(feature, "status", None)
                    == "Enabled"
                    for feature in getattr(capability, "supportedFeatures", None) or []
                }
                shared = {
                    "engine_versions": _pg_engine_versions(capability),
                    "storage_extra_autosize": {"Enabled": True, "Disabled": False}.get(
                        getattr(capability, "storageAutoGrowthSupported", None),
                        features.get("StorageAutoGrowth"),
                    ),
                    # IndexTuning → advice; AdaptiveAutoVacuumAutoApply → apply (vacuum GUCs).
                    # ConfigTuning may be Writes tuning, but it's not documented.
                    # https://learn.microsoft.com/en-us/azure/postgresql/monitor/concepts-autonomous-tuning
                    # https://learn.microsoft.com/en-us/azure/postgresql/monitor/concepts-adaptive-autovacuum
                    # https://learn.microsoft.com/en-us/azure/postgresql/monitor/concepts-intelligent-tuning
                    "autotuning_advice": features.get("IndexTuning", False),
                    "autotuning_apply": features.get(
                        "AdaptiveAutoVacuumAutoApply", False
                    ),
                }
                for edition in (
                    getattr(capability, "supportedServerEditions", None) or []
                ):
                    # Azure storageSizeMb values are MiB.
                    # Premium SSD v2 is General Purpose and Memory Optimized only, Burstable is capped by Premium SSD (~32 TiB).
                    # https://learn.microsoft.com/en-us/azure/postgresql/compute-storage/concepts-storage-premium-ssd-v2
                    sizes_gb = [
                        round(int(size_mb) / 1024 * _GIB_TO_GB)
                        for storage_edition in _pg_supported_storage_editions(edition)
                        for storage_mb in (
                            getattr(storage_edition, "supportedStorageMb", None) or []
                        )
                        for size_mb in (
                            getattr(storage_mb, "storageSizeMb", None),
                            getattr(storage_mb, "maximumStorageSizeMb", None),
                        )
                        if size_mb is not None
                    ]
                    storage_ids_by_edition[edition.name] |= _pg_edition_storage_ids(
                        edition
                    )
                    shared["storage_extra_min"] = min(sizes_gb, default=None)
                    shared["storage_extra_max"] = max(sizes_gb, default=None)
                    for sku in getattr(edition, "supportedServerSkus", None) or []:
                        status = getattr(sku, "status", None)
                        if (
                            status
                            and str(status).lower().replace("_", "")
                            in _PG_CAPABILITY_DISABLED_STATUSES
                        ):
                            continue
                        # https://learn.microsoft.com/en-us/azure/postgresql/high-availability/concepts-high-availability
                        # Burstable does not support HA (the API may still list modes).
                        ha_modes = {
                            getattr(mode, "value", str(mode))
                            for mode in getattr(sku, "supportedHaMode", None) or []
                        }
                        ha = [DatabaseHaLevel.NONE]
                        if edition.name != "Burstable":
                            if "ZoneRedundant" in ha_modes:
                                ha.append(DatabaseHaLevel.MULTI_ZONE)
                            if "SameZone" in ha_modes:
                                ha.append(DatabaseHaLevel.SINGLE_ZONE)
                        ha_strategy = [DatabaseHaStrategy.NONE]
                        if len(ha) > 1:
                            ha_strategy.append(DatabaseHaStrategy.PASSIVE_STANDBY)
                        previous = caps_by_id.get(sku.name)
                        if previous and DatabaseHaLevel.MULTI_ZONE in previous["ha"]:
                            ha = previous["ha"]
                        else:
                            ha = DatabaseHaLevel.ordered(ha)
                        security_profile = getattr(
                            sku, "securityProfile", None
                        ) or getattr(sku, "security_profile", None)
                        facts = {
                            **shared,
                            "edition": edition.name,
                            "vcpus": int(sku.vCores) if sku.vCores else None,
                            "memory_amount": (
                                int(sku.supportedMemoryPerVcoreMb * sku.vCores)
                                if sku.vCores and sku.supportedMemoryPerVcoreMb
                                else None
                            ),
                            "ha": ha,
                            "ha_strategy": DatabaseHaStrategy.ordered(ha_strategy),
                            # https://learn.microsoft.com/en-us/azure/reliability/reliability-database-postgresql
                            "sla": (
                                99.99
                                if DatabaseHaLevel.MULTI_ZONE in ha
                                else 99.95
                                if DatabaseHaLevel.SINGLE_ZONE in ha
                                else 99.9
                            ),
                            "security_profile": security_profile
                            or (previous or {}).get("security_profile"),
                        }
                        caps_by_id[sku.name] = facts
                        caps_locations[sku.name].add(location)
                        edition_caps[edition.name] = facts
        with sentry_capture_or_raise(vendor=vendor):
            for item in _pg_retail_prices(location):
                product = item.get("productName", "")
                product_l = product.lower()
                if (
                    "compute" not in product_l
                    or "cosmos" in product_l
                    or "single server" in product_l
                    or not (
                        "flexible server" in product_l or "flex server" in product_l
                    )
                ):
                    continue
                arm = item.get("armSkuName", "")
                series_match = _PG_PRODUCT_SERIES_RE.search(product)
                series_name = series_match["series"] if series_match else ""
                edition_name = next(
                    (
                        edition
                        for edition, tokens in _PG_EDITION_PRODUCT_TOKENS.items()
                        if any(token in product_l for token in tokens)
                    ),
                    "MemoryOptimized"
                    if series_name.startswith(("E", "M"))
                    else "GeneralPurpose",
                )
                if arm.startswith("Standard_") or arm.upper() in _PG_FLAT_COMPUTE_SKUS:
                    match = _PG_DATABASE_NAME_RE.match(arm)
                    if match is None:
                        continue
                    database_id = (
                        f"Standard_{match['family'].upper()}"
                        f"{match['vcpus']}{match['features'].lower()}"
                    )
                    if match["version"]:
                        database_id += f"_v{match['version']}"
                    retail_concrete.setdefault(database_id, edition_name)
                # Series meters (no Standard_* size) are ignored for existence;
                # they still price sizes via _pg_lookup_retail_price.
        vendor.progress_tracker.advance_task()
    vendor.progress_tracker.hide_task()
    _pg_check_capabilities_parsed(
        vendor, capabilities_seen, len(edition_caps), "server editions"
    )

    # Capabilities SKUs (confidential only from ACC regions), plus Retail sizes
    # that fill gaps inside series already offered by capabilities.
    wanted: dict[str, str] = {}
    for database_id, facts in caps_by_id.items():
        profile = (facts.get("security_profile") or "").lower()
        if profile.startswith("confidential") and not (
            caps_locations[database_id] & _PG_CONFIDENTIAL_CAPABILITY_REGIONS
        ):
            continue
        wanted[database_id] = facts["edition"]
    caps_series = {_parse_database_name(database_id)[0] for database_id in wanted}
    for database_id, edition_name in retail_concrete.items():
        series, _family, _vcpus, _version = _parse_database_name(database_id)
        if series not in caps_series:
            continue
        wanted.setdefault(database_id, edition_name)

    rows = []
    for database_id, edition_name in wanted.items():
        own = caps_by_id.get(database_id)
        facts = (
            own
            or edition_caps.get(edition_name)
            or next(iter(edition_caps.values()), None)
        )
        if facts is None:
            continue
        server = servers_by_id.get(database_id)
        series, _family, vcpus, _version = _parse_database_name(database_id)
        ha, ha_strategy, sla = facts["ha"], facts["ha_strategy"], facts["sla"]
        if own:
            edition_name = own["edition"]
            vcpus = own["vcpus"] or vcpus
            memory_amount = own["memory_amount"]
        else:
            if server and server.vcpus:
                vcpus = server.vcpus
            memory_amount = (
                int(server.memory_amount) if server and server.memory_amount else None
            )
            if edition_name == "Burstable" and edition_name not in edition_caps:
                ha, ha_strategy, sla = (
                    [DatabaseHaLevel.NONE],
                    [DatabaseHaStrategy.NONE],
                    99.9,
                )
        spec_parts = []
        if vcpus is not None:
            spec_parts.append(f"{vcpus} vCPU{'s' if vcpus != 1 else ''}")
        if memory_amount is not None:
            spec_parts.append(f"{memory_amount // 1024} GB RAM")
        description = f"PostgreSQL {edition_name}"
        if spec_parts:
            description += f" ({', '.join(spec_parts)})"
        name = database_id.removeprefix("Standard_")
        sku_prefix = _PG_SKU_NAME_PREFIX.get(edition_name)
        rows.append(
            {
                "vendor_id": vendor.vendor_id,
                "database_id": database_id,
                "name": name,
                "api_reference": database_id,
                # https://www.pulumi.com/registry/packages/azure/api-docs/postgresql/flexibleserver/
                "api_reference_object": {
                    "sku_name": (
                        f"{sku_prefix}_{database_id}" if sku_prefix else database_id
                    )
                },
                "display_name": name,
                "description": description,
                "server_id": server.server_id if server else None,
                "engine": DatabaseEngine.POSTGRESQL,
                "wire_protocol": DatabaseWireProtocol.POSTGRESQL,
                "engine_versions": facts["engine_versions"],
                "family": _pg_edition_family(edition_name),
                # the series of the server it runs on (e.g. Bv1 for B1ms), the parsed series
                # (the retail price series, e.g. Bs) if there is no such server
                "series": (server.series if server else None) or series,
                # unknown (None) for an edition the capabilities API did not list
                "compatible_storage_ids": (
                    sorted(storage_ids_by_edition[edition_name])
                    if edition_name in storage_ids_by_edition
                    else None
                ),
                "vcpus": vcpus,
                "memory_amount": memory_amount,
                "storage_size": None,
                "storage_extra_autosize": facts["storage_extra_autosize"],
                # https://learn.microsoft.com/en-us/azure/postgresql/backup-restore/concepts-backup-restore
                "scheduled_backups": True,
                "autotuning_advice": facts["autotuning_advice"],
                "autotuning_apply": facts["autotuning_apply"],
                # https://learn.microsoft.com/en-us/azure/postgresql/security/security-overview#data-protection
                "disk_encryption": True,
                # https://learn.microsoft.com/en-us/azure/postgresql/configure-maintain/concepts-major-version-upgrade
                "auto_upgrade_versions": True,
                # https://learn.microsoft.com/en-us/azure/postgresql/parameters/concepts-parameters
                "custom_config": True,
                # https://learn.microsoft.com/en-us/azure/postgresql/extensions/concepts-extensions-considerations
                "custom_extensions": True,
                "storage_extra_min": facts["storage_extra_min"],
                "storage_extra_max": facts["storage_extra_max"],
                "ha": ha,
                "ha_strategy": ha_strategy,
                # https://learn.microsoft.com/en-us/azure/postgresql/network/concepts-networking-public
                # https://learn.microsoft.com/en-us/azure/postgresql/network/concepts-networking-private
                # https://learn.microsoft.com/en-us/azure/postgresql/network/concepts-networking-private-link
                # https://learn.microsoft.com/en-us/azure/postgresql/flexible-server/how-to-configure-sign-in-azure-ad-authentication
                # https://learn.microsoft.com/en-us/azure/postgresql/flexible-server/how-to-connect-tls-ssl
                # https://learn.microsoft.com/en-us/azure/postgresql/flexible-server/concepts-data-encryption
                # https://learn.microsoft.com/en-us/azure/postgresql/flexible-server/concepts-audit
                "security_features": [
                    DatabaseSecurityFeature.IP_FILTERING,
                    DatabaseSecurityFeature.PRIVATE_NETWORK,
                    DatabaseSecurityFeature.NETWORK_PEERING,
                    DatabaseSecurityFeature.IDENTITY_BASED_AUTH,
                    DatabaseSecurityFeature.ENFORCED_TLS,
                    DatabaseSecurityFeature.CUSTOMER_MANAGED_KEYS,
                    DatabaseSecurityFeature.AUDIT_LOGGING,
                ],
                # https://learn.microsoft.com/en-us/azure/postgresql/read-replica/concepts-read-replicas
                "max_read_replicas": 0 if edition_name == "Burstable" else 5,
                # https://learn.microsoft.com/en-us/azure/postgresql/connectivity/concepts-pgbouncer
                "connection_pool": True,
                # https://learn.microsoft.com/en-us/azure/postgresql/monitor/concepts-monitoring
                "system_monitoring": True,
                # https://learn.microsoft.com/en-us/azure/postgresql/monitor/concepts-query-performance-insight
                "database_monitoring": True,
                "continuous_backups": 35,
                "sla": sla,
                # VM size retirements (e.g. B-series v1) are not announced for
                # Flexible Server compute, so don't inherit the VM lifecycle.
                "status": Status.ACTIVE,
            }
        )
    return rows


def inventory_database_prices(vendor):
    """List Azure Database for PostgreSQL Flexible Server on-demand prices from the Retail Pricing API.

    SKU catalog comes from ``vendor.databases`` (built by ``inventory_databases`` /
    capabilities). Per-region capabilities are not used for pricing: emit a row
    whenever Retail has a meter for a known instance in that region.

    OfferRestricted=Enabled means this subscription cannot list or provision
    Flexible Server SKUs there (empty supportedServerEditions), so capabilities
    give no confirmed region availability. Retail list prices may still exist;
    we keep those rows.
    https://learn.microsoft.com/en-us/azure/postgresql/troubleshoot/how-to-resolve-capacity-errors
    https://learn.microsoft.com/en-us/rest/api/postgresql/capabilities-by-location/list

    More information: <https://learn.microsoft.com/en-us/rest/api/cost-management/retail-prices/azure-retail-prices>.
    """
    items = []
    seen = set()
    regions = _pg_database_regions(vendor)
    vendor.progress_tracker.start_task(
        name="Scanning region(s) for database_price(s)", total=len(regions)
    )
    for region in regions:
        with sentry_capture_or_raise(vendor=vendor):
            prices_by_arm: dict[str, list[dict]] = defaultdict(list)
            for item in _pg_retail_prices(region.api_reference):
                arm = item.get("armSkuName", "")
                if arm and (
                    "compute" in item.get("productName", "").lower()
                    or arm.startswith("Standard_")
                    or arm.upper() in _PG_FLAT_COMPUTE_SKUS
                    or item.get("meterName", "").upper() in _PG_FLAT_COMPUTE_SKUS
                ):
                    prices_by_arm[arm].append(item)

            for database in vendor.databases:
                if not database.status.is_orderable:
                    continue
                price_item = _pg_lookup_retail_price(
                    vendor=vendor,
                    database_id=database.database_id,
                    # series of the database, e.g. Dsv3 to match the product names
                    edition_name=_parse_database_name(database.database_id)[0],
                    prices_by_arm=prices_by_arm,
                )
                if price_item is None:
                    continue
                base_price = _pg_hourly_compute_price(
                    price_item, database.vcpus, database_id=database.database_id
                )
                # https://azure.microsoft.com/pricing/details/postgresql/flexible-server/
                # HA bills primary + standby at the same rate (exactly 2x); SameZone
                # and ZoneRedundant cost the same. No separate retail HA meters.
                ha_levels = {DatabaseHaLevel(level) for level in database.ha or []}
                price_rows = [
                    (DatabaseHaLevel.NONE, DatabaseHaStrategy.NONE, base_price)
                ] + [
                    (level, DatabaseHaStrategy.PASSIVE_STANDBY, base_price * 2)
                    for level in (
                        DatabaseHaLevel.MULTI_ZONE,
                        DatabaseHaLevel.SINGLE_ZONE,
                    )
                    if level in ha_levels
                ]
                for ha, ha_strategy, price in price_rows:
                    key = (region.region_id, database.database_id, ha, ha_strategy)
                    if key in seen:
                        continue
                    seen.add(key)
                    items.append(
                        {
                            "vendor_id": vendor.vendor_id,
                            "region_id": region.region_id,
                            "database_id": database.database_id,
                            "allocation": Allocation.ONDEMAND,
                            "ha": ha,
                            "ha_strategy": ha_strategy,
                            "unit": PriceUnit.HOUR,
                            "price": price,
                            "price_upfront": 0,
                            "price_tiered": [],
                            "currency": price_item.get("currencyCode", "USD"),
                        }
                    )
        vendor.progress_tracker.advance_task()
    vendor.progress_tracker.hide_task()
    return items


def inventory_database_storages(vendor):
    """List all Azure Database for PostgreSQL Flexible Server storage options via the capabilities API."""
    storages: dict[str, dict] = {}
    capabilities_seen = 0
    regions = _pg_database_regions(vendor)
    vendor.progress_tracker.start_task(
        name="Scanning region(s) for database_storage(s)", total=len(regions)
    )
    for region in regions:
        location = region.api_reference
        with sentry_capture_or_raise(vendor=vendor):
            for capability in _pg_capabilities(location):
                capabilities_seen += 1
                for edition in (
                    getattr(capability, "supportedServerEditions", None) or []
                ):
                    for storage_edition in (
                        getattr(edition, "supportedStorageEditions", None) or []
                    ):
                        if (
                            getattr(storage_edition, "reason", None)
                            == _PG_UNSUPPORTED_STORAGE_REASON
                        ):
                            continue
                        storage_id = storage_edition.name
                        if not storage_id:
                            continue

                        sizes_mb: list[int] = []
                        max_iops_values: list[int] = []
                        max_throughput = None
                        default_mb = getattr(
                            storage_edition, "defaultStorageSizeMb", None
                        )
                        if default_mb is not None:
                            sizes_mb.append(int(default_mb))
                        for storage_mb in storage_edition.supportedStorageMb or []:
                            size = getattr(storage_mb, "storageSizeMb", None)
                            if size is not None:
                                sizes_mb.append(int(size))
                            maximum_size = getattr(
                                storage_mb, "maximumStorageSizeMb", None
                            )
                            if maximum_size is not None:
                                sizes_mb.append(int(maximum_size))
                            iops = getattr(storage_mb, "supportedIops", None)
                            if iops is not None:
                                max_iops_values.append(int(iops))
                            maximum_iops = getattr(
                                storage_mb, "supportedMaximumIops", None
                            )
                            if maximum_iops is not None:
                                max_iops_values.append(int(maximum_iops))
                            for tier in (
                                getattr(storage_mb, "supportedIopsTiers", None) or []
                            ):
                                tier_iops = getattr(tier, "iops", None)
                                if tier_iops is not None:
                                    max_iops_values.append(int(tier_iops))
                            throughput = getattr(
                                storage_mb, "supportedMaximumThroughput", None
                            )
                            if throughput is not None:
                                max_throughput = max(
                                    max_throughput or 0, int(throughput)
                                )

                        bounds = {
                            # Azure storageSizeMb values are MiB
                            "min_size": (
                                round(min(sizes_mb) / 1024 * _GIB_TO_GB)
                                if sizes_mb
                                else None
                            ),
                            "max_size": (
                                round(max(sizes_mb) / 1024 * _GIB_TO_GB)
                                if sizes_mb
                                else None
                            ),
                            "max_iops": (
                                max(max_iops_values) if max_iops_values else None
                            ),
                            "max_throughput": max_throughput,
                        }
                        merged = storages.setdefault(
                            storage_id,
                            {
                                "min_size": None,
                                "max_size": None,
                                "max_iops": None,
                                "max_throughput": None,
                            },
                        )
                        for key in (
                            "min_size",
                            "max_size",
                            "max_iops",
                            "max_throughput",
                        ):
                            left, right = merged.get(key), bounds.get(key)
                            if left is None:
                                merged[key] = right
                            elif right is not None:
                                merged[key] = (
                                    min(left, right)
                                    if key == "min_size"
                                    else max(left, right)
                                )
        vendor.progress_tracker.advance_task()
    vendor.progress_tracker.hide_task()
    _pg_check_capabilities_parsed(
        vendor, capabilities_seen, len(storages), "storage editions"
    )

    items = []
    for storage_id, bounds in sorted(storages.items()):
        description_parts = [_PG_STORAGE_DESCRIPTIONS.get(storage_id, storage_id)]
        min_size = bounds.get("min_size")
        max_size = bounds.get("max_size")
        if min_size is not None and max_size is not None:
            description_parts.append(f"{min_size}-{max_size} GB")
        elif min_size is not None:
            description_parts.append(f"from {min_size} GB")
        elif max_size is not None:
            description_parts.append(f"up to {max_size} GB")
        if bounds.get("max_iops") is not None:
            description_parts.append(f"up to {bounds['max_iops']} IOPS")
        if bounds.get("max_throughput") is not None:
            description_parts.append(
                f"up to {bounds['max_throughput']} MB/s throughput"
            )
        items.append(
            {
                "vendor_id": vendor.vendor_id,
                "database_storage_id": storage_id,
                "name": storage_id,
                "description": ", ".join(description_parts),
                "scope": DatabaseStorageScope.DATA,
                "min_size": bounds.get("min_size"),
                "max_size": bounds.get("max_size"),
                "max_iops": bounds.get("max_iops"),
                "max_throughput": bounds.get("max_throughput"),
            }
        )

    items.append(
        {
            "vendor_id": vendor.vendor_id,
            "database_storage_id": _PG_BACKUP_STORAGE_ID,
            "name": _PG_BACKUP_STORAGE_ID,
            "description": "Flexible Server backup storage (locally redundant)",
            # Backup SKU not in capabilities API; id matches retail Backup Storage LRS meter.
            # https://learn.microsoft.com/en-us/azure/postgresql/backup-restore/concepts-backup-restore
            "scope": DatabaseStorageScope.BACKUP,
            "redundancy": "LRS",
        }
    )
    return items


def inventory_database_storage_prices(vendor):
    """Look up Azure Database for PostgreSQL Flexible Server storage prices via the Azure Retail Prices API.

    For more information, see <https://learn.microsoft.com/en-us/rest/api/cost-management/retail-prices/azure-retail-prices>.
    """
    items = []
    regions = _pg_database_regions(vendor)
    vendor.progress_tracker.start_task(
        name="Scanning region(s) for database_storage_price(s)",
        total=len(regions),
    )
    for region in regions:
        location = region.api_reference
        with sentry_capture_or_raise(vendor=vendor):
            supported_storage_ids = _pg_supported_storage_ids(location)
            for item in _pg_retail_prices(location):
                product = (item.get("productName") or "").lower()
                meter = (item.get("meterName") or "").lower()
                storage_id = (
                    _PG_STORAGE_RETAIL_TO_ID.get(meter)
                    if product in _PG_STORAGE_RETAIL_PRODUCTS
                    else None
                )
                if not storage_id:
                    continue
                if (
                    storage_id != _PG_BACKUP_STORAGE_ID
                    and storage_id not in supported_storage_ids
                ):
                    continue
                multiplier = STORAGE_PRICE_UNIT_MAPPING.get(item.get("unitOfMeasure"))
                if multiplier is None:
                    continue
                items.append(
                    {
                        "vendor_id": vendor.vendor_id,
                        "region_id": region.region_id,
                        "database_storage_id": storage_id,
                        "unit": PriceUnit.GB_MONTH,
                        "price": float(item["retailPrice"]) * multiplier,
                        "price_upfront": 0,
                        "price_tiered": [],
                        "currency": item.get("currencyCode", "USD"),
                    }
                )
        vendor.progress_tracker.advance_task()
    vendor.progress_tracker.hide_task()
    return items
