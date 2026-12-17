from datetime import UTC, date, datetime, timedelta
from re import compile as recompile
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

import pytest
from sqlmodel import Session, SQLModel, create_engine, select

from sc_crawler.table_fields import (
    DatabaseHaLevel,
    DatabaseHaStrategy,
    Disk,
    Status,
    StorageType,
)
from sc_crawler.tables import Country, Database, Region, Server, Zone
from sc_crawler.vendor_helpers import (
    bootable_storage_ids,
    disk_speed_totals,
    orderable_regions,
    parallel_fetch_servers,
    region_status_from_rules,
    server_status_from_availability_categories,
    split_disk_speed,
)
from sc_crawler.vendors import vendors

_ALICLOUD_CATEGORY_TO_SERVER_STATUS = {
    "WithStock": Status.ACTIVE,
    "ClosedWithStock": Status.PLANNED_FOR_RETIREMENT,
    "WithoutStock": Status.INACTIVE,
    "ClosedWithoutStock": Status.RETIRED,
}


def test_status_best_picks_lifecycle_order():
    assert Status.best({Status.RETIRED, Status.ACTIVE}) == Status.ACTIVE
    assert (
        Status.best({Status.RETIRED, Status.PLANNED_FOR_RETIREMENT})
        == Status.PLANNED_FOR_RETIREMENT
    )
    assert Status.best({Status.RETIRED, Status.INACTIVE}) == Status.INACTIVE
    assert Status.best({Status.RETIRED}) == Status.RETIRED
    assert Status.best({Status.ARCHIVED, Status.RETIRED}) == Status.RETIRED


def test_status_is_orderable():
    assert Status.ACTIVE.is_orderable
    assert Status.PLANNED_FOR_RETIREMENT.is_orderable
    assert not Status.INACTIVE.is_orderable
    assert not Status.RETIRED.is_orderable
    assert not Status.ARCHIVED.is_orderable


def test_status_archived_is_general():
    assert Status.ARCHIVED.is_general
    assert not Status.RETIRED.is_general


def test_set_table_rows_inactive_keeps_archived():
    engine = create_engine("sqlite://")
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        session.add(Country(country_id="DE", continent="Europe"))
        vendor = session.merge(vendors.hcloud.model_copy())
        for region_id, status in [("2", Status.ARCHIVED), ("nbg1", Status.ACTIVE)]:
            session.add(
                Region(
                    vendor_id="hcloud",
                    region_id=region_id,
                    name=region_id,
                    api_reference=region_id,
                    display_name=region_id,
                    country_id="DE",
                    green_energy=True,
                    status=status,
                )
            )
        session.commit()
        vendor.session = session
        vendor.set_table_rows_inactive(Region)
        statuses = dict(session.exec(select(Region.region_id, Region.status)).all())
    assert statuses == {"2": Status.ARCHIVED, "nbg1": Status.INACTIVE}


def _vendor_with_stored_regions(session, statuses):
    """hcloud with a stored region and zone for each item of `statuses`."""
    SQLModel.metadata.create_all(session.get_bind())
    session.add(Country(country_id="DE", continent="Europe"))
    vendor = session.merge(vendors.hcloud.model_copy())
    for region_id, status in statuses.items():
        fields = {
            "vendor_id": "hcloud",
            "region_id": region_id,
            "name": region_id,
            "api_reference": region_id,
            "display_name": region_id,
            "status": status,
        }
        session.add(Region(**fields, country_id="DE", green_energy=True))
        session.add(Zone(**fields, zone_id=region_id))
    session.commit()
    vendor.session = session
    vendor.progress_tracker = MagicMock()
    return vendor


@pytest.mark.parametrize("table", [Region, Zone])
def test_set_table_rows_inactive_keeps_retired_but_not_retiring_regions(table):
    statuses = {
        "fsn1": Status.PLANNED_FOR_RETIREMENT,
        "hel1": Status.RETIRED,
        "nbg1": Status.ACTIVE,
    }
    with Session(create_engine("sqlite://")) as session:
        vendor = _vendor_with_stored_regions(session, statuses)
        vendor.set_table_rows_inactive(table)
        result = dict(session.exec(select(table.region_id, table.status)).all())
    assert result == {
        "fsn1": Status.INACTIVE,
        "hel1": Status.RETIRED,
        "nbg1": Status.INACTIVE,
    }


@pytest.mark.parametrize("table", [Server, Database])
def test_set_table_rows_inactive_keeps_retiring_servers_and_databases(table):
    session = Mock()
    vendor = vendors.hcloud.model_copy()
    vendor.session = session
    vendor.set_table_rows_inactive(table)
    query = session.exec.call_args.args[0]
    params = query.compile().params.values()
    kept = next(value for value in params if isinstance(value, list))
    assert set(kept) == {
        Status.ARCHIVED,
        Status.RETIRED,
        Status.PLANNED_FOR_RETIREMENT,
    }


def test_retiring_region_is_not_orderable_when_no_longer_returned():
    """Two pulls: the vendor drops one of the two retiring regions."""
    statuses = dict.fromkeys(["fsn1", "nbg1"], Status.PLANNED_FOR_RETIREMENT)
    returned = {
        "vendor_id": "hcloud",
        "region_id": "nbg1",
        "name": "nbg1",
        "api_reference": "nbg1",
        "display_name": "nbg1",
        "country_id": "DE",
        "status": Status.PLANNED_FOR_RETIREMENT,
    }
    with Session(create_engine("sqlite://")) as session:
        vendor = _vendor_with_stored_regions(session, statuses)
        vendor._methods = SimpleNamespace(inventory_regions=lambda vendor: [returned])
        vendor.inventory_regions()
        session.expire_all()
        assert [region.region_id for region in orderable_regions(vendor)] == ["nbg1"]


def test_alicloud_stock_categories_match_status_orderability():
    assert _ALICLOUD_CATEGORY_TO_SERVER_STATUS["WithStock"].is_orderable
    assert _ALICLOUD_CATEGORY_TO_SERVER_STATUS["ClosedWithStock"].is_orderable
    assert not _ALICLOUD_CATEGORY_TO_SERVER_STATUS["WithoutStock"].is_orderable
    assert not _ALICLOUD_CATEGORY_TO_SERVER_STATUS["ClosedWithoutStock"].is_orderable


def test_server_status_from_availability_categories_maps_each_value():
    assert (
        server_status_from_availability_categories(
            {"WithStock"},
            _ALICLOUD_CATEGORY_TO_SERVER_STATUS,
        )
        == Status.ACTIVE
    )
    assert (
        server_status_from_availability_categories(
            {"ClosedWithStock"},
            _ALICLOUD_CATEGORY_TO_SERVER_STATUS,
        )
        == Status.PLANNED_FOR_RETIREMENT
    )
    assert (
        server_status_from_availability_categories(
            {"WithoutStock"},
            _ALICLOUD_CATEGORY_TO_SERVER_STATUS,
        )
        == Status.INACTIVE
    )
    assert (
        server_status_from_availability_categories(
            {"ClosedWithoutStock"},
            _ALICLOUD_CATEGORY_TO_SERVER_STATUS,
        )
        == Status.RETIRED
    )


def test_server_status_from_availability_categories_picks_best_across_zones():
    assert (
        server_status_from_availability_categories(
            {"ClosedWithoutStock", "WithStock", "WithoutStock"},
            _ALICLOUD_CATEGORY_TO_SERVER_STATUS,
        )
        == Status.ACTIVE
    )
    assert (
        server_status_from_availability_categories(
            {"ClosedWithoutStock", "ClosedWithStock"},
            _ALICLOUD_CATEGORY_TO_SERVER_STATUS,
        )
        == Status.PLANNED_FOR_RETIREMENT
    )


def test_server_status_from_availability_categories_missing_is_inactive():
    assert (
        server_status_from_availability_categories(
            set(),
            _ALICLOUD_CATEGORY_TO_SERVER_STATUS,
        )
        == Status.INACTIVE
    )
    assert (
        server_status_from_availability_categories(
            {"UnknownCategory"},
            _ALICLOUD_CATEGORY_TO_SERVER_STATUS,
        )
        == Status.INACTIVE
    )


def test_database_ha_level_ordered():
    assert DatabaseHaLevel.ordered(
        {DatabaseHaLevel.NONE, DatabaseHaLevel.SINGLE_ZONE}
    ) == [DatabaseHaLevel.SINGLE_ZONE, DatabaseHaLevel.NONE]
    assert DatabaseHaLevel.ordered(
        {
            DatabaseHaLevel.NONE,
            DatabaseHaLevel.MULTI_REGION,
            DatabaseHaLevel.MULTI_ZONE,
            DatabaseHaLevel.SINGLE_ZONE,
        }
    ) == [
        DatabaseHaLevel.MULTI_REGION,
        DatabaseHaLevel.MULTI_ZONE,
        DatabaseHaLevel.SINGLE_ZONE,
        DatabaseHaLevel.NONE,
    ]


def test_database_ha_strategy_ordered():
    assert DatabaseHaStrategy.ordered({DatabaseHaStrategy.NONE}) == [
        DatabaseHaStrategy.NONE
    ]
    assert DatabaseHaStrategy.ordered(
        {
            DatabaseHaStrategy.NONE,
            DatabaseHaStrategy.PASSIVE_STANDBY,
            DatabaseHaStrategy.READABLE_CLUSTER,
            DatabaseHaStrategy.MULTI_MASTER,
        }
    ) == [
        DatabaseHaStrategy.MULTI_MASTER,
        DatabaseHaStrategy.READABLE_CLUSTER,
        DatabaseHaStrategy.PASSIVE_STANDBY,
        DatabaseHaStrategy.NONE,
    ]


def test_azure_gpu_memory_is_gib():
    from sc_crawler.vendors._azure import _gpu_spec

    assert _gpu_spec("Standard_ND96isr_H100_v5", "8") == (8, "H100", 80 * 1024)


def test_disk_speed_totals_sums_known_values():
    disks = [
        Disk(size=10, storage_type=StorageType.SSD, read_iops_max=100),
        Disk(
            size=10,
            storage_type=StorageType.NVME_SSD,
            read_iops_max=50,
            write_iops_max=20,
        ),
        Disk(size=10, storage_type=StorageType.SSD),
    ]
    assert disk_speed_totals(disks) == {
        "storage_read_iops_max": 150,
        "storage_write_iops_max": 20,
        "storage_read_throughput_max": None,
        "storage_write_throughput_max": None,
    }
    assert disk_speed_totals([]) == dict.fromkeys(
        [
            "storage_read_iops_max",
            "storage_write_iops_max",
            "storage_read_throughput_max",
            "storage_write_throughput_max",
        ]
    )


def test_split_disk_speed():
    assert split_disk_speed(1_000, 4) == 250
    assert split_disk_speed(1_000, 3) == 333
    assert split_disk_speed(None, 4) is None
    assert split_disk_speed(0, 4) is None
    assert split_disk_speed(1_000, 0) is None


def test_disk_speed_fields_default_to_none_for_old_rows():
    # rows stored before the speed fields existed
    disk = Disk.model_validate({"size": 10, "storage_type": "ssd"})
    assert (
        disk.read_iops_max,
        disk.write_iops_max,
        disk.read_throughput_max,
        disk.write_throughput_max,
    ) == (None, None, None, None)


def test_bootable_storage_ids_keep_the_compatible_order():
    # ids not in the compatible list are ignored, the order is kept
    assert bootable_storage_ids(["c", "a", "b"], {"a", "zz"}) == ["c", "b"]
    assert bootable_storage_ids(["a"], set()) == ["a"]
    assert bootable_storage_ids(["a"], {"a"}) == []


def test_region_status_from_rules():
    today = datetime.now(UTC).date()
    rules = (
        (recompile(r"cn-nanjing"), date(2026, 7, 15)),
        (recompile(r"cn-today"), today),
        (recompile(r"cn-future"), today + timedelta(days=30)),
    )
    assert region_status_from_rules("cn-nanjing", rules) == Status.RETIRED
    # RETIRED from the retirement date
    assert region_status_from_rules("cn-today", rules) == Status.RETIRED
    assert region_status_from_rules("cn-future", rules) == Status.PLANNED_FOR_RETIREMENT
    # no matching rule: the default, which is ACTIVE unless given
    assert region_status_from_rules("eu-central-1", rules) == Status.ACTIVE
    assert (
        region_status_from_rules("eu-central-1", rules, Status.INACTIVE)
        == Status.INACTIVE
    )
    # the rule replaces the default (e.g. the status from the API)
    assert region_status_from_rules("cn-nanjing", rules, Status.INACTIVE) == (
        Status.RETIRED
    )
    # not accessible to us: INACTIVE until the retirement date
    assert region_status_from_rules("cn-future", rules, Status.INACTIVE) == (
        Status.INACTIVE
    )
    # the pattern has to match the full region id
    assert region_status_from_rules("cn-nanjing-2", rules) == Status.ACTIVE
    assert region_status_from_rules("eu-central-1", ()) == Status.ACTIVE


@pytest.mark.parametrize("by", ["regions", "zones"])
def test_parallel_fetch_servers_only_in_orderable_locations(by):
    # one location for each status, each with a server not available elsewhere
    locations = [Mock(api_reference=status.name, status=status) for status in Status]
    vendor = Mock(**{by: locations})
    servers = parallel_fetch_servers(
        vendor, lambda location: [{"server_id": f"in {location}"}], "server_id", by
    )
    assert {server["server_id"] for server in servers} == {
        "in ACTIVE",
        "in PLANNED_FOR_RETIREMENT",
    }


@pytest.mark.parametrize("zones", [["a", "b"], ["b", "a"]])
@pytest.mark.parametrize(
    ("statuses", "kept"),
    [
        ({"a": Status.ACTIVE, "b": Status.RETIRED}, "a"),
        ({"a": Status.PLANNED_FOR_RETIREMENT, "b": Status.RETIRED}, "a"),
        ({"a": Status.INACTIVE, "b": Status.ACTIVE}, "b"),
    ],
)
def test_parallel_fetch_servers_keeps_the_best_status(zones, statuses, kept):
    vendor = Mock(zones=[Mock(api_reference=z, status=Status.ACTIVE) for z in zones])
    servers = parallel_fetch_servers(
        vendor,
        lambda zone: [{"name": "n1", "zone": zone, "status": statuses[zone]}],
        "name",
        "zones",
    )
    assert servers == [{"name": "n1", "zone": kept, "status": statuses[kept]}]


def test_parallel_fetch_servers_keeps_the_last_one_without_status():
    vendor = Mock(zones=[Mock(api_reference=z, status=Status.ACTIVE) for z in "ab"])
    servers = parallel_fetch_servers(
        vendor, lambda zone: [{"name": "n1", "zone": zone}], "name", "zones"
    )
    assert servers == [{"name": "n1", "zone": "b"}]
