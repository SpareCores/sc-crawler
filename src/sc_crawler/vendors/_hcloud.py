"""Inventory of Hetzner Cloud via its API and manual data entry: servers, storages, traffic and IPv4 addresses, with their prices."""

import os
from datetime import UTC, date, datetime, timedelta
from functools import cache
from re import compile as recompile

from hcloud import Client

from ..logger import logger
from ..lookup import map_compliance_frameworks_to_vendor
from ..sentry import sentry_capture_or_raise
from ..table_fields import (
    Allocation,
    CpuAllocation,
    CpuArchitecture,
    Hypervisor,
    PriceUnit,
    Status,
    StorageType,
    TrafficDirection,
)
from ..vendor_helpers import region_status_from_rules, retirement_date_from_rules

# ##############################################################################
# Cached client wrappers


@cache
def _client() -> Client:
    """Authorized Hetzner Cloud client using the HCLOUD_TOKEN env var."""
    try:
        token = os.environ["HCLOUD_TOKEN"]
    except KeyError:
        raise KeyError("Missing environment variable: HCLOUD_TOKEN")
    return Client(token=token)


# not caching actual client calls, as the API returns highly recursive
# and often cyclic objects that is not compatible with cachier/pickle

# ##############################################################################
# Internal helpers


def _get_locations():
    """List all locations via API call.

    Replaces the deprecated datacenters endpoint.
    Reference: <https://docs.hetzner.cloud/reference/cloud#tag/locations/GET/locations>
    Changelog: <https://docs.hetzner.cloud/changelog#2026-06-02-datacenters-deprecated>
    """
    # example list_locations response:
    # {
    #     'locations': [
    #         {
    #             'id': 1,
    #             'name': 'fsn1',
    #             'description': 'Falkenstein DC Park 1',
    #             'country': 'DE',
    #             'city': 'Falkenstein',
    #             'latitude': 50.47612,
    #             'longitude': 12.370071,
    #             'network_zone': 'eu-central'
    #         },
    #         {
    #             'id': 2,
    #             'name': 'nbg1',
    #             'description': 'Nuremberg DC Park 1',
    #             'country': 'DE',
    #             'city': 'Nuremberg',
    #             'latitude': 49.452102,
    #             'longitude': 11.076665,
    #             'network_zone': 'eu-central'
    #         },
    #         # ...
    #     ],
    #     'meta': {
    #         'pagination': {
    #             'last_page': 1,
    #             'next_page': None,
    #             'page': 1,
    #             'per_page': 25,
    #             'previous_page': None,
    #             'total_entries': 6
    #         }
    #     }
    # }
    return _client().locations.get_all()


def _get_server_types():
    """List all server types via API call.

    Reference: <https://docs.hetzner.cloud/reference/cloud#tag/server-types/GET/server_types>
    """
    # example list_server_types response:
    # {
    #     'server_types': [
    #         {
    #             'id': 22,
    #             'name': 'cpx11',
    #             'architecture': 'x86',
    #             'cores': 2,
    #             'cpu_type': 'shared',
    #             'category': 'regular_purpose',
    #             'deprecated': False,
    #             'deprecation': None,
    #             'description': 'CPX 11',
    #             'disk': 40,
    #             'memory': 2,
    #             'prices': [
    #                 {
    #                     'location': 'ash',
    #                     'price_hourly': {
    #                         'gross': '0.0280000000000000',
    #                         'net': '0.0280000000'
    #                     },
    #                     'price_monthly': {
    #                         'gross': '17.4900000000000000',
    #                         'net': '17.4900000000'
    #                     },
    #                     'included_traffic': 1099511627776,
    #                     'price_per_tb_traffic': {
    #                         'gross': '1.0000000000000000',
    #                         'net': '1.0000000000'
    #                     }
    #                 },
    #                 {
    #                     'location': 'fsn1',
    #                     'price_hourly': {
    #                         'gross': '0.0088000000000000',
    #                         'net': '0.0088000000'
    #                     },
    #                     'price_monthly': {
    #                         'gross': '5.4900000000000000',
    #                         'net': '5.4900000000'
    #                     },
    #                     'included_traffic': 21990232555520,
    #                     'price_per_tb_traffic': {
    #                         'gross': '1.0000000000000000',
    #                         'net': '1.0000000000'
    #                     }
    #                 },
    #                 # ...
    #             ],
    #             'storage_type': 'local',
    #             'locations': [
    #                 {
    #                     'id': 1,
    #                     'name': 'fsn1',
    #                     'available': False,
    #                     'recommended': False,
    #                     'deprecation': {
    #                         'announced': '2025-10-16T06:00:00Z',
    #                         'unavailable_after': '2025-12-31T23:59:59Z'
    #                     }
    #                 },
    #                 {
    #                     'id': 2,
    #                     'name': 'nbg1',
    #                     'available': False,
    #                     'recommended': False,
    #                     'deprecation': {
    #                         'announced': '2025-10-16T06:00:00Z',
    #                         'unavailable_after': '2025-12-31T23:59:59Z'
    #                     }
    #                 },
    #                 # ...
    #             ]
    #         },
    #         # ...
    #     ],
    #     'meta': {
    #         'pagination': {
    #             'last_page': 1,
    #             'next_page': None,
    #             'page': 1,
    #             'per_page': 50,
    #             'previous_page': None,
    #             'total_entries': 25
    #         }
    #     }
    # }
    return _client().server_types.get_all()


@cache
def _warn_unknown_server(kind: str, name: str) -> None:
    """Warn about a server type without family/series, once per name and run."""
    logger.warning(f"Unknown Hetzner server {kind} of {name}, leaving {kind} empty.")


def _server_family(server):
    """Human-friendly server family from the API `category`, e.g. Cost Optimized.

    Returns None if the API has no category, so no family is guessed.
    """
    if server.category:
        return server.category.replace("_", " ").title()
    _warn_unknown_server("family", server.name)
    return None


# Server type names are the series letters followed by the size/generation digits,
# e.g. cx23 (cx), cax11 (cax), cpx31 (cpx), ccx53 (ccx). The API has no series field
# and the Hetzner docs do not define it, so this is a naming convention.
_SERVER_SERIES_RE = recompile(r"^([a-z]+)\d+$")


def _server_series(server):
    """Series of a server type: the letters of its name, e.g. cx for cx23.

    Returns None for names not matching the pattern, so no series is guessed.
    """
    if match := _SERVER_SERIES_RE.match(server.name):
        return match.group(1)
    _warn_unknown_server("series", server.name)
    return None


def _server_cpu(server):
    """Manual mapping of CPU info for server types based on the API `category`.

    Categories (as of 2026-10):

    - `cost_optimized`: CX (x86, "Intel®/AMD") and CAX (Arm64, "Ampere®")
    - `regular_purpose`: CPX (shared, AMD)
    - `general_purpose`: CCX Gen1 (dedicated, Intel) and later CCX (dedicated, AMD)

    Sources (manufacturer only, no CPU family/model listed):

    - <https://www.hetzner.com/cloud/cost-optimized/>
    - <https://www.hetzner.com/cloud/regular-performance/>
    - <https://www.hetzner.com/cloud/general-purpose/>
    - <https://docs.hetzner.com/cloud/servers/deprecated-plans/>
    - <https://docs.hetzner.com/cloud/servers/faq/>
    """
    name = server.name.upper()
    arch = server.architecture
    if server.category == "cost_optimized":
        if arch == "arm":
            return ("Ampere", "Ampere Altra", None)
        # CX can be Intel or AMD. Hetzner picks the CPU by availability
        # (it can change on rescale); the caller cannot choose. Server
        # variants are not implemented yet.
        if name in [
            "CX11",
            "CX21",
            "CX31",
            "CX41",
            "CX51",
            "CX22",
            "CX32",
            "CX42",
            "CX52",
        ]:
            return ("Intel", "Xeon Gold", None)
        return (None, None, None)
    if server.category == "regular_purpose" and arch == "x86":
        if name in ["CPX11", "CPX21", "CPX31", "CPX41", "CPX51"]:
            return ("AMD", "EPYC", None)
        return ("AMD", None, None)
    if server.category == "general_purpose" and arch == "x86":
        # CCX11–CCX51 are deprecated Intel dedicated plans.
        if name in ["CCX11", "CCX21", "CCX31", "CCX41", "CCX51"]:
            return ("Intel", None, None)
        return ("AMD", None, None)
    raise ValueError(
        f"Unknown Hetzner Cloud server type: {server.name} "
        f"(category={server.category}, architecture={arch})"
    )


def _active_regions(vendor):
    """Regions currently returned by the API, skipping stale ones from the DB (e.g. `sin-dc1`)."""
    return [region for region in vendor.regions if region.status == Status.ACTIVE]


# https://docs.hetzner.cloud/reference/cloud#tag/server-types/list_server_types
# https://docs.hetzner.cloud/changelog#2025-09-24-per-location-server-types
def _hcloud_location_status(location, now: datetime) -> Status:
    if location is None:
        return Status.INACTIVE
    deprecation = location.deprecation
    if deprecation is not None:
        unavailable_after = deprecation.unavailable_after
        if unavailable_after is not None:
            if unavailable_after.tzinfo is None:
                unavailable_after = unavailable_after.replace(tzinfo=UTC)
            if unavailable_after <= now:
                return Status.RETIRED
        return Status.PLANNED_FOR_RETIREMENT
    if location.available is False:
        return Status.INACTIVE
    return Status.ACTIVE


def _hcloud_server_status(server, now: datetime) -> Status:
    """Map Hetzner per-location support/deprecation to a single Server status.

    Sold out locations (`available is False`) count as ACTIVE: the type is still
    offered there, only out of stock, which often changes within hours. The
    related per-location prices stay INACTIVE (see `inventory_server_prices`).
    """
    if not server.locations:
        return Status.INACTIVE
    statuses = {_hcloud_location_status(location, now) for location in server.locations}
    return Status.best(
        {Status.ACTIVE if status == Status.INACTIVE else status for status in statuses}
    )


def _hcloud_server_retirement_date(server, status: Status) -> date | None:
    """Latest `deprecation.unavailable_after` of the locations, if the type is retiring.

    `unavailable_after` is the last moment the type can be ordered (e.g.
    `2025-12-31T23:59:59Z`), so the retirement date is the day after it.
    Types still offered without deprecation in any location have no date.
    """
    if status not in (Status.PLANNED_FOR_RETIREMENT, Status.RETIRED):
        return None
    dates = [
        location.deprecation.unavailable_after
        for location in server.locations
        if location.deprecation and location.deprecation.unavailable_after
    ]
    if not dates:
        return None
    return (max(dates) + timedelta(seconds=1)).date()


# Retirement dates of the types removed from the API, for the ones crawled
# before the per-location deprecation dates were stored. As in
# `_hcloud_server_retirement_date`, the day after the last day the type could be
# ordered, from the API changelog: https://docs.hetzner.cloud/changelog
# Rule format: (compiled regex on the type name, retirement date).
_HCLOUD_RETIREMENT_RULES = (
    (recompile(r"^ccx[1-5]1$"), date(2023, 7, 18)),  # Intel dedicated vCPU
    (recompile(r"^ccx[1-6]2$"), date(2023, 9, 27)),  # AMD dedicated vCPU gen1
    (recompile(r"^cx[1-5]1$"), date(2024, 9, 6)),  # Intel shared vCPU gen1
    (recompile(r"^cx[2-5]2$"), date(2026, 1, 1)),  # Intel shared vCPU gen2
)


def _retired_servers(vendor, server_types) -> list[dict]:
    """Known servers no longer returned by the API, as RETIRED Server dicts.

    The server types endpoint returns the full catalogue (deprecated types
    included until they are removed), so a missing type is retired, not a
    partial response. The stored retirement date is kept, falling back to
    `_HCLOUD_RETIREMENT_RULES`.
    """
    listed = {str(server.id) for server in server_types}
    return [
        server.model_dump(exclude={"observed_at"})
        | {
            "status": Status.RETIRED,
            "retirement_date": server.retirement_date
            or retirement_date_from_rules(server.name, _HCLOUD_RETIREMENT_RULES),
        }
        for server in vendor.servers
        if server.server_id not in listed
    ]


# ##############################################################################
# Public methods to fetch data


def inventory_compliance_frameworks(vendor):
    """Manual list of known compliance frameworks at Hetzner.

    Data collected from <https://www.hetzner.com/unternehmen/zertifizierung>."""
    return map_compliance_frameworks_to_vendor(vendor.vendor_id, ["iso27001"])


# Region retirement dates published only in docs or announcements (e.g. found
# by the monthly vendor audit), with the source URL next to each rule.
# Rule format: (compiled regex on the region id, retirement date).
_HCLOUD_REGION_RETIREMENT_RULES = ()


def inventory_regions(vendor):
    """List all regions via API call.

    Using the unique location `name` (e.g. `fsn1`) as the region id
    instead of the numeric location id, as the numeric ids were
    renumbered when the datacenters endpoint got deprecated, while
    the names are stable and are also used to reference locations in
    the server type prices, and can be passed instead of the `id` in
    most `hcloud` API endpoints via the `id_or_name` method.
    The former datacenter region ids (and their zones) are archived via
    [sc_crawler.archive_rules][].

    All regions are powered by green energy as per
    <https://www.hetzner.com/unternehmen/umweltschutz/>.
    """
    items = []
    for location in _get_locations():
        with sentry_capture_or_raise(vendor=vendor):
            city = location.city
            state = None
            if ", " in city:
                city_part, maybe_state = city.rsplit(", ", 1)
                if len(maybe_state) == 2 and maybe_state.isalpha():
                    city = city_part
                    state = maybe_state
            items.append(
                {
                    "vendor_id": vendor.vendor_id,
                    "region_id": location.name,
                    "name": location.name,
                    "api_reference": location.name,
                    "display_name": f"{city} ({location.country})",
                    "aliases": [],
                    "country_id": location.country,
                    "state": state,
                    "city": city,
                    "address_line": None,
                    "zip_code": None,
                    "lat": location.latitude,
                    "lon": location.longitude,
                    "founding_year": None,
                    "green_energy": True,
                    "status": region_status_from_rules(
                        location.name, _HCLOUD_REGION_RETIREMENT_RULES
                    ),
                }
            )
    return items


def inventory_zones(vendor):
    """List all regions as availability zones.

    There is no concept of having multiple availability zones within
    a location at Hetzner Cloud, so creating 1-1 dummy Zones reusing
    the Region id and name.

    """
    items = []
    for region in _active_regions(vendor):
        items.append(
            {
                "vendor_id": vendor.vendor_id,
                "region_id": region.region_id,
                "zone_id": region.region_id,
                "name": region.name,
                "api_reference": region.name,
                "display_name": region.name,
            }
        )
    return items


def inventory_servers(vendor):
    """List all server types from API and manual data entry from the Hetzner Cloud homepage.

    CPU information is recorded from <https://www.hetzner.com/cloud/> as not exposed via API.

    Lifecycle (per-location server type fields): `deprecation.unavailable_after` in
    past -> RETIRED, `deprecation` present -> PLANNED_FOR_RETIREMENT,
    empty locations -> INACTIVE, otherwise (including sold out) ACTIVE.
    See `_hcloud_server_status`. Known types removed from the API -> RETIRED,
    see `_retired_servers`. The retirement date is the latest
    `deprecation.unavailable_after`, see `_hcloud_server_retirement_date`.
    """
    now = datetime.now(UTC)
    server_types = _get_server_types()
    items = []
    for server in server_types:
        with sentry_capture_or_raise(vendor=vendor):
            # CPU info not available via the API,
            # collected from https://www.hetzner.com/cloud/
            cpu = _server_cpu(server)
            status = _hcloud_server_status(server, now)
            items.append(
                {
                    "vendor_id": vendor.vendor_id,
                    "server_id": str(server.id),
                    "name": server.name,
                    "api_reference": server.name,
                    # https://www.pulumi.com/registry/packages/hcloud/api-docs/server/
                    "api_reference_object": {"server_type": server.name},
                    "display_name": server.name,
                    "description": server.description,
                    "family": _server_family(server),
                    "series": _server_series(server),
                    "vcpus": server.cores,
                    # all Cloud servers are KVM VMs (bare metal root servers are a
                    # separate product, not in the Cloud API):
                    # https://docs.hetzner.com/cloud/technical-details/faq/
                    "hypervisor": Hypervisor.KVM,
                    "cpu_allocation": (
                        CpuAllocation.SHARED
                        if server.cpu_type == "shared"
                        else CpuAllocation.DEDICATED
                    ),
                    "cpu_cores": None,
                    "cpu_speed": None,
                    "cpu_architecture": (
                        CpuArchitecture.ARM64
                        if server.architecture == "arm"
                        else CpuArchitecture.X86_64
                    ),
                    "cpu_manufacturer": cpu[0],
                    "cpu_family": cpu[1],
                    "cpu_model": cpu[2],
                    "cpus": [],
                    "memory_amount": server.memory * 1000,
                    "memory_ecc": True,
                    "accelerator_count": 0,
                    "accelerator_memory_min": 0,
                    "accelerator_memory_total": 0,
                    "accelerator_manufacturer": None,
                    "accelerator_model": None,
                    "accelerators": [],
                    "storage_size": server.disk,
                    "storage_type": StorageType.NVME_SSD,
                    "storages": [],
                    # https://docs.hetzner.com/cloud/volumes/overview/
                    "compatible_storage_ids": ["block"],
                    # servers boot from the local disk of the plan: an `image` is
                    # required to create a server, Volumes can only be attached
                    # https://docs.hetzner.cloud/reference/cloud#tag/servers/create_server
                    "bootable_storage_ids": [],
                    # TODO: have to implement manual mapping for network_speed related fields
                    "network_speed_baseline": None,
                    "network_speed_max": None,
                    "network_storage_speed_baseline": None,
                    "network_storage_speed_max": None,
                    # https://docs.hetzner.com/cloud/billing/faq/#how-do-you-bill-for-traffic
                    "inbound_traffic": 0,  # free
                    "outbound_traffic": (
                        max(
                            [region.get("included_traffic") for region in server.prices]
                        )
                        / (1024**3)
                    ),
                    "ipv4": 0,
                    "status": status,
                    "retirement_date": _hcloud_server_retirement_date(server, status),
                }
            )
    return items + _retired_servers(vendor, server_types)


def inventory_server_prices(vendor):
    """List server prices per location from the server types API.

    `prices[].location` and `locations[].location.name` are both the
    location name, which is also used as our Region id.
    """
    now = datetime.now(UTC)
    items = []
    for server in _get_server_types():
        server_locations = {
            loc.location.name: loc for loc in server.locations or [] if loc.location
        }
        for price in server.prices:
            region_id = price["location"]
            hourly_price = float(price["price_hourly"]["net"])
            # Hetzner provides separate hourly and monthly prices,
            # so to describe the monthly cap with tiered hourly pricing,
            # we need to proxy the number of discounted hours in a month
            # (rounding to full hours is a good-enough approximation)
            monthly_cap = int(float(price["price_monthly"]["net"]) / hourly_price)
            status = _hcloud_location_status(server_locations.get(region_id), now)
            price_status = Status.ACTIVE if status.is_orderable else Status.INACTIVE
            items.append(
                {
                    "vendor_id": vendor.vendor_id,
                    "region_id": region_id,
                    # zone_id is a dummy region_id as there are no zones at Hetzner
                    "zone_id": region_id,
                    "server_id": str(server.id),
                    "operating_system": "Linux",
                    "allocation": Allocation.ONDEMAND,
                    "unit": PriceUnit.HOUR,
                    "price": hourly_price,
                    "price_upfront": 0,
                    "price_tiered": [
                        {"lower": 0, "upper": monthly_cap, "price": hourly_price},
                        {"lower": monthly_cap + 1, "upper": "Infinity", "price": 0},
                    ],
                    "currency": "EUR",
                    "status": price_status,
                }
            )
    return items


def inventory_server_prices_spot(vendor):
    """There are no spot instances at Hetzner."""
    return []


def inventory_storages(vendor):
    """Block storage volume information collected manually.

    There is not information shared vie the API, so information
    was collected manually from:

    - <https://www.hetzner.com/cloud/>
    - <https://docs.hetzner.cloud/#volumes-create-a-volume>
    - <https://docs.hetzner.com/cloud/volumes/overview/>
    """
    items = [
        {
            "storage_id": "block",
            "vendor_id": vendor.vendor_id,
            "name": "Block storage volume",
            "description": None,
            "storage_type": StorageType.SSD,
            "max_iops": 7500,
            "max_throughput": 300,
            "min_size": 10,
            "max_size": 10000,
        }
    ]
    return items


def inventory_storage_prices(vendor):
    """Block storage volume pricing information collected manually.

    Source: <https://www.hetzner.com/cloud/block-storage/>
    """
    items = []
    for region in _active_regions(vendor):
        items.append(
            {
                "vendor_id": vendor.vendor_id,
                "region_id": region.region_id,
                "storage_id": "block",
                "unit": PriceUnit.GB_MONTH,
                "price": 0.0440,
                "currency": "EUR",
            }
        )
    return items


def inventory_traffic_prices(vendor):
    """Traffic price collected manually.

    Source: <https://docs.hetzner.com/robot/general/traffic/>
    """
    items = []
    for region in _active_regions(vendor):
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
        items.append(
            {
                "vendor_id": vendor.vendor_id,
                "region_id": region.region_id,
                "price": 1 / 1024,
                "price_tiered": [],
                "currency": "EUR",
                "unit": PriceUnit.GB_MONTH,
                "direction": TrafficDirection.OUT,
            }
        )
    return items


def inventory_ipv4_prices(vendor):
    """IPv4 price collected manually.

    Source: <https://docs.hetzner.com/cloud/servers/overview#network-options>
    """
    items = []
    for region in _active_regions(vendor):
        items.append(
            {
                "vendor_id": vendor.vendor_id,
                "region_id": region.region_id,
                "price": 0.50,
                "currency": "EUR",
                "unit": PriceUnit.MONTH,
            }
        )
    return items


def inventory_databases(vendor):
    """Hetzner Cloud does not offer managed PostgreSQL."""
    return []


def inventory_database_prices(vendor):
    return []


def inventory_database_storages(vendor):
    return []


def inventory_database_storage_prices(vendor):
    return []
