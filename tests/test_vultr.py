from unittest.mock import Mock, patch

import pytest

from sc_crawler.table_fields import (
    AcceleratorType,
    Allocation,
    DatabaseEngine,
    DatabaseHaLevel,
    DatabaseHaStrategy,
    Hypervisor,
    PriceUnit,
    Status,
    StorageType,
)
from sc_crawler.vendors._vultr import (
    _BLOCK_STORAGE_IDS,
    _database_description,
    _database_family,
    _database_series,
    _server_description,
    _server_family,
    _server_series,
    _warn_unknown,
    inventory_database_prices,
    inventory_database_storage_prices,
    inventory_database_storages,
    inventory_databases,
    inventory_server_prices,
    inventory_server_prices_spot,
    inventory_servers,
    inventory_storage_prices,
    inventory_storages,
)


def _plan(plan_id, locations):
    return {
        "id": plan_id,
        "type": "vc2",
        "vcpu_count": 1,
        "ram": 1024,
        "disk": 25,
        "disk_count": 1,
        "bandwidth": 1024,
        "cpu_model": "",
        "locations": locations,
    }


def _metal_plan(plan_id, locations):
    return {
        "id": plan_id,
        "type": "SSD",
        "cpu_count": 6,
        "cpu_threads": 12,
        "cpu_manufacturer": "Intel",
        "cpu_model": "E-2286G",
        "cpu_mhz": 4000,
        "ram": 32768,
        "disk": 960,
        "disk_count": 2,
        "bandwidth": 5120,
        "locations": locations,
    }


def test_vultr_inventory_servers_status_from_locations():
    vendor = Mock(vendor_id="vultr")
    with (
        patch(
            "sc_crawler.vendors._vultr._get_plans",
            return_value=[
                _plan("vc2-1c-1gb", ["ewr"]),
                _plan("vc2-1c-0.5gb-free", ["ewr"]),
                _plan("vc2-24c-97gb", []),
            ],
        ),
        patch(
            "sc_crawler.vendors._vultr._get_plans_metal",
            return_value=[_metal_plan("vbm-6c-32gb", ["ewr"])],
        ),
    ):
        rows = inventory_servers(vendor)
    by_id = {row["server_id"]: row for row in rows}
    assert by_id["vc2-1c-1gb"]["status"] == Status.ACTIVE
    assert by_id["vc2-1c-1gb"]["api_reference_object"] == {"plan": "vc2-1c-1gb"}
    assert by_id["vc2-1c-0.5gb-free"]["status"] == Status.INACTIVE
    assert by_id["vc2-24c-97gb"]["status"] == Status.INACTIVE
    assert by_id["vc2-1c-1gb"]["compatible_storage_ids"] == _BLOCK_STORAGE_IDS
    assert by_id["vbm-6c-32gb"]["compatible_storage_ids"] == []
    # 2 disks, with the disk type in the `type` field
    assert by_id["vbm-6c-32gb"]["storage_size"] == 2 * 960
    assert by_id["vbm-6c-32gb"]["storage_type"] == StorageType.SSD
    # only VX1 plans boot from Block Storage
    assert by_id["vc2-1c-1gb"]["bootable_storage_ids"] == []
    assert by_id["vbm-6c-32gb"]["bootable_storage_ids"] == []
    assert by_id["vc2-1c-1gb"]["hypervisor"] == Hypervisor.KVM
    assert by_id["vbm-6c-32gb"]["hypervisor"] == Hypervisor.BARE_METAL


def _server_row(plan):
    with (
        patch("sc_crawler.vendors._vultr._get_plans", return_value=[plan]),
        patch("sc_crawler.vendors._vultr._get_plans_metal", return_value=[]),
    ):
        (row,) = inventory_servers(Mock(vendor_id="vultr"))
    return row


def test_vultr_inventory_servers_vx1_boots_from_all_block_storage_tiers():
    row = _server_row(_plan("vx1-g-2c-8g", ["ewr"]) | {"type": "vx1"})
    assert row["compatible_storage_ids"] == _BLOCK_STORAGE_IDS
    assert row["bootable_storage_ids"] == _BLOCK_STORAGE_IDS


@pytest.mark.parametrize(
    ("plan_fields", "storage_size", "storage_type", "description"),
    [
        # `disk` is a placeholder without a local disk
        (
            {
                "type": "vx1",
                "disk": 1,
                "disk_type": "VX",
                "storage_type": "block_storage",
            },
            0,
            None,
            "VX1 Cloud Compute (1 vCPUs, 1 GiB RAM)",
        ),
        (
            {
                "type": "vx1",
                "disk": 120,
                "disk_type": "VX",
                "storage_type": "local_and_block_storage",
            },
            120,
            StorageType.NVME_SSD,
            "VX1 Cloud Compute (1 vCPUs, 1 GiB RAM, 120 GB NVMe)",
        ),
        (
            {"type": "vc2", "disk_type": "SSD", "storage_type": "local_storage"},
            25,
            StorageType.SSD,
            "Cloud Compute (1 vCPUs, 1 GiB RAM, 25 GB SSD)",
        ),
    ],
)
def test_vultr_inventory_servers_local_disk(
    plan_fields, storage_size, storage_type, description
):
    row = _server_row(_plan("vx1-g-1c-1g", ["ewr"]) | plan_fields)
    assert row["storage_size"] == storage_size
    assert row["storage_type"] == storage_type
    assert row["description"] == description


def _vdm_row(plan_id, **gpu_fields):
    return _server_row(_plan(plan_id, ["ewr"]) | {"type": "vdm"} | gpu_fields)


@pytest.mark.parametrize(
    ("plan_id", "brand", "count", "model", "family", "memory_gb"),
    [
        ("vcg-a16-6c-60g-16vram", "NVIDIA", 1, "A16", "Ampere", 16),
        ("vcg-a16-12c-120g-32vram", "NVIDIA", 2, "A16", "Ampere", 16),
        ("vcg-a16-96c-960g-256vram", "NVIDIA", 16, "A16", "Ampere", 16),
        ("vcg-a40-24c-120g-48vram", "NVIDIA", 1, "A40", "Ampere", 48),
        ("vcg-a40-96c-480g-192vram", "NVIDIA", 4, "A40", "Ampere", 48),
        ("vcg-a100-12c-120g-80vram", "NVIDIA", 1, "A100", "Ampere", 80),
        ("vcg-a100-96c-960g-640vram", "NVIDIA", 8, "A100", "Ampere", 80),
        ("vcg-h100-216c-1914gb-640vram", "NVIDIA", 8, "H100", "Hopper", 80),
        ("vcg-b200-248c-2826g-1536vram", "NVIDIA", 8, "B200", "Blackwell", 192),
        ("vcg-b200-248c-2826g-1536vram-roce", "NVIDIA", 8, "B200", "Blackwell", 192),
        ("vcg-mi355x-252c-2872g-2304vram", "AMD", 8, "MI355X", "CDNA4", 288),
        ("vcg-mi325x-252c-2872g-1536vram", "AMD", 8, "MI325X", "CDNA3", 256),
        # differently cased brand
        ("vcg-a16-6c-60g-16vram", "Nvidia", 1, "A16", "Ampere", 16),
    ],
)
def test_vultr_vdm_gpu_from_plan_id(plan_id, brand, count, model, family, memory_gb):
    row = _vdm_row(plan_id, gpu_brand=brand)
    assert row["accelerator_count"] == count
    assert row["accelerator_type"] == AcceleratorType.GPU
    assert row["accelerator_manufacturer"] == brand.upper()
    assert row["accelerator_family"] == family
    assert row["accelerator_model"] == model
    assert row["accelerator_memory_min"] == memory_gb * 1024
    assert row["accelerator_memory_total"] == count * memory_gb * 1024
    assert f", {count}x{model} {memory_gb} GiB VRAM)" in row["description"]


@pytest.mark.parametrize(
    ("plan_id", "gpu_fields", "manufacturer"),
    [
        ("vcg-a16-6c-60g-16vram", {}, None),
        ("vcg-a16-6c-60g-16vram", {"gpu_brand": "none"}, None),
        ("vcg-h200-200c-2000g-1128vram", {"gpu_brand": "NVIDIA"}, "NVIDIA"),
        ("vcg-a16-6c-60g", {"gpu_brand": "NVIDIA"}, "NVIDIA"),
        ("foo", {"gpu_brand": "NVIDIA"}, "NVIDIA"),
    ],
)
def test_vultr_vdm_gpu_unresolved_is_empty_and_warned(
    plan_id, gpu_fields, manufacturer
):
    with patch("sc_crawler.vendors._vultr.logger.warning") as warning:
        row = _vdm_row(plan_id, **gpu_fields)
    assert row["accelerator_count"] == 0
    assert row["accelerator_type"] is None
    assert row["accelerator_manufacturer"] == manufacturer
    assert row["accelerator_family"] is None
    assert row["accelerator_model"] is None
    assert row["accelerator_memory_min"] == 0
    assert row["accelerator_memory_total"] == 0
    assert "VRAM" not in row["description"]
    assert f"Cannot fill the missing GPU fields of Vultr plan {plan_id}." in [
        call.args[0] for call in warning.call_args_list
    ]


@pytest.mark.parametrize(
    ("plan_id", "gpu_fields", "count", "memory_total_gb"),
    [
        ("vcg-a16-6c-60g-16vram", {"gpu_type": "NVIDIA_A16"}, 1, 16),
        ("vcg-a16-6c-60g-16vram", {"gpu_type": "NVIDIA_A16", "gpu_count": 1}, 1, 16),
        ("vcg-a16-6c-60g-16vram", {"gpu_vram_gb": 32}, 2, 32),
        ("vcg-a16-6c-60g", {"gpu_vram_gb": 16}, 1, 16),
        ("vcg-mi325x-252c-2872g-1536vram", {"gpu_type": "AMD_MI325X"}, 8, 2048),
        (
            "vcg-mi325x-252c-2872g-1536vram",
            {"gpu_type": "AMD_MI325X", "gpu_vram_gb": 1536},
            8,
            2048,
        ),
        # a new VRAM value from the API is kept
        ("vcg-mi325x-252c-2872g-1536vram", {"gpu_vram_gb": 1024}, 4, 1024),
    ],
)
def test_vultr_vdm_partial_gpu_fields(plan_id, gpu_fields, count, memory_total_gb):
    brand = "AMD" if "mi325x" in plan_id else "NVIDIA"
    row = _vdm_row(plan_id, gpu_brand=brand, **gpu_fields)
    assert row["accelerator_count"] == count
    assert row["accelerator_type"] == AcceleratorType.GPU
    assert row["accelerator_memory_total"] == memory_total_gb * 1024


def test_vultr_fractional_gpu_count():
    row = _vdm_row(
        "vcg-a16-2c-16g-4vram",
        type="vcg",
        gpu_brand="NVIDIA",
        gpu_type="NVIDIA_A16",
        gpu_vram_gb=4,
        gpu_count="1/4",
    )
    assert row["accelerator_count"] == 0.25
    assert ", 0.25xA16 16 GiB VRAM)" in row["description"]


@pytest.mark.parametrize(
    ("memory_mib", "expected"),
    [
        (512, "0.5 GiB RAM"),
        (16384, "16 GiB RAM"),
        (2063722, "2015.35 GiB RAM"),
        (3145728, "3072 GiB RAM"),
    ],
)
def test_vultr_description_memory(memory_mib, expected):
    server = _server_description("F", 4, memory_mib, 384, StorageType.NVME_SSD)
    assert server == f"F (4 vCPUs, {expected}, 384 GB NVMe)"
    database = _database_description("F", 4, memory_mib, 384)
    assert database == f"F (4 vCPUs, {expected}, 384 GB SSD)"


def test_vultr_inventory_databases_maps_plans_and_versions():
    vendor = Mock(vendor_id="vultr")
    with (
        patch(
            "sc_crawler.vendors._vultr._get_database_plans",
            return_value=[
                {
                    "id": "vultr-dbaas-business-cc-2-80-4",
                    "type": "vdb",
                    "name": "Managed PostgreSQL 2vCPU",
                    "vcpu_count": 2,
                    "ram": 4096,
                    "disk": 80,
                    "number_of_nodes": 1,
                    "locations": ["ewr", "fra"],
                },
                {
                    "id": "vultr-dbaas-business-cc-4-160-8-ha",
                    "type": "vdb",
                    "name": "Managed PostgreSQL 4vCPU HA",
                    "vcpu_count": 4,
                    "ram": 8192,
                    "disk": 160,
                    "number_of_nodes": 2,
                    "locations": [],
                },
            ],
        ),
        patch(
            "sc_crawler.vendors._vultr._get_database_available_services",
            return_value={"available_services": {"pg": ["15", "16"]}},
        ),
    ):
        rows = inventory_databases(vendor)
    by_id = {row["database_id"]: row for row in rows}
    assert (
        by_id["vultr-dbaas-business-cc-2-80-4"]["engine"] == DatabaseEngine.POSTGRESQL
    )
    assert by_id["vultr-dbaas-business-cc-2-80-4"]["engine_versions"] == ["15", "16"]
    assert by_id["vultr-dbaas-business-cc-2-80-4"]["family"] == "Business"
    # the series is the hardware, the description keeps the tier and hardware text
    assert by_id["vultr-dbaas-business-cc-2-80-4"]["series"] == "vc2"
    # storage is bundled in the plan: nothing to attach, which is not the same as unknown
    assert by_id["vultr-dbaas-business-cc-2-80-4"]["compatible_storage_ids"] == []
    assert (
        "Business Cloud Compute"
        in by_id["vultr-dbaas-business-cc-2-80-4"]["description"]
    )
    assert by_id["vultr-dbaas-business-cc-2-80-4"]["ha"] == [DatabaseHaLevel.NONE]
    assert by_id["vultr-dbaas-business-cc-2-80-4"]["status"] == Status.ACTIVE
    assert by_id["vultr-dbaas-business-cc-4-160-8-ha"]["ha"] == [
        DatabaseHaLevel.SINGLE_ZONE
    ]
    assert by_id["vultr-dbaas-business-cc-4-160-8-ha"]["ha_strategy"] == [
        DatabaseHaStrategy.READABLE_CLUSTER
    ]
    assert by_id["vultr-dbaas-business-cc-4-160-8-ha"]["status"] == Status.INACTIVE


def _vendor_with_regions():
    vendor = Mock(vendor_id="vultr")
    vendor.regions = [
        Mock(region_id="ewr", status=Status.ACTIVE),
        Mock(region_id="fra", status=Status.ACTIVE),
        Mock(region_id="cmh", status=Status.INACTIVE),
    ]
    return vendor


def _block_storage_tier(name, iops, throughput, price, regions):
    return {
        "name": name,
        "ratelimit_iops": iops,
        "ratelimit_bandwidth": throughput,
        "price": price,
        "locations": [
            {"region": region, "BLOCKID": 1, "bootable": "yes"} for region in regions
        ],
    }


_BLOCK_STORAGE_TIERS = [
    _block_storage_tier("accelerated", "10000", "400", "0.1000", ["ewr", "msp"]),
    _block_storage_tier("performance", "3200", "200", "0.0500", ["ewr", "cmh"]),
    _block_storage_tier("premium", "1500", "150", "0.0360", ["ewr", "fra"]),
    _block_storage_tier("standard", "500", "100", "0.0180", ["ewr", "fra"]),
]


def test_vultr_inventory_storages_from_tiers():
    with patch(
        "sc_crawler.vendors._vultr._get_block_storage_tiers",
        return_value=_BLOCK_STORAGE_TIERS,
    ):
        rows = inventory_storages(Mock(vendor_id="vultr"))
    assert [row["storage_id"] for row in rows] == _BLOCK_STORAGE_IDS
    assert [
        (row["name"], row["storage_type"], row["max_iops"], row["max_throughput"])
        for row in rows
    ] == [
        ("Accelerated Block Storage", StorageType.NVME_SSD, 10_000, 400),
        ("Performance Block Storage", StorageType.NVME_SSD, 3_200, 200),
        ("Premium Block Storage", StorageType.HDD, 1_500, 150),
        ("Standard Block Storage", StorageType.HDD, 500, 100),
    ]
    assert {row["min_size"] for row in rows} == {10}


def test_vultr_inventory_storage_prices_only_in_active_regions():
    with patch(
        "sc_crawler.vendors._vultr._get_block_storage_tiers",
        return_value=_BLOCK_STORAGE_TIERS,
    ):
        rows = inventory_storage_prices(_vendor_with_regions())
    assert [(row["storage_id"], row["region_id"], row["price"]) for row in rows] == [
        ("block_storage_high_perf", "ewr", 0.1),
        ("block_storage_performance", "ewr", 0.05),
        ("block_storage_premium", "ewr", 0.036),
        ("block_storage_premium", "fra", 0.036),
        ("block_storage_storage_opt", "ewr", 0.018),
        ("block_storage_storage_opt", "fra", 0.018),
    ]
    assert {(row["unit"], row["currency"]) for row in rows} == {
        (PriceUnit.GB_MONTH, "USD")
    }


def test_vultr_unknown_block_storage_tier_raises(monkeypatch):
    monkeypatch.delenv("SENTRY_DSN", raising=False)
    tier = _block_storage_tier("extreme", "1", "1", "1", ["ewr"])
    with patch(
        "sc_crawler.vendors._vultr._get_block_storage_tiers", return_value=[tier]
    ):
        with pytest.raises(KeyError):
            inventory_storages(Mock(vendor_id="vultr"))
        with pytest.raises(KeyError):
            inventory_storage_prices(_vendor_with_regions())


def test_vultr_inventory_server_prices_skip_inactive_and_unknown_regions():
    vendor = _vendor_with_regions()
    plan = {
        "id": "voc-c-1c-2gb-25s-amd",
        "hourly_cost": 0.038,
        "monthly_cost": 28,
        "hourly_cost_preemptible": 0.02,
        "monthly_cost_preemptible": 14,
        "deploy_ondemand": True,
        "deploy_preemptible": True,
        "locations": ["ewr", "cmh", "mci"],
    }
    with (
        patch("sc_crawler.vendors._vultr._get_plans", return_value=[plan]),
        patch("sc_crawler.vendors._vultr._get_plans_metal", return_value=[]),
    ):
        ondemand = inventory_server_prices(vendor)
        spot = inventory_server_prices_spot(vendor)
    assert [row["region_id"] for row in ondemand] == ["ewr"]
    assert [row["region_id"] for row in spot] == ["ewr"]


def test_vultr_inventory_database_prices_uses_hourly_with_monthly_tiers():
    vendor = _vendor_with_regions()
    vendor.databases = [
        Mock(database_id="vultr-dbaas-cc-2-80-4"),
        Mock(database_id="vultr-dbaas-cc-4-160-8-ha"),
    ]
    with patch(
        "sc_crawler.vendors._vultr._get_database_plans",
        return_value=[
            {
                "id": "vultr-dbaas-cc-2-80-4",
                "hourly_cost": 0.09,
                "monthly_cost": 60,
                "number_of_nodes": 1,
                "locations": ["EWR", "CMH", "MCI"],
                "currency": "USD",
            },
            {
                "id": "vultr-dbaas-cc-4-160-8-ha",
                "monthly_cost": 120,
                "number_of_nodes": 2,
                "locations": ["FRA"],
                "currency": "USD",
            },
        ],
    ):
        rows = inventory_database_prices(vendor)
    assert sorted((row["database_id"], row["region_id"]) for row in rows) == [
        ("vultr-dbaas-cc-2-80-4", "ewr"),
        ("vultr-dbaas-cc-4-160-8-ha", "fra"),
    ]
    by_id = {row["database_id"]: row for row in rows}
    single = by_id["vultr-dbaas-cc-2-80-4"]
    assert single["allocation"] == Allocation.ONDEMAND
    assert single["unit"] == PriceUnit.HOUR
    assert single["price"] == 0.09
    assert single["price_tiered"] == [
        {"lower": 0, "upper": 666, "price": 0.09},
        {"lower": 667, "upper": "Infinity", "price": 0},
    ]
    ha = by_id["vultr-dbaas-cc-4-160-8-ha"]
    assert ha["unit"] == PriceUnit.HOUR
    assert ha["price"] == 120 / 730
    assert ha["price_tiered"] == [
        {"lower": 0, "upper": 730, "price": 120 / 730},
        {"lower": 731, "upper": "Infinity", "price": 0},
    ]
    assert ha["ha"] == DatabaseHaLevel.SINGLE_ZONE


def test_vultr_inventory_database_storage_collectors_are_empty():
    vendor = Mock(vendor_id="vultr")
    assert inventory_database_storages(vendor) == []
    assert inventory_database_storage_prices(vendor) == []


@pytest.mark.parametrize(
    "plan_type,plan_id,family,series",
    [
        # ids from the live public /v2/plans and /v2/plans-metal responses
        ("vc2", "vc2-1c-0.5gb", "Cloud Compute", "vc2"),
        ("vhf", "vhf-2c-2gb", "High Frequency Compute", "vhf"),
        ("vhp", "vhp-2c-4gb-amd", "High Performance", "vhp-amd"),
        ("vhp", "vhp-1c-1gb-intel", "High Performance", "vhp-intel"),
        ("voc", "voc-g-1c-4gb-30s-amd", "Optimized Cloud Compute", "voc-g"),
        ("voc", "voc-m-1c-8gb-50s-amd", "Optimized Cloud Compute", "voc-m"),
        ("vx1", "vx1-m-2c-16g", "VX1 Cloud Compute", "vx1-m"),
        ("vcg", "vcg-l40s-16c-180g-48vram", "Cloud GPU", "l40s"),
        ("vdm", "vcg-a100-12c-120g-80vram", "Dedicated Metal GPU", "a100"),
        ("SSD", "vbm-4c-32gb", "Bare Metal SSD", None),
        ("NVMe", "vbm-24c-384gb-amd", "Bare Metal NVMe", None),
        ("NVMe", "vbm-112c-2048gb-8-h100-gpu", "Bare Metal NVMe", None),
    ],
)
def test_vultr_server_family_and_series(plan_type, plan_id, family, series):
    server = {"id": plan_id, "type": plan_type}
    assert _server_family(server) == family
    assert _server_series(server) == series


def test_vultr_unknown_plan_type_is_empty_and_warned_once():
    _warn_unknown.cache_clear()
    new = {"id": "vzz-2c-4gb", "type": "vzz"}
    with patch("sc_crawler.vendors._vultr.logger") as logger:
        assert _server_family(new) is None
        assert _server_family(new) is None
        assert _server_series(new) is None
        assert _server_series(new) is None
        # known values do not warn
        assert _server_family({"id": "vc2-1c-1gb", "type": "vc2"}) == "Cloud Compute"
    warnings = [call.args[0] for call in logger.warning.call_args_list]
    assert len(warnings) == 2
    assert "family of vzz" in warnings[0]
    assert "series of vzz-2c-4gb" in warnings[1]


@pytest.mark.parametrize(
    "plan_id,plan_type,family,series",
    [
        ("vultr-dbaas-hobbyist-cc-1-25-1", "vdb", "Hobbyist", "vc2"),
        ("vultr-dbaas-startup-cc-hp-amd-1-64-2", "cc_hp_amd", "Startup", "vhp-amd"),
        (
            "vultr-dbaas-business-cc-hp-intel-2-128-4",
            "cc_hp_intel",
            "Business",
            "vhp-intel",
        ),
        ("vultr-dbaas-premium-occ-gp-1-30-4", "occ_gp", "Premium", "voc-g"),
        ("vultr-dbaas-premium-occ-so-1-150-8", "occ_so", "Premium", "voc-s"),
    ],
)
def test_vultr_database_family_is_tier_and_series_is_hardware(
    plan_id, plan_type, family, series
):
    plan = {"id": plan_id, "type": plan_type}
    assert _database_family(plan) == family
    assert _database_series(plan) == series


def test_vultr_unknown_database_tier_and_type_are_empty_and_warned():
    _warn_unknown.cache_clear()
    plan = {"id": "vultr-dbaas-enterprise-zz-1-1-1", "type": "zz"}
    with patch("sc_crawler.vendors._vultr.logger") as logger:
        assert _database_family(plan) is None
        assert _database_series(plan) is None
    warnings = [call.args[0] for call in logger.warning.call_args_list]
    assert len(warnings) == 2
