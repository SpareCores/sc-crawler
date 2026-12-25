from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from sqlmodel import Session, SQLModel, create_engine

from sc_crawler import tables
from sc_crawler.table_fields import PriceUnit, Status, TrafficDirection
from sc_crawler.vendors import hcloud
from sc_crawler.vendors._hcloud import (
    _hcloud_location_status,
    _hcloud_server_retirement_date,
    _hcloud_server_status,
    _retired_servers,
    _server_cpu,
    _server_family,
    _server_series,
    _warn_unknown_server,
    inventory_ipv4_prices,
    inventory_servers,
    inventory_storage_prices,
    inventory_traffic_prices,
)

_NOW = datetime(2026, 8, 17, tzinfo=UTC)


def _location(*, deprecation=None, available=True, name="fsn1"):
    return SimpleNamespace(
        location=SimpleNamespace(name=name),
        deprecation=deprecation,
        available=available,
    )


def test_hcloud_location_status():
    future = _NOW + timedelta(days=30)
    past = _NOW - timedelta(days=1)

    assert _hcloud_location_status(_location(), _NOW) == Status.ACTIVE
    assert (
        _hcloud_location_status(
            _location(deprecation=SimpleNamespace(unavailable_after=future)),
            _NOW,
        )
        == Status.PLANNED_FOR_RETIREMENT
    )
    assert (
        _hcloud_location_status(
            _location(deprecation=SimpleNamespace(unavailable_after=past)),
            _NOW,
        )
        == Status.RETIRED
    )
    assert _hcloud_location_status(_location(available=False), _NOW) == Status.INACTIVE
    assert _hcloud_location_status(None, _NOW) == Status.INACTIVE


def test_hcloud_server_status_from_per_location_deprecation():
    future = _NOW + timedelta(days=30)
    past = _NOW - timedelta(days=1)

    assert (
        _hcloud_server_status(
            SimpleNamespace(locations=[_location()]),
            now=_NOW,
        )
        == Status.ACTIVE
    )
    assert (
        _hcloud_server_status(
            SimpleNamespace(
                locations=[
                    _location(deprecation=SimpleNamespace(unavailable_after=future))
                ],
            ),
            now=_NOW,
        )
        == Status.PLANNED_FOR_RETIREMENT
    )
    assert (
        _hcloud_server_status(
            SimpleNamespace(
                locations=[
                    _location(),
                    _location(
                        deprecation=SimpleNamespace(unavailable_after=future),
                        name="nbg1",
                    ),
                ],
            ),
            now=_NOW,
        )
        == Status.ACTIVE
    )
    assert (
        _hcloud_server_status(
            SimpleNamespace(
                locations=[
                    _location(),
                    _location(
                        deprecation=SimpleNamespace(unavailable_after=past),
                        name="nbg1",
                    ),
                ],
            ),
            now=_NOW,
        )
        == Status.ACTIVE
    )
    assert (
        _hcloud_server_status(
            SimpleNamespace(
                locations=[
                    _location(deprecation=SimpleNamespace(unavailable_after=past))
                ],
            ),
            now=_NOW,
        )
        == Status.RETIRED
    )
    # sold out everywhere is still offered
    assert (
        _hcloud_server_status(
            SimpleNamespace(locations=[_location(available=False)]),
            now=_NOW,
        )
        == Status.ACTIVE
    )
    # sold out beats retired elsewhere
    assert (
        _hcloud_server_status(
            SimpleNamespace(
                locations=[
                    _location(available=False),
                    _location(
                        deprecation=SimpleNamespace(unavailable_after=past),
                        name="nbg1",
                    ),
                ],
            ),
            now=_NOW,
        )
        == Status.ACTIVE
    )


def test_hcloud_server_cpu_marks_legacy_ccx_as_intel():
    assert _server_cpu(
        SimpleNamespace(name="ccx11", architecture="x86", category="general_purpose")
    ) == ("Intel", None, None)
    assert _server_cpu(
        SimpleNamespace(name="ccx13", architecture="x86", category="general_purpose")
    ) == ("AMD", None, None)


def test_hcloud_server_status_without_locations_is_inactive():
    assert (
        _hcloud_server_status(SimpleNamespace(locations=None), now=_NOW)
        == Status.INACTIVE
    )
    assert (
        _hcloud_server_status(SimpleNamespace(locations=[]), now=_NOW)
        == Status.INACTIVE
    )


def test_hcloud_inventory_servers_maps_compatible_storage_ids():
    server = SimpleNamespace(
        id=1,
        name="cx22",
        description="Test server",
        cores=2,
        cpu_type="shared",
        architecture="x86",
        memory=4,
        disk=40,
        prices=[{"included_traffic": 1024}],
        locations=[],
        category="Cost Optimized",
    )

    with (
        patch("sc_crawler.vendors._hcloud._get_server_types", return_value=[server]),
        patch(
            "sc_crawler.vendors._hcloud._server_cpu",
            return_value=("Intel", "Xeon", "Test"),
        ),
    ):
        rows = inventory_servers(SimpleNamespace(vendor_id="hcloud", servers=[]))

    assert len(rows) == 1
    assert rows[0]["compatible_storage_ids"] == ["block"]
    # servers boot from their local disk, never from a Volume
    assert rows[0]["bootable_storage_ids"] == []


@pytest.mark.parametrize(
    "name,category,family,series",
    [
        ("cx23", "cost_optimized", "Cost Optimized", "cx"),
        ("cax11", "cost_optimized", "Cost Optimized", "cax"),
        ("cpx31", "regular_purpose", "Regular Purpose", "cpx"),
        ("ccx53", "general_purpose", "General Purpose", "ccx"),
    ],
)
def test_hcloud_server_family_and_series(name, category, family, series):
    server = SimpleNamespace(name=name, category=category)
    assert _server_family(server) == family
    assert _server_series(server) == series


def test_hcloud_unknown_family_and_series_are_empty_and_warned_once():
    _warn_unknown_server.cache_clear()
    unknown = SimpleNamespace(name="123-new", category=None)
    with patch("sc_crawler.vendors._hcloud.logger") as logger:
        assert _server_family(unknown) is None
        assert _server_family(unknown) is None
        assert _server_series(unknown) is None
        assert _server_series(unknown) is None
        # known values do not warn
        known = SimpleNamespace(name="cx23", category="cost_optimized")
        assert _server_family(known) == "Cost Optimized"
        assert _server_series(known) == "cx"
    warnings = [call.args[0] for call in logger.warning.call_args_list]
    assert len(warnings) == 2
    assert "family of 123-new" in warnings[0]
    assert "series of 123-new" in warnings[1]


def test_hcloud_inventory_servers_sets_series():
    server = SimpleNamespace(
        id=1,
        name="cx22",
        description="Test server",
        cores=2,
        cpu_type="shared",
        architecture="x86",
        memory=4,
        disk=40,
        prices=[{"included_traffic": 1024}],
        locations=[],
        category="cost_optimized",
    )
    with (
        patch("sc_crawler.vendors._hcloud._get_server_types", return_value=[server]),
        patch(
            "sc_crawler.vendors._hcloud._server_cpu",
            return_value=("Intel", "Xeon", "Test"),
        ),
    ):
        rows = inventory_servers(SimpleNamespace(vendor_id="hcloud", servers=[]))
    assert rows[0]["family"] == "Cost Optimized"
    assert rows[0]["series"] == "cx"


def test_hcloud_retired_servers_are_known_ones_missing_from_the_api():
    def _server(server_id, name, retirement_date=None, status=Status.INACTIVE):
        return SimpleNamespace(
            server_id=server_id,
            name=name,
            retirement_date=retirement_date,
            model_dump=lambda exclude: {
                "server_id": server_id,
                "status": status,
                "cpu_speed": 2.0,
            },
        )

    vendor = SimpleNamespace(
        servers=[
            _server("1", "cx23"),
            _server("2", "foo"),
            _server("3", "cx22"),
            _server("4", "cx32", retirement_date=date(2025, 12, 1)),
        ]
    )
    assert _retired_servers(vendor, [SimpleNamespace(id=1)]) == [
        {
            "server_id": "2",
            "status": Status.RETIRED,
            "retirement_date": None,
            "cpu_speed": None,
        },
        # from _HCLOUD_RETIREMENT_RULES
        {
            "server_id": "3",
            "status": Status.RETIRED,
            "retirement_date": date(2026, 1, 1),
            "cpu_speed": None,
        },
        # the stored date is kept
        {
            "server_id": "4",
            "status": Status.RETIRED,
            "retirement_date": date(2025, 12, 1),
            "cpu_speed": None,
        },
    ]
    listed = [SimpleNamespace(id=i) for i in range(1, 5)]
    assert _retired_servers(vendor, listed) == []


def test_hcloud_server_retirement_date_is_the_day_after_the_latest_unavailable_after():
    def _location(unavailable_after):
        deprecation = (
            SimpleNamespace(unavailable_after=unavailable_after)
            if unavailable_after
            else None
        )
        return SimpleNamespace(deprecation=deprecation)

    server = SimpleNamespace(
        locations=[
            _location(datetime(2025, 12, 31, 23, 59, 59, tzinfo=UTC)),
            _location(datetime(2026, 3, 31, 23, 59, 59, tzinfo=UTC)),
            _location(None),
        ]
    )
    for status in (Status.PLANNED_FOR_RETIREMENT, Status.RETIRED):
        assert _hcloud_server_retirement_date(server, status) == date(2026, 4, 1)
    # still offered without deprecation in a location
    assert _hcloud_server_retirement_date(server, Status.ACTIVE) is None
    # deprecated without a date
    assert (
        _hcloud_server_retirement_date(
            SimpleNamespace(locations=[_location(None)]), Status.PLANNED_FOR_RETIREMENT
        )
        is None
    )


def test_inventory_servers_loads_known_servers_after_retired_servers_lookup(
    monkeypatch,
):
    """Benchmarks and descriptions load for servers already in the database.

    On an empty database the new rows are only picked up by the next pull.
    """
    server = {
        "vendor_id": "hcloud",
        "server_id": "1",
        "name": "cx23",
        "api_reference": "cx23",
        "display_name": "cx23",
        "description": "cx23",
        "vcpus": 2,
        "cpu_allocation": "Shared",
        "cpu_architecture": "x86_64",
        "cpu_flags": [],
        "cpus": [],
        "memory_amount": 4096,
        "accelerator_count": 0,
        "accelerators": [],
        "storage_size": 40,
        "storages": [],
        "inbound_traffic": 0,
        "outbound_traffic": 0,
        "ipv4": 1,
        "status": Status.ACTIVE,
    }

    def inventory_servers(vendor):
        # the vendor method reads the relationship before the new rows are inserted
        return [server, *_retired_servers(vendor, [SimpleNamespace(id=1)])]

    benchmarked, described = [], []
    monkeypatch.setattr(tables, "inspector_data_path", lambda: None)
    monkeypatch.setattr(tables, "descriptions_data_path", lambda: None)
    monkeypatch.setattr(tables, "inspect_update_server_dict", lambda item: item)
    monkeypatch.setattr(
        tables,
        "inspect_server_benchmarks",
        lambda item: benchmarked.append(item.server_id) or [],
    )
    monkeypatch.setattr(
        tables,
        "ingest_server_description",
        lambda item: described.append(item.server_id),
    )

    engine = create_engine("sqlite://")
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        vendor = session.merge(hcloud)
        session.merge(tables.Server.model_validate(server))
        session.commit()
        vendor.session = session
        vendor.progress_tracker = MagicMock()
        vendor._methods = SimpleNamespace(inventory_servers=inventory_servers)
        vendor.inventory_servers()

    assert benchmarked == ["1"]
    assert described == ["1"]


def _price(net):
    return {"net": f"{net:.4f}", "gross": f"{net * 1.19:.4f}"}


def _traffic_price(location, net):
    return {"location": location, "price_per_tb_traffic": _price(net)}


def _patch_pricing(server_types):
    """Mock the client, so that the request of the pricing endpoint is covered as well."""
    client = MagicMock()
    client.request.return_value = {
        "pricing": {
            "currency": "EUR",
            "primary_ips": [
                {
                    "type": ip_type,
                    "prices": [
                        {"location": location, "price_monthly": _price(price)}
                        for location in ("fsn1", "sin")
                    ],
                }
                for ip_type, price in (("ipv4", 0.5), ("ipv6", 0))
            ],
            "volume": {"price_per_gb_month": _price(0.0572)},
            "server_types": server_types,
        }
    }
    return patch("sc_crawler.vendors._hcloud._client", return_value=client)


def _pricing_vendor():
    return SimpleNamespace(
        vendor_id="hcloud",
        regions=[
            SimpleNamespace(region_id="fsn1", status=Status.ACTIVE),
            SimpleNamespace(region_id="sin", status=Status.ACTIVE),
            SimpleNamespace(region_id="sin-dc1", status=Status.INACTIVE),
        ],
    )


def test_hcloud_net_prices_from_pricing_api():
    server_types = [
        {"prices": [_traffic_price("fsn1", 1), _traffic_price("sin", 7.4)]},
        {"prices": [_traffic_price("fsn1", 1)]},
    ]
    vendor = _pricing_vendor()
    with _patch_pricing(server_types) as client:
        storage_prices = inventory_storage_prices(vendor)
        traffic_prices = inventory_traffic_prices(vendor)
        ipv4_prices = inventory_ipv4_prices(vendor)

    client.return_value.request.assert_called_with(method="GET", url="/pricing")
    assert {
        row["currency"] for row in storage_prices + traffic_prices + ipv4_prices
    } == {"EUR"}
    assert [
        (row["region_id"], row["storage_id"], row["unit"], row["price"])
        for row in storage_prices
    ] == [
        ("fsn1", "block", PriceUnit.GB_MONTH, 0.0572),
        ("sin", "block", PriceUnit.GB_MONTH, 0.0572),
    ]
    assert {
        (row["region_id"], row["direction"]): row["price"] for row in traffic_prices
    } == {
        ("fsn1", TrafficDirection.IN): 0,
        ("fsn1", TrafficDirection.OUT): 1 / 1024,
        ("sin", TrafficDirection.IN): 0,
        ("sin", TrafficDirection.OUT): 7.4 / 1024,
    }
    assert [(row["region_id"], row["unit"], row["price"]) for row in ipv4_prices] == [
        ("fsn1", PriceUnit.MONTH, 0.5),
        ("sin", PriceUnit.MONTH, 0.5),
    ]


@pytest.mark.parametrize(
    "server_types",
    [
        # server types disagree
        [
            {"prices": [_traffic_price("fsn1", 1), _traffic_price("sin", 7.4)]},
            {"prices": [_traffic_price("sin", 8)]},
        ],
        # no server type in the location
        [{"prices": [_traffic_price("fsn1", 1)]}],
    ],
)
def test_hcloud_traffic_price_raises_without_a_single_price(server_types, monkeypatch):
    monkeypatch.delenv("SENTRY_DSN", raising=False)
    with (
        _patch_pricing(server_types),
        pytest.raises(ValueError, match="Expected one traffic price in sin"),
    ):
        inventory_traffic_prices(_pricing_vendor())
