"""Helpers shared by the vendor modules of [sc_crawler.vendors][], e.g. fetching the servers of all regions in parallel."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, date, datetime
from itertools import chain, repeat
from re import Pattern
from typing import Callable, Collection, List, Literal, Mapping, Optional

from .table_fields import DISK_SPEED_FIELDS, Disk, Status
from .tables import Region, Vendor


def server_status_from_availability_categories(
    categories: Collection[str],
    category_to_status: Mapping[str, Status],
    *,
    missing_status: Status = Status.INACTIVE,
) -> Status:
    """Map vendor availability categories to a single Server/Database status.

    Each category is mapped via ``category_to_status``. If more than one
    status results, ``Status.best`` selects the best. Empty or unmapped
    ``categories`` return ``missing_status``.
    """
    if not categories:
        return missing_status

    mapped = {
        category_to_status[category]
        for category in categories
        if category in category_to_status
    }
    if not mapped:
        return missing_status

    return Status.best(mapped)


@dataclass(frozen=True)
class RetirementRule:
    """Vendor-documented retirement date of the SKUs fully matching a pattern.

    Listed in the `_<VENDOR>_RETIREMENT_RULES` of the vendor modules.
    """

    pattern: Pattern
    """Compiled regex on the SKU name."""
    retirement_date: date
    """End of support if published, else end of sale."""
    retired_after_retirement_date: bool = True
    """Set to `False` if the SKUs can still be ordered after the date (e.g. at OCI).

    Such SKUs stay `PLANNED_FOR_RETIREMENT` after the date, both in
    [status_from_rules][sc_crawler.vendor_helpers.status_from_rules] and when no
    longer returned by the vendor. It has no effect on the status set by the
    vendor modules from other signals.
    """


def matching_retirement_rule(
    name: str, rules: Collection[RetirementRule]
) -> Optional[RetirementRule]:
    """First rule fully matching the SKU `name`, or `None` if no rule matches."""
    for rule in rules:
        if rule.pattern.fullmatch(name):
            return rule
    return None


def retirement_date_from_rules(
    name: str, rules: Collection[RetirementRule]
) -> Optional[date]:
    """Retirement date of the first rule fully matching the SKU `name`, or `None`."""
    rule = matching_retirement_rule(name, rules)
    return rule.retirement_date if rule else None


def status_from_retirement_date(
    retirement_date: Optional[date], as_of: Optional[date] = None
) -> Status:
    """Server/Database status from a retirement date.

    `RETIRED` from the retirement date (inclusive), `PLANNED_FOR_RETIREMENT`
    before, and `ACTIVE` without a retirement date.
    """
    if retirement_date is None:
        return Status.ACTIVE
    if (as_of or datetime.now(UTC).date()) >= retirement_date:
        return Status.RETIRED
    return Status.PLANNED_FOR_RETIREMENT


def status_from_rules(name: str, rules: Collection[RetirementRule]) -> Status:
    """Server/Database status from the first rule fully matching the SKU `name`.

    The same as [status_from_retirement_date][sc_crawler.vendor_helpers.status_from_retirement_date]
    of the rule's date, except that rules with `retired_after_retirement_date=False`
    stay `PLANNED_FOR_RETIREMENT` after the date. `ACTIVE` if no rule matches.
    """
    rule = matching_retirement_rule(name, rules)
    if rule is None:
        return Status.ACTIVE
    if not rule.retired_after_retirement_date:
        return Status.PLANNED_FOR_RETIREMENT
    return status_from_retirement_date(rule.retirement_date)


def orderable_after_retirement_date(
    name: str, rules: Collection[RetirementRule]
) -> bool:
    """If the first rule fully matching the SKU `name` has `retired_after_retirement_date=False`."""
    rule = matching_retirement_rule(name, rules)
    return rule is not None and not rule.retired_after_retirement_date


def fetch_servers(fn: Callable, where: str, vendor: Optional[Vendor]) -> List[dict]:
    """Fetch servers of a region/zone.

    Args:
        fn: A function that takes the region or zone id as its first and only argument.
            The returning list must conform with the Server object, or need to
            be in a format that [preprocess_servers][sc_crawler.vendor_helpers.preprocess_servers]'s
            `fn` can manage.
        where: A [Region][sc_crawler.tables.Region] or [Zone][sc_crawler.tables.Zone]
            `api_reference` or similar that is passed to `fn`.
        vendor: Optional [Vendor][sc_crawler.tables.Vendor] instance used for
            logging and progress bar updates.
    """
    servers = fn(where)
    if vendor:
        vendor.log(f"{len(servers)} server(s) found in {where}.")
    if vendor:
        vendor.progress_tracker.advance_task()
    return servers


def parallel_fetch_servers(
    vendor: Vendor, fn: Callable, id_col: str, by: Literal["regions", "zones"]
) -> List[dict]:
    """Fetch servers of all regions/zones in parallel on 8 threads.

    Args:
        vendor: Required [Vendor][sc_crawler.tables.Vendor] instance used for
            the regions lookup, logging and progress bar updates.
        fn: A function to be passed to [fetch_servers][sc_crawler.vendor_helpers.fetch_servers].
        id_col: Field name to be used to deduplicate the list of server dicts.
        by: What objects of the `vendor` to iterate on.
    """

    locations = [
        i.api_reference for i in getattr(vendor, by) if i.status == Status.ACTIVE
    ]
    vendor.progress_tracker.start_task(
        name=f"Scanning {by} for server(s)", total=len(locations)
    )

    with ThreadPoolExecutor(max_workers=8) as executor:
        servers = executor.map(fetch_servers, repeat(fn), locations, repeat(vendor))
    servers = list(chain.from_iterable(servers))

    vendor.log(f"{len(servers)} server(s) found in {len(locations)} {by}.")
    servers = list({s[id_col]: s for s in servers}.values())
    vendor.log(f"{len(servers)} unique server(s) found.")
    active_servers = [
        s for s in servers if s.get("status", Status.ACTIVE) == Status.ACTIVE
    ]
    vendor.log(f"{len(active_servers)} ACTIVE server(s) found.")
    vendor.progress_tracker.hide_task()
    return servers


def preprocess_servers(servers: List[dict], vendor: Vendor, fn: Callable) -> List[dict]:
    """Preprocess servers before inserting into the database.

    Takes a list of dicts and tranform to a list of dicts that
    follows the [Server][sc_crawler.tables.Server] schema.

    Args:
        servers: To be passed to `fn`.
        vendor: The related [Vendor][sc_crawler.tables.Vendor] instance used
            for database connection, logging and progress bar updates.
        fn: A function that takes a server from `servers` (one-by-one) and the `vendor`.
    """
    vendor.progress_tracker.start_task(
        name="Preprocessing server(s)", total=len(servers)
    )
    processed = []
    for server in servers:
        processed.append(fn(server, vendor))
        vendor.progress_tracker.advance_task()
    vendor.progress_tracker.hide_task()
    return processed


def add_vendor_id(obj: dict, vendor: Vendor) -> dict:
    """Adds `vendor_id` field to a dict."""
    obj["vendor_id"] = vendor.vendor_id
    return obj


def get_region_by_id(region_id: str, vendor: Vendor) -> Optional[Region]:
    """Get a [region][sc_crawler.tables.Region] by its ID or alias.

    Args:
        region_id: The ID or alias of the region to get.
        vendor: The [vendor][sc_crawler.tables.Vendor] to get the region from.

    Returns:
        The [region][sc_crawler.tables.Region] if found, otherwise None.
    """
    return next(
        (
            region
            for region in vendor.regions
            if (region_id in [region.api_reference, *region.aliases])
        ),
        None,
    )


def disk_speed_totals(storages: List[Disk]) -> dict:
    """Server `storage_*` speed columns summed over the disks with known values."""
    return {
        f"storage_{field}": sum(
            getattr(disk, field) for disk in storages if getattr(disk, field)
        )
        or None
        for field in DISK_SPEED_FIELDS
    }


def split_disk_speed(total: Optional[int], disks: int) -> Optional[int]:
    """Speed of one of `disks` identical disks from a published server total."""
    return round(total / disks) if total and disks else None


def bootable_storage_ids(
    compatible: Optional[List[str]], not_bootable: Collection[str]
) -> Optional[List[str]]:
    """Compatible storages that can also be the boot disk, None if compatibility is unknown.

    Examples:
        >>> bootable_storage_ids(["gp3", "st1", "sc1"], {"st1", "sc1"})
        ['gp3']
        >>> bootable_storage_ids([], {"st1"})
        []
        >>> bootable_storage_ids(None, {"st1"}) is None
        True
    """
    if compatible is None:
        return None
    return [storage_id for storage_id in compatible if storage_id not in not_bootable]
