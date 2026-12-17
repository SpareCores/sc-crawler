from contextlib import ExitStack, contextmanager
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from sc_crawler.inspector import _standardize_gpu_family, _standardize_gpu_model
from sc_crawler.table_fields import (
    AcceleratorType,
    Allocation,
    DatabaseHaLevel,
    DatabaseHaStrategy,
    DatabaseSecurityFeature,
    Hypervisor,
    PriceUnit,
    Status,
    StorageType,
)
from sc_crawler.utils import _GIB_TO_GB, _MIB_TO_MB
from sc_crawler.vendors._gcp import (
    _PG_STORAGE_SPECS,
    _PG_TIER_FAMILY_SERIES,
    _PG_TIER_STORAGE_IDS,
    _SERIES_TO_FAMILY,
    _STORAGE_SERIES,
    STORAGE_ALLOWLIST,
    STORAGE_PERFORMANCE,
    _compatible_storage_names,
    _gcp_accelerator_type,
    _gcp_deprecation_status,
    _local_ssd_partition_gib,
    _local_ssd_speed,
    _machine_family,
    _pg_compute_sku_class,
    _pg_storage_id,
    _pg_tier_family_series,
    _pg_tier_storage_ids,
    _search_servers,
    _server_accelerators,
    _server_bundled_local_ssd_gib,
    _server_family,
    _skus_dict,
    _support_key,
    _warn_unknown_family,
    _warn_unknown_local_ssd_speed,
    _warn_unknown_storage_series,
    _warn_unknown_tier_storage,
    inventory_database_prices,
    inventory_database_storage_prices,
    inventory_databases,
    inventory_ipv4_prices,
    inventory_server_prices,
    inventory_server_prices_spot,
    inventory_servers,
    inventory_storage_prices,
    inventory_storages,
    inventory_traffic_prices,
    inventory_zones,
)

# us-central1 rates, rounded to the catalog's units + nanos pairs
# https://cloud.google.com/products/compute/pricing/accelerator-optimized
A3_CORE = (0, 32_220_000)
A3_RAM = (0, 2_817_000)
H100 = (11, 60_000_000)
# Catalog Local SSD is GiB-month ($0.08); server prices convert with /730
# https://cloud.google.com/products/compute/pricing/storage-optimized
LOCAL_SSD_MONTHLY = (0, 80_000_000)
LOCAL_SSD_HOURLY = 0.08 / 730
A3_HIGHGPU_4G_LOCAL_SSD_GIB = 3000


def _sku(
    description: str,
    *,
    resource_group: str,
    regions: list[str],
    units: int,
    nanos: int,
    resource_family: str = "Compute",
    usage_type: str = "OnDemand",
    usage_unit: str | None = None,
    extra_tiers: list[tuple[float, int, int]] | None = None,
):
    if usage_unit is None:
        usage_unit = {"RAM": "GiBy.h", "LocalSSD": "GiBy.mo"}.get(resource_group, "h")
    tiers = [
        SimpleNamespace(
            start_usage_amount=0.0,
            unit_price=SimpleNamespace(units=units, nanos=nanos, currency_code="USD"),
        )
    ]
    for start, tier_units, tier_nanos in extra_tiers or []:
        tiers.append(
            SimpleNamespace(
                start_usage_amount=start,
                unit_price=SimpleNamespace(
                    units=tier_units, nanos=tier_nanos, currency_code="USD"
                ),
            )
        )
    return SimpleNamespace(
        description=description,
        category=SimpleNamespace(
            resource_family=resource_family,
            resource_group=resource_group,
            usage_type=usage_type,
        ),
        service_regions=regions,
        pricing_info=[
            SimpleNamespace(
                pricing_expression=SimpleNamespace(
                    usage_unit=usage_unit,
                    tiered_rates=tiers,
                )
            )
        ],
    )


def _a3_highgpu_4g_skus(usage_type: str = "OnDemand"):
    spot = usage_type == "Preemptible"
    prefix = "Spot Preemptible " if spot else ""
    gpu_suffix = "attached to Spot Preemptible VMs running in" if spot else "running in"
    local_ssd_description = (
        "SSD backed Local Storage attached to Spot Preemptible VMs"
        if spot
        else "SSD backed Local Storage"
    )
    return [
        _sku(
            f"{prefix}A3 Instance Core running in Americas",
            resource_group="CPU",
            regions=["us-central1"],
            units=A3_CORE[0],
            nanos=A3_CORE[1],
            usage_type=usage_type,
        ),
        _sku(
            f"{prefix}A3 Instance Ram running in Americas",
            resource_group="RAM",
            regions=["us-central1"],
            units=A3_RAM[0],
            nanos=A3_RAM[1],
            usage_type=usage_type,
        ),
        _sku(
            f"Nvidia H100 80GB GPU {gpu_suffix} Americas",
            resource_group="GPU",
            regions=["us-central1"],
            units=H100[0],
            nanos=H100[1],
            usage_type=usage_type,
        ),
        _sku(
            local_ssd_description,
            # live Catalog uses LocalSSD (not the PD "SSD" group)
            resource_group="LocalSSD",
            resource_family="Storage",
            regions=["us-central1"],
            units=LOCAL_SSD_MONTHLY[0],
            nanos=LOCAL_SSD_MONTHLY[1],
            usage_type=usage_type,
        ),
    ]


def _gcp_accelerators(accelerators):
    """Patch the machineTypes name -> guestAcceleratorType lookup."""
    return patch(
        "sc_crawler.vendors._gcp._server_accelerators", return_value=accelerators
    )


def _gcp_bundled_local_ssd(sizes):
    """Patch server name -> bundled Local SSD GiB lookup."""
    return patch(
        "sc_crawler.vendors._gcp._server_bundled_local_ssd_gib", return_value=sizes
    )


def _gcp_vendor(*, servers):
    vendor = Mock(vendor_id="gcp")
    vendor.regions = [
        SimpleNamespace(
            name="us-central1",
            region_id="us-central1",
            status=Status.ACTIVE,
            zones=[
                SimpleNamespace(
                    name="us-central1-a", zone_id="us-central1-a", status=Status.ACTIVE
                )
            ],
        )
    ]
    vendor.servers = servers
    return vendor


def _a3_highgpu_4g(gpu_count=4):
    return SimpleNamespace(
        name="a3-highgpu-4g",
        server_id="a3-highgpu-4g",
        vcpus=104,
        memory_amount=936 * 1024,
        accelerator_count=gpu_count,
        # standardized for cross-vendor comparison, see _standardize_gpu_model
        accelerator_model="H100",
    )


@contextmanager
def _a3_price_patches(
    skus, *, accelerator="nvidia-h100-80gb", local_ssd_gib=A3_HIGHGPU_4G_LOCAL_SSD_GIB
):
    with ExitStack() as stack:
        stack.enter_context(patch("sc_crawler.vendors._gcp._skus", return_value=skus))
        stack.enter_context(
            patch("sc_crawler.vendors._gcp._server_in_zone", return_value=True)
        )
        stack.enter_context(_gcp_accelerators({"a3-highgpu-4g": accelerator}))
        stack.enter_context(
            _gcp_bundled_local_ssd(
                {"a3-highgpu-4g": local_ssd_gib} if local_ssd_gib else {}
            )
        )
        yield


@pytest.fixture(autouse=True)
def _clear_caches():
    _skus_dict.cache_clear()
    _server_accelerators.cache_clear()
    _server_bundled_local_ssd_gib.cache_clear()
    yield
    _skus_dict.cache_clear()
    _server_accelerators.cache_clear()
    _server_bundled_local_ssd_gib.cache_clear()


def test_gcp_skus_dict_indexes_gpu_skus():
    skus = [
        # newer GPU SKUs drop the Nvidia/Tesla prefix
        _sku(
            "H200 141GB GPU running in Netherlands",
            resource_group="GPU",
            regions=["europe-west4"],
            units=10,
            nanos=500_000_000,
        ),
        _sku(
            "Nvidia H100 80GB Mega GPU attached to Spot Preemptible VMs running in Tokyo",
            resource_group="GPU",
            regions=["asia-northeast1"],
            units=9,
            nanos=272_460_000,
            usage_type="Preemptible",
        ),
        _sku(
            "Nvidia H100 80GB Plus GPU running in Americas",
            resource_group="GPU",
            regions=["us-central1"],
            units=10,
            nanos=344_275_712,
        ),
        # G4 catalog name has no "GPU" token
        # https://cloud.google.com/skus/sku-groups/g4-on-demand-vms
        _sku(
            "RTX 6000 96GB running in Belgium",
            resource_group="GPU",
            regions=["europe-west1"],
            units=4,
            nanos=500_000_000,
        ),
        _sku(
            "RTX 6000 96GB attached to Spot Preemptible VMs running in Belgium",
            resource_group="GPU",
            regions=["europe-west1"],
            units=1,
            nanos=720_000_000,
            usage_type="Preemptible",
        ),
        # only Spot and OnDemand GPUs are priced
        _sku(
            "Nvidia Tesla T4 GPU attached to Sole Tenancy VMs running in Americas",
            resource_group="GPU",
            regions=["us-central1"],
            units=0,
            nanos=350_000_000,
        ),
        _sku(
            "Commitment v1: H200 141GB GPU running in Americas for 3 Years",
            resource_group="GPU",
            regions=["us-central1"],
            units=5,
            nanos=0,
            usage_type="Commit3Yr",
        ),
    ]
    with patch("sc_crawler.vendors._gcp._skus", return_value=skus):
        lookup = _skus_dict()

    assert lookup["gpu"]["nvidia-h200-141gb"]["europe-west4"]["ondemand"] == (
        pytest.approx(10.5),
        "USD",
    )
    assert lookup["gpu"]["nvidia-h100-mega-80gb"]["asia-northeast1"]["spot"] == (
        pytest.approx(9.27246),
        "USD",
    )
    assert lookup["gpu"]["nvidia-h100-mega-80gb"]["us-central1"]["ondemand"] == (
        pytest.approx(10.344275712),
        "USD",
    )
    assert lookup["gpu"]["nvidia-rtx-pro-6000"]["europe-west1"]["ondemand"] == (
        pytest.approx(4.5),
        "USD",
    )
    assert lookup["gpu"]["nvidia-rtx-pro-6000"]["europe-west1"]["spot"] == (
        pytest.approx(1.72),
        "USD",
    )
    assert "nvidia-tesla-t4" not in lookup["gpu"]


def test_gcp_skus_dict_indexes_local_ssd_spot_and_ondemand():
    skus = [
        *_a3_highgpu_4g_skus(),
        *_a3_highgpu_4g_skus("Preemptible"),
        _sku(
            "C4D Instance Local SSD running in Americas",
            resource_group="LocalSSD",
            regions=["us-central1"],
            units=0,
            nanos=160_000_000,
            usage_unit="GiBy.mo",
        ),
        _sku(
            "Spot Preemptible C4D Instance Local SSD running in Americas",
            resource_group="LocalSSD",
            regions=["us-central1"],
            units=0,
            nanos=65_000_000,
            usage_type="Preemptible",
            usage_unit="GiBy.mo",
        ),
    ]
    with patch("sc_crawler.vendors._gcp._skus", return_value=skus):
        lookup = _skus_dict()

    # Catalog keeps GiB-month; hourly conversion happens in inventory_server_prices
    assert lookup["storage"]["local-ssd"]["us-central1"]["ondemand"] == (
        pytest.approx(0.08),
        "USD",
    )
    assert lookup["storage"]["local-ssd"]["us-central1"]["spot"] == (
        pytest.approx(0.08),
        "USD",
    )
    assert lookup["local_ssd"]["c4d"]["us-central1"]["ondemand"] == (
        pytest.approx(0.16),
        "USD",
    )
    assert lookup["local_ssd"]["c4d"]["us-central1"]["spot"] == (
        pytest.approx(0.065),
        "USD",
    )


def test_gcp_inventory_server_prices_prefers_c4d_local_ssd_sku():
    server = SimpleNamespace(
        name="c4d-standard-8-lssd",
        server_id="c4d-standard-8-lssd",
        vcpus=8,
        memory_amount=31 * 1024,
        accelerator_count=0,
        accelerator_model=None,
    )
    skus = [
        _sku(
            "C4D Instance Core running in Americas",
            resource_group="CPU",
            regions=["us-central1"],
            units=0,
            nanos=32_703_500,
        ),
        _sku(
            "C4D Instance Ram running in Americas",
            resource_group="RAM",
            regions=["us-central1"],
            units=0,
            nanos=3_495_578,
            usage_unit="GBy.h",
        ),
        _sku(
            "C4D Instance Local SSD running in Americas",
            resource_group="LocalSSD",
            regions=["us-central1"],
            units=0,
            nanos=160_000_000,
            usage_unit="GiBy.mo",
        ),
        _sku(
            "SSD backed Local Storage",
            resource_group="LocalSSD",
            resource_family="Storage",
            regions=["us-central1"],
            units=0,
            nanos=80_000_000,
            usage_unit="GiBy.mo",
        ),
    ]
    vendor = _gcp_vendor(servers=[server])
    with (
        patch("sc_crawler.vendors._gcp._skus", return_value=skus),
        patch("sc_crawler.vendors._gcp._server_in_zone", return_value=True),
        _gcp_accelerators({}),
        _gcp_bundled_local_ssd({"c4d-standard-8-lssd": 375}),
    ):
        prices = inventory_server_prices(vendor)

    expected = 8 * 0.0327035 + 31 * _GIB_TO_GB * 0.003495578 + 375 * 0.16 / 730
    assert len(prices) == 1
    assert prices[0]["price"] == pytest.approx(expected)


# us-central1 OnDemand rates from the Billing Catalog. standardlssd and highlssd
# share Core/Ram and differ on Local SSD.
# https://cloud.google.com/products/compute/pricing/storage-optimized
_Z4D_CORE = 0.032704
_Z4D_RAM = 0.003496
_Z4D_STANDARD_SSD_MONTHLY = 0.2464
_Z4D_HIGH_SSD_MONTHLY = 0.1632


def _z4d_skus():
    return [
        _sku(
            "Z4D-HIGHMEM-STANDARDLSSD Instance Core running in Iowa",
            resource_group="CPU",
            regions=["us-central1"],
            units=0,
            nanos=32_704_000,
        ),
        _sku(
            "Z4D-HIGHMEM-STANDARDLSSD Instance Ram running in Iowa",
            resource_group="RAM",
            regions=["us-central1"],
            units=0,
            nanos=3_496_000,
        ),
        _sku(
            "Z4D-HIGHMEM-STANDARDLSSD Instance Local SSD running in Iowa",
            resource_group="LocalSSD",
            regions=["us-central1"],
            units=0,
            nanos=246_400_000,
        ),
        _sku(
            "Z4D-HIGHMEM-HIGHLSSD Instance Core running in Iowa",
            resource_group="CPU",
            regions=["us-central1"],
            units=0,
            nanos=32_704_000,
        ),
        _sku(
            "Z4D-HIGHMEM-HIGHLSSD Instance Ram running in Iowa",
            resource_group="RAM",
            regions=["us-central1"],
            units=0,
            nanos=3_496_000,
        ),
        _sku(
            "Z4D-HIGHMEM-HIGHLSSD Instance Local SSD running in Iowa",
            resource_group="LocalSSD",
            regions=["us-central1"],
            units=0,
            nanos=163_200_000,
        ),
        _sku(
            "Z4D-HIGHMEM-HIGHLSSD Sole Tenancy Instance Local SSD running in Iowa",
            resource_group="LocalSSD",
            regions=["us-central1"],
            units=0,
            nanos=1,
        ),
    ]


def test_gcp_skus_dict_indexes_z4d_ssd_ratios_separately():
    with patch("sc_crawler.vendors._gcp._skus", return_value=_z4d_skus()):
        lookup = _skus_dict()

    assert "z4d" not in lookup["cpu"]
    assert lookup["cpu"]["z4d-highmem-standardlssd"]["us-central1"]["ondemand"] == (
        pytest.approx(_Z4D_CORE),
        "USD",
    )
    assert lookup["ram"]["z4d-highmem-highlssd"]["us-central1"]["ondemand"] == (
        pytest.approx(_Z4D_RAM),
        "USD",
    )
    assert lookup["local_ssd"]["z4d-highmem-standardlssd"]["us-central1"][
        "ondemand"
    ] == (pytest.approx(_Z4D_STANDARD_SSD_MONTHLY), "USD")
    assert lookup["local_ssd"]["z4d-highmem-highlssd"]["us-central1"]["ondemand"] == (
        pytest.approx(_Z4D_HIGH_SSD_MONTHLY),
        "USD",
    )


@pytest.mark.parametrize(
    ("name", "vcpus", "memory_gib", "ssd_gib", "ssd_monthly", "official"),
    [
        (
            "z4d-highmem-16-standardlssd",
            16,
            126,
            3500,
            _Z4D_STANDARD_SSD_MONTHLY,
            2.145129863,
        ),
        (
            "z4d-highmem-192-highlssd",
            192,
            1512,
            84_000,
            _Z4D_HIGH_SSD_MONTHLY,
            30.344298082,
        ),
    ],
)
def test_gcp_inventory_server_prices_z4d(
    name, vcpus, memory_gib, ssd_gib, ssd_monthly, official
):
    server = SimpleNamespace(
        name=name,
        server_id=name,
        vcpus=vcpus,
        memory_amount=memory_gib * 1024,
        accelerator_count=0,
        accelerator_model=None,
    )
    vendor = _gcp_vendor(servers=[server])
    with (
        patch("sc_crawler.vendors._gcp._skus", return_value=_z4d_skus()),
        patch("sc_crawler.vendors._gcp._server_in_zone", return_value=True),
        _gcp_accelerators({}),
        _gcp_bundled_local_ssd({name: ssd_gib}),
    ):
        prices = inventory_server_prices(vendor)

    expected = vcpus * _Z4D_CORE + memory_gib * _Z4D_RAM + ssd_gib * ssd_monthly / 730
    assert len(prices) == 1
    assert prices[0]["price"] == pytest.approx(expected)
    assert prices[0]["price"] == pytest.approx(official)
    assert prices[0]["allocation"] == Allocation.ONDEMAND


def test_gcp_inventory_server_prices_spot_skips_bare_metal():
    # the z4d standardlssd SKUs, also as Spot SKUs
    spot_skus = [
        _sku(
            f"Spot Preemptible Z4D-HIGHMEM-STANDARDLSSD Instance {resource} running in Iowa",
            resource_group=resource_group,
            regions=["us-central1"],
            units=0,
            nanos=nanos,
            usage_type="Preemptible",
        )
        for resource, resource_group, nanos in (
            ("Core", "CPU", 13_000_000),
            ("Ram", "RAM", 1_400_000),
            ("Local SSD", "LocalSSD", 98_000_000),
        )
    ]
    servers = [
        SimpleNamespace(
            name=name,
            server_id=name,
            vcpus=384,
            memory_amount=3072 * 1024,
            accelerator_count=0,
            accelerator_model=None,
        )
        for name in (
            "z4d-highmem-384-standardlssd",
            "z4d-highmem-384-standardlssd-metal",
        )
    ]
    vendor = _gcp_vendor(servers=servers)
    with (
        patch("sc_crawler.vendors._gcp._skus", return_value=_z4d_skus() + spot_skus),
        patch("sc_crawler.vendors._gcp._server_in_zone", return_value=True),
        _gcp_accelerators({}),
        _gcp_bundled_local_ssd({server.name: 84_000 for server in servers}),
    ):
        ondemand = inventory_server_prices(vendor)
        spot = inventory_server_prices_spot(vendor)

    # Spot VMs don't support bare metal instances, on-demand prices stay
    assert sorted(price["server_id"] for price in ondemand) == [
        "z4d-highmem-384-standardlssd",
        "z4d-highmem-384-standardlssd-metal",
    ]
    assert [price["server_id"] for price in spot] == ["z4d-highmem-384-standardlssd"]


def test_gcp_skus_dict_indexes_tpu_chip_skus():
    skus = [
        _sku(
            "TpuV5e running in Americas",
            resource_group="TPU",
            regions=["us-central1", "us-east1"],
            units=1,
            nanos=200_000_000,
        ),
        _sku(
            "TpuV5e attached to Spot Preemptible VMs running in Americas",
            resource_group="TPU",
            regions=["us-central1"],
            units=0,
            nanos=342_218_000,
            usage_type="Preemptible",
        ),
        _sku(
            "TPU7x running in Americas",
            resource_group="TPU",
            regions=["us-central1"],
            units=12,
            nanos=0,
        ),
        _sku(
            "DWS Defined Duration TPU7x running in Columbus",
            resource_group="TPU",
            regions=["us-east5"],
            units=6,
            nanos=0,
        ),
        _sku(
            "Capacity Optimized TpuV6e running in Americas",
            resource_group="TPU",
            regions=["us-central1"],
            units=4,
            nanos=0,
        ),
    ]
    with patch("sc_crawler.vendors._gcp._skus", return_value=skus):
        lookup = _skus_dict()

    assert lookup["tpu"]["v5e"]["us-central1"]["ondemand"] == (
        pytest.approx(1.2),
        "USD",
    )
    assert lookup["tpu"]["v5e"]["us-east1"]["ondemand"] == (pytest.approx(1.2), "USD")
    assert lookup["tpu"]["v5e"]["us-central1"]["spot"] == (
        pytest.approx(0.342218),
        "USD",
    )
    assert lookup["tpu"]["v7x"]["us-central1"]["ondemand"] == (pytest.approx(12), "USD")
    assert "us-east5" not in lookup["tpu"]["v7x"]
    assert "v6e" not in lookup["tpu"]


@pytest.mark.parametrize(
    ("name", "chips", "version", "chip_price", "official"),
    [
        # https://cloud.google.com/tpu/pricing — per chip-hour, host VM included
        ("ct5lp-hightpu-4t", 4, "v5e", 1.2, 4.8),
        ("ct5l-hightpu-1t", 1, "v5e", 1.2, 1.2),
        ("ct5p-hightpu-4t", 4, "v5p", 4.2, 16.8),
        ("ct6e-standard-4t", 4, "v6e", 2.7, 10.8),
        ("tpu7x-standard-4t", 4, "v7x", 12, 48),
    ],
)
def test_gcp_inventory_server_prices_tpu_chips(
    name, chips, version, chip_price, official
):
    server = SimpleNamespace(
        name=name,
        server_id=name,
        vcpus=112,
        memory_amount=192 * 1024,
        accelerator_count=chips,
        accelerator_model=version,
    )
    sku_name = {"v5e": "TpuV5e", "v5p": "TpuV5p", "v6e": "TpuV6e", "v7x": "TPU7x"}[
        version
    ]
    units = int(chip_price)
    nanos = round((chip_price - units) * 1_000_000_000)
    skus = [
        _sku(
            f"{sku_name} running in Americas",
            resource_group="TPU",
            regions=["us-central1"],
            units=units,
            nanos=nanos,
        )
    ]
    vendor = _gcp_vendor(servers=[server])
    with (
        patch("sc_crawler.vendors._gcp._skus", return_value=skus),
        patch("sc_crawler.vendors._gcp._server_in_zone", return_value=True),
        _gcp_bundled_local_ssd({}),
    ):
        prices = inventory_server_prices(vendor)

    assert len(prices) == 1
    assert prices[0]["price"] == pytest.approx(chips * chip_price)
    assert prices[0]["price"] == pytest.approx(official)
    assert prices[0]["allocation"] == Allocation.ONDEMAND


def test_gcp_skus_dict_price_includes_whole_units():
    """The per GPU hourly rates have a non-zero whole-dollar part."""
    with patch("sc_crawler.vendors._gcp._skus", return_value=_a3_highgpu_4g_skus()):
        lookup = _skus_dict()

    price, _ = lookup["gpu"]["nvidia-h100-80gb"]["us-central1"]["ondemand"]
    assert price == pytest.approx(11.06)


def test_gcp_inventory_server_prices_includes_gpus_and_bundled_local_ssd():
    vendor = _gcp_vendor(servers=[_a3_highgpu_4g()])
    with _a3_price_patches(_a3_highgpu_4g_skus()):
        prices = inventory_server_prices(vendor)

    cpu_and_ram = 0.03222 * 104 + 0.002817 * 936
    gpus = 11.06 * 4
    local_ssd = LOCAL_SSD_HOURLY * A3_HIGHGPU_4G_LOCAL_SSD_GIB
    assert len(prices) == 1
    assert prices[0]["price"] == pytest.approx(cpu_and_ram + gpus + local_ssd)
    assert prices[0]["allocation"] == Allocation.ONDEMAND
    assert prices[0]["unit"] == PriceUnit.HOUR
    # the 4 H100s dominate the bill
    assert prices[0]["price"] > 5 * cpu_and_ram


def test_gcp_inventory_server_prices_skip_inactive_zones():
    vendor = _gcp_vendor(servers=[_a3_highgpu_4g()])
    vendor.regions[0].zones.append(
        SimpleNamespace(
            name="us-central1-x", zone_id="us-central1-x", status=Status.INACTIVE
        )
    )
    with _a3_price_patches(_a3_highgpu_4g_skus()):
        prices = inventory_server_prices(vendor)
    assert [price["zone_id"] for price in prices] == ["us-central1-a"]


def test_gcp_inventory_server_prices_spot_includes_gpus_and_bundled_local_ssd():
    vendor = _gcp_vendor(servers=[_a3_highgpu_4g()])
    with _a3_price_patches(_a3_highgpu_4g_skus("Preemptible")):
        prices = inventory_server_prices_spot(vendor)

    assert len(prices) == 1
    assert prices[0]["allocation"] == Allocation.SPOT
    assert prices[0]["price"] == pytest.approx(
        0.03222 * 104
        + 0.002817 * 936
        + 11.06 * 4
        + LOCAL_SSD_HOURLY * A3_HIGHGPU_4G_LOCAL_SSD_GIB
    )
    # Local SSD must not be applied as a raw GiB-month rate (that made Spot ≫ OnDemand)
    assert prices[0]["price"] < 0.08 * A3_HIGHGPU_4G_LOCAL_SSD_GIB


def test_gcp_inventory_server_prices_keys_gpu_skus_on_accelerator_type():
    """Server.accelerator_model is standardized ("H100"), so it cannot key the SKU lookup."""
    vendor = _gcp_vendor(servers=[_a3_highgpu_4g()])
    with _a3_price_patches(_a3_highgpu_4g_skus()):
        prices = inventory_server_prices(vendor)

    assert vendor.servers[0].accelerator_model not in _skus_dict()["gpu"]
    assert len(prices) == 1


def test_gcp_inventory_server_prices_skips_gpu_server_without_gpu_sku():
    """Publishing a CPU + RAM only price for a GPU machine understates the bill."""
    vendor = _gcp_vendor(servers=[_a3_highgpu_4g()])
    with _a3_price_patches(_a3_highgpu_4g_skus(), accelerator="nvidia-h200-141gb"):
        prices = inventory_server_prices(vendor)

    assert prices == []


def test_gcp_inventory_server_prices_without_gpus():
    vendor = _gcp_vendor(
        servers=[
            SimpleNamespace(
                name="n2-standard-8",
                server_id="n2-standard-8",
                vcpus=8,
                memory_amount=32 * 1024,
                accelerator_count=0,
                accelerator_model=None,
            )
        ]
    )
    skus = [
        _sku(
            "N2 Instance Core running in Americas",
            resource_group="CPU",
            regions=["us-central1"],
            units=0,
            nanos=31_611_000,
        ),
        _sku(
            "N2 Instance Ram running in Americas",
            resource_group="RAM",
            regions=["us-central1"],
            units=0,
            nanos=4_237_000,
        ),
    ]
    with (
        patch("sc_crawler.vendors._gcp._skus", return_value=skus),
        patch("sc_crawler.vendors._gcp._server_in_zone", return_value=True),
        _gcp_accelerators({}),
        _gcp_bundled_local_ssd({}),
    ):
        prices = inventory_server_prices(vendor)

    assert len(prices) == 1
    assert prices[0]["price"] == pytest.approx(0.031611 * 8 + 0.004237 * 32)


def test_gcp_search_servers_fills_gpu_and_bundled_local_ssd_fields():
    machine = SimpleNamespace(
        id=1724003,
        name="a4x-maxgpu-4g-metal",
        description="Accelerator Optimized: 4 NVIDIA GB300 GPU, 144 vCPUs, 960GB RAM",
        guest_cpus=144,
        is_shared_cpu=False,
        architecture="ARM64",
        memory_mb=960 * 1024,
        deprecated=SimpleNamespace(state="", obsolete="", deleted=""),
        accelerators=[
            SimpleNamespace(
                guest_accelerator_type="nvidia-gb300",
                guest_accelerator_count=4,
            )
        ],
        bundled_local_ssds=SimpleNamespace(partition_count=4),
    )
    with patch("sc_crawler.vendors._gcp._servers", return_value=[machine]):
        rows = _search_servers("us-central1-a")

    row = rows[0]
    assert row["hypervisor"] == Hypervisor.BARE_METAL
    assert row["accelerator_count"] == 4
    assert row["accelerator_type"] == AcceleratorType.GPU
    assert row["accelerator_model"] == "GB300"
    assert row["accelerator_manufacturer"] == "NVIDIA"
    assert row["accelerator_family"] == "Blackwell"
    assert row["accelerator_memory_min"] == 279 * 1024
    assert row["accelerator_memory_total"] == 4 * 279 * 1024
    assert len(row["accelerators"]) == 4
    assert row["accelerators"][0] == {
        "manufacturer": "NVIDIA",
        "family": "Blackwell",
        "model": "GB300",
        "memory": 279 * 1024,
    }
    assert row["storage_size"] == round(4 * 3000 * 1024**3 / 1000**3)
    assert row["storage_type"] == StorageType.NVME_SSD
    # one entry per disk; no documented speed for A4X: entries without speed
    assert (
        row["storages"]
        == [
            {
                "storage_type": StorageType.NVME_SSD,
                "size": round(3000 * 1024**3 / 1000**3),
                "read_iops_max": None,
                "write_iops_max": None,
                "read_throughput_max": None,
                "write_throughput_max": None,
            }
        ]
        * 4
    )


def _srv(name, series, gpu=None, vcpus=8):
    return {"name": name, "series": series, "accelerator_model": gpu, "vcpus": vcpus}


def test_gcp_compatible_storage_names():
    # A3 H200 has no Throughput, A3 H100 has all five
    assert "hyperdisk-throughput" not in _compatible_storage_names(
        _srv("a3-ultragpu-8g", "a3", "H200")
    )
    assert "hyperdisk-throughput" in _compatible_storage_names(
        _srv("a3-highgpu-8g", "a3", "H100")
    )
    # A4X Max has Throughput, plain A4X does not
    assert "hyperdisk-throughput" in _compatible_storage_names(
        _srv("a4x-maxgpu-4g-metal", "a4x", "GB300")
    )
    assert "hyperdisk-throughput" not in _compatible_storage_names(
        _srv("a4x-highgpu-4g", "a4x", "GB200")
    )
    # M4 has Throughput
    assert "hyperdisk-throughput" in _compatible_storage_names(
        _srv("m4-megamem-28", "m4", vcpus=28)
    )
    # c2d, e2, n1, n2 and n2d need account team allow-listing for Balanced (HA):
    # not compatible
    for series in ("c2d", "e2", "n1", "n2", "n2d"):
        names = _compatible_storage_names(_srv(f"{series}-standard-2", series))
        assert "hyperdisk-balanced" not in names
        assert "hyperdisk-balanced-high-availability" not in names
    # n1-megamem uses the M1 row: Balanced and Extreme, but no Throughput
    names = _compatible_storage_names(_srv("n1-megamem-96", "n1", vcpus=96))
    assert "hyperdisk-balanced" in names
    assert "hyperdisk-extreme" in names
    assert "hyperdisk-throughput" not in names
    # C2 supports no Hyperdisk (only Persistent Disk)
    names = _compatible_storage_names(_srv("c2-standard-8", "c2"))
    assert not any(n.startswith("hyperdisk") for n in names)


def test_gcp_search_servers_shared_core_series_is_n1():
    # f1-micro and g1-small belong to the N1 series, other series keep the name prefix
    machines = [
        SimpleNamespace(
            id=i,
            name=name,
            description="",
            guest_cpus=1,
            is_shared_cpu=False,
            architecture="X86_64",
            memory_mb=1024,
            deprecated=SimpleNamespace(state="", obsolete="", deleted=""),
            accelerators=[],
            bundled_local_ssds=None,
        )
        for i, name in enumerate(["f1-micro", "g1-small", "n2d-standard-96"])
    ]
    with patch("sc_crawler.vendors._gcp._servers", return_value=machines):
        rows = _search_servers("us-central1-a")

    assert {row["name"]: row["series"] for row in rows} == {
        "f1-micro": "n1",
        "g1-small": "n1",
        "n2d-standard-96": "n2d",
    }


def test_gcp_compatible_storage_names_undocumented_tpu_copy_siblings():
    # no doc lists tpu7 and ct4p disks: they follow tpu7x and ct5lp
    for name, series, sibling in [
        ("tpu7-standard-4t", "tpu7", ("tpu7x-standard-4t", "tpu7x")),
        ("ct4p-hightpu-4t", "ct4p", ("ct5lp-hightpu-4t", "ct5lp")),
    ]:
        names = _compatible_storage_names(_srv(name, series))
        assert names
        assert names == _compatible_storage_names(_srv(*sibling))


def test_gcp_unknown_storage_series_is_unknown_and_warned_once():
    _warn_unknown_storage_series.cache_clear()
    with patch("sc_crawler.vendors._gcp.logger") as logger:
        assert (
            _compatible_storage_names(_srv("brandnew-standard-4", "brandnew")) is None
        )
        assert (
            _compatible_storage_names(_srv("brandnew-standard-8", "brandnew")) is None
        )
        assert _compatible_storage_names(_srv("c4-standard-8", "c4"))
    warnings = [call.args[0] for call in logger.warning.call_args_list]
    assert len(warnings) == 1
    assert "series brandnew" in warnings[0]


def test_gcp_every_family_series_has_storage_support():
    # catches a series added to the family table but forgotten in the storage tables
    supported = set().union(*_STORAGE_SERIES.values())
    missing = [
        series
        for series in _SERIES_TO_FAMILY
        if _support_key(_srv(f"{series}-x", series)) not in supported
        # A3 and A4X are split by GPU model in the storage tables
        and series not in ("a3", "a4x")
        # f1 and g1 are name prefixes only, their series is n1
        and series not in ("f1", "g1")
    ]
    assert missing == []


def test_gcp_inventory_servers_adds_compatible_storage_ids():
    vendor = Mock(vendor_id="gcp")
    server = {
        "name": "a2-highgpu-1g",
        "series": "a2",
        "accelerator_model": "A100",
        "vcpus": 12,
    }
    storages = [
        {"name": "hyperdisk-balanced", "storage_id": "40001"},
        {"name": "hyperdisk-ml", "storage_id": "40004"},
    ]
    with (
        patch("sc_crawler.vendors._gcp.parallel_fetch_servers", return_value=[server]),
        patch(
            "sc_crawler.vendors._gcp.preprocess_servers",
            side_effect=lambda s, *a: s,
        ),
        patch("sc_crawler.vendors._gcp.inventory_storages", return_value=storages),
    ):
        rows = inventory_servers(vendor)

    # A2 supports only Hyperdisk ML
    assert rows[0]["compatible_storage_ids"] == ["40004"]


@pytest.mark.parametrize(
    ("name", "series", "vcpus", "bootable"),
    [
        # Extreme, ML and Throughput are never boot disks
        (
            "c3-standard-176",
            "c3",
            176,
            [
                "hyperdisk-balanced",
                "hyperdisk-balanced-high-availability",
                "pd-balanced",
                "pd-ssd",
            ],
        ),
        # older series have no Hyperdisk Balanced, also the shared-core N1 types
        # (_search_servers puts f1-micro in the n1 series)
        ("n2-standard-80", "n2", 80, ["pd-standard", "pd-balanced", "pd-ssd"]),
        ("f1-micro", "n1", 1, ["pd-standard", "pd-balanced", "pd-ssd"]),
    ],
)
def test_gcp_inventory_servers_adds_bootable_storage_ids(name, series, vcpus, bootable):
    vendor = Mock(vendor_id="gcp")
    server = {"name": name, "series": series, "accelerator_model": None, "vcpus": vcpus}
    # storage ids are the names, to keep the expectations readable
    names = [
        "hyperdisk-balanced",
        "hyperdisk-balanced-high-availability",
        "hyperdisk-extreme",
        "hyperdisk-throughput",
        "hyperdisk-ml",
        "pd-standard",
        "pd-balanced",
        "pd-ssd",
    ]
    storages = [{"name": n, "storage_id": n} for n in names]
    with (
        patch("sc_crawler.vendors._gcp.parallel_fetch_servers", return_value=[server]),
        patch(
            "sc_crawler.vendors._gcp.preprocess_servers",
            side_effect=lambda s, *a: s,
        ),
        patch("sc_crawler.vendors._gcp.inventory_storages", return_value=storages),
    ):
        rows = inventory_servers(vendor)
    assert rows[0]["bootable_storage_ids"] == bootable
    assert set(bootable) <= set(rows[0]["compatible_storage_ids"])


def test_gcp_inventory_servers_keeps_unknown_series_storage_unknown():
    vendor = Mock(vendor_id="gcp")
    server = {
        "name": "brandnew-standard-4",
        "series": "brandnew",
        "accelerator_model": None,
        "vcpus": 4,
    }
    with (
        patch("sc_crawler.vendors._gcp.parallel_fetch_servers", return_value=[server]),
        patch(
            "sc_crawler.vendors._gcp.preprocess_servers",
            side_effect=lambda s, *a: s,
        ),
        patch("sc_crawler.vendors._gcp.inventory_storages", return_value=[]),
    ):
        rows = inventory_servers(vendor)
    assert rows[0]["compatible_storage_ids"] is None
    assert rows[0]["bootable_storage_ids"] is None


def test_gcp_compatible_storage_names_persistent_disk():
    # C2 has no Hyperdisk at all, only Persistent Disk
    assert _compatible_storage_names(_srv("c2-standard-8", "c2")) == [
        "pd-standard",
        "pd-balanced",
        "pd-ssd",
    ]
    # A3 H100 has SSD and Balanced PD, but not Standard PD
    names = _compatible_storage_names(_srv("a3-highgpu-8g", "a3", "H100"))
    assert "pd-ssd" in names and "pd-balanced" in names
    assert "pd-standard" not in names
    # newer series have no Persistent Disk
    assert not any(
        n.startswith("pd-")
        for n in _compatible_storage_names(_srv("c4-standard-8", "c4"))
    )


def test_gcp_compatible_storage_names_extreme_min_vcpus():
    # a3-highgpu-1g is too small for Extreme, a3-highgpu-8g is big enough
    small = _compatible_storage_names(_srv("a3-highgpu-1g", "a3", "H100", vcpus=26))
    big = _compatible_storage_names(_srv("a3-highgpu-8g", "a3", "H100", vcpus=208))
    assert "hyperdisk-extreme" not in small
    assert "hyperdisk-extreme" in big
    # c3 needs 88 vCPUs
    assert "hyperdisk-extreme" not in _compatible_storage_names(
        _srv("c3-standard-4", "c3", vcpus=4)
    )
    assert "hyperdisk-extreme" in _compatible_storage_names(
        _srv("c3-standard-176", "c3", vcpus=176)
    )


def test_gcp_compatible_storage_names_bare_metal_throughput():
    # bare metal loses Throughput, except C4D
    c3 = _compatible_storage_names(_srv("c3-standard-192-metal", "c3", vcpus=192))
    c4d = _compatible_storage_names(_srv("c4d-standard-384-metal", "c4d", vcpus=384))
    assert "hyperdisk-throughput" not in c3
    assert "hyperdisk-throughput" in c4d
    # the normal VM keeps it
    assert "hyperdisk-throughput" in _compatible_storage_names(
        _srv("c3-standard-8", "c3")
    )


@pytest.mark.parametrize(
    ("server_name", "expected"),
    [
        ("c4-standard-4-lssd", 375),
        ("c4-standard-288-lssd-metal", 3000),
        ("c4d-standard-384-lssd-metal", 3000),
        # C4D VM disks stay 375 GiB
        ("c4d-standard-384-lssd", 375),
        ("a4x-highgpu-4g", 3000),
        ("a4x-maxgpu-4g-metal", 3000),
        ("z3-highmem-8-highlssd", 3000),
        ("z3-highmem-192-highlssd-metal", 6000),
        ("z4d-highmem-16-standardlssd", 3500),
        ("z4d-highmem-192-highlssd", 3500),
        ("z4d-highmem-384-standardlssd-metal", 7000),
        ("z4m-highmem-16", 14000),
    ],
)
def test_gcp_local_ssd_partition_gib(server_name, expected):
    assert _local_ssd_partition_gib(server_name) == expected


def _mib(read_iops, write_iops, read_mib, write_mib):
    """Expected speed tuple from a docs row (throughput in MiB/s)."""
    return (
        read_iops,
        write_iops,
        round(read_mib * _MIB_TO_MB),
        round(write_mib * _MIB_TO_MB),
    )


@pytest.mark.parametrize(
    "server_name,disks,expected",
    [
        # Titanium SSD scales linearly with the number of disks
        ("c4-standard-4-lssd", 1, _mib(150_000, 75_000, 625, 330)),
        ("c4-standard-32-lssd", 5, _mib(750_000, 375_000, 3_125, 1_650)),
        ("c4a-standard-64-lssd", 14, _mib(2_100_000, 1_050_000, 9_100, 4_620)),
        ("z3-highmem-8-highlssd", 1, _mib(750_000, 500_000, 3_000, 2_500)),
        ("z4m-highmem-192", 12, _mib(15_600_000, 12_288_000, 75_600, 57_600)),
        # bare metal with larger disks
        (
            "c4-standard-288-lssd-metal",
            6,
            _mib(7_200_000, 3_600_000, 30_000, 15_840),
        ),
        (
            "c4d-standard-384-lssd-metal",
            4,
            _mib(4_800_000, 2_400_000, 20_000, 10_560),
        ),
        # C4D VM with the same totals over 32 smaller disks
        ("c4d-standard-384-lssd", 32, _mib(4_800_000, 2_400_000, 20_000, 10_560)),
        (
            "z4d-highmem-384-standardlssd-metal",
            12,
            _mib(15_600_000, 12_288_000, 75_600, 57_600),
        ),
        # Z3 bare metal follows the VM rate
        (
            "z3-highmem-192-highlssd-metal",
            12,
            _mib(9_000_000, 6_000_000, 36_000, 30_000),
        ),
        # Local SSD by disk count, not linear (same speed for 4 and 8 disks)
        ("c3-standard-22-lssd", 4, _mib(680_000, 360_000, 2_650, 1_400)),
        ("c3-standard-44-lssd", 8, _mib(680_000, 360_000, 2_650, 1_400)),
        ("a3-ultragpu-8g", 32, _mib(3_200_000, 1_600_000, 12_480, 6_240)),
    ],
)
def test_gcp_local_ssd_speed(server_name, disks, expected):
    assert _local_ssd_speed(server_name, disks, vcpus=192) == expected


@pytest.mark.parametrize(
    "server_name,disks",
    [
        # A4X: no performance figures in the docs
        ("a4x-highgpu-4g", 4),
        # disk count missing from the Local SSD table
        ("c3-standard-x-lssd", 12),
        # unknown series
        ("x9-standard-8-lssd", 1),
    ],
)
def test_gcp_local_ssd_speed_unknown_is_empty_and_warned(server_name, disks):
    _warn_unknown_local_ssd_speed.cache_clear()
    with patch("sc_crawler.vendors._gcp.logger") as logger:
        assert _local_ssd_speed(server_name, disks, vcpus=192) == (
            None,
            None,
            None,
            None,
        )
    warnings = [call.args[0] for call in logger.warning.call_args_list]
    assert len(warnings) == 1
    assert server_name in warnings[0]


@pytest.mark.parametrize(
    "server_name,disks,vcpus,expected",
    [
        # A2 reaches the documented speed only with at least 24 vCPUs
        ("a2-ultragpu-1g", 1, 12, (None, None, None, None)),
        ("a2-ultragpu-2g", 2, 24, _mib(340_000, 180_000, 1_320, 700)),
    ],
)
def test_gcp_local_ssd_speed_a2_min_vcpus(server_name, disks, vcpus, expected):
    _warn_unknown_local_ssd_speed.cache_clear()
    with patch("sc_crawler.vendors._gcp.logger") as logger:
        assert _local_ssd_speed(server_name, disks, vcpus) == expected
    # documented rule, not a missing table row
    logger.warning.assert_not_called()


def test_gcp_search_servers_z4d_titanium_ssd_size():
    machine = SimpleNamespace(
        id=1,
        name="z4d-highmem-192-highlssd",
        description="",
        guest_cpus=192,
        is_shared_cpu=False,
        architecture="X86_64",
        memory_mb=1512 * 1024,
        deprecated=SimpleNamespace(state="", obsolete="", deleted=""),
        accelerators=[],
        bundled_local_ssds=SimpleNamespace(partition_count=24),
    )
    with patch("sc_crawler.vendors._gcp._servers", return_value=[machine]):
        rows = _search_servers("us-central1-a")

    assert rows[0]["storage_size"] == round(24 * 3500 * _GIB_TO_GB)
    assert rows[0]["storage_type"] == StorageType.NVME_SSD
    assert (
        rows[0]["storage_read_iops_max"],
        rows[0]["storage_write_iops_max"],
        rows[0]["storage_read_throughput_max"],
        rows[0]["storage_write_throughput_max"],
    ) == (15_600_000, 12_288_000, 79_272, 60_398)
    # one entry per partition, the VM-level speed split evenly
    assert (
        rows[0]["storages"]
        == [
            {
                "storage_type": StorageType.NVME_SSD,
                "size": round(3500 * _GIB_TO_GB),
                "read_iops_max": 650_000,
                "write_iops_max": 512_000,
                "read_throughput_max": round(79_272 / 24),
                "write_throughput_max": round(60_398 / 24),
            }
        ]
        * 24
    )


def test_gcp_search_servers_parses_fractional_g4_vgpu():
    """MachineTypes API reports count=1 for G4 vGPU slices; fraction is in description."""
    machine = SimpleNamespace(
        id=999935024,
        name="g4-standard-6",
        description="Graphics Optimized: 1/8 NVIDIA RTX PRO 6000 GPU, 6 vCPUs, 22GB RAM",
        guest_cpus=6,
        is_shared_cpu=False,
        architecture="X86_64",
        memory_mb=22528,
        deprecated=SimpleNamespace(state="", obsolete="", deleted=""),
        accelerators=[
            SimpleNamespace(
                guest_accelerator_type="nvidia-rtx-pro-6000",
                guest_accelerator_count=1,
            )
        ],
        bundled_local_ssds=None,
    )
    with patch("sc_crawler.vendors._gcp._servers", return_value=[machine]):
        row = _search_servers("us-east1-b")[0]

    assert row["accelerator_count"] == 0.125
    assert row["accelerator_model"] == "RTX PRO 6000"
    assert row["accelerator_memory_min"] == 12 * 1024
    assert row["accelerator_memory_total"] == 12 * 1024
    assert len(row["accelerators"]) == 1
    assert row["accelerators"][0]["memory"] == 12 * 1024


def _g4_server(name, vcpus, memory_gib, gpu_count):
    return SimpleNamespace(
        name=name,
        server_id=name,
        vcpus=vcpus,
        memory_amount=memory_gib * 1024,
        accelerator_count=gpu_count,
        accelerator_model="RTX PRO 6000",
    )


# us-central1 rates
# https://cloud.google.com/skus/sku-groups/g4-on-demand-vms
G4_SKUS = [
    _sku(
        "G4 Instance Core running in Iowa",
        resource_group="CPU",
        regions=["us-central1"],
        units=0,
        nanos=48_910_000,
    ),
    _sku(
        "G4 Instance Ram running in Iowa",
        resource_group="RAM",
        regions=["us-central1"],
        units=0,
        nanos=5_870_000,
    ),
    _sku(
        "RTX 6000 96GB running in Iowa",
        resource_group="GPU",
        regions=["us-central1"],
        units=1,
        nanos=95_650_000,
    ),
    # covers vCPUs, memory and the GPU slice of a g4-standard-6
    _sku(
        "1/8 vGPU no lssd running in Iowa",
        resource_group="GPU",
        regions=["us-central1"],
        units=0,
        nanos=646_880_000,
    ),
    _sku(
        "1/8 vGPU no lssd attached to DWS Defined Duration VMs running in Iowa",
        resource_group="GPU",
        regions=["us-central1"],
        units=0,
        nanos=323_440_000,
    ),
]


@pytest.mark.parametrize(
    ("server", "expected"),
    [
        (_g4_server("g4-standard-6", 6, 22, 0.125), 0.646880),
        (_g4_server("g4-standard-12", 12, 45, 0.25), 1.293760),
        (_g4_server("g4-standard-24", 24, 90, 0.5), 2.587520),
        # whole GPU shapes keep the Core + Ram + GPU composition
        (_g4_server("g4-standard-48", 48, 180, 1.0), 4.499930),
    ],
)
def test_gcp_inventory_server_prices_fractional_gpu_uses_slice_sku(server, expected):
    """Google does not price fractional G4 shapes by scaling the whole GPU SKU."""
    vendor = _gcp_vendor(servers=[server])
    with (
        patch("sc_crawler.vendors._gcp._skus", return_value=G4_SKUS),
        patch("sc_crawler.vendors._gcp._server_in_zone", return_value=True),
        _gcp_accelerators({server.name: "nvidia-rtx-pro-6000"}),
        _gcp_bundled_local_ssd({}),
    ):
        prices = inventory_server_prices(vendor)

    assert len(prices) == 1
    assert prices[0]["price"] == pytest.approx(expected)


def test_gcp_inventory_server_prices_a4_uses_spot_machine_slice_sku():
    server = SimpleNamespace(
        name="a4-highgpu-8g",
        server_id="a4-highgpu-8g",
        vcpus=224,
        memory_amount=3968 * 1024,
        accelerator_count=8,
        accelerator_model="B200",
    )
    skus = [
        _sku(
            "Spot Preemptible A4 Nvidia B200 (1 gpu slice) running in Americas",
            resource_group="GPU",
            regions=["us-central1"],
            units=4,
            nanos=954_200_000,
            # This live SKU is categorized as OnDemand despite its description.
            usage_type="OnDemand",
        )
    ]
    vendor = _gcp_vendor(servers=[server])
    with (
        patch("sc_crawler.vendors._gcp._skus", return_value=skus),
        patch("sc_crawler.vendors._gcp._server_in_zone", return_value=True),
        _gcp_accelerators({"a4-highgpu-8g": "nvidia-b200"}),
        _gcp_bundled_local_ssd({"a4-highgpu-8g": 12000}),
    ):
        ondemand_prices = inventory_server_prices(vendor)
        spot_prices = inventory_server_prices_spot(vendor)

    assert ondemand_prices == []
    assert len(spot_prices) == 1
    assert spot_prices[0]["price"] == pytest.approx(39.6336)


@pytest.mark.parametrize(
    ("server_name", "expected"),
    [
        ("n2d-standard-96", "n2d"),
        ("n1-megamem-96", "m1"),
        ("n1-ultramem-40", "m1"),
        ("n1-ultramem-160", "m1"),
        ("a3-highgpu-8g", "a3"),
        ("a3-megagpu-8g", "a3plus"),
        ("a3-ultragpu-8g", "a3ultra"),
        ("m4-ultramem-112", "m4"),
        ("m4-ultramem-224", "m4ultramem224"),
        ("m4n-ultramem-224", "m4nultramem224"),
        ("z4d-highmem-16-standardlssd", "z4d-highmem-standardlssd"),
        # bare metal uses the same SKUs
        ("z4d-highmem-384-standardlssd-metal", "z4d-highmem-standardlssd"),
        ("z4d-highmem-192-highlssd", "z4d-highmem-highlssd"),
    ],
)
def test_gcp_server_family(server_name, expected):
    assert _server_family(server_name) == expected


@pytest.mark.parametrize(
    ("server_name", "expected"),
    [
        ("c4-standard-8", "General Purpose"),
        ("n2-highmem-16", "General Purpose"),
        # shared-core machine types of the N1 series
        ("f1-micro", "General Purpose"),
        ("g1-small", "General Purpose"),
        ("c2-standard-4", "Compute Optimized"),
        ("m3-ultramem-64", "Memory Optimized"),
        # M1 machine types are named after N1
        ("n1-megamem-96", "Memory Optimized"),
        ("n1-ultramem-160", "Memory Optimized"),
        ("z3-highmem-88", "Storage Optimized"),
        ("c4n-standard-8", "Network Optimized"),
        ("a3-highgpu-8g", "GPU Machines"),
        ("ct6e-standard-4t", "TPU Machines"),
        ("ct5l-hightpu-4t", "TPU Machines"),
        ("tpu7-standard-4t", "TPU Machines"),
        # series not (yet) classified
        ("brand-new-standard-8", None),
    ],
)
def test_gcp_machine_family(server_name, expected):
    assert _machine_family(server_name) == expected


@pytest.mark.parametrize(
    ("description", "usage_unit", "nanos", "expected"),
    [
        ("C4 Instance Ram running in Americas", "GiBy.h", 3_938_000, 0.003938),
        # a few families are billed per decimal GB-hour
        (
            "C4D Instance Ram running in Americas",
            "GBy.h",
            3_495_578,
            0.003495578 * _GIB_TO_GB,
        ),
        (
            "M4Ultramem224 Instance Ram running in Americas",
            "GBy.h",
            5_675_880,
            0.00567588 * _GIB_TO_GB,
        ),
        # the space before "Instance" is missing in some descriptions
        (
            "M4NUltramem224Instance Ram running in Iowa",
            "GiBy.h",
            10_216_600,
            0.0102166,
        ),
    ],
)
def test_gcp_skus_dict_normalizes_ram_to_gib(description, usage_unit, nanos, expected):
    skus = [
        _sku(
            description,
            resource_group="RAM",
            regions=["us-central1"],
            units=0,
            nanos=nanos,
            usage_unit=usage_unit,
        )
    ]
    with patch("sc_crawler.vendors._gcp._skus", return_value=skus):
        lookup = _skus_dict()

    family = description.split(" ")[0].replace("Instance", "").lower()
    price, _ = lookup["ram"][family]["us-central1"]["ondemand"]
    assert price == pytest.approx(expected)


@pytest.mark.parametrize(
    (
        "server_name",
        "cpu_description",
        "cpu_nanos",
        "ram_description",
        "ram_nanos",
        "ram_unit",
        "expected",
    ),
    [
        (
            "m4-ultramem-224",
            "M4Ultramem224 Instance Core running in Americas",
            23_170_000,
            "M4Ultramem224 Instance Ram running in Americas",
            5_675_880,
            "GBy.h",
            41.464125836,
        ),
        (
            "m4n-ultramem-224",
            "M4NUltramem224 Instance Core running in Iowa",
            41_706_000,
            "M4NUltramem224Instance Ram running in Iowa",
            10_216_600,
            "GiBy.h",
            70.1513472,
        ),
    ],
)
def test_gcp_inventory_server_prices_uses_specialized_ultramem_skus(
    server_name,
    cpu_description,
    cpu_nanos,
    ram_description,
    ram_nanos,
    ram_unit,
    expected,
):
    server = SimpleNamespace(
        name=server_name,
        server_id=server_name,
        vcpus=224,
        memory_amount=5952 * 1024,
        accelerator_count=0,
        accelerator_model=None,
    )
    skus = [
        _sku(
            cpu_description,
            resource_group="CPU",
            regions=["us-central1"],
            units=0,
            nanos=cpu_nanos,
        ),
        _sku(
            ram_description,
            resource_group="RAM",
            regions=["us-central1"],
            units=0,
            nanos=ram_nanos,
            usage_unit=ram_unit,
        ),
    ]
    vendor = _gcp_vendor(servers=[server])
    with (
        patch("sc_crawler.vendors._gcp._skus", return_value=skus),
        patch("sc_crawler.vendors._gcp._server_in_zone", return_value=True),
        _gcp_accelerators({}),
        _gcp_bundled_local_ssd({}),
    ):
        prices = inventory_server_prices(vendor)

    assert len(prices) == 1
    assert prices[0]["price"] == pytest.approx(expected)


def test_gcp_search_servers_tpu_missing_from_catalog_is_google():
    machine = SimpleNamespace(
        id=7002,
        name="tpu7-standard-1t",
        description="",
        guest_cpus=24,
        is_shared_cpu=False,
        architecture="X86_64",
        memory_mb=96 * 1024,
        deprecated=SimpleNamespace(state="", obsolete="", deleted=""),
        accelerators=[
            SimpleNamespace(guest_accelerator_type="tpu7", guest_accelerator_count=1)
        ],
        bundled_local_ssds=None,
    )
    with patch("sc_crawler.vendors._gcp._servers", return_value=[machine]):
        row = _search_servers("us-central1-a")[0]

    assert row["accelerator_type"] == AcceleratorType.NPU
    assert row["accelerator_manufacturer"] == "Google"
    assert row["accelerator_memory_min"] is None


def test_gcp_search_servers_fills_tpu_fields():
    machine = SimpleNamespace(
        id=7001,
        name="ct5lp-hightpu-4t",
        description="112 vCPUs, 192 GB RAM, 4 Google TPUs",
        guest_cpus=112,
        is_shared_cpu=False,
        architecture="X86_64",
        memory_mb=192 * 1024,
        deprecated=SimpleNamespace(state="", obsolete="", deleted=""),
        accelerators=[
            SimpleNamespace(guest_accelerator_type="ct5lp", guest_accelerator_count=4)
        ],
        bundled_local_ssds=None,
    )
    with patch("sc_crawler.vendors._gcp._servers", return_value=[machine]):
        rows = _search_servers("us-central1-a")

    row = rows[0]
    assert row["accelerator_count"] == 4
    assert row["accelerator_type"] == AcceleratorType.NPU
    assert row["accelerator_model"] == "v5e"
    assert row["accelerator_manufacturer"] == "Google"
    assert row["accelerator_family"] == "TPU"
    assert row["accelerator_memory_min"] == 16 * 1024
    assert row["accelerator_memory_total"] == 4 * 16 * 1024
    assert (
        row["accelerators"]
        == [
            {
                "manufacturer": "Google",
                "family": "TPU",
                "model": "v5e",
                "memory": 16 * 1024,
            }
        ]
        * 4
    )


def test_standardize_gpu_model_maps_nvidia_gb300():
    assert _standardize_gpu_model("nvidia-gb300") == "GB300"
    assert _standardize_gpu_family({"accelerator_model": "GB300"}) == "Blackwell"


@pytest.mark.parametrize(
    ("raw", "model", "family"),
    [
        ("ct5l", "v5e", "TPU"),
        ("ct5lp", "v5e", "TPU"),
        ("ct5p", "v5p", "TPU"),
        ("ct6e", "v6e", "TPU"),
        ("tpu7x", "v7x", "TPU"),
        ("TPU7x", "v7x", "TPU"),
        ("TPU v5e", "v5e", "TPU"),
        ("ct3", "v3", "TPU"),
        ("ct3p", "v3", "TPU"),
    ],
)
def test_standardize_gpu_model_and_family_maps_gcp_tpu(raw, model, family):
    assert _standardize_gpu_model(raw) == model
    assert (
        _standardize_gpu_family({"accelerator_model": _standardize_gpu_model(raw)})
        == family
    )


def test_gcp_storage_allowlist_matches_performance_map():
    assert set(STORAGE_ALLOWLIST) == set(STORAGE_PERFORMANCE)
    assert "hyperdisk-balanced" in STORAGE_ALLOWLIST
    assert "hyperdisk-ml" in STORAGE_ALLOWLIST
    assert STORAGE_PERFORMANCE["pd-ssd"] == {
        "max_iops": 100_000,
        "max_throughput": 1_200,
    }
    assert STORAGE_PERFORMANCE["hyperdisk-balanced"] == {
        "max_iops": 160_000,
        "max_throughput": 2_400,
    }


def test_gcp_skus_dict_indexes_hyperdisk_capacity_skus():
    skus = [
        _sku(
            "Hyperdisk Balanced Capacity in Iowa",
            resource_group="SSD",
            resource_family="Storage",
            regions=["us-central1"],
            units=0,
            nanos=80_000_000,
            usage_unit="GiBy.mo",
        ),
        _sku(
            "Hyperdisk Balanced High Availability Capacity in Iowa",
            resource_group="SSD",
            resource_family="Storage",
            regions=["us-central1"],
            units=0,
            nanos=160_000_000,
            usage_unit="GiBy.mo",
        ),
        _sku(
            "Hyperdisk ML Capacity in Iowa",
            resource_group="SSD",
            resource_family="Storage",
            regions=["us-central1"],
            units=0,
            nanos=80_000_000,
            usage_unit="GiBy.mo",
        ),
        _sku(
            "SSD backed PD Capacity",
            resource_group="SSD",
            resource_family="Storage",
            regions=["us-central1"],
            units=0,
            nanos=170_000_000,
            usage_unit="GiBy.mo",
        ),
        _sku(
            "Balanced PD Capacity",
            resource_group="SSD",
            resource_family="Storage",
            regions=["us-central1"],
            units=0,
            nanos=100_000_000,
            usage_unit="GiBy.mo",
        ),
        # free tier then paid tier — use the paid rate
        _sku(
            "Storage PD Capacity",
            resource_group="PDStandard",
            resource_family="Storage",
            regions=["us-central1"],
            units=0,
            nanos=0,
            usage_unit="GiBy.mo",
            extra_tiers=[(30.0, 0, 40_000_000)],
        ),
        # IOPS add-ons must not overwrite capacity prices
        _sku(
            "Hyperdisk Balanced Iops in Iowa",
            resource_group="SSD",
            resource_family="Storage",
            regions=["us-central1"],
            units=0,
            nanos=5_000_000,
            usage_unit="h",
        ),
        # Confidential Mode must not overwrite standard capacity
        _sku(
            "Hyperdisk Balanced Capacity Confidential Mode in Iowa",
            resource_group="SSD",
            resource_family="Storage",
            regions=["us-central1"],
            units=0,
            nanos=200_000_000,
            usage_unit="GiBy.mo",
        ),
        # Async Replication must not overwrite capacity (was ~40% of capacity)
        _sku(
            "Asynchronous Replication Protection - Hyperdisk Balanced Capacity in Iowa",
            resource_group="SSD",
            resource_family="Storage",
            regions=["us-central1"],
            units=0,
            nanos=32_000_000,
            usage_unit="GiBy.mo",
        ),
        _sku(
            "Asynchronous Replication Protection - Hyperdisk Balanced High Availability Capacity in Iowa",
            resource_group="SSD",
            resource_family="Storage",
            regions=["us-central1"],
            units=0,
            nanos=64_000_000,
            usage_unit="GiBy.mo",
        ),
        # Regional PD must not overwrite zonal capacity (was 2x)
        _sku(
            "Regional SSD backed PD Capacity",
            resource_group="SSD",
            resource_family="Storage",
            regions=["us-central1"],
            units=0,
            nanos=340_000_000,
            usage_unit="GiBy.mo",
        ),
        _sku(
            "Regional Balanced PD Capacity",
            resource_group="SSD",
            resource_family="Storage",
            regions=["us-central1"],
            units=0,
            nanos=200_000_000,
            usage_unit="GiBy.mo",
        ),
        _sku(
            "Regional Storage PD Capacity",
            resource_group="PDStandard",
            resource_family="Storage",
            regions=["us-central1"],
            units=0,
            nanos=80_000_000,
            usage_unit="GiBy.mo",
        ),
    ]
    with patch("sc_crawler.vendors._gcp._skus", return_value=skus):
        lookup = _skus_dict()

    assert lookup["storage"]["hyperdisk-balanced"]["us-central1"]["ondemand"] == (
        pytest.approx(0.08),
        "USD",
    )
    assert lookup["storage"]["hyperdisk-balanced-high-availability"]["us-central1"][
        "ondemand"
    ] == (pytest.approx(0.16), "USD")
    assert lookup["storage"]["hyperdisk-ml"]["us-central1"]["ondemand"] == (
        pytest.approx(0.08),
        "USD",
    )
    assert lookup["storage"]["pd-ssd"]["us-central1"]["ondemand"] == (
        pytest.approx(0.17),
        "USD",
    )
    assert lookup["storage"]["pd-balanced"]["us-central1"]["ondemand"] == (
        pytest.approx(0.1),
        "USD",
    )
    assert lookup["storage"]["pd-standard"]["us-central1"]["ondemand"] == (
        pytest.approx(0.04),
        "USD",
    )


def test_gcp_inventory_storages_maps_pd_and_hyperdisk_performance():
    zone = SimpleNamespace(
        name="us-central1-a", zone_id="us-central1-a", status=Status.ACTIVE
    )
    region = SimpleNamespace(
        name="us-central1",
        region_id="us-central1",
        zones=[zone],
        status=Status.ACTIVE,
    )
    vendor = Mock(vendor_id="gcp")
    vendor.zones = [zone]
    vendor.regions = [region]
    vendor.progress_tracker = Mock(
        start_task=Mock(), advance_task=Mock(), hide_task=Mock()
    )
    vendor.log = Mock()

    zonal_types = [
        SimpleNamespace(
            id=30001,
            name="pd-standard",
            description="Standard Persistent Disk",
            valid_disk_size="10GB-65536GB",
        ),
        SimpleNamespace(
            id=30002,
            name="pd-ssd",
            description="SSD Persistent Disk",
            valid_disk_size="10GB-65536GB",
        ),
        SimpleNamespace(
            id=30007,
            name="pd-balanced",
            description="Balanced Persistent Disk",
            valid_disk_size="10GB-65536GB",
        ),
        SimpleNamespace(
            id=40001,
            name="hyperdisk-balanced",
            description="Hyperdisk Balanced",
            valid_disk_size="4GB-65536GB",
        ),
        SimpleNamespace(
            id=40002,
            name="hyperdisk-extreme",
            description="Hyperdisk Extreme",
            valid_disk_size="64GB-65536GB",
        ),
        SimpleNamespace(
            id=40003,
            name="hyperdisk-throughput",
            description="Hyperdisk Throughput",
            valid_disk_size="2048GB-32768GB",
        ),
        SimpleNamespace(
            id=40004,
            name="hyperdisk-ml",
            description="Hyperdisk ML",
            valid_disk_size="4GB-65536GB",
        ),
        # excluded: complex Extreme PD / local SSD not in allowlist
        SimpleNamespace(
            id=30005,
            name="pd-extreme",
            description="Extreme Persistent Disk",
            valid_disk_size="500GB-65536GB",
        ),
        SimpleNamespace(
            id=10001,
            name="local-ssd",
            description="Local SSD",
            valid_disk_size="375GB-375GB",
        ),
    ]
    regional_types = [
        SimpleNamespace(
            id=50001,
            name="hyperdisk-balanced-high-availability",
            description="Hyperdisk Balanced High Availability",
            valid_disk_size="4GB-65536GB",
        ),
    ]

    with (
        patch("sc_crawler.vendors._gcp._storages", return_value=zonal_types),
        patch("sc_crawler.vendors._gcp._region_storages", return_value=regional_types),
    ):
        items = inventory_storages(vendor)

    by_name = {s["name"]: s for s in items}
    assert set(by_name) == set(STORAGE_ALLOWLIST)
    assert by_name["pd-standard"]["storage_type"] == StorageType.HDD
    assert by_name["pd-standard"]["max_iops"] == 15_000
    assert by_name["pd-standard"]["max_throughput"] == 1_200
    assert by_name["pd-ssd"]["max_iops"] == 100_000
    assert by_name["hyperdisk-balanced"]["max_iops"] == 160_000
    assert by_name["hyperdisk-balanced"]["max_throughput"] == 2_400
    assert by_name["hyperdisk-balanced"]["min_size"] == 4
    # sizes are GiB in the API ("2048GB-32768GB" = 2 TiB - 32 TiB): stored in GB
    assert by_name["hyperdisk-throughput"]["min_size"] == 2199
    assert by_name["hyperdisk-throughput"]["max_size"] == 35184
    assert by_name["hyperdisk-balanced-high-availability"]["storage_id"] == "50001"
    assert by_name["hyperdisk-balanced-high-availability"]["max_iops"] == 100_000
    assert by_name["hyperdisk-ml"]["max_throughput"] == 2_097_152
    assert "pd-extreme" not in by_name
    assert "local-ssd" not in by_name


def test_gcp_inventory_storages_stops_after_first_zone_and_region():
    # inactive (e.g. removed) zone and region: skipped
    zone_x = SimpleNamespace(
        name="us-east2-a", zone_id="us-east2-a", status=Status.INACTIVE
    )
    region_x = SimpleNamespace(
        name="us-east2", region_id="us-east2", zones=[zone_x], status=Status.INACTIVE
    )
    zone_a = SimpleNamespace(
        name="us-central1-a", zone_id="us-central1-a", status=Status.ACTIVE
    )
    zone_b = SimpleNamespace(
        name="us-central1-b", zone_id="us-central1-b", status=Status.ACTIVE
    )
    region_a = SimpleNamespace(
        name="us-central1",
        region_id="us-central1",
        zones=[zone_a],
        status=Status.ACTIVE,
    )
    region_b = SimpleNamespace(
        name="us-west1", region_id="us-west1", zones=[zone_b], status=Status.ACTIVE
    )
    vendor = Mock(vendor_id="gcp")
    vendor.zones = [zone_x, zone_a, zone_b]
    vendor.regions = [region_x, region_a, region_b]
    vendor.log = Mock()

    zonal = [
        SimpleNamespace(
            id=30001,
            name="pd-standard",
            description="Standard Persistent Disk",
            valid_disk_size="10GB-65536GB",
        ),
        SimpleNamespace(
            id=30002,
            name="pd-ssd",
            description="SSD Persistent Disk",
            valid_disk_size="10GB-65536GB",
        ),
        SimpleNamespace(
            id=30007,
            name="pd-balanced",
            description="Balanced Persistent Disk",
            valid_disk_size="10GB-65536GB",
        ),
        SimpleNamespace(
            id=40001,
            name="hyperdisk-balanced",
            description="Hyperdisk Balanced",
            valid_disk_size="4GB-65536GB",
        ),
        SimpleNamespace(
            id=40002,
            name="hyperdisk-extreme",
            description="Hyperdisk Extreme",
            valid_disk_size="64GB-65536GB",
        ),
        SimpleNamespace(
            id=40003,
            name="hyperdisk-throughput",
            description="Hyperdisk Throughput",
            valid_disk_size="2048GB-32768GB",
        ),
        SimpleNamespace(
            id=40004,
            name="hyperdisk-ml",
            description="Hyperdisk ML",
            valid_disk_size="4GB-65536GB",
        ),
    ]
    regional = [
        SimpleNamespace(
            id=50001,
            name="hyperdisk-balanced-high-availability",
            description="Hyperdisk Balanced High Availability",
            valid_disk_size="4GB-65536GB",
        ),
    ]

    with (
        patch("sc_crawler.vendors._gcp._storages", return_value=zonal) as zonal_mock,
        patch(
            "sc_crawler.vendors._gcp._region_storages", return_value=regional
        ) as regional_mock,
    ):
        items = inventory_storages(vendor)

    assert zonal_mock.call_count == 1
    zonal_mock.assert_called_once_with("us-central1-a")
    assert regional_mock.call_count == 1
    regional_mock.assert_called_once_with("us-central1")
    assert {s["name"] for s in items} == set(STORAGE_ALLOWLIST)


def test_gcp_inventory_storage_prices_use_capacity_skus():
    vendor = Mock(vendor_id="gcp")
    vendor.regions = [
        SimpleNamespace(
            name="us-central1",
            region_id="us-central1",
            status=Status.ACTIVE,
            zones=[SimpleNamespace(name="us-central1-a")],
        )
    ]
    vendor.storages = [
        SimpleNamespace(storage_id="40001", name="hyperdisk-balanced"),
        SimpleNamespace(
            storage_id="50001", name="hyperdisk-balanced-high-availability"
        ),
    ]
    vendor.log = Mock()
    skus = [
        _sku(
            "Hyperdisk Balanced Capacity in Iowa",
            resource_group="SSD",
            resource_family="Storage",
            regions=["us-central1"],
            units=0,
            nanos=80_000_000,
            usage_unit="GiBy.mo",
        ),
        _sku(
            "Hyperdisk Balanced High Availability Capacity in Iowa",
            resource_group="SSD",
            resource_family="Storage",
            regions=["us-central1"],
            units=0,
            nanos=160_000_000,
            usage_unit="GiBy.mo",
        ),
    ]
    with patch("sc_crawler.vendors._gcp._skus", return_value=skus):
        prices = inventory_storage_prices(vendor)

    by_id = {p["storage_id"]: p for p in prices}
    # per GiB-month SKUs, stored per GB-month as the sizes
    assert by_id["40001"]["price"] == pytest.approx(0.08 / _GIB_TO_GB)
    assert by_id["40001"]["price"] == pytest.approx(0.0745, abs=1e-4)
    assert by_id["40001"]["unit"] == PriceUnit.GB_MONTH
    assert by_id["50001"]["price"] == pytest.approx(0.16 / _GIB_TO_GB)


@pytest.mark.parametrize(
    "guest_accelerator_type,expected",
    [
        ("nvidia-h100-80gb", AcceleratorType.GPU),
        ("nvidia-future-gpu", AcceleratorType.GPU),
        ("ct5lp", AcceleratorType.NPU),
        ("tpu7x", AcceleratorType.NPU),
        ("unknown-accelerator", None),
    ],
)
def test_gcp_accelerator_type(guest_accelerator_type, expected):
    assert _gcp_accelerator_type(guest_accelerator_type) == expected


@pytest.mark.parametrize(
    ("raw", "model", "family"),
    [
        ("nvidia-rtx-pro-6000", "RTX PRO 6000", "Blackwell"),
        ("RTX PRO 6000", "RTX PRO 6000", "Blackwell"),
        ("RTX Pro 6000", "RTX PRO 6000", "Blackwell"),
        ("RTX PRO 6000 Blackwell", "RTX PRO 6000", "Blackwell"),
        ("RTX PRO 6000 Blackwell Server Edition", "RTX PRO 6000", "Blackwell"),
        ("RTX PRO 4500", "RTX PRO 4500", "Blackwell"),
        ("RTX Pro 4500", "RTX PRO 4500", "Blackwell"),
        ("L4", "L4", "Ada Lovelace"),
        ("L40S", "L40S", "Ada Lovelace"),
    ],
)
def test_standardize_gpu_model_and_family_rtx_pro_is_blackwell(raw, model, family):
    assert _standardize_gpu_model(raw) == model
    assert _standardize_gpu_family({"accelerator_model": model}) == family


@pytest.mark.parametrize(
    ("raw", "memory", "family"),
    [
        ("RTX 6000", 48 * 1024, "Ada Lovelace"),
        ("RTX6000", 48 * 1024, "Ada Lovelace"),
        ("RTX 6000", 24 * 1024, "Turing"),
        ("Quadro RTX 6000", 24 * 1024, "Turing"),
        ("RTX 6000", None, None),
    ],
)
def test_standardize_gpu_family_rtx_6000_by_memory(raw, memory, family):
    model = _standardize_gpu_model(raw)
    assert model == "RTX 6000"
    assert (
        _standardize_gpu_family(
            {"accelerator_model": model, "accelerator_memory_min": memory}
        )
        == family
    )


@pytest.mark.parametrize(
    ("family_slug", "family", "series"),
    [
        ("f1-micro", "General Purpose", "Shared Core"),
        ("g1-small", "General Purpose", "Shared Core"),
        ("n1-standard", "General Purpose", "n1"),
        ("n1-highmem", "General Purpose", "n1"),
        ("perf-optimized-N", "General Purpose", "n2"),
        ("perf-optimized-C4", "General Purpose", "c4"),
        ("perf-optimized-C4D", "General Purpose", "c4d"),
        ("c4a-highmem", "General Purpose", "c4a"),
        ("memory-optimized-N", "Memory Optimized", "Memory-optimized-N2"),
    ],
)
def test_gcp_pg_tier_family_series(family_slug, family, series):
    assert _pg_tier_family_series(family_slug) == (family, series)


@pytest.mark.parametrize(
    "family_slug,storage_ids",
    [
        ("f1-micro", ["cloudsql-ssd-standard", "cloudsql-hdd"]),
        ("n1-highmem", ["cloudsql-ssd-standard", "cloudsql-hdd"]),
        ("perf-optimized-N", ["cloudsql-ssd"]),
        ("memory-optimized-N", ["cloudsql-ssd"]),
        ("perf-optimized-C4", ["cloudsql-hyperdisk"]),
        ("perf-optimized-C4D", ["cloudsql-hyperdisk"]),
        ("c4a-highmem", ["cloudsql-hyperdisk"]),
    ],
)
def test_gcp_pg_tier_storage_ids(family_slug, storage_ids):
    assert _pg_tier_storage_ids(family_slug) == storage_ids


def test_gcp_pg_tier_storage_table_is_consistent():
    # every storage id exists in the storage specs
    for ids in _PG_TIER_STORAGE_IDS.values():
        assert set(ids) <= set(_PG_STORAGE_SPECS)
    # every tier with a family/series also has storage
    assert set(_PG_TIER_FAMILY_SERIES) <= set(_PG_TIER_STORAGE_IDS)


def test_gcp_unknown_tier_storage_is_unknown_and_warned_once():
    _warn_unknown_tier_storage.cache_clear()
    with patch("sc_crawler.vendors._gcp.logger") as logger:
        assert _pg_tier_storage_ids("brand-new-tier") is None
        assert _pg_tier_storage_ids("brand-new-tier") is None
        assert _pg_tier_storage_ids("c4a-highmem")
    warnings = [call.args[0] for call in logger.warning.call_args_list]
    assert len(warnings) == 1
    assert "brand-new-tier" in warnings[0]


def test_gcp_unknown_family_is_empty_and_warned_once():
    _warn_unknown_family.cache_clear()
    with patch("sc_crawler.vendors._gcp.logger") as logger:
        assert _pg_tier_family_series("brand-new-tier") == (None, None)
        assert _pg_tier_family_series("brand-new-tier") == (None, None)
        assert _machine_family("brandnew-standard-4") is None
        assert _machine_family("brandnew-standard-8") is None
        # a known series does not warn
        assert _machine_family("c4-standard-8") == "General Purpose"
    warnings = [call.args[0] for call in logger.warning.call_args_list]
    assert len(warnings) == 2
    assert "Cloud SQL tier family of brand-new-tier" in warnings[0]
    assert "server family of brandnew" in warnings[1]


def _gcp_pg_sku(description: str, *, regions: list[str], units: int, nanos: int):
    return SimpleNamespace(
        description=description,
        service_regions=regions,
        pricing_info=[
            SimpleNamespace(
                pricing_expression=SimpleNamespace(
                    tiered_rates=[
                        SimpleNamespace(
                            unit_price=SimpleNamespace(
                                units=units,
                                nanos=nanos,
                                currency_code="USD",
                            )
                        )
                    ],
                    usage_unit="h",
                )
            )
        ],
    )


def test_gcp_deprecation_status_from_deprecation_state():
    # https://cloud.google.com/compute/docs/reference/rest/v1/machineTypes
    assert _gcp_deprecation_status("") == Status.ACTIVE
    assert _gcp_deprecation_status("ACTIVE") == Status.ACTIVE
    assert _gcp_deprecation_status(None) == Status.ACTIVE
    assert _gcp_deprecation_status("DEPRECATED") == Status.PLANNED_FOR_RETIREMENT
    assert _gcp_deprecation_status("OBSOLETE") == Status.RETIRED
    assert _gcp_deprecation_status("DELETED") == Status.RETIRED


def test_gcp_inventory_databases_inherits_gce_machine_type_status():
    vendor = Mock(vendor_id="gcp")
    vendor.regions = []
    vendor.servers = [
        Mock(
            server_id="n1-standard-4",
            api_reference="n1-standard-4",
            status=Status.PLANNED_FOR_RETIREMENT,
        )
    ]
    vendor.progress_tracker = Mock(
        start_task=Mock(), advance_task=Mock(), hide_task=Mock()
    )
    with (
        patch(
            "sc_crawler.vendors._gcp._pg_sqladmin_metadata",
            return_value={
                "tiers": [
                    {
                        "tier": "db-n1-standard-4",
                        "RAM": "16106127360",
                        "region": ["us-central1"],
                    },
                    {
                        "tier": "db-perf-optimized-N-4",
                        "RAM": "17179869184",
                        "region": ["us-central1"],
                    },
                    # tier family missing from the storage table
                    {
                        "tier": "db-brand-new-tier-4",
                        "RAM": "17179869184",
                        "region": ["us-central1"],
                    },
                ],
                "engine_versions": ["16"],
                "custom_config": True,
                "custom_extensions": True,
            },
        ),
        patch(
            "sc_crawler.vendors._gcp._pg_billing_catalog",
            return_value=({}, frozenset()),
        ),
    ):
        rows = inventory_databases(vendor)
    by_id = {row["database_id"]: row for row in rows}
    assert by_id["db-n1-standard-4"]["status"] == Status.PLANNED_FOR_RETIREMENT
    # no matching GCE machine type
    assert by_id["db-perf-optimized-N-4"]["status"] == Status.ACTIVE
    assert by_id["db-n1-standard-4"]["family"] == "General Purpose"
    assert by_id["db-n1-standard-4"]["series"] == "n1"
    assert by_id["db-perf-optimized-N-4"]["family"] == "General Purpose"
    assert by_id["db-perf-optimized-N-4"]["series"] == "n2"
    assert by_id["db-n1-standard-4"]["compatible_storage_ids"] == [
        "cloudsql-ssd-standard",
        "cloudsql-hdd",
    ]
    assert by_id["db-perf-optimized-N-4"]["compatible_storage_ids"] == ["cloudsql-ssd"]
    # unknown tier: storage unknown (None), not "no storage"
    assert by_id["db-brand-new-tier-4"]["compatible_storage_ids"] is None


def test_gcp_inventory_databases_ha_uses_own_price_family_only():
    vendor = Mock(vendor_id="gcp")
    vendor.regions = []
    vendor.servers = []
    vendor.progress_tracker = Mock(
        start_task=Mock(), advance_task=Mock(), hide_task=Mock()
    )
    tiers = [
        {
            "tier": "db-n1-standard-4",
            "RAM": "16106127360",
            "region": ["us-central1"],
        },
        {
            "tier": "db-perf-optimized-N-4",
            "RAM": "17179869184",
            "region": ["us-central1"],
        },
    ]
    with (
        patch(
            "sc_crawler.vendors._gcp._pg_sqladmin_metadata",
            return_value={
                "tiers": tiers,
                "engine_versions": ["16"],
                "custom_config": True,
                "custom_extensions": True,
            },
        ),
        patch(
            "sc_crawler.vendors._gcp._pg_billing_catalog",
            # Only Enterprise Plus regional HA meters — must not imply Enterprise HA.
            return_value=({}, frozenset({("us-central1", "enterprise_plus")})),
        ),
    ):
        rows = inventory_databases(vendor)
    by_id = {row["database_id"]: row for row in rows}
    assert by_id["db-n1-standard-4"]["ha"] == [DatabaseHaLevel.NONE]
    assert by_id["db-n1-standard-4"]["sla"] is None
    assert by_id["db-n1-standard-4"]["api_reference_object"] == {
        "settings": {"tier": "db-n1-standard-4"}
    }
    assert by_id["db-perf-optimized-N-4"]["ha"] == [
        DatabaseHaLevel.MULTI_ZONE,
        DatabaseHaLevel.NONE,
    ]
    assert by_id["db-perf-optimized-N-4"]["sla"] == 99.99


def test_gcp_inventory_databases_ha_multi_zone_from_regional_billing():
    vendor = Mock(vendor_id="gcp")
    vendor.regions = []
    vendor.servers = []
    vendor.progress_tracker = Mock(
        start_task=Mock(), advance_task=Mock(), hide_task=Mock()
    )
    tiers = [
        {
            "tier": "db-perf-optimized-N-4",
            "RAM": "17179869184",
            "region": ["us-central1"],
        },
        {
            "tier": "db-n1-standard-4",
            "RAM": "16106127360",
            "region": ["us-central1"],
        },
        {"tier": "db-f1-micro", "RAM": "644245094", "region": ["us-central1"]},
    ]
    with (
        patch(
            "sc_crawler.vendors._gcp._pg_sqladmin_metadata",
            return_value={
                "tiers": tiers,
                "engine_versions": ["16"],
                "custom_config": True,
                "custom_extensions": True,
            },
        ),
        patch(
            "sc_crawler.vendors._gcp._pg_billing_catalog",
            return_value=(
                {},
                frozenset(
                    {
                        ("us-central1", "enterprise"),
                        ("us-central1", "enterprise_plus"),
                        ("us-central1", "shared"),
                    }
                ),
            ),
        ),
    ):
        rows = inventory_databases(vendor)
    by_id = {row["database_id"]: row for row in rows}
    assert by_id["db-n1-standard-4"]["ha"] == [
        DatabaseHaLevel.MULTI_ZONE,
        DatabaseHaLevel.NONE,
    ]
    assert by_id["db-n1-standard-4"]["ha_strategy"] == [
        DatabaseHaStrategy.PASSIVE_STANDBY,
        DatabaseHaStrategy.NONE,
    ]
    assert by_id["db-n1-standard-4"]["sla"] == 99.95
    assert by_id["db-perf-optimized-N-4"]["ha"] == [
        DatabaseHaLevel.MULTI_ZONE,
        DatabaseHaLevel.NONE,
    ]
    assert by_id["db-perf-optimized-N-4"]["ha_strategy"] == [
        DatabaseHaStrategy.PASSIVE_STANDBY,
        DatabaseHaStrategy.NONE,
    ]
    assert by_id["db-perf-optimized-N-4"]["sla"] == 99.99
    assert by_id["db-perf-optimized-N-4"]["security_features"] == [
        DatabaseSecurityFeature.IP_FILTERING,
        DatabaseSecurityFeature.PRIVATE_NETWORK,
        DatabaseSecurityFeature.NETWORK_PEERING,
        DatabaseSecurityFeature.IDENTITY_BASED_AUTH,
        DatabaseSecurityFeature.CLIENT_CERT_AUTH,
        DatabaseSecurityFeature.ENFORCED_TLS,
        DatabaseSecurityFeature.CUSTOMER_MANAGED_KEYS,
        DatabaseSecurityFeature.AUDIT_LOGGING,
    ]
    assert by_id["db-n1-standard-4"]["sla"] == 99.95
    assert by_id["db-f1-micro"]["ha"] == [
        DatabaseHaLevel.MULTI_ZONE,
        DatabaseHaLevel.NONE,
    ]
    assert by_id["db-f1-micro"]["sla"] is None
    # shared-core tiers support read replicas too
    assert by_id["db-f1-micro"]["max_read_replicas"] == 10
    assert by_id["db-n1-standard-4"]["max_read_replicas"] == 10


def test_gcp_inventory_databases_filters_engine_versions_by_edition():
    vendor = Mock(vendor_id="gcp")
    vendor.regions = []
    vendor.servers = []
    vendor.progress_tracker = Mock(
        start_task=Mock(), advance_task=Mock(), hide_task=Mock()
    )
    tiers = [
        {
            "tier": "db-f1-micro",
            "RAM": "644245094",
            "region": ["us-central1"],
        },
        {
            "tier": "db-perf-optimized-N-8",
            "RAM": str(64 * 1024**3),
            "region": ["us-central1"],
        },
        {
            "tier": "db-perf-optimized-C4-2",
            "RAM": str(15 * 1024**3),
            "region": ["us-central1"],
        },
        {
            "tier": "db-c4a-highmem-4",
            "RAM": str(32 * 1024**3),
            "region": ["us-central1"],
        },
    ]
    with (
        patch(
            "sc_crawler.vendors._gcp._pg_sqladmin_metadata",
            return_value={
                "tiers": tiers,
                # flags.list can advertise unreleased majors; create-instance rejects 19.
                "engine_versions": [
                    "9.6",
                    "10",
                    "11",
                    "12",
                    "13",
                    "14",
                    "15",
                    "16",
                    "17",
                    "18",
                    "19",
                ],
                "custom_config": True,
                "custom_extensions": True,
            },
        ),
        patch(
            "sc_crawler.vendors._gcp._pg_billing_catalog",
            return_value=({}, frozenset()),
        ),
    ):
        rows = inventory_databases(vendor)
    by_id = {row["database_id"]: row for row in rows}
    assert by_id["db-f1-micro"]["engine_versions"] == [
        "9.6",
        "10",
        "11",
        "12",
        "13",
        "14",
        "15",
        "16",
        "17",
        "18",
    ]
    assert by_id["db-perf-optimized-N-8"]["engine_versions"] == [
        "12",
        "13",
        "14",
        "15",
        "16",
        "17",
        "18",
    ]
    # only C4A drops PostgreSQL 12
    assert by_id["db-perf-optimized-C4-2"]["engine_versions"] == [
        "12",
        "13",
        "14",
        "15",
        "16",
        "17",
        "18",
    ]
    assert by_id["db-c4a-highmem-4"]["engine_versions"] == [
        "13",
        "14",
        "15",
        "16",
        "17",
        "18",
    ]


def test_gcp_compute_sku_class():
    assert _pg_compute_sku_class(
        "Cloud SQL for PostgreSQL: Zonal - Enterprise Plus N vCPU in Iowa"
    ) == ("enterprise_plus", "vcpu")
    assert _pg_compute_sku_class(
        "Cloud SQL for PostgreSQL: Zonal - Enterprise Plus N RAM in Iowa"
    ) == ("enterprise_plus", "ram")
    assert _pg_compute_sku_class(
        "Cloud SQL for Postgres: Zonal - Enterprise Plus Performance Optimized C4A vCPU in Iowa"
    ) == ("enterprise_plus_c4a", "vcpu")
    assert _pg_compute_sku_class(
        "Cloud SQL for PostgreSQL: Zonal - Enterprise Plus C4A RAM in Iowa"
    ) == ("enterprise_plus_c4a", "ram")
    assert _pg_compute_sku_class(
        "Cloud SQL for PostgreSQL: Zonal - Enterprise Plus C4 vCPU in Johannesburg"
    ) == ("enterprise_plus_c4", "vcpu")
    assert _pg_compute_sku_class(
        "Cloud SQL for PostgreSQL: Regional - Enterprise Plus C4 RAM in Johannesburg"
    ) == ("enterprise_plus_c4", "ram")
    assert _pg_compute_sku_class(
        "Cloud SQL for Postgres: Zonal - Enterprise N4 vCPU in Iowa"
    ) == ("enterprise_n4", "vcpu")
    assert _pg_compute_sku_class(
        "Cloud SQL for PostgreSQL: Zonal - vCPU in Americas"
    ) == ("enterprise", "vcpu")
    assert (
        _pg_compute_sku_class(
            "FDC Trial in Cloud SQL for PostgreSQL: Zonal - vCPU in Mexico"
        )
        is None
    )


def test_gcp_inventory_databases_enterprise_plus_without_regional_ha():
    vendor = Mock(vendor_id="gcp")
    vendor.regions = []
    vendor.servers = []
    vendor.progress_tracker = Mock(
        start_task=Mock(), advance_task=Mock(), hide_task=Mock()
    )
    tiers = [
        {
            "tier": "db-perf-optimized-N-4",
            "RAM": "17179869184",
            "region": ["us-central1"],
        },
    ]
    with (
        patch(
            "sc_crawler.vendors._gcp._pg_sqladmin_metadata",
            return_value={
                "tiers": tiers,
                "engine_versions": ["16"],
                "custom_config": True,
                "custom_extensions": True,
            },
        ),
        patch(
            "sc_crawler.vendors._gcp._pg_billing_catalog",
            return_value=({}, frozenset()),
        ),
    ):
        rows = inventory_databases(vendor)
    assert rows[0]["ha"] == [DatabaseHaLevel.NONE]
    assert rows[0]["sla"] is None


def test_gcp_tier_pricing_from_billing_fixture():
    # 0.0413 vCPU * 4 + 0.007 RAM * 15 GiB = 0.2702
    skus = [
        _gcp_pg_sku(
            "Cloud SQL for PostgreSQL: Zonal - vCPU in Americas",
            regions=["us-central1"],
            units=0,
            nanos=41_300_000,
        ),
        _gcp_pg_sku(
            "Cloud SQL for PostgreSQL: Zonal - RAM in Americas",
            regions=["us-central1"],
            units=0,
            nanos=7_000_000,
        ),
    ]
    vendor = Mock(vendor_id="gcp")
    vendor.regions = [Mock(region_id="1", api_reference="us-central1")]
    vendor.progress_tracker = Mock(
        start_task=Mock(), advance_task=Mock(), hide_task=Mock()
    )
    tiers = [
        {
            "tier": "db-n1-standard-4",
            "RAM": "16106127360",
            "region": ["us-central1"],
        }
    ]
    with (
        patch("sc_crawler.vendors._gcp._cloud_sql_skus", return_value=skus),
        patch(
            "sc_crawler.vendors._gcp._pg_sqladmin_metadata",
            return_value={"tiers": tiers},
        ),
    ):
        prices = inventory_database_prices(vendor)
    assert len(prices) == 1
    assert prices[0]["database_id"] == "db-n1-standard-4"
    assert abs(prices[0]["price"] - 0.2702) < 0.001
    assert prices[0]["currency"] == "USD"
    assert prices[0]["ha"] == DatabaseHaLevel.NONE
    assert prices[0]["ha_strategy"] == DatabaseHaStrategy.NONE
    assert (
        _pg_storage_id(
            "Cloud SQL for PostgreSQL: Zonal - Enterprise Plus Standard Storage in Iowa"
        )
        == "cloudsql-ssd"
    )
    assert (
        _pg_storage_id("Cloud SQL for PostgreSQL: Zonal - Standard storage in Americas")
        == "cloudsql-ssd-standard"
    )
    assert (
        _pg_storage_id("Cloud SQL for PostgreSQL: Zonal - Low cost storage in Americas")
        == "cloudsql-hdd"
    )
    assert (
        _pg_storage_id(
            "Cloud SQL for Postgres: Zonal - Enterprise Storage Hyperdisk Balanced Capacity in Iowa"
        )
        == "cloudsql-hyperdisk"
    )


def test_gcp_tier_description():
    vendor = Mock(vendor_id="gcp")
    vendor.regions = []
    vendor.servers = []
    vendor.progress_tracker = Mock(
        start_task=Mock(), advance_task=Mock(), hide_task=Mock()
    )
    tiers = [
        {"tier": "db-n1-standard-4", "RAM": "16106127360", "region": ["us-central1"]},
        {"tier": "db-f1-micro", "RAM": "644245094", "region": ["us-central1"]},
    ]
    with (
        patch(
            "sc_crawler.vendors._gcp._pg_sqladmin_metadata",
            return_value={
                "tiers": tiers,
                "engine_versions": ["16"],
                "custom_config": True,
                "custom_extensions": True,
            },
        ),
        patch(
            "sc_crawler.vendors._gcp._pg_billing_catalog",
            return_value=({}, frozenset()),
        ),
    ):
        rows = inventory_databases(vendor)
    by_id = {row["database_id"]: row for row in rows}
    assert (
        by_id["db-n1-standard-4"]["description"]
        == "PostgreSQL Cloud SQL N1 Standard (4 vCPUs, 15 GB RAM)"
    )
    assert (
        by_id["db-f1-micro"]["description"]
        == "PostgreSQL Cloud SQL Shared f1-micro (0.6 GB RAM)"
    )
    assert by_id["db-n1-standard-4"]["storage_size"] is None


def test_gcp_database_prices_use_region_name_not_numeric_id():
    skus = [
        _gcp_pg_sku(
            "Cloud SQL for PostgreSQL: Zonal - vCPU in Americas",
            regions=["us-central1"],
            units=0,
            nanos=41_300_000,
        ),
        _gcp_pg_sku(
            "Cloud SQL for PostgreSQL: Zonal - RAM in Americas",
            regions=["us-central1"],
            units=0,
            nanos=7_000_000,
        ),
    ]
    vendor = Mock(vendor_id="gcp")
    vendor.regions = [Mock(region_id="999", api_reference="us-central1")]
    vendor.progress_tracker = Mock(
        start_task=Mock(), advance_task=Mock(), hide_task=Mock()
    )
    tiers = [
        {
            "tier": "db-n1-standard-4",
            "RAM": "16106127360",
            "region": ["us-central1"],
        }
    ]
    with (
        patch("sc_crawler.vendors._gcp._cloud_sql_skus", return_value=skus),
        patch(
            "sc_crawler.vendors._gcp._pg_sqladmin_metadata",
            return_value={"tiers": tiers},
        ),
    ):
        prices = inventory_database_prices(vendor)
    assert len(prices) == 1
    assert prices[0]["region_id"] == "999"
    assert prices[0]["database_id"] == "db-n1-standard-4"
    assert prices[0]["price"] > 0
    assert prices[0]["ha"] == DatabaseHaLevel.NONE
    assert prices[0]["ha_strategy"] == DatabaseHaStrategy.NONE


def test_gcp_enterprise_plus_prices_use_plus_meters_not_enterprise_n4():
    # Plus N: 0.0537 * 4 + 0.0091 * 32 = 0.506
    # Plus C4 / C4A: 0.054 * 4 + 0.009 * 32 = 0.504
    skus = [
        _gcp_pg_sku(
            "Cloud SQL for PostgreSQL: Zonal - Enterprise Plus N vCPU in Iowa",
            regions=["us-central1"],
            units=0,
            nanos=53_700_000,
        ),
        _gcp_pg_sku(
            "Cloud SQL for PostgreSQL: Zonal - Enterprise Plus N RAM in Iowa",
            regions=["us-central1"],
            units=0,
            nanos=9_100_000,
        ),
        _gcp_pg_sku(
            "Cloud SQL for PostgreSQL: Regional - Enterprise Plus N vCPU in Iowa",
            regions=["us-central1"],
            units=0,
            nanos=107_400_000,
        ),
        _gcp_pg_sku(
            "Cloud SQL for PostgreSQL: Regional - Enterprise Plus N RAM in Iowa",
            regions=["us-central1"],
            units=0,
            nanos=18_200_000,
        ),
        _gcp_pg_sku(
            "Cloud SQL for Postgres: Zonal - Enterprise Plus Performance Optimized C4A vCPU in Iowa",
            regions=["us-central1"],
            units=0,
            nanos=54_000_000,
        ),
        _gcp_pg_sku(
            "Cloud SQL for PostgreSQL: Zonal - Enterprise Plus C4A RAM in Iowa",
            regions=["us-central1"],
            units=0,
            nanos=9_000_000,
        ),
        _gcp_pg_sku(
            "Cloud SQL for Postgres: Regional - Enterprise Plus Performance Optimized C4A vCPU in Iowa",
            regions=["us-central1"],
            units=0,
            nanos=108_000_000,
        ),
        _gcp_pg_sku(
            "Cloud SQL for PostgreSQL: Regional - Enterprise Plus C4A RAM in Iowa",
            regions=["us-central1"],
            units=0,
            nanos=18_000_000,
        ),
        _gcp_pg_sku(
            "Cloud SQL for PostgreSQL: Zonal - Enterprise Plus C4 vCPU in Iowa",
            regions=["us-central1"],
            units=0,
            nanos=54_000_000,
        ),
        _gcp_pg_sku(
            "Cloud SQL for PostgreSQL: Zonal - Enterprise Plus C4 RAM in Iowa",
            regions=["us-central1"],
            units=0,
            nanos=9_000_000,
        ),
        _gcp_pg_sku(
            "Cloud SQL for PostgreSQL: Regional - Enterprise Plus C4 vCPU in Iowa",
            regions=["us-central1"],
            units=0,
            nanos=108_000_000,
        ),
        _gcp_pg_sku(
            "Cloud SQL for PostgreSQL: Regional - Enterprise Plus C4 RAM in Iowa",
            regions=["us-central1"],
            units=0,
            nanos=18_000_000,
        ),
        # Wrong meter for Plus tiers — must not be selected.
        _gcp_pg_sku(
            "Cloud SQL for Postgres: Zonal - Enterprise N4 vCPU in Iowa",
            regions=["us-central1"],
            units=0,
            nanos=41_300_000,
        ),
    ]
    vendor = Mock(vendor_id="gcp")
    vendor.regions = [Mock(region_id="1", api_reference="us-central1")]
    vendor.progress_tracker = Mock(
        start_task=Mock(), advance_task=Mock(), hide_task=Mock()
    )
    tiers = [
        {
            "tier": "db-c4a-highmem-4",
            "RAM": str(32 * 1024**3),
            "region": ["us-central1"],
        },
        {
            "tier": "db-perf-optimized-N-4",
            "RAM": str(32 * 1024**3),
            "region": ["us-central1"],
        },
        {
            "tier": "db-memory-optimized-N-4",
            "RAM": str(32 * 1024**3),
            "region": ["us-central1"],
        },
        {
            "tier": "db-perf-optimized-C4-4",
            "RAM": str(32 * 1024**3),
            "region": ["us-central1"],
        },
    ]
    with (
        patch("sc_crawler.vendors._gcp._cloud_sql_skus", return_value=skus),
        patch(
            "sc_crawler.vendors._gcp._pg_sqladmin_metadata",
            return_value={"tiers": tiers},
        ),
    ):
        prices = inventory_database_prices(vendor)
    by_id_ha = {(row["database_id"], row["ha"]): row for row in prices}
    for database_id in ("db-perf-optimized-N-4", "db-memory-optimized-N-4"):
        zonal = by_id_ha[(database_id, DatabaseHaLevel.NONE)]
        regional = by_id_ha[(database_id, DatabaseHaLevel.MULTI_ZONE)]
        assert abs(zonal["price"] - 0.506) < 0.001
        assert abs(regional["price"] - 1.012) < 0.001
        assert regional["ha_strategy"] == DatabaseHaStrategy.PASSIVE_STANDBY
    c4a_zonal = by_id_ha[("db-c4a-highmem-4", DatabaseHaLevel.NONE)]
    c4a_regional = by_id_ha[("db-c4a-highmem-4", DatabaseHaLevel.MULTI_ZONE)]
    assert abs(c4a_zonal["price"] - 0.504) < 0.001
    assert abs(c4a_regional["price"] - 1.008) < 0.001
    c4_zonal = by_id_ha[("db-perf-optimized-C4-4", DatabaseHaLevel.NONE)]
    c4_regional = by_id_ha[("db-perf-optimized-C4-4", DatabaseHaLevel.MULTI_ZONE)]
    assert abs(c4_zonal["price"] - 0.504) < 0.001
    assert abs(c4_regional["price"] - 1.008) < 0.001


def test_gcp_inventory_skips_custom_tiers():
    vendor = Mock(vendor_id="gcp")
    vendor.regions = [Mock(region_id="1", api_reference="us-central1")]
    vendor.servers = []
    vendor.progress_tracker = Mock(
        start_task=Mock(), advance_task=Mock(), hide_task=Mock()
    )
    tiers = [
        {
            "tier": "db-custom-N4-4-32768",
            "RAM": str(32 * 1024**3),
            "region": ["us-central1"],
        },
        {
            "tier": "db-custom-4-16384",
            "RAM": str(16 * 1024**3),
            "region": ["us-central1"],
        },
        {
            "tier": "db-n1-standard-4",
            "RAM": str(15 * 1024**3),
            "region": ["us-central1"],
        },
    ]
    with (
        patch(
            "sc_crawler.vendors._gcp._pg_sqladmin_metadata",
            return_value={
                "tiers": tiers,
                "engine_versions": ["16"],
                "custom_config": True,
                "custom_extensions": True,
            },
        ),
        patch(
            "sc_crawler.vendors._gcp._pg_billing_catalog",
            return_value=({}, frozenset()),
        ),
        patch("sc_crawler.vendors._gcp._cloud_sql_skus", return_value=[]),
    ):
        databases = inventory_databases(vendor)
        prices = inventory_database_prices(vendor)
    assert [row["database_id"] for row in databases] == ["db-n1-standard-4"]
    assert prices == []


def test_gcp_database_prices_emit_regional_ha_rows():
    skus = [
        _gcp_pg_sku(
            "Cloud SQL for PostgreSQL: Zonal - vCPU in Americas",
            regions=["us-central1"],
            units=0,
            nanos=41_300_000,
        ),
        _gcp_pg_sku(
            "Cloud SQL for PostgreSQL: Zonal - RAM in Americas",
            regions=["us-central1"],
            units=0,
            nanos=7_000_000,
        ),
        _gcp_pg_sku(
            "Cloud SQL for PostgreSQL: Regional - vCPU in Americas",
            regions=["us-central1"],
            units=0,
            nanos=82_600_000,
        ),
        _gcp_pg_sku(
            "Cloud SQL for PostgreSQL: Regional - RAM in Americas",
            regions=["us-central1"],
            units=0,
            nanos=14_000_000,
        ),
    ]
    vendor = Mock(vendor_id="gcp")
    vendor.regions = [Mock(region_id="1", api_reference="us-central1")]
    vendor.progress_tracker = Mock(
        start_task=Mock(), advance_task=Mock(), hide_task=Mock()
    )
    tiers = [
        {
            "tier": "db-n1-standard-4",
            "RAM": "16106127360",
            "region": ["us-central1"],
        }
    ]
    with (
        patch("sc_crawler.vendors._gcp._cloud_sql_skus", return_value=skus),
        patch(
            "sc_crawler.vendors._gcp._pg_sqladmin_metadata",
            return_value={"tiers": tiers},
        ),
    ):
        prices = inventory_database_prices(vendor)
    by_ha = {(row["ha"], row["ha_strategy"]): row for row in prices}
    assert set(by_ha) == {
        (DatabaseHaLevel.NONE, DatabaseHaStrategy.NONE),
        (DatabaseHaLevel.MULTI_ZONE, DatabaseHaStrategy.PASSIVE_STANDBY),
    }
    assert (
        abs(by_ha[(DatabaseHaLevel.NONE, DatabaseHaStrategy.NONE)]["price"] - 0.2702)
        < 0.001
    )
    assert (
        abs(
            by_ha[(DatabaseHaLevel.MULTI_ZONE, DatabaseHaStrategy.PASSIVE_STANDBY)][
                "price"
            ]
            - 0.5404
        )
        < 0.001
    )


def test_gcp_skus_dict_indexes_c2_skus_with_and_without_instance():
    skus = [
        _sku(
            "Compute optimized Instance Core running in Israel",
            resource_group="CPU",
            regions=["me-west1"],
            units=0,
            nanos=40_000_000,
        ),
        _sku(
            "Compute optimized Core running in Americas",
            resource_group="CPU",
            regions=["us-central1"],
            units=0,
            nanos=33_982_000,
        ),
        _sku(
            "Spot Preemptible Compute optimized Ram running in Americas",
            resource_group="RAM",
            regions=["us-central1"],
            units=0,
            nanos=1_822_000,
            usage_type="Preemptible",
        ),
    ]
    with patch("sc_crawler.vendors._gcp._skus", return_value=skus):
        lookup = _skus_dict()

    assert lookup["cpu"]["c2"]["me-west1"]["ondemand"] == (pytest.approx(0.04), "USD")
    assert lookup["cpu"]["c2"]["us-central1"]["ondemand"] == (
        pytest.approx(0.033982),
        "USD",
    )
    assert lookup["ram"]["c2"]["us-central1"]["spot"] == (
        pytest.approx(0.001822),
        "USD",
    )


@pytest.mark.parametrize(
    ("name", "billed_vcpus", "memory_gib"),
    [
        ("e2-micro", 0.25, 1),
        ("e2-small", 0.5, 2),
        ("e2-medium", 1, 4),
    ],
)
def test_gcp_inventory_server_prices_bills_e2_shared_core_fraction(
    name, billed_vcpus, memory_gib
):
    server = SimpleNamespace(
        name=name,
        server_id=name,
        vcpus=2,
        memory_amount=memory_gib * 1024,
        accelerator_count=0,
        accelerator_model=None,
    )
    skus = [
        _sku(
            "E2 Instance Core running in Americas",
            resource_group="CPU",
            regions=["us-central1"],
            units=0,
            nanos=21_811_590,
        ),
        _sku(
            "E2 Instance Ram running in Americas",
            resource_group="RAM",
            regions=["us-central1"],
            units=0,
            nanos=2_923_530,
        ),
    ]
    vendor = _gcp_vendor(servers=[server])
    with (
        patch("sc_crawler.vendors._gcp._skus", return_value=skus),
        patch("sc_crawler.vendors._gcp._server_in_zone", return_value=True),
        _gcp_accelerators({}),
        _gcp_bundled_local_ssd({}),
    ):
        prices = inventory_server_prices(vendor)

    assert len(prices) == 1
    assert prices[0]["price"] == pytest.approx(
        billed_vcpus * 0.02181159 + memory_gib * 0.00292353
    )
    if name == "e2-micro":
        # us-central1 price on https://cloud.google.com/products/compute/pricing
        assert prices[0]["price"] == pytest.approx(0.008376, abs=1e-6)


def test_gcp_inventory_regions_and_zones_status_from_deprecation_state():
    from sc_crawler.vendors._gcp import inventory_regions, inventory_zones

    def deprecated(state):
        return SimpleNamespace(state=state)

    regions = [
        SimpleNamespace(id=1, name="us-central1", deprecated=deprecated("")),
        SimpleNamespace(id=2, name="europe-west1", deprecated=deprecated("DEPRECATED")),
        SimpleNamespace(id=3, name="us-east1", deprecated=deprecated("OBSOLETE")),
    ]
    with patch("sc_crawler.vendors._gcp._regions", return_value=regions):
        items = inventory_regions(Mock(vendor_id="gcp"))
    assert {item["name"]: item["status"] for item in items} == {
        "us-central1": Status.ACTIVE,
        "europe-west1": Status.PLANNED_FOR_RETIREMENT,
        "us-east1": Status.RETIRED,
    }

    url = "https://www.googleapis.com/compute/v1/projects/p/regions/us-central1"
    zones = [
        SimpleNamespace(
            id=11, name="us-central1-a", region=url, deprecated=deprecated("")
        ),
        SimpleNamespace(
            id=12, name="us-central1-b", region=url, deprecated=deprecated("DEPRECATED")
        ),
        SimpleNamespace(
            id=13, name="us-central1-c", region=url, deprecated=deprecated("DELETED")
        ),
    ]
    vendor = Mock(vendor_id="gcp")
    vendor.regions = [
        SimpleNamespace(name="us-central1", region_id="1", status=Status.ACTIVE)
    ]
    with patch("sc_crawler.vendors._gcp._zones", return_value=zones):
        items = inventory_zones(vendor)
    assert {item["name"]: item["status"] for item in items} == {
        "us-central1-a": Status.ACTIVE,
        "us-central1-b": Status.PLANNED_FOR_RETIREMENT,
        "us-central1-c": Status.RETIRED,
    }


def test_gcp_inventory_server_prices_in_retiring_but_not_in_retired_zones():
    vendor = _gcp_vendor(servers=[_a3_highgpu_4g()])
    for name, status in [
        ("us-central1-b", Status.PLANNED_FOR_RETIREMENT),
        ("us-central1-c", Status.RETIRED),
    ]:
        vendor.regions[0].zones.append(
            SimpleNamespace(name=name, zone_id=name, status=status)
        )
    with _a3_price_patches(_a3_highgpu_4g_skus()):
        prices = inventory_server_prices(vendor)
    assert [price["zone_id"] for price in prices] == ["us-central1-a", "us-central1-b"]


def test_gcp_inventory_storages_from_retiring_but_not_from_retired_zones_and_regions():
    zone_retired = SimpleNamespace(
        name="us-east2-a", zone_id="us-east2-a", status=Status.RETIRED
    )
    region_retired = SimpleNamespace(
        name="us-east2", region_id="us-east2", status=Status.RETIRED
    )
    zone_retiring = SimpleNamespace(
        name="us-central1-a",
        zone_id="us-central1-a",
        status=Status.PLANNED_FOR_RETIREMENT,
    )
    region_retiring = SimpleNamespace(
        name="us-central1",
        region_id="us-central1",
        status=Status.PLANNED_FOR_RETIREMENT,
    )
    vendor = Mock(vendor_id="gcp")
    vendor.zones = [zone_retired, zone_retiring]
    vendor.regions = [region_retired, region_retiring]
    zonal = [
        SimpleNamespace(
            id=30001,
            name="pd-standard",
            description="Standard Persistent Disk",
            valid_disk_size="10GB-65536GB",
        )
    ]
    regional = [
        SimpleNamespace(
            id=50001,
            name="hyperdisk-balanced-high-availability",
            description="Hyperdisk Balanced High Availability",
            valid_disk_size="4GB-65536GB",
        )
    ]
    with (
        patch("sc_crawler.vendors._gcp._storages", return_value=zonal) as zonal_mock,
        patch(
            "sc_crawler.vendors._gcp._region_storages", return_value=regional
        ) as regional_mock,
    ):
        inventory_storages(vendor)
    zonal_mock.assert_called_once_with("us-central1-a")
    regional_mock.assert_called_once_with("us-central1")


def test_gcp_inventory_servers_available_only_in_a_retiring_zone():
    vendor = Mock(vendor_id="gcp")
    vendor.zones = [
        Mock(api_reference="zone-active", status=Status.ACTIVE),
        Mock(api_reference="zone-retiring", status=Status.PLANNED_FOR_RETIREMENT),
        Mock(api_reference="zone-retired", status=Status.RETIRED),
    ]

    def search_servers(zone_name):
        # a server type in each zone, named after the zone
        return [
            {
                "name": f"n1-{zone_name}",
                "series": "n1",
                "accelerator_model": None,
                "vcpus": 4,
            }
        ]

    with (
        patch("sc_crawler.vendors._gcp._search_servers", side_effect=search_servers),
        patch(
            "sc_crawler.vendors._gcp.preprocess_servers",
            side_effect=lambda servers, *args: servers,
        ),
        patch("sc_crawler.vendors._gcp.inventory_storages", return_value=[]),
    ):
        rows = inventory_servers(vendor)
    assert {row["name"] for row in rows} == {"n1-zone-active", "n1-zone-retiring"}


def _vendor_with_a_region_per_status():
    """One region for each status, all with an active zone."""
    vendor = Mock(vendor_id="gcp")
    vendor.regions = [
        SimpleNamespace(
            name=status.name,
            region_id=status.name,
            api_reference=status.name,
            status=status,
            zones=[
                SimpleNamespace(
                    name=f"{status.name}-a",
                    zone_id=f"{status.name}-a",
                    status=Status.ACTIVE,
                )
            ],
        )
        for status in Status
    ]
    vendor.servers = [_a3_highgpu_4g()]
    vendor.storages = [SimpleNamespace(storage_id="40001", name="hyperdisk-balanced")]
    return vendor


def _in_all_regions(skus):
    for sku in skus:
        sku.service_regions = [status.name for status in Status]
    return skus


_ORDERABLE = {"ACTIVE", "PLANNED_FOR_RETIREMENT"}


@pytest.mark.parametrize(
    ("state", "zone_status"),
    [
        ("", Status.ACTIVE),
        ("DEPRECATED", Status.PLANNED_FOR_RETIREMENT),
        ("OBSOLETE", Status.RETIRED),
    ],
)
def test_gcp_inventory_zones_not_orderable_in_not_orderable_regions(state, zone_status):
    zones = [
        SimpleNamespace(
            id=f"{status.name}-a",
            name=f"{status.name}-a",
            region=f"https://www.googleapis.com/compute/v1/projects/p/regions/{status.name}",
            deprecated=SimpleNamespace(state=state),
        )
        for status in Status
    ]
    with patch("sc_crawler.vendors._gcp._zones", return_value=zones):
        items = inventory_zones(_vendor_with_a_region_per_status())
    statuses = {item["region_id"]: item["status"] for item in items}
    # all zones are listed: skipped ones would keep PLANNED_FOR_RETIREMENT in the db
    assert set(statuses) == {status.name for status in Status}
    # the zone's own status is kept in the orderable regions
    assert statuses["ACTIVE"] == zone_status
    assert statuses["PLANNED_FOR_RETIREMENT"] == zone_status
    assert statuses["RETIRED"] == Status.RETIRED
    closed = Status.RETIRED if state == "OBSOLETE" else Status.INACTIVE
    assert statuses["INACTIVE"] == closed
    # never ARCHIVED: only the archive rules can set it
    assert statuses["ARCHIVED"] == closed


@pytest.mark.parametrize(
    ("inventory", "usage_type"),
    [
        (inventory_server_prices, "OnDemand"),
        (inventory_server_prices_spot, "Preemptible"),
    ],
)
def test_gcp_inventory_server_prices_only_in_orderable_regions(inventory, usage_type):
    skus = _in_all_regions(_a3_highgpu_4g_skus(usage_type))
    with _a3_price_patches(skus):
        prices = inventory(_vendor_with_a_region_per_status())
    assert {price["region_id"] for price in prices} == _ORDERABLE


def test_gcp_inventory_region_level_prices_only_in_orderable_regions():
    skus = _in_all_regions(
        [
            _sku(
                "Hyperdisk Balanced Capacity",
                resource_group="SSD",
                resource_family="Storage",
                regions=[],
                units=0,
                nanos=80_000_000,
                usage_unit="GiBy.mo",
            ),
            _sku(
                "Network Internet Standard Tier Data Transfer Out",
                resource_group="StandardInternetEgress",
                resource_family="Network",
                regions=[],
                units=0,
                nanos=85_000_000,
                usage_unit="GiBy",
            ),
        ]
    )
    vendor = _vendor_with_a_region_per_status()
    with patch("sc_crawler.vendors._gcp._skus", return_value=skus):
        for inventory in [
            inventory_storage_prices,
            inventory_traffic_prices,
            inventory_ipv4_prices,
        ]:
            prices = inventory(vendor)
            assert {price["region_id"] for price in prices} == _ORDERABLE


def test_gcp_inventory_database_prices_only_in_orderable_regions():
    prefix = "Cloud SQL for PostgreSQL: Zonal"
    skus = _in_all_regions(
        [
            _gcp_pg_sku(f"{prefix} - vCPU in X", regions=[], units=0, nanos=41_300_000),
            _gcp_pg_sku(f"{prefix} - RAM in X", regions=[], units=0, nanos=7_000_000),
        ]
    )
    storage = _gcp_pg_sku(
        f"{prefix} - Standard storage in X", regions=[], units=0, nanos=170_000_000
    )
    storage.pricing_info[0].pricing_expression.usage_unit = "GiBy.mo"
    skus += _in_all_regions([storage])
    tiers = [{"tier": "db-n1-standard-4", "RAM": "16106127360", "region": []}]
    vendor = _vendor_with_a_region_per_status()
    with (
        patch("sc_crawler.vendors._gcp._cloud_sql_skus", return_value=skus),
        patch(
            "sc_crawler.vendors._gcp._pg_sqladmin_metadata",
            return_value={"tiers": tiers},
        ),
    ):
        prices = inventory_database_prices(vendor)
        storage_prices = inventory_database_storage_prices(vendor)
    assert {price["region_id"] for price in prices} == _ORDERABLE
    assert {price["region_id"] for price in storage_prices} == _ORDERABLE
