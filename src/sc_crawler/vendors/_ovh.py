"""Inventory of OVHcloud Public Cloud via its API: servers, storages, traffic, IPv4 addresses and managed PostgreSQL, with their prices."""

from datetime import date
from functools import cache
from os import environ, getenv
from typing import Any, List, Optional

from cachier import cachier
from ovh import Client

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
    Disk,
    Hypervisor,
    PriceUnit,
    Status,
    StorageType,
    TrafficDirection,
)
from ..utils import (
    _HOURS_PER_MONTH,
    _MIB_PER_GIB,
    _MICROCENTS_PER_CURRENCY_UNIT,
    scmodels_to_dict,
)
from ..vendor_helpers import (
    disk_speed_totals,
    orderable_regions,
    region_status_from_rules,
    split_disk_speed,
    status_from_retirement_date,
)


@cache
def _client() -> Client:
    """Create an OVHcloud API client using a service account via OAuth2.

    Note that the classic API authentication flow with user approval is not
    supported due to its short token expiration and the need for user
    interaction.

    Environment variables required:
    - `OVH_ENDPOINT`: API endpoint (e.g. ovh-eu)
    - `OVH_CLIENT_ID`
    - `OVH_CLIENT_SECRET`
    """
    for ev in ["OVH_ENDPOINT", "OVH_CLIENT_ID", "OVH_CLIENT_SECRET"]:
        if ev not in environ:
            raise KeyError(f"Missing environment variable: {ev}")
    return Client()


@cachier(separate_files=True)
def _get_cached(path: str, **params) -> Any:
    """GET an API path, with the response cached on disk by cachier.

    Used for the slow (1+ sec) endpoints. The path (including the project id)
    and the query parameters are part of the cache key. Each response is stored
    in a separate file to avoid loading all the other (large) responses on each
    lookup.
    """
    return _client().get(path, **params)


@cache
def _get_project_id() -> str:
    """Get project ID from environment or first available project.

    Returns:
        str: Project ID from OVH_PROJECT_ID env var or first project in account.

    Raises:
        RuntimeError: If no projects defined as environment variable or found in OVHcloud account.
    """
    project_id = getenv("OVH_PROJECT_ID")
    if project_id:
        return project_id.strip()

    # fall back to first project in account (if any)
    # example GET /cloud/project response:
    # [
    #     '00000000000000000000000000000000'
    # ]
    projects = _client().get("/cloud/project")
    if not projects:
        raise RuntimeError("No projects defined/found in OVHcloud account")
    return projects[0]


@cache
def _get_regions(project_id: Optional[str] = None) -> list[str]:
    """Fetch available regions enabled for a project.

    The catalogue-based region extraction is preferred over this function in
    general, as it's more complete: not all regions might be enabled for a
    project.

    Regions offering neither compute (see `_is_compute_region`) nor managed
    databases (e.g. the `RBX-ARCHIVE` Cold Archive storage region) are skipped.

    Args:
        project_id: Project ID to use for listing regions. Defaults to the first project in the account if not provided.

    Returns:
        List of region codes
    """
    try:
        # example GET /cloud/project/{serviceName}/region response:
        # [
        #     'AP-SOUTH-MUM',
        #     'AP-SOUTH-MUM-1',
        #     'AP-SOUTHEAST-SYD',
        #     # ...
        # ]
        regions = _client().get(
            f"/cloud/project/{project_id or _get_project_id()}/region"
        )
    except Exception as e:
        raise Exception(f"Failed to fetch regions for project {project_id}: {e}") from e
    # pass the project id on only when provided to reuse the cached responses
    project_args = (project_id,) if project_id else ()
    compute_regions = {r for r in regions if _is_compute_region(r, *project_args)}
    if len(compute_regions) == len(regions):
        return regions
    # managed databases are not listed as a region service
    database_regions = {
        offer["region"] for offer in _get_database_availability(*project_args)
    }
    return [r for r in regions if r in compute_regions or r in database_regions]


@cache
def _get_region(region_name: str, project_id: Optional[str] = None) -> dict:
    """Fetch region details.

    Args:
        region_name: Name of the region to fetch details for.
        project_id: Project ID to use for listing regions. Defaults to the first project in the account if not provided.

    Returns:
        Region dictionary.
    """
    project_id = project_id or _get_project_id()
    # example GET /cloud/project/{serviceName}/region/{regionName} response:
    # {
    #     'name': 'EU-SOUTH-MIL',
    #     'continentCode': 'EU',
    #     'datacenterLocation': 'MIL',
    #     'status': 'UP',
    #     'type': 'region-3-az',
    #     'services': [
    #         {
    #             'name': 'share',
    #             'status': 'UP',
    #             'endpoint': 'https://share.eu-south-mil.caas.ovh.net/v2'
    #         },
    #         # ...
    #         {
    #             'name': 'instance',
    #             'status': 'UP',
    #             'endpoint': 'https://compute.eu-south-mil.cloud.ovh.net/v2.1/00000000000000000000000000000000'
    #         },
    #         # ...
    #     ],
    #     'ipCountries': [
    #         'it'
    #     ],
    #     'countryCode': 'it',
    #     'availabilityZones': [
    #         'eu-south-mil-a',
    #         'eu-south-mil-b',
    #         'eu-south-mil-c'
    #     ]
    # }
    return _get_cached(f"/cloud/project/{project_id}/region/{region_name}")


def _is_compute_region(region_name: str, project_id: Optional[str] = None) -> bool:
    """Check if a region offers instances and block storage.

    3AZ regions do not list the `volume` service, but offer block storage
    as per <https://www.ovhcloud.com/en/public-cloud/regions-availability/>.
    Storage-only regions (e.g. `GRA`, `RBX-ARCHIVE`) list only Object Storage
    related services.
    """
    project_args = (project_id,) if project_id else ()
    services = {s["name"] for s in _get_region(region_name, *project_args)["services"]}
    return bool(services & {"instance", "volume"})


@cache
def _get_volume_types(region_name: str, project_id: Optional[str] = None) -> list[dict]:
    """Fetch block storage volume types available in a region.

    Args:
        region_name: Name of the region to list volume types for.
        project_id: Project ID to use for listing volume types. Defaults to the first project in the account if not provided.

    Returns:
        List of volume type dictionaries.
    """
    project_id = project_id or _get_project_id()
    # example GET /cloud/project/{serviceName}/region/{regionName}/volumeType response:
    # [
    #     {'name': 'high-speed-gen2-luks'},
    #     {'name': 'high-speed-luks'},
    #     {'name': 'classic-luks'},
    #     {'name': 'high-speed-gen2'},
    #     {'name': 'high-speed'},
    #     {'name': 'classic'}
    # ]
    return _get_cached(f"/cloud/project/{project_id}/region/{region_name}/volumeType")


def _get_region_storage_ids(region_name: str) -> set[str]:
    """Storage ids available in a region.

    Encrypted (`-luks`) volume types are variants of the same storage. 3AZ
    regions list `classic-multiattach` instead of `classic`.
    """
    return {
        t["name"].removesuffix("-luks").removesuffix("-multiattach")
        for t in _get_volume_types(region_name)
    }


def _flavor_availability() -> dict[tuple[str, str], bool]:
    """Whether a flavor's hourly plan is available, by (region, plan code).

    The flavor API can list the same flavor/region more than once.
    """
    availability: dict[tuple[str, str], bool] = {}
    for flavor in _get_flavors():
        plan_code = (flavor.get("planCodes") or {}).get("hourly")
        if plan_code:
            key = (flavor["region"], plan_code)
            availability[key] = availability.get(key, False) or bool(
                flavor.get("available")
            )
    return availability


@cache
def _get_flavors(project_id: Optional[str] = None) -> list[dict]:
    """Fetch instance flavors available to a project.

    Args:
        project_id: Project ID to use for listing flavors. Defaults to the first project in the account if not provided.

    Returns:
        List of flavor dictionaries.
    """
    project_id = project_id or _get_project_id()
    # example GET /cloud/project/{serviceName}/flavor response:
    # [
    #     {
    #         'id': 'b9ce7433-fbc9-47a4-a369-f789f3c5607e',
    #         'name': 'b2-7',
    #         'region': 'SBG7',
    #         'ram': 7,
    #         'disk': 50,
    #         'vcpus': 2,
    #         'type': 'ovh.ssd.eg',
    #         'osType': 'linux',
    #         'inboundBandwidth': 250,
    #         'outboundBandwidth': 250,
    #         'available': True,
    #         'planCodes': {
    #             'monthly': 'b2-7.monthly.postpaid',
    #             'hourly': 'b2-7.consumption',
    #             'license': None
    #         },
    #         'capabilities': [
    #             {
    #                 'name': 'resize',
    #                 'enabled': True
    #             },
    #             {
    #                 'name': 'snapshot',
    #                 'enabled': True
    #             },
    #             {
    #                 'name': 'volume',
    #                 'enabled': True
    #             },
    #             {
    #                 'name': 'failoverip',
    #                 'enabled': True
    #             }
    #         ],
    #         'quota': 800
    #     },
    #     # ...
    # ]
    return _client().get(f"/cloud/project/{project_id}/flavor")


@cache
def _get_catalog(subsidiary: str = getenv("OVH_SUBSIDIARY", "IE")) -> dict:
    """Fetch service catalog.

    Args:
        subsidiary: OVH subsidiary to use for fetching the public catalog.

    Returns:
        Catalog dictionary with plans and addons.
    """
    # example GET /order/catalog/public/cloud response:
    # {
    #     'catalogId': 9694,
    #     'locale': {
    #         'currencyCode': 'EUR',
    #         'subsidiary': 'IE',
    #         'taxRate': 23
    #     },
    #     'plans': [
    #         {
    #             'planCode': 'credit',
    #             'invoiceName': 'Public Cloud credit',
    #             'addonFamilies': [],
    #             'product': 'voucher',
    #             'pricingType': 'purchase',
    #             'consumptionConfiguration': None,
    #             'pricings': [
    #                 {
    #                     'phase': 0,
    #                     'capacities': [
    #                         'installation'
    #                     ],
    #                     'commitment': 0,
    #                     'description': 'purchase (only applicable 1 time)',
    #                     'interval': 0,
    #                     'intervalUnit': 'none',
    #                     'quantity': {
    #                         'min': 1,
    #                         'max': None
    #                     },
    #                     'repeat': {
    #                         'min': 1,
    #                         'max': 1
    #                     },
    #                     'price': 1000000,
    #                     'formattedPrice': '€ 0.01',
    #                     'tax': 230000,
    #                     'mode': 'default',
    #                     'strategy': 'tiered',
    #                     'mustBeCompleted': False,
    #                     'type': 'purchase',
    #                     'promotions': [],
    #                     'engagementConfiguration': None
    #                 }
    #             ],
    #             'configurations': [
    #                 {
    #                     'name': 'type',
    #                     'isCustom': False,
    #                     'isMandatory': True,
    #                     'values': [
    #                         'public_cloud'
    #                     ]
    #                 }
    #             ],
    #             'family': None,
    #             'blobs': None
    #         },
    #         # ...
    #     ],
    #     'products': [
    #         {
    #             'name': 'publiccloud-instance',
    #             'description': 'Public Cloud Instance',
    #             'blobs': None,
    #             'configurations': [
    #                 {
    #                     'name': 'instanceParams',
    #                     'isCustom': True,
    #                     'isMandatory': False,
    #                     'values': None
    #                 },
    #                 {
    #                     'name': 'instanceId',
    #                     'isCustom': True,
    #                     'isMandatory': False,
    #                     'values': None
    #                 }
    #             ]
    #         },
    #         # ...
    #     ],
    #     'addons': [
    #         {
    #             'planCode': 'h100-760.consumption',
    #             'invoiceName': 'h100-760',
    #             'addonFamilies': [
    #                 {
    #                     'name': 'local-storage',
    #                     'exclusive': False,
    #                     'mandatory': False,
    #                     'addons': [
    #                         'instance.local-storage-free-gb.hour.consumption'
    #                     ],
    #                     'default': None
    #                 }
    #             ],
    #             'product': 'publiccloud-instance',
    #             'pricingType': 'consumption',
    #             'consumptionConfiguration': {
    #                 'billingStrategy': 'ping',
    #                 'prorataUnit': 'second',
    #                 'pingEndPolicy': 'prorata'
    #             },
    #             'pricings': [
    #                 {
    #                     'phase': 0,
    #                     'capacities': [
    #                         'consumption'
    #                     ],
    #                     'commitment': 0,
    #                     'description': 'hourly prices',
    #                     'interval': 1,
    #                     'intervalUnit': 'hour',
    #                     'quantity': {
    #                         'min': 1,
    #                         'max': None
    #                     },
    #                     'repeat': {
    #                         'min': 1,
    #                         'max': None
    #                     },
    #                     'price': 560000000,
    #                     'formattedPrice': '€ 5.60',
    #                     'tax': 128800000,
    #                     'mode': 'default',
    #                     'strategy': 'tiered',
    #                     'mustBeCompleted': False,
    #                     'type': 'consumption',
    #                     'promotions': [],
    #                     'engagementConfiguration': None
    #                 }
    #             ],
    #             'configurations': [],
    #             'family': None,
    #             'blobs': {
    #                 'commercial': {
    #                     'brick': 'gpu',
    #                     'brickSubtype': None,
    #                     'name': 'h100-760',
    #                     'price': {
    #                         'interval': 'PT1H',
    #                         'precision': 4,
    #                         'unit': 'h'
    #                     }
    #                 },
    #                 'tags': [
    #                     'active'
    #                 ],
    #                 'technical': {
    #                     'bandwidth': {
    #                         'guaranteed': False,
    #                         'level': 16000,
    #                         'unlimited': False
    #                     },
    #                     'cpu': {
    #                         'cores': 60,
    #                         'frequency': 3,
    #                         'model': 'vCore',
    #                         'type': 'vCore'
    #                     },
    #                     'gpu': {
    #                         'memory': {
    #                             'interface': 'HBM2',
    #                             'size': 80
    #                         },
    #                         'model': 'H100',
    #                         'number': 2
    #                     },
    #                     'memory': {
    #                         'size': 760
    #                     },
    #                     'name': 'h100-760',
    #                     'os': {
    #                         'family': 'linux'
    #                     },
    #                     'storage': {
    #                         'disks': [
    #                             {
    #                                 'capacity': 200,
    #                                 'number': 1,
    #                                 'technology': 'NVMe'
    #                             },
    #                             {
    #                                 'capacity': 3840,
    #                                 'number': 2,
    #                                 'technology': 'NVMe Passthrough'
    #                             }
    #                         ],
    #                         'raid': 'local'
    #                     },
    #                     'vrack': {
    #                         'guaranteed': False,
    #                         'level': 16000,
    #                         'unlimited': False
    #                     }
    #                 }
    #             }
    #         },
    #         # ...
    #     ],
    #     'planFamilies': [
    #         {
    #             'name': 'project'
    #         }
    #     ]
    # }
    return _get_cached("/order/catalog/public/cloud", ovhSubsidiary=subsidiary)


@cache
def _get_database_availability(project_id: Optional[str] = None) -> list[dict]:
    """Fetch Public Cloud Databases availability combinations.

    Endpoint: `GET /cloud/project/{serviceName}/database/availability`
    https://eu.api.ovh.com/console/?section=%2Fcloud&branch=v1#get-/cloud/project/-serviceName-/database/availability
    """
    project_id = project_id or _get_project_id()
    # example GET /cloud/project/{serviceName}/database/availability response:
    # [
    #     {
    #         'category': 'operational',
    #         'engine': 'postgresql',
    #         'version': '15',
    #         'region': 'AP-SOUTH-MUM',
    #         'plan': 'production',
    #         'backups': {
    #             'available': True,
    #             'retentionDays': 14
    #         },
    #         'lifecycle': {
    #             'status': 'STABLE',
    #             'startDate': '2026-02-16',
    #             'endOfLife': '2027-11-11',
    #             'endOfSale': '2027-05-12'
    #         },
    #         'specifications': {
    #             'flavor': 'b3-8',
    #             'network': 'private',
    #             'nodes': {
    #                 'minimum': 2,
    #                 'maximum': 2
    #             },
    #             'storage': {
    #                 'minimum': {
    #                     'unit': 'GB',
    #                     'value': 160
    #                 },
    #                 'maximum': {
    #                     'unit': 'GB',
    #                     'value': 800
    #                 },
    #                 'step': {
    #                     'unit': 'GB',
    #                     'value': 10
    #                 },
    #                 'typeSelection': [
    #                     {
    #                         'if': [
    #                             {
    #                                 'key': 'size',
    #                                 'operation': 'gt',
    #                                 'value': 100
    #                             }
    #                         ],
    #                         'then': 'high-speed-gen2'
    #                     }
    #                 ]
    #             }
    #         },
    #         'planCode': 'postgresql-production-b3-8.hour.consumption',
    #         'planCodeStorage': 'postgresql-production-additionnal-storage-gb.hour.consumption',
    #         'planCodes': None,
    #         'default': False,
    #         'backup': 'automatic',
    #         'backupRetentionDays': 14,
    #         'status': 'STABLE',
    #         'startDate': '2026-02-16',
    #         'endOfLife': None,
    #         'upstreamEndOfLife': None,
    #         'flavor': 'b3-8',
    #         'network': 'private',
    #         'minNodeNumber': 2,
    #         'maxNodeNumber': 2,
    #         'minDiskSize': 160,
    #         'maxDiskSize': 800,
    #         'stepDiskSize': 10
    #     },
    #     # ...
    # ]
    return _get_cached(f"/cloud/project/{project_id}/database/availability")


@cache
def _get_database_capabilities(project_id: Optional[str] = None) -> dict:
    """Fetch Public Cloud Databases engine, plan, and flavor capabilities.

    Endpoint: `GET /cloud/project/{serviceName}/database/capabilities`
    https://eu.api.ovh.com/console/?section=%2Fcloud&branch=v1#get-/cloud/project/-serviceName-/database/capabilities
    """
    project_id = project_id or _get_project_id()
    # example GET /cloud/project/{serviceName}/database/capabilities response:
    # {
    #     'engines': [
    #         {
    #             'name': 'postgresql',
    #             'storage': 'replicated',
    #             'versions': [
    #                 '14',
    #                 '15',
    #                 '16',
    #                 '17',
    #                 '18'
    #             ],
    #             'defaultVersion': '18',
    #             'description': 'object-relational database management system',
    #             'sslModes': [
    #                 'require'
    #             ],
    #             'category': 'operational'
    #         },
    #         # ...
    #     ],
    #     'plans': [
    #         {
    #             'lifecycle': {
    #                 'status': 'STABLE',
    #                 'startDate': '2023-12-07'
    #             },
    #             'name': 'production',
    #             'description': 'Production grade plan',
    #             'backupRetention': 'P14D',
    #             'order': 4,
    #             'tags': []
    #         },
    #         # ...
    #     ],
    #     'flavors': [
    #         {
    #             'lifecycle': {
    #                 'status': 'STABLE',
    #                 'startDate': '2024-02-01'
    #             },
    #             'name': 'b3-8',
    #             'generation': 'Gen 3',
    #             'core': 2,
    #             'memory': 8,
    #             'storage': 50,
    #             'specifications': {
    #                 'core': 2,
    #                 'memory': {
    #                     'unit': 'GB',
    #                     'value': 8
    #                 },
    #                 'storage': {
    #                     'unit': 'GB',
    #                     'value': 50
    #                 }
    #             },
    #             'order': 0,
    #             'tags': []
    #         },
    #         # ...
    #     ],
    #     'options': [
    #         {
    #             'name': 'databaseName',
    #             'type': 'string'
    #         }
    #     ],
    #     'regions': [
    #         'SGP',
    #         'EU-WEST-PAR',
    #         'EU-SOUTH-MIL',
    #         # ...
    #     ],
    #     'disks': [
    #         'high-speed-gen2',
    #         'high-speed'
    #     ],
    #     'diskTypes': [
    #         {
    #             'name': 'high-speed-gen2',
    #             'regions': [
    #                 'AP-SOUTH-MUM',
    #                 'BHS',
    #                 'DE',
    #                 # ...
    #             ],
    #             'specs': {
    #                 'iops': {
    #                     'min': 3000,
    #                     'max': 20000,
    #                     'perGB': 30
    #                 },
    #                 'throughput': {
    #                     'min': 50,
    #                     'max': 512,
    #                     'perGB': 0.5
    #                 }
    #             }
    #         },
    #         # ...
    #     ]
    # }
    return _client().get(f"/cloud/project/{project_id}/database/capabilities")


# Server family by the `brickSubtype` of the catalog `blobs.commercial`, with the
# wording of the ranges on the pricing page. GPU flavors have the `gpu` brick and no
# subtype. Legacy flavors have no `commercial` data at all, so they have no family.
# https://www.ovhcloud.com/en/public-cloud/prices/
_BRICK_SUBTYPE_FAMILY = {
    "general-purpose": "General Purpose",
    "cpu": "Compute Optimized",
    "ram": "Memory Optimized",
    "iops": "Storage Optimized",
    "discovery": "Discovery",
    "metal": "Metal",
}


# Since 2026-10-01, the local storage of Gen3 (B3, C3, R3) instances and the
# public IPv4 of all instance ranges are billed separately from the (unchanged)
# hourly instance price:
# https://blog.ovhcloud.com/en/posts/public-cloud-pricing-update-october-2026/
# The local storage price is taken from the public catalog, falling back to the
# announced price while it's still listed at 0 (as of 2026-10-29), and the IPv4
# price is from the announcement, as the catalog lists the
# "publiccloud-publicip-ip" product as "included".
_GEN3_FAMILIES = ("b3", "c3", "r3")
_GEN3_LOCAL_STORAGE_PLAN = "instance.local-storage-gen3-gb.hour.consumption"
_GEN3_LOCAL_STORAGE_GB_HOUR_PRICE = 0.0001458
_IPV4_HOUR_PRICE = 0.0027


def _is_gen3(server_id: str) -> bool:
    """Check if an instance type is Gen3 with separately billed local storage."""
    return server_id.split("-")[0] in _GEN3_FAMILIES


def _get_flex_flavors() -> dict[str, int]:
    """Map flex flavor names to their local disk size (GB).

    Flex flavors come with a fixed 50 GB local disk (so they can be resized to
    smaller flavors as well) and share the hourly plan code with the related
    classic flavor, thus they are only listed in the flavor API. Flex flavors
    with the same disk size as the classic flavor are skipped as duplicates.
    """
    flavors = [f for f in _get_flavors() if f["osType"] == "linux"]
    classic_disks = {
        f["name"]: f["disk"] for f in flavors if not f["name"].endswith("-flex")
    }
    return {
        f["name"]: f["disk"]
        for f in flavors
        if f["name"].endswith("-flex")
        and f["disk"] != classic_disks.get(f["name"].removesuffix("-flex"))
    }


def _get_catalog_hourly_price(plan_code: str) -> float:
    """Hourly price of a catalog addon, or 0 if missing."""
    addon = next(
        (a for a in _get_catalog()["addons"] if a["planCode"] == plan_code), None
    )
    if not addon or not addon.get("pricings"):
        return 0
    return addon["pricings"][0]["price"] / _MICROCENTS_PER_CURRENCY_UNIT


def _get_server_family(commercial: dict) -> str | None:
    """Map the catalog `commercial` data of a flavor to the server family.

    Returns None for flavors without a known category, so no family is guessed.
    """
    if commercial.get("brick") == "gpu":
        return "Cloud GPU"
    return _BRICK_SUBTYPE_FAMILY.get(commercial.get("brickSubtype"))


def _get_server_series(server_id: str) -> str | None:
    """Server series from the flavor name prefix, e.g. b3 for b3-16, l40s for l40s-90.

    Flavors of the same prefix are kept together, e.g. t1-le-45 is in the t1 series.
    """
    return server_id.lower().split("-")[0] or None


def _get_gpu_info(
    flavor_name: str,
) -> tuple[int, int | None, str | None, str | None, str | None]:
    """Map GPU flavor name to GPU specs based on verified data.

    GPU Memory Specifications (retrieved 2025-11-19):
    OVHcloud Prices Page: https://www.ovhcloud.com/en/public-cloud/prices/
    OVHcloud Product Page: https://www.ovhcloud.com/en/public-cloud/gpu/
    - A10: 24GB GDDR6
    - Quadro RTX 5000: 16GB GDDR6
    - Tesla V100: 16GB HBM2
    - Tesla V100S: 32GB HBM2
    - L4: 24GB GDDR6
    - L40S: 48GB GDDR6
    - H100: 80GB HBM3
    - A100: 80GB HBM2e

    GPU Architecture Information (retrieved 2025-11-19):
    Source: NVIDIA Official Product Pages and Architecture Whitepapers
    - H100: Hopper Architecture - https://www.nvidia.com/en-us/data-center/h100/
    - A100: Ampere Architecture - https://www.nvidia.com/en-us/data-center/a100/
    - A10: Ampere Architecture - https://www.nvidia.com/en-us/data-center/products/a10-gpu/
    - L40S: Ada Lovelace Architecture - https://www.nvidia.com/en-us/data-center/l40s/
    - L4: Ada Lovelace Architecture - https://www.nvidia.com/en-us/data-center/l4/
    - Tesla V100/V100S: Volta Architecture - https://www.nvidia.com/en-us/data-center/v100/
    - Quadro RTX 5000: Turing Architecture - https://www.nvidia.com/en-us/design-visualization/quadro/rtx-5000/

    Instance Specifications (from OVHcloud Cloud Manager, retrieved 2025-11-19):
    GPU counts per instance type and system configurations (vCores, RAM, storage)
    are documented in individual GPU mapping comments below.

    Returns:
        tuple: (gpu_count, gpu_memory_total, gpu_manufacturer, gpu_family, gpu_model)
               or (0, None, None, None, None) if not a GPU instance
    """
    name_lower = flavor_name.lower()

    # Parse GPU instance naming pattern: <gpu_model>-<instance_size>

    # NVIDIA H100 (80GB HBM3 per GPU) - Hopper Architecture
    # OVHcloud instances (source: OVHcloud Cloud Manager, 2025-11-19):
    # - h100-380: 1x H100, 380 GB RAM, 30 vCores (3 GHz), 200 GB + 3.84 TB NVMe Passthrough, 8,000 Mbit/s
    # - h100-760: 2x H100, 760 GB RAM, 60 vCores (3 GHz), 200 GB + 2x 3.84 TB NVMe Passthrough, 16,000 Mbit/s
    # - h100-1520: 4x H100, 1,520 GB RAM, 120 vCores (3 GHz), 200 GB + 4x 3.84 TB NVMe Passthrough, 25,000 Mbit/s
    if name_lower.startswith("h100-"):
        try:
            size = int(name_lower.split("-")[1])
            gpu_count = size // 380
            return gpu_count, gpu_count * 80 * _MIB_PER_GIB, "NVIDIA", "Hopper", "H100"
        except (IndexError, ValueError):
            return 0, None, None, None, None

    # NVIDIA A100 (80GB HBM2e per GPU) - Ampere Architecture
    # - a100-180: 1x A100, 180 GB RAM, 15 vCores, 300 GB NVMe, 8,000 Mbit/s
    # - a100-360: 2x A100, 360 GB RAM, 30 vCores, 500 GB NVMe, 16,000 Mbit/s
    # - a100-720: 4x A100, 720 GB RAM, 60 vCores, 500 GB NVMe, 25,000 Mbit/s
    if name_lower.startswith("a100-"):
        try:
            size = int(name_lower.split("-")[1])
            gpu_count = size // 180
            return gpu_count, gpu_count * 80 * _MIB_PER_GIB, "NVIDIA", "Ampere", "A100"
        except (IndexError, ValueError):
            return 0, None, None, None, None

    # NVIDIA A10 Tensor Core GPU (24GB GDDR6 per GPU) - Ampere Architecture
    # OVHcloud instances:
    # - a10-45: 1x A10, 45 GB RAM, 30 vCores (3.3 GHz), 400 GB SSD, 8,000 Mbit/s
    # - a10-90: 2x A10, 90 GB RAM, 60 vCores (3.3 GHz), 400 GB SSD, 16,000 Mbit/s
    # - a10-180: 4x A10, 180 GB RAM, 120 vCores (3.3 GHz), 400 GB SSD, 25,000 Mbit/s
    if name_lower.startswith("a10-"):
        try:
            size = int(name_lower.split("-")[1])
            gpu_count = size // 45
            return gpu_count, gpu_count * 24 * _MIB_PER_GIB, "NVIDIA", "Ampere", "A10"
        except (IndexError, ValueError):
            return 0, None, None, None, None

    # NVIDIA L40S (48GB GDDR6 per GPU) - Ada Lovelace Architecture
    # OVHcloud instances:
    # - l40s-90: 1x L40S, 90 GB RAM, 15 vCores (2.75 GHz), 400 GB NVMe, 8,000 Mbit/s
    # - l40s-180: 2x L40S, 180 GB RAM, 30 vCores (2.75 GHz), 400 GB NVMe, 16,000 Mbit/s
    # - l40s-360: 4x L40S, 360 GB RAM, 60 vCores (2.75 GHz), 400 GB NVMe, 25,000 Mbit/s
    if name_lower.startswith("l40s-"):
        try:
            size = int(name_lower.split("-")[1])
            gpu_count = size // 90
            return (
                gpu_count,
                gpu_count * 48 * _MIB_PER_GIB,
                "NVIDIA",
                "Ada Lovelace",
                "L40S",
            )
        except (IndexError, ValueError):
            return 0, None, None, None, None

    # NVIDIA L4 Tensor Core GPU (24GB GDDR6 per GPU) - Ada Lovelace Architecture
    # OVHcloud instances:
    # - l4-90: 1x L4, 90 GB RAM, 22 vCores (2.75 GHz), 400 GB NVMe, 8,000 Mbit/s
    # - l4-180: 2x L4, 180 GB RAM, 45 vCores (2.75 GHz), 400 GB NVMe, 16,000 Mbit/s
    # - l4-360: 4x L4, 360 GB RAM, 90 vCores (2.75 GHz), 400 GB NVMe, 25,000 Mbit/s
    if name_lower.startswith("l4-"):
        try:
            size = int(name_lower.split("-")[1])
            gpu_count = size // 90
            return (
                gpu_count,
                gpu_count * 24 * _MIB_PER_GIB,
                "NVIDIA",
                "Ada Lovelace",
                "L4",
            )
        except (IndexError, ValueError):
            return 0, None, None, None, None

    # NVIDIA Tesla V100S (32GB HBM2 per GPU) - Volta Architecture
    # OVHcloud instances - Standard series:
    # - t2-45: 1x V100S, 45 GB RAM, 15 vCores (2.9 GHz), 400 GB NVMe, 2,000 Mbit/s
    # - t2-90: 2x V100S, 90 GB RAM, 30 vCores (2.9 GHz), 800 GB NVMe, 4,000 Mbit/s
    # - t2-180: 4x V100S, 180 GB RAM, 60 vCores (2.9 GHz), 50 GB + 2x 2 TB NVMe Passthrough, 10,000 Mbit/s
    # OVHcloud instances - Limited Edition (LE) series:
    # - t2-le-45: 1x V100S, 45 GB RAM, 15 vCores (2.9 GHz), 300 GB NVMe, 2,000 Mbit/s
    # - t2-le-90: 2x V100S, 90 GB RAM, 30 vCores (2.9 GHz), 500 GB NVMe, 4,000 Mbit/s
    # - t2-le-180: 4x V100S, 180 GB RAM, 60 vCores (2.9 GHz), 500 GB NVMe, 10,000 Mbit/s
    if name_lower.startswith("t2-") or name_lower.startswith("t2-le-"):
        try:
            # Extract size: 't2-45' -> 45, 't2-le-45' -> 45
            parts = name_lower.split("-")
            size = int(parts[-1])
            gpu_count = size // 45
            return gpu_count, gpu_count * 32 * _MIB_PER_GIB, "NVIDIA", "Volta", "V100S"
        except (IndexError, ValueError):
            return 0, None, None, None, None

    # NVIDIA Tesla V100 (16GB HBM2 per GPU) - Volta Architecture
    # OVHcloud instances - Standard series:
    # - t1-45: 1x V100, 45 GB RAM, 8 vCores (3 GHz), 400 GB NVMe, 2,000 Mbit/s
    # - t1-90: 2x V100, 90 GB RAM, 18 vCores (3 GHz), 800 GB NVMe, 4,000 Mbit/s
    # - t1-180: 4x V100, 180 GB RAM, 36 vCores (3 GHz), 50 GB + 2x 2 TB NVMe Passthrough, 10,000 Mbit/s
    # OVHcloud instances - Limited Edition (LE) series:
    # - t1-le-45: 1x V100, 45 GB RAM, 8 vCores (3 GHz), 300 GB NVMe, 2,000 Mbit/s
    # - t1-le-90: 2x V100, 90 GB RAM, 16 vCores (3 GHz), 400 GB NVMe, 4,000 Mbit/s
    # - t1-le-180: 4x V100, 180 GB RAM, 32 vCores (3 GHz), 400 GB NVMe, 10,000 Mbit/s
    if name_lower.startswith("t1-") or name_lower.startswith("t1-le-"):
        try:
            # Extract size: 't1-45' -> 45, 't1-le-45' -> 45
            parts = name_lower.split("-")
            size = int(parts[-1])
            gpu_count = size // 45
            return gpu_count, gpu_count * 16 * _MIB_PER_GIB, "NVIDIA", "Volta", "V100"
        except (IndexError, ValueError):
            return 0, None, None, None, None

    # NVIDIA Quadro RTX 5000 (16GB GDDR6 per GPU) - Turing Architecture
    # OVHcloud instances:
    # - rtx5000-28: 1x Quadro RTX 5000, 28 GB RAM, 4 vCores (3.3 GHz), 400 GB SSD, 2,000 Mbit/s
    # - rtx5000-56: 2x Quadro RTX 5000, 56 GB RAM, 8 vCores (3.3 GHz), 400 GB SSD, 4,000 Mbit/s
    # - rtx5000-84: 3x Quadro RTX 5000, 84 GB RAM, 16 vCores (3.3 GHz), 400 GB SSD, 10,000 Mbit/s
    if name_lower.startswith("rtx5000-"):
        try:
            size = int(name_lower.split("-")[1])
            gpu_count = size // 28
            return (
                gpu_count,
                gpu_count * 16 * _MIB_PER_GIB,
                "NVIDIA",
                "Turing",
                "Quadro RTX 5000",
            )
        except (IndexError, ValueError):
            return 0, None, None, None, None

    # Not a GPU instance
    return 0, None, None, None, None


def inventory_compliance_frameworks(vendor):
    """Manual list of known compliance frameworks on OVHcloud.

    Data sources:

    - General information and list of supported compliance programs: <https://www.ovhcloud.com/en/compliance/>
    - ISO/IEC 27001/27017/27018: <https://www.ovhcloud.com/en/compliance/iso-27001-27017-27018/>
    - SOC 1, SOC 2, SOC 3 with SOC 2 Type 2 details: <https://www.ovhcloud.com/en/compliance/soc-1-2-3/>
    """
    # Additional OVHcloud compliance frameworks you may want to support later
    # (not yet present in lookup.py — listed here for reference only):
    #   - ISO/IEC 27017 (cloud security controls)
    #       URL: https://www.ovhcloud.com/en/compliance/iso-27001-27017-27018/
    #       Suggested ID: "iso27017"
    #   - ISO/IEC 27018 (protection of PII in public cloud)
    #       URL: https://www.ovhcloud.com/en/compliance/iso-27001-27017-27018/
    #       Suggested ID: "iso27018"
    #   - SOC 1 (SSAE18 Type 2)
    #       URL: https://www.ovhcloud.com/en/compliance/soc-1-2-3/
    #       Suggested ID: "soc1t2"
    #   - SOC 3 (general report)
    #       URL: https://www.ovhcloud.com/en/compliance/soc-1-2-3/
    #       Suggested ID: "soc3"
    #   - PCI DSS (payment card industry data security standard)
    #       URL: https://www.ovhcloud.com/en/compliance/pci-dss/
    #       Suggested ID: "pci-dss"
    #   - HDS (Hébergement de Données de Santé / Healthcare data hosting compliance)
    #       URL: https://www.ovhcloud.com/en/compliance/hds/
    #       Suggested ID: "hds"
    #   - ANSSI SecNumCloud (France national cloud security label)
    #       URL: https://www.ovhcloud.com/en/compliance/secnumcloud/
    #       Suggested ID: "secnumcloud"
    #   - ISO 14001 (environmental management systems — non-security but published by OVHcloud)
    #       URL: https://www.ovhcloud.com/en/compliance/iso-14001/
    #       Suggested ID: "iso14001"
    return map_compliance_frameworks_to_vendor(vendor.vendor_id, ["iso27001", "soc2t2"])


# Region retirement dates published only in docs or announcements (e.g. found
# by the monthly vendor audit), with the source URL next to each rule.
# Rule format: (compiled regex on the region id, retirement date).
_OVH_REGION_RETIREMENT_RULES = ()


def inventory_regions(vendor) -> list[dict]:
    """List all available OVHcloud Public Cloud regions.

    Data sources:

    - <https://www.ovhcloud.com/en/public-cloud/regions-availability/>
    - <https://www.ovhcloud.com/en/about-us/global-infrastructure/expansion-regions-az/>
    - <https://vms.status-ovhcloud.com/>
    - Google Maps search for the datacenter location or city-level coordinates
    """
    items = []
    regions = _get_regions()
    datacenters = {
        # Europe (EMEA)
        "SBG": {
            "country_id": "FR",
            "city": "Strasbourg",
            "address_line": "9 Rue du Bass. de l'Industrie",
            "zip_code": "67000",
            "lat": 48.5854388,
            "lon": 7.7974307,
        },
        "GRA": {
            "country_id": "FR",
            "city": "Gravelines",
            "address_line": "1 Rte de la Frm Masson",
            "zip_code": "59820",
            "lat": 51.0166852,
            "lon": 2.1551437,
        },
        "RBX": {
            "country_id": "FR",
            "city": "Roubaix",
            "address_line": "2 Rue Kellermann",
            "zip_code": "59100",
            "lat": 50.691834,
            "lon": 3.2003148,
        },
        "PAR": {
            "country_id": "FR",
            "city": "Paris",
            "address_line": "12 Rue Riquet",
            "zip_code": "75019",
            "lat": 48.8885363,
            "lon": 2.3755977,
        },
        "UK": {
            "country_id": "GB",
            "city": "London",
            "address_line": "8 Viking Way",
            "zip_code": "DA8 1EW",
            "lat": 51.4915264,
            "lon": 0.1668186,
        },
        "DE": {
            "country_id": "DE",
            "city": "Frankfurt",
            # city-level coordinates from Google Maps
            "lat": 50.1109221,
            "lon": 8.6821267,
        },
        "WAW": {
            "country_id": "PL",
            "city": "Warsaw",
            "address_line": "Kazimierza Kamińskiego 6",
            "zip_code": "05-850",
            "lat": 52.2077264,
            "lon": 20.8080621,
        },
        "MIL": {
            "country_id": "IT",
            "city": "Milan",
            # OVH office in Milan, Italy
            "lat": 45.4992183,
            "lon": 9.1832528,
        },
        # North America
        "BHS": {
            "country_id": "CA",
            "city": "Beauharnois",
            "address_line": "50 Rue de l'Aluminerie",
            "state": "Quebec",
            "zip_code": "J6N 0C2",
            "lat": 45.3093037,
            "lon": -73.8965535,
        },
        "TOR": {
            "country_id": "CA",
            "city": "Toronto",
            "address_line": "17 Vondrau Dr",
            "state": "Ontario",
            "zip_code": "N3E 1B8",
            "lat": 43.4273216,
            "lon": -80.3726843,
        },
        "HIL": {
            "country_id": "US",
            "city": "Hillsboro",
            "state": "Oregon",
            # city-level coordinates from Google Maps
            "lat": 45.520137,
            "lon": -122.9898308,
        },
        "VIN": {
            "country_id": "US",
            "city": "Vint Hill",
            "address_line": "6872 Watson Ct",
            "state": "North Virginia",
            "zip_code": "20187",
            "lat": 38.7474561,
            "lon": -77.6744531,
        },
        # Asia-Pacific
        "SGP": {
            "country_id": "SG",
            "city": "Singapore",
            "address_line": "1 Paya Lebar Link",
            "zip_code": "408533",
            "lat": 1.3177101,
            "lon": 103.893902,
        },
        "SYD": {
            "country_id": "AU",
            "city": "Sydney",
            # city-level coordinates from Google Maps
            "lat": -33.8727409,
            "lon": 151.2057136,
        },
        "YNM": {
            "country_id": "IN",
            "city": "Mumbai",
            # city-level coordinates from Google Maps
            "lat": 19.0824822,
            "lon": 72.7141328,
        },
    }

    vendor.progress_tracker.start_task(name="Fetching regions", total=len(regions))
    for region in regions:
        with sentry_capture_or_raise(vendor=vendor):
            datacenter = _get_region(region)["datacenterLocation"]
            lookup = datacenters[datacenter]
            items.append(
                {
                    "vendor_id": vendor.vendor_id,
                    "region_id": region,
                    "name": region,
                    "api_reference": region,
                    "display_name": f"{region} ({lookup['country_id']})",
                    "aliases": [],
                    "country_id": lookup["country_id"],
                    "state": lookup.get("state"),
                    "city": lookup.get("city"),
                    "address_line": lookup.get("address_line"),
                    "zip_code": lookup.get("zip_code"),
                    "lon": lookup.get("lon"),
                    "lat": lookup.get("lat"),
                    # OVHcloud region page confirms Frankfurt (Limburg), Warsaw (Ożarów), London (Erith)
                    # as specific datacenter locations opened in 2016
                    "founding_year": 2016
                    if datacenter in ["DE", "WAW", "UK"]
                    else None,
                    "green_energy": None,
                    "status": region_status_from_rules(
                        region, _OVH_REGION_RETIREMENT_RULES
                    ),
                }
            )
        vendor.progress_tracker.advance_task()
    vendor.progress_tracker.hide_task()

    return items


def inventory_zones(vendor) -> list[dict]:
    """List all availability zones.

    Data sources:

    - `/cloud/project/{serviceName}/region/{regionName}` API endpoint provides AZs for 3AZ regions
    - 1AZ zones have a standard "a" suffix as per <https://www.ovhcloud.com/en/about-us/global-infrastructure/expansion-regions-az/>
    """

    items = []
    regions = orderable_regions(vendor)
    vendor.progress_tracker.start_task(name="Fetching zones", total=len(regions))
    for region in regions:
        zones = _get_region(region.api_reference)["availabilityZones"]
        if not zones:
            # single zone regions have a standard "a" suffix
            zones = [region.api_reference.lower() + "-a"]
        for zone in zones:
            items.append(
                {
                    "vendor_id": vendor.vendor_id,
                    "region_id": region.region_id,
                    "zone_id": zone,
                    "name": zone,
                    "api_reference": zone,
                    "display_name": zone,
                }
            )
        vendor.progress_tracker.advance_task()
    vendor.progress_tracker.hide_task()
    return items


def inventory_servers(vendor) -> list[dict]:
    """List all server types (called "flavors" at OVHcloud).

    Lifecycle: `active` catalog tag (`blobs.tags`) or available in any region
    of the project's flavor API (so the server has ACTIVE prices) -> ACTIVE,
    otherwise INACTIVE (e.g. untagged t1/t2 flavors are ACTIVE, flavors with
    the `legacy` tag are not in the flavor API). There is no retirement date.

    Flex flavors are listed as separate servers with their own local disk
    size, except when it matches the classic flavor (see `_get_flex_flavors`).
    """
    items = []
    available_plan_codes = {
        plan_code
        for (_, plan_code), available in _flavor_availability().items()
        if available
    }
    flex_flavors = _get_flex_flavors()

    server_plans = [
        s
        for s in _get_catalog()["addons"]
        if (
            s.get("product") == "publiccloud-instance"
            and s.get("blobs")
            and s["blobs"].get("technical")
            # TODO list Windows machines later
            and s["blobs"].get("technical").get("os", {}).get("family") == "linux"
            # filter for hourly rates for now
            and s.get("planCode", "").endswith(".consumption")
        )
    ]
    # dedupe just in case
    servers = {}
    for server_plan in server_plans:
        servers[server_plan["invoiceName"]] = server_plan

    no_family: list[str] = []
    for server_id, server in servers.items():
        blobs = server.get("blobs", {})
        if not blobs:
            continue

        commercial = blobs.get("commercial", {})
        technical = blobs.get("technical", {})
        name = commercial.get("name", server_id)
        family = _get_server_family(commercial)
        if family is None:
            no_family.append(server_id)

        # all resources are dedicated expect for the Discovery series
        vcpus = technical.get("cpu", {}).get("cores", 0)
        cpu_allocation = (
            CpuAllocation.SHARED
            if commercial.get("brickSubtype") == "discovery"
            else CpuAllocation.DEDICATED
        )

        memory = technical.get("memory", {})
        memory_size_gb = memory.get("size", None)
        memory_size = memory_size_gb * _MIB_PER_GIB if memory_size_gb else None

        _gpu_count, _gpu_memory_total, gpu_manufacturer, gpu_family, _gpu_model = (
            _get_gpu_info(server_id)
        )
        gpu = technical.get("gpu", {})
        gpu_count = _gpu_count or gpu.get("number", 0)
        gpu_memory_per_gpu = (
            gpu.get("memory").get("size", 0) * _MIB_PER_GIB if gpu.get("memory") else 0
        )
        gpu_memory_total = _gpu_memory_total or (
            gpu_memory_per_gpu * gpu_count if gpu_memory_per_gpu and gpu_count else 0
        )
        gpu_model = _gpu_model or gpu.get("model", None)

        storages: List[Disk] = []
        for disk in technical.get("nvme", {}).get("disks", []):
            capacity = disk.get("capacity", 0)
            if not capacity:
                continue
            for _ in range(disk.get("number", 1)):
                storages.append(
                    Disk(
                        size=capacity,
                        storage_type=StorageType.NVME_SSD,
                    )
                )
        for disk in technical.get("storage", {}).get("disks", []):
            capacity = disk.get("capacity", 0)
            if not capacity:
                continue
            is_nvme = (
                "nvme"
                in disk.get("technology", "").lower()
                + disk.get("interface", "").lower()
            )
            storage_type = StorageType.NVME_SSD if is_nvme else StorageType.SSD
            # e.g. 2x 960 GB on bm-s1, 4x 3840 GB passthrough NVMe on h100-1520
            for _ in range(disk.get("number", 1)):
                storages.append(
                    Disk(
                        size=capacity,
                        storage_type=storage_type,
                        # Single IOPS figure without read/write split, stored as read.
                        # Only listed for older families on single-disk entries,
                        # e.g. 4000 on c2-15; split if ever listed for several disks.
                        read_iops_max=split_disk_speed(
                            disk.get("iops"), disk.get("number", 1)
                        ),
                    )
                )
        storage_type = storages[0].storage_type if storages else None

        def describe(storages: List[Disk]) -> str:
            nvme_size = sum(
                d.size for d in storages if d.storage_type == StorageType.NVME_SSD
            )
            ssd_size = sum(
                d.size for d in storages if d.storage_type == StorageType.SSD
            )
            parts = [
                f"{vcpus} vCPUs",
                f"{memory_size_gb} GiB RAM",
                f"{nvme_size} GB NVMe" if nvme_size else None,
                f"{ssd_size} GB SSD" if ssd_size else None,
                (
                    f"{gpu_count}x{gpu_model} {int(gpu_memory_per_gpu / _MIB_PER_GIB)} GiB VRAM"
                    if gpu_count and gpu_model
                    else None
                ),
            ]
            parts_str = ", ".join(filter(None, parts))
            return f"{family} ({parts_str})" if family else parts_str

        network_speed = technical.get("bandwidth", {}).get("level", None)
        network_speed_gbps = network_speed / 1000 if network_speed else None
        network_speed_max = technical.get("vrack", {}).get("level", None)
        network_speed_max_gbps = network_speed_max / 1000 if network_speed_max else None
        # Block Storage volumes are currently not available for Metal instances
        # https://docs.ovhcloud.com/en/guides/public-cloud/compute/create-and-configure-an-additional-disk-on-an-instance
        compatible_storage_ids = (
            []
            if commercial.get("brickSubtype") == "metal"
            else ["classic", "high-speed", "high-speed-gen2"]
        )

        item = {
            "vendor_id": vendor.vendor_id,
            "server_id": server_id,
            "name": server_id,
            "api_reference": server_id,
            # Pulumi Instance requires flavor.flavor_id (region-specific UUID);
            # cannot store one value on Server. Resolve via _get_flavors at
            # provision time using api_reference (flavor name).
            # https://www.pulumi.com/registry/packages/ovh/api-docs/cloudproject/instance/
            "api_reference_object": None,
            "display_name": name,
            "description": describe(storages),
            "family": family,
            "series": _get_server_series(server_id),
            "vcpus": vcpus,
            # Metal instances are physical servers, the others run on KVM (also
            # verified from lscpu on B3-8 instance on 2025-11-17):
            # https://blog.ovhcloud.com/en/posts/metal-instances-the-power-of-bare-metal-and-the-automation-of-the-cloud-with-pay-as-you-go/
            "hypervisor": (
                Hypervisor.BARE_METAL
                if commercial.get("brickSubtype") == "metal"
                else Hypervisor.KVM
            ),
            "cpu_allocation": cpu_allocation,
            "cpu_cores": None,
            "cpu_speed": technical.get("cpu", {}).get("frequency"),
            "cpu_architecture": CpuArchitecture.X86_64,  # All OVHcloud instances use x86_64
            "cpu_manufacturer": None,
            "cpu_family": None,
            "cpu_model": None,
            "cpu_flags": [],
            "cpus": [],
            "memory_amount": memory_size,
            "memory_generation": None,
            "memory_speed": None,
            "memory_ecc": None,
            "accelerator_count": gpu_count,
            "accelerator_memory_min": gpu_memory_per_gpu,
            "accelerator_memory_total": gpu_memory_total,
            "accelerator_type": AcceleratorType.GPU if gpu_count else None,
            "accelerator_manufacturer": gpu_manufacturer,
            "accelerator_family": gpu_family,
            "accelerator_model": gpu_model,
            "accelerators": [],  # TODO fill this array
            "storage_size": sum(disk.size for disk in storages),
            "storage_type": storage_type,
            "storages": storages,
            # sum over the bundled disks with a known value, None if none is known
            **disk_speed_totals(storages),
            "compatible_storage_ids": compatible_storage_ids,
            # any volume can be made bootable (from an image) and booted from:
            # "Cinder makes a volume bootable when the --image parameter is passed."
            # https://docs.ovhcloud.com/en/guides/public-cloud/compute/start-instance-on-attached-volume
            "bootable_storage_ids": compatible_storage_ids,
            "network_speed_baseline": network_speed_gbps,
            "network_speed_max": network_speed_max_gbps,
            # TODO: have to implement manual mapping for network_storage_speed related fields
            "network_storage_speed_baseline": None,
            "network_storage_speed_max": None,
            # no bundled free traffic as all traffic is unmetered
            # https://www.ovhcloud.com/en-ie/public-cloud/prices/
            "inbound_traffic": 0,
            "outbound_traffic": 0,
            # since 2026-10-01, IPv4 is billed separately on every instance range
            # (see inventory_ipv4_prices), so none is included in the instance
            "ipv4": 0,
            "status": (
                Status.ACTIVE
                if "active" in (blobs.get("tags") or [])
                or server["planCode"] in available_plan_codes
                else Status.INACTIVE
            ),
        }
        items.append(item)

        flex_id = f"{server_id}-flex"
        if flex_id in flex_flavors and storage_type:
            flex_storages = [
                Disk(size=flex_flavors[flex_id], storage_type=storage_type)
            ]
            items.append(
                {
                    **item,
                    "server_id": flex_id,
                    "name": flex_id,
                    "api_reference": flex_id,
                    "display_name": f"{name}-flex",
                    "description": describe(flex_storages),
                    "storage_size": flex_flavors[flex_id],
                    "storages": flex_storages,
                    # the catalog IOPS are for the classic disk only
                    **disk_speed_totals(flex_storages),
                }
            )

    if no_family:
        logger.warning(
            f"No known category in the OVHcloud catalog for {len(no_family)} servers "
            f"(e.g. {', '.join(no_family[:5])}), leaving family empty."
        )
    return items


def inventory_server_prices(vendor) -> list[dict]:
    """Fetch server pricing and regional availability.

    Region availability information is fetched from the
    `/cloud/project/{serviceName}/flavor` API endpoint, then the related prices
    are fetched from the `/order/catalog/public/cloud` API endpoint.

    Flex flavors share the hourly plan code with the related classic flavor,
    so these are mapped to their own server id via the flavor name.

    The mandatory local storage of Gen3 instances is billed separately, so its
    price (for the flavor's disk size) is added to the instance price.
    """
    regions = scmodels_to_dict(orderable_regions(vendor), keys=["api_reference"])
    # list all addon prices and convert to a lookup dict
    catalog = _get_catalog()
    addons = {addon["planCode"]: addon for addon in catalog["addons"]}
    local_storage_gb_price = _get_catalog_hourly_price(_GEN3_LOCAL_STORAGE_PLAN)
    if not local_storage_gb_price:
        # the announced fallback price is in EUR, so non-EUR subsidiaries are
        # not supported while the price is missing from the catalog
        if catalog["locale"]["currencyCode"] != "EUR":
            raise ValueError(
                "No Gen3 local storage price in the catalog and no fallback "
                f"for {catalog['locale']['currencyCode']}"
            )
        local_storage_gb_price = _GEN3_LOCAL_STORAGE_GB_HOUR_PRICE
    flex_flavors = _get_flex_flavors()
    # list all server <> region offers with a link to the price list
    offers = _get_flavors()
    offers = [o for o in offers if o["osType"] == "linux"]
    availability = _flavor_availability()
    items = []
    # the same flavor/region can be listed multiple times by the flavor API
    seen_offers: set[tuple[str, str]] = set()
    excluded: set[str] = set()
    vendor.progress_tracker.start_task(name="Fetching server offers", total=len(offers))
    for offer in offers:
        vendor.progress_tracker.advance_task()
        region = regions.get(offer["region"])
        plan_code = (offer.get("planCodes") or {}).get("hourly")
        addon = addons.get(plan_code)
        if addon is None:
            # e.g. private/ephemeral flavors (h200-1920-eph) are listed by the
            # flavor API, but have no price in the public catalog
            msg = (
                f"Excluding offer for {offer.get('name')} ({plan_code}) in "
                f"{offer['region']}: no matching addon in the public catalog"
            )
            if msg not in excluded:
                excluded.add(msg)
                vendor.log(msg)
            continue
        if region is None:
            msg = f"Excluding offer for {addon['invoiceName']} from unknown or closed region: {offer['region']}"
            if msg not in excluded:
                excluded.add(msg)
                vendor.log(msg)
            continue
        # flex flavors with the same disk as the classic flavor are duplicates
        server_id = (
            offer["name"] if offer["name"] in flex_flavors else addon["invoiceName"]
        )
        if (offer["region"], server_id) in seen_offers:
            continue
        seen_offers.add((offer["region"], server_id))
        price = addon["pricings"][0]["price"] / _MICROCENTS_PER_CURRENCY_UNIT
        if _is_gen3(server_id):
            price += offer["disk"] * local_storage_gb_price
        # TODO check if server id is known for this vendor?
        for zone in region.zones:
            if not zone.status.is_orderable:
                continue
            items.append(
                {
                    "vendor_id": vendor.vendor_id,
                    "region_id": region.region_id,
                    "zone_id": zone.zone_id,
                    "server_id": server_id,
                    "operating_system": addon["blobs"]["technical"]["os"]["family"],
                    "allocation": Allocation.ONDEMAND,
                    # we already filtered for hourly plan
                    "unit": PriceUnit.HOUR,
                    "price": price,
                    "price_upfront": 0,
                    "price_tiered": [],
                    "currency": catalog["locale"]["currencyCode"],
                    # e.g. sold out in the region
                    "status": (
                        Status.ACTIVE
                        if availability.get((offer["region"], plan_code))
                        else Status.INACTIVE
                    ),
                }
            )
    vendor.progress_tracker.hide_task()
    return items


def inventory_server_prices_spot(vendor) -> list[dict]:
    """There are no spot instances in OVHcloud Public Cloud."""
    return []


def inventory_storages(vendor) -> list[dict]:
    """List all block storage offerings.

    Data sources:

    - <https://www.ovhcloud.com/en-ie/public-cloud/block-storage/>
    - <https://www.ovhcloud.com/en-ie/public-cloud/prices/>
    - API endpoint: `/order/catalog/public/cloud` with `publiccloud-volume-classic` product name

    Sizes are in GB (decimal) and throughput values are in MB/s as per the documentation.
    Maximum volume size is 12 TB (12,000 GB) as stated on the product page.
    """
    items = [
        {
            "storage_id": "classic",
            "vendor_id": vendor.vendor_id,
            "name": "Classic Volume",
            # quote from homepage
            "description": "Perfect for the daily application needs of databases, virtual machines, and backups.",
            "storage_type": StorageType.NVME_SSD,
            "max_iops": 500,
            "max_throughput": 64,
            "min_size": 10,
            "max_size": 12_000,
        },
        {
            "storage_id": "high-speed",
            "vendor_id": vendor.vendor_id,
            "name": "High Speed Volume Gen 1",
            # quote from homepage
            "description": "Offers optimised and scalable performance, and is recommended for intensive workloads.",
            "storage_type": StorageType.NVME_SSD,
            "max_iops": 3_000,
            "max_throughput": 128,
            "min_size": 10,
            "max_size": 12_000,
        },
        {
            "storage_id": "high-speed-gen2",
            "vendor_id": vendor.vendor_id,
            "name": "High Speed Volume Gen 2",
            # quote from homepage
            "description": "Offers optimised and scalable performance, and is recommended for intensive workloads.",
            "storage_type": StorageType.NVME_SSD,
            "max_iops": 20_000,
            "max_throughput": 512,
            "min_size": 10,
            "max_size": 12_000,
        },
    ]
    return items


def inventory_storage_prices(vendor) -> list[dict]:
    """Extract storage prices from OVHCloud catalog.

    The catalog does not provide a detailed price list, only differentiates the
    prices of the known 3 storage types between regions with a single or three
    zones. Availability is checked per region via `_get_region_storage_ids`.
    """
    catalog = _get_catalog()
    addons = {addon["planCode"]: addon for addon in catalog["addons"]}

    items = []
    for storage in vendor.storages:
        for region in orderable_regions(vendor):
            if not _is_compute_region(region.api_reference):
                continue
            if storage.storage_id not in _get_region_storage_ids(region.api_reference):
                continue
            addon_name = f"volume.{storage.storage_id}.consumption"
            if sum(zone.status.is_orderable for zone in region.zones) > 1:
                addon_name += ".3AZ"
            addon = addons[addon_name]
            price = addon["pricings"][0]["price"] / _MICROCENTS_PER_CURRENCY_UNIT
            items.append(
                {
                    "vendor_id": vendor.vendor_id,
                    "region_id": region.region_id,
                    "storage_id": storage.storage_id,
                    "unit": PriceUnit.GB_MONTH,
                    "price": price * _HOURS_PER_MONTH,
                    "currency": catalog["locale"]["currencyCode"],
                }
            )
    return items


def inventory_traffic_prices(vendor) -> list[dict]:
    """OVHcloud Public Cloud bandwidth pricing.

    As per <https://www.ovhcloud.com/en/public-cloud/prices>:

    > Outbound public network traffic is included in the price of instances on
    > all locations, except the Asia-Pacific region (Singapore, Sydney and
    > Mumbai). In the tree regions, 1 TB/month of outbound public traffic is
    > included for each Public Cloud project. Beyond this quota, each additional
    > GB of traffic is charged. Inbound network traffic from the public network
    > is included in all cases and in all regions.

    The overage traffic priced at €0.01 ex. VAT/GB (see on the homepage after
    selecting one of the Asia-Pacific regions).
    """
    # Outbound traffic pricing for Asia-Pacific regions (Singapore, Sydney, Mumbai)
    # Tier 1: 1-1024 GiB = Free (included in project quota)
    # Tier 2: 1025+ GiB = $0.0109/GB
    outbound_SYD_SGP_MUM_tiers = [
        {
            "lower": 1,
            "upper": 1024,
            "price": 0,
        },
        {
            "lower": 1025,
            "upper": "Infinity",
            "price": 0.01,
        },
    ]

    items = []
    for region in orderable_regions(vendor):
        # Incoming public traffic
        items.append(
            {
                "vendor_id": vendor.vendor_id,
                "region_id": region.region_id,
                "price": 0,
                "price_tiered": [],
                "currency": "EUR",
                "unit": PriceUnit.GB_MONTH,
                "direction": TrafficDirection.IN,
            }
        )
        # Outgoing public traffic
        datacenter = _get_region(region.region_id)["datacenterLocation"]
        # Asia-Pacific region (Singapore, Sydney and Mumbai)
        is_apac = datacenter in ["SGP", "SYD", "YNM"]
        items.append(
            {
                "vendor_id": vendor.vendor_id,
                "region_id": region.region_id,
                "price": 0.01 if is_apac else 0,  # max tier price
                "price_tiered": outbound_SYD_SGP_MUM_tiers if is_apac else [],
                "currency": "EUR",
                "unit": PriceUnit.GB_MONTH,
                "direction": TrafficDirection.OUT,
            }
        )
    return items


def inventory_ipv4_prices(vendor) -> list[dict]:
    """OVHcloud Public Cloud IPv4 pricing.

    Since 2026-10-01, public IPv4 addresses are billed separately at
    €0.0027/hour as per the announcement. Note that the API catalog endpoint
    still states the "publiccloud-publicip-ip" product to be included on the
    single-AZ and 3AZ regions (as of 2026-10-27).

    The IPv4 price is stored per region and not per server family, as OVH
    bills it separately on every instance range (including Gen2 and earlier,
    not only Gen3 as the announcement says it was previously included in),
    so no IPv4 is included in the servers (see the `ipv4` field).

    Data sources:

    - <https://blog.ovhcloud.com/en/posts/public-cloud-pricing-update-october-2026/>
    - <https://us.ovhcloud.com/resources/blog/public-cloud-our-prices-are-changing/>
    - <https://www.ovhcloud.com/en/public-cloud/prices>
    """
    items = []
    for region in orderable_regions(vendor):
        if not _is_compute_region(region.api_reference):
            continue
        # NOTE Local Zones (with different IPv4 prices) are not supported, see inventory_regions
        items.append(
            {
                "vendor_id": vendor.vendor_id,
                "region_id": region.region_id,
                "price": _IPV4_HOUR_PRICE,
                "currency": "EUR",
                "unit": PriceUnit.HOUR,
            }
        )
    return items


_APAC_DATABASE_REGIONS = frozenset({"SGP", "AP-SOUTH-MUM", "SYD"})


def _catalog_suffixes(region) -> tuple[str, ...]:
    """Return catalog addon suffixes to try for a database region."""
    if region.region_id in _APAC_DATABASE_REGIONS:
        return (".apac", ".APAC", "")
    if sum(zone.status.is_orderable for zone in region.zones) > 1:
        return (".3az", ".3AZ", "")
    return ("",)


def _database_end_of_sale(*lifecycles: dict | None) -> date | None:
    """Earliest `endOfSale` of the plan and flavor `capabilities` lifecycles.

    The `endOfSale` of the `availability` rows is the end of sale of the engine
    version, not of the plan or flavor, so it is not used here.
    """
    dates = [
        date.fromisoformat(lifecycle["endOfSale"])
        for lifecycle in lifecycles
        if lifecycle and lifecycle.get("endOfSale")
    ]
    return min(dates, default=None)


def inventory_databases(vendor):
    """List Public Cloud Databases for PostgreSQL compute SKUs.

    The availability API returns one row per region, version, and network mode.
    Rows sharing the same engine/plan/flavor are collapsed into a single SKU.

    Lifecycle (`availability[].lifecycle.status`): `END_OF_LIFE` -> RETIRED,
    `STABLE`/`BETA` -> ACTIVE, otherwise INACTIVE. An ACTIVE SKU with an
    `endOfSale` date in the lifecycle of its plan or flavor (`capabilities`) is
    PLANNED_FOR_RETIREMENT or RETIRED, with that retirement date (see
    `_database_end_of_sale`).

    Data sources:

    - `GET /cloud/project/{serviceName}/database/availability`
    - `GET /cloud/project/{serviceName}/database/capabilities`
    - https://docs.ovhcloud.com/en/guides/public-cloud/databases/postgresql-capabilities
    - https://docs.ovhcloud.com/en/guides/public-cloud/databases/postgresql-concept-high-availability
    """
    vendor.progress_tracker.start_task(name="Fetching database catalogs", total=None)
    availability = _get_database_availability()
    capabilities = _get_database_capabilities()
    vendor.progress_tracker.hide_task()

    flavors = {f["name"]: f for f in capabilities.get("flavors", [])}
    plans = {p["name"]: p for p in capabilities.get("plans", [])}
    regions = scmodels_to_dict(vendor.regions, keys=["api_reference"])
    server_ids = {server.server_id for server in vendor.servers}

    offers_by_id: dict[str, list[dict]] = {}
    for offer in availability:
        if offer.get("engine") != "postgresql":
            continue
        flavor_name = offer.get("specifications", {}).get("flavor")
        if not flavor_name:
            continue
        database_id = f"{offer['engine']}-{offer['plan']}-{flavor_name}"
        offers_by_id.setdefault(database_id, []).append(offer)

    items = []
    for database_id, offers in offers_by_id.items():
        sample = offers[0]
        engine = sample["engine"]
        plan = sample["plan"]
        flavor_name = sample["specifications"]["flavor"]
        flavor = flavors.get(flavor_name)
        if flavor is None:
            continue

        flavor_specs = flavor.get("specifications", {})
        vcpus = flavor_specs.get("core")
        memory = flavor_specs.get("memory", {}).get("value")
        # Do not use capabilities.flavors[].storage — that is the compute VM NVMe size
        # (e.g. b3-16 = 100 GB), not DBaaS usable disk. Usable storage comes from
        # availability specifications.storage.minimum / maximum (pricing: "From X GiB").
        # https://www.ovhcloud.com/en/public-cloud/prices/
        # https://docs.ovhcloud.com/en/guides/public-cloud/databases/postgresql-capabilities
        plan_label = plan.replace("-", " ").title()

        engine_versions: set[str] = set()
        ha: set[DatabaseHaLevel] = set()
        ha_strategy: set[DatabaseHaStrategy] = set()
        max_read_replicas = 0
        storage_size = None
        storage_extra_max = None
        has_additional_storage = False
        scheduled_backups = False
        continuous_backups = 0
        sla = None
        offer_statuses: set[Status] = set()

        for offer in offers:
            lifecycle = offer.get("lifecycle", {}).get("status")
            if lifecycle == "END_OF_LIFE":
                offer_status = Status.RETIRED
            elif lifecycle in {"STABLE", "BETA"}:
                offer_status = Status.ACTIVE
            else:
                offer_status = Status.INACTIVE
            offer_statuses.add(offer_status)

            region = regions.get(offer.get("region"))
            multi_az = region is not None and (
                sum(zone.status.is_orderable for zone in region.zones) > 1
            )
            nodes = offer.get("specifications", {}).get("nodes", {})
            min_nodes = nodes.get("minimum", 1)
            max_nodes = nodes.get("maximum", min_nodes)
            storage = offer.get("specifications", {}).get("storage", {})
            storage_min = storage.get("minimum", {}).get("value")
            storage_max = storage.get("maximum", {}).get("value")
            backups = offer.get("backups", {})
            scheduled = backups.get("available")
            retention = backups.get("retentionDays", 0)

            # skip versions no longer sold (e.g. PostgreSQL 14 is END_OF_SALE)
            if offer_status == Status.ACTIVE:
                engine_versions.add(offer["version"])
            max_read_replicas = max(max_read_replicas, max_nodes - 1)
            scheduled_backups = scheduled_backups or bool(scheduled)
            continuous_backups = max(continuous_backups, retention)
            if storage_min is not None:
                storage_size = (
                    storage_min
                    if storage_size is None
                    else max(storage_size, storage_min)
                )
            if (
                storage_min is not None
                and storage_max is not None
                and storage_max > storage_min
            ):
                headroom = storage_max - storage_min
                storage_extra_max = (
                    headroom
                    if storage_extra_max is None
                    else max(storage_extra_max, headroom)
                )
                # Mirror inventory_database_storages: skip unavailable/EOL offers.
                if lifecycle not in {"UNAVAILABLE", "END_OF_LIFE"}:
                    has_additional_storage = True

            # Node count is fixed per plan (`minimum` == `maximum` for PG today).
            # https://docs.ovhcloud.com/en/guides/public-cloud/databases/postgresql-concept-high-availability
            if min_nodes == 1 or min_nodes < max_nodes:
                ha.add(DatabaseHaLevel.NONE)
                ha_strategy.add(DatabaseHaStrategy.NONE)
            if min_nodes > 1:
                ha.add(
                    DatabaseHaLevel.MULTI_ZONE
                    if multi_az
                    else DatabaseHaLevel.SINGLE_ZONE
                )
                ha_strategy.add(DatabaseHaStrategy.READABLE_CLUSTER)

            if plan in {"enterprise", "advanced"}:
                offer_sla = 99.99 if multi_az else 99.95
            elif plan in {"business", "production"}:
                offer_sla = 99.95 if multi_az else 99.9
            else:
                offer_sla = None
            if offer_sla is not None:
                sla = offer_sla if sla is None else max(sla, offer_sla)

        status = Status.best(offer_statuses) if offer_statuses else Status.INACTIVE
        end_of_sale = _database_end_of_sale(
            plans.get(plan, {}).get("lifecycle"), flavor.get("lifecycle")
        )
        if end_of_sale and status == Status.ACTIVE:
            status = status_from_retirement_date(end_of_sale)
        retirement_date = (
            end_of_sale
            if status in (Status.PLANNED_FOR_RETIREMENT, Status.RETIRED)
            else None
        )
        spec_parts = [
            f"{vcpus} vCPU{'s' if vcpus != 1 else ''}" if vcpus else None,
            f"{memory} GB RAM" if memory else None,
            f"{storage_size} GB SSD" if storage_size else None,
        ]

        items.append(
            {
                "vendor_id": vendor.vendor_id,
                "database_id": database_id,
                "name": database_id,
                "api_reference": database_id,
                # https://www.pulumi.com/registry/packages/ovh/api-docs/cloudproject/database/
                "api_reference_object": {
                    "engine": engine,
                    "plan": plan,
                    "flavor": flavor_name,
                },
                "display_name": f"{plan_label} {flavor_name}",
                "description": f"PostgreSQL {plan_label} ({', '.join(filter(None, spec_parts))})",
                "server_id": flavor_name if flavor_name in server_ids else None,
                "engine": DatabaseEngine.POSTGRESQL,
                "wire_protocol": DatabaseWireProtocol.POSTGRESQL,
                "engine_versions": sorted(engine_versions),
                # Service plan tier (Essential, Production, Advanced, ...).
                "family": plan_label,
                # hardware of the plan: b3 (General Purpose) or db1 (DBaaS only flavor)
                "series": _get_server_series(flavor_name),
                "vcpus": vcpus,
                "memory_amount": memory * _MIB_PER_GIB if memory is not None else None,
                "storage_size": storage_size,
                "storage_extra_min": 0 if storage_extra_max is not None else None,
                "storage_extra_max": storage_extra_max,
                # Flexible storage is increased manually; disk-full goes read-only until storage is provisioned.
                # https://docs.ovhcloud.com/en/guides/public-cloud/databases/postgresql-capabilities/
                "storage_extra_autosize": False,
                "compatible_storage_ids": (
                    [f"postgresql-{plan}-additional"] if has_additional_storage else []
                ),
                "ha": DatabaseHaLevel.ordered(ha),
                "ha_strategy": DatabaseHaStrategy.ordered(ha_strategy),
                "max_read_replicas": max_read_replicas,
                # https://docs.ovhcloud.com/en/guides/public-cloud/databases/advanced-configuration
                "custom_config": True,
                # https://docs.ovhcloud.com/en/guides/public-cloud/databases/postgresql-extensions
                "custom_extensions": True,
                # https://docs.ovhcloud.com/en/guides/public-cloud/databases/concepts-security-overview
                "disk_encryption": True,
                # https://docs.ovhcloud.com/en/guides/public-cloud/databases/capabilities
                "auto_upgrade_versions": True,
                "scheduled_backups": scheduled_backups,
                "continuous_backups": continuous_backups,
                # https://docs.ovhcloud.com/en/guides/public-cloud/databases/postgresql-pool
                "connection_pool": True,
                # https://docs.ovhcloud.com/en/guides/public-cloud/databases/postgresql-capabilities
                "system_monitoring": True,
                "database_monitoring": True,
                "autotuning_advice": None,
                "autotuning_apply": None,
                "sla": sla,
                "status": status,
                "retirement_date": retirement_date,
                # https://docs.ovhcloud.com/en/guides/public-cloud/databases/concepts-security-overview
                "security_features": [
                    DatabaseSecurityFeature.IP_FILTERING,
                    DatabaseSecurityFeature.PRIVATE_NETWORK,
                    DatabaseSecurityFeature.ENFORCED_TLS,
                    DatabaseSecurityFeature.AUDIT_LOGGING,
                ],
            }
        )
    return items


def inventory_database_prices(vendor):
    """Fetch Public Cloud Databases for PostgreSQL on-demand compute prices.

    Hourly consumption addons come from `/order/catalog/public/cloud`.
    Catalog lookup uses `databases.{planCode}` with `.apac` / `.3az` suffixes.
    Price is the full cluster amount (per-node catalog rate * included nodes).
    """
    regions = scmodels_to_dict(orderable_regions(vendor), keys=["api_reference"])
    databases = {database.database_id: database for database in vendor.databases}
    vendor.progress_tracker.start_task(name="Fetching database prices", total=None)
    catalog = _get_catalog()
    availability = _get_database_availability()
    vendor.progress_tracker.hide_task()

    addons = {addon["planCode"]: addon for addon in catalog.get("addons", [])}
    currency = catalog.get("locale", {}).get("currencyCode", "EUR")
    items = []
    seen: set[tuple[str, str, DatabaseHaLevel, DatabaseHaStrategy]] = set()
    excluded: set[str] = set()
    for offer in availability:
        if offer.get("engine") != "postgresql":
            continue
        if offer.get("lifecycle", {}).get("status") in {"UNAVAILABLE", "END_OF_LIFE"}:
            continue
        region = regions.get(offer.get("region"))
        if region is None:
            vendor.log(
                f"Excluding database offer from unknown or closed region: {offer['region']}"
            )
            continue
        specs = offer.get("specifications", {})
        flavor_name = specs.get("flavor")
        plan = offer["plan"]
        database_id = f"{offer['engine']}-{plan}-{flavor_name}"
        if databases and database_id not in databases:
            continue
        multi_az = sum(zone.status.is_orderable for zone in region.zones) > 1
        suffixes = _catalog_suffixes(region)
        plan_code = offer.get("planCode", "")
        catalog_key = (
            plan_code
            if plan_code.startswith("databases.")
            else f"databases.{plan_code}"
        )
        addon = None
        for suffix in suffixes:
            addon = addons.get(catalog_key + suffix)
            if addon:
                break
        if addon is None:
            # availability has one row per version/network mode, log only once
            msg = f"Excluding {database_id} in {region.region_id}: no catalog addon"
            if msg not in excluded:
                excluded.add(msg)
                vendor.log(msg)
            continue
        node_price = None
        for pricing in addon.get("pricings", []):
            if pricing.get("interval") == 0 and "consumption" in pricing.get(
                "capacities", []
            ):
                node_price = pricing["price"] / _MICROCENTS_PER_CURRENCY_UNIT
                break
        if node_price is None:
            continue
        min_nodes = specs.get("nodes", {}).get("minimum", 1)
        if min_nodes > 1:
            ha = DatabaseHaLevel.MULTI_ZONE if multi_az else DatabaseHaLevel.SINGLE_ZONE
            ha_strategy = DatabaseHaStrategy.READABLE_CLUSTER
        else:
            ha = DatabaseHaLevel.NONE
            ha_strategy = DatabaseHaStrategy.NONE
        key = (region.region_id, database_id, ha, ha_strategy)
        if key in seen:
            continue
        seen.add(key)
        items.append(
            {
                "vendor_id": vendor.vendor_id,
                "region_id": region.region_id,
                "database_id": database_id,
                "allocation": Allocation.ONDEMAND,
                "ha": ha,
                "ha_strategy": ha_strategy,
                "unit": PriceUnit.HOUR,
                "price": node_price * min_nodes,
                "price_upfront": 0,
                "price_tiered": [],
                "currency": currency,
            }
        )
    return items


def inventory_database_storages(vendor):
    """List extra disk for Public Cloud PostgreSQL.

    Each flavor includes a base volume; extra GB can be attached up to the
    availability maximum and is billed separately per plan.
    https://docs.ovhcloud.com/en/guides/public-cloud/databases/resize-cluster-storage
    https://docs.ovhcloud.com/en/guides/public-cloud/databases/pricing
    """
    availability = _get_database_availability()
    caps = _get_database_capabilities()
    disk_types = caps.get("diskTypes", [])
    iops_values = [
        disk_type.get("specs", {}).get("iops", {}).get("max")
        for disk_type in disk_types
        if isinstance(disk_type.get("specs", {}).get("iops", {}).get("max"), int)
    ]
    throughput_values = []
    for disk_type in disk_types:
        throughput_max = disk_type.get("specs", {}).get("throughput", {}).get("max")
        if throughput_max is None:
            throughput_values = []
            break
        if isinstance(throughput_max, int):
            throughput_values.append(throughput_max)
    max_iops = min(iops_values) if iops_values else None
    max_throughput = min(throughput_values) if throughput_values else None

    merged: dict[str, dict] = {}
    for offer in availability:
        if offer.get("engine") != "postgresql":
            continue
        if offer.get("lifecycle", {}).get("status") in {"UNAVAILABLE", "END_OF_LIFE"}:
            continue
        storage = offer.get("specifications", {}).get("storage", {})
        storage_min = storage.get("minimum", {}).get("value")
        storage_max = storage.get("maximum", {}).get("value")
        if storage_min is None or storage_max is None:
            continue
        additional_max = storage_max - storage_min
        if additional_max <= 0:
            continue
        plan = offer["plan"]
        storage_id = f"postgresql-{plan}-additional"
        row = merged.get(storage_id)
        if row is None:
            plan_label = plan.replace("-", " ").title()
            merged[storage_id] = {
                "vendor_id": vendor.vendor_id,
                "database_storage_id": storage_id,
                "name": storage_id,
                "description": f"PostgreSQL {plan_label} additional storage",
                "scope": DatabaseStorageScope.DATA,
                "min_size": 0,
                "max_size": additional_max,
                "max_iops": max_iops,
                "max_throughput": max_throughput,
            }
        else:
            row["max_size"] = max(row["max_size"], additional_max)
    return list(merged.values())


def inventory_database_storage_prices(vendor):
    """Fetch extra PostgreSQL disk prices (GB-month) from the public catalog."""
    regions = scmodels_to_dict(orderable_regions(vendor), keys=["api_reference"])
    storages = {storage.database_storage_id for storage in vendor.database_storages}
    catalog = _get_catalog()
    availability = _get_database_availability()
    addons = {addon["planCode"]: addon for addon in catalog.get("addons", [])}
    currency = catalog.get("locale", {}).get("currencyCode", "EUR")
    items = []
    seen: set[tuple[str, str]] = set()
    for offer in availability:
        if offer.get("engine") != "postgresql":
            continue
        if offer.get("lifecycle", {}).get("status") in {"UNAVAILABLE", "END_OF_LIFE"}:
            continue
        region = regions.get(offer.get("region"))
        if region is None:
            vendor.log(
                f"Excluding database storage from unknown or closed region: {offer['region']}"
            )
            continue
        plan = offer["plan"]
        storage_id = f"postgresql-{plan}-additional"
        if storages and storage_id not in storages:
            continue
        suffixes = _catalog_suffixes(region)
        catalog_key = (
            f"databases.postgresql-{plan}-additionnal-storage-gb.hour.consumption"
        )
        addon = None
        for suffix in suffixes:
            addon = addons.get(catalog_key + suffix)
            if addon:
                break
        if addon is None:
            vendor.log(
                f"Excluding {storage_id} in {region.region_id}: no catalog addon"
            )
            continue
        gb_hour = None
        for pricing in addon.get("pricings", []):
            if pricing.get("interval") == 0 and "consumption" in pricing.get(
                "capacities", []
            ):
                gb_hour = pricing["price"] / _MICROCENTS_PER_CURRENCY_UNIT
                break
        if gb_hour is None:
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
                "price": gb_hour * _HOURS_PER_MONTH,
                "price_upfront": 0,
                "price_tiered": [],
                "currency": currency,
            }
        )
    return items
