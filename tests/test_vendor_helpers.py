from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from sqlmodel import Session, SQLModel, create_engine, select, update

from sc_crawler.insert import insert_items
from sc_crawler.table_fields import (
    CpuAllocation,
    CpuArchitecture,
    DatabaseHaLevel,
    DatabaseHaStrategy,
    Disk,
    Status,
    StorageType,
)
from sc_crawler.tables import Country, Database, Region, Server, Vendor
from sc_crawler.vendor_helpers import (
    bootable_storage_ids,
    disk_speed_totals,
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


def test_set_table_rows_inactive_keeps_retiring_and_retired():
    # these statuses are only valid for servers and databases, but the filter is
    # generic, so it is checked on the minimal Region rows
    statuses = {
        "fsn1": Status.PLANNED_FOR_RETIREMENT,
        "hel1": Status.RETIRED,
        "nbg1": Status.ACTIVE,
    }
    engine = create_engine("sqlite://")
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        session.add(Country(country_id="DE", continent="Europe"))
        vendor = session.merge(vendors.hcloud.model_copy())
        for region_id in statuses:
            session.add(
                Region(
                    vendor_id="hcloud",
                    region_id=region_id,
                    name=region_id,
                    api_reference=region_id,
                    display_name=region_id,
                    country_id="DE",
                    green_energy=True,
                )
            )
        session.commit()
        for region_id, status in statuses.items():
            session.exec(
                update(Region)
                .where(Region.region_id == region_id)
                .values(status=status)
            )
        vendor.session = session
        vendor.set_table_rows_inactive(Region)
        result = dict(session.exec(select(Region.region_id, Region.status)).all())
    assert result == statuses | {"nbg1": Status.INACTIVE}


def _retirement_row(model, row_id, status, retirement_date, vendor_id="hcloud"):
    row = {
        "vendor_id": vendor_id,
        "name": row_id,
        "api_reference": row_id,
        "display_name": row_id,
        "description": row_id,
        "status": status,
        "retirement_date": retirement_date,
    }
    if model is Database:
        return row | {"database_id": row_id}
    return row | {
        "server_id": row_id,
        "vcpus": 1,
        "memory_amount": 1024,
        "cpu_allocation": CpuAllocation.SHARED,
        "cpu_architecture": CpuArchitecture.X86_64,
    }


@pytest.mark.parametrize("model", [Server, Database])
def test_set_table_rows_inactive_retires_planned_rows_from_their_date(model):
    today = datetime.now(UTC).date()
    past = today - timedelta(days=1)
    # not tomorrow, so that the test also passes when run at midnight
    future = today + timedelta(days=2)
    planned = Status.PLANNED_FOR_RETIREMENT
    rows = {
        "planned-past": (planned, past),
        "planned-today": (planned, today),
        "planned-future": (planned, future),
        "planned-no-date": (planned, None),
        "planned-filtered": (planned, past),
        "retired": (Status.RETIRED, past),
        "archived": (Status.ARCHIVED, past),
        "active": (Status.ACTIVE, None),
    }
    engine = create_engine("sqlite://")
    SQLModel.metadata.create_all(engine)
    # no rules, so that the vendor SDK is not needed
    no_rules = patch.object(Vendor, "_get_methods", return_value=SimpleNamespace())
    with Session(engine) as session, no_rules:
        vendor = session.merge(vendors.hcloud.model_copy())
        session.merge(vendors.aws.model_copy())
        for row_id, (status, retirement_date) in rows.items():
            session.add(
                model(**_retirement_row(model, row_id, status, retirement_date))
            )
        session.add(model(**_retirement_row(model, "other", planned, past, "aws")))
        session.commit()
        vendor.session = session
        vendor.set_table_rows_inactive(model, model.name != "planned-filtered")
        result = {
            name: (status, retirement_date)
            for name, status, retirement_date in session.exec(
                select(model.name, model.status, model.retirement_date)
            ).all()
        }
    assert result == rows | {
        "planned-past": (Status.RETIRED, past),
        "planned-today": (Status.RETIRED, today),
        "active": (Status.INACTIVE, None),
        # another vendor
        "other": (planned, past),
    }


@pytest.mark.parametrize("model", [Server, Database])
def test_planned_rows_past_their_date_stay_planned_if_returned_by_the_vendor(model):
    past = datetime.now(UTC).date() - timedelta(days=1)
    rows = [
        _retirement_row(model, name, Status.PLANNED_FOR_RETIREMENT, past)
        for name in ("returned", "gone")
    ]
    engine = create_engine("sqlite://")
    SQLModel.metadata.create_all(engine)
    # no rules, so that the vendor SDK is not needed
    no_rules = patch.object(Vendor, "_get_methods", return_value=SimpleNamespace())
    with Session(engine) as session, no_rules:
        vendor = session.merge(vendors.hcloud.model_copy())
        session.add_all([model(**row) for row in rows])
        session.commit()
        vendor.session = session
        vendor.progress_tracker = MagicMock()
        vendor.set_table_rows_inactive(model)
        insert_items(model, rows[:1], vendor)
        result = dict(session.exec(select(model.name, model.status)).all())
    assert result == {
        "returned": Status.PLANNED_FOR_RETIREMENT,
        "gone": Status.RETIRED,
    }


def test_set_table_rows_inactive_keeps_planned_rows_orderable_after_their_date():
    pytest.importorskip("oci")
    past = date(2022, 2, 28)
    planned = Status.PLANNED_FOR_RETIREMENT
    engine = create_engine("sqlite://")
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        vendor = session.merge(vendors.oci.model_copy())
        # the last one matches no rule with retired_after_retirement_date=False
        for name in ("VM.Standard2.1", "VM.Standard.E3.Flex.1-16", "VM.DenseIO2.8"):
            session.add(Server(**_retirement_row(Server, name, planned, past, "oci")))
        session.commit()
        vendor.session = session
        vendor.set_table_rows_inactive(Server)
        result = dict(session.exec(select(Server.name, Server.status)).all())
    assert result == {
        "VM.Standard2.1": planned,
        "VM.Standard.E3.Flex.1-16": planned,
        "VM.DenseIO2.8": Status.RETIRED,
    }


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
