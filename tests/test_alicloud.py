from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
from alibabacloud_tea_openapi.exceptions import (
    ClientException,
    ServerException,
    ThrottlingException,
)
from cachier import get_global_params, set_global_params
from darabonba.exceptions import RetryError
from Tea.exceptions import TeaException, UnretryableException

from sc_crawler.inspector import _standardize_gpu_count
from sc_crawler.table_fields import (
    AcceleratorType,
    Allocation,
    DatabaseHaLevel,
    DatabaseHaStrategy,
    DatabaseSecurityFeature,
    Disk,
    Hypervisor,
    PriceUnit,
    Status,
    StorageType,
)
from sc_crawler.utils import _GIB_TO_GB
from sc_crawler.vendor_helpers import server_status_from_availability_categories
from sc_crawler.vendors._alicloud import (
    _ALICLOUD_STATUS_CATEGORY_TO_SERVER_LIFECYCLE,
    _ALICLOUD_STATUS_CATEGORY_TO_SERVER_STATUS,
    _DESCRIBE_PRICE_INTERVAL,
    _DISK_CATEGORY_TO_STORAGE_IDS,
    _accelerator_type,
    _call_with_retries,
    _compatible_storage_ids,
    _fetch_rds_offers,
    _fetch_rds_price,
    _get_instance_price,
    _get_instance_type_disk_categories,
    _get_region_availability_info,
    _get_zones,
    _gpu_manufacturer_of_family,
    _gpu_memory_by_spec,
    _instance_category,
    _is_transient_error,
    _local_disk_speed,
    _local_disks,
    _parse_rds_available_zones,
    _parse_rds_price,
    _rds_class_editions,
    _rds_class_memory,
    _rds_class_status,
    _rds_class_vcpus,
    _rds_map_regions,
    _rds_multi_zone,
    _rds_region_prices,
    _rds_region_storage_prices,
    _rds_security_features,
    _RdsEndpointUnavailable,
    _RdsPriceUnavailable,
    _supported_resources,
    _warn_unknown_category,
    _warn_unknown_disk_category,
    _warn_unknown_local_disk_speed,
    inventory_database_prices,
    inventory_database_storage_prices,
    inventory_database_storages,
    inventory_databases,
    inventory_regions,
    inventory_server_prices,
    inventory_server_prices_spot,
    inventory_servers,
    inventory_storage_prices,
    inventory_storages,
)


@pytest.fixture(autouse=True)
def no_disk_cache():
    """Never read or write the cachier disk cache in tests."""
    enabled = get_global_params().caching_enabled
    set_global_params(caching_enabled=False)
    yield
    set_global_params(caching_enabled=enabled)


def test_standardize_gpu_count_from_alicloud_gpuspec():
    """AliCloud encodes fractional vGPUs in GPUSpec, e.g. "NVIDIA P4*1/4"."""
    assert _standardize_gpu_count("NVIDIA P4*1/4", 1) == 0.25
    assert _standardize_gpu_count("NVIDIA T4/8", 1) == 0.125
    assert _standardize_gpu_count("NVIDIA A10*1", 1) == 1
    # whole counts are returned as-is, so descriptions stay "8xV100"
    assert _standardize_gpu_count("NVIDIA V100", 8) == 8
    assert isinstance(_standardize_gpu_count("NVIDIA V100", 8), int)
    assert _standardize_gpu_count("", 0) == 0


def _instance_type(type_id, family, category):
    return {
        "InstanceTypeId": type_id,
        "InstanceTypeFamily": family,
        "InstanceCategory": category,
        "CpuArchitecture": "X86",
        "CpuCoreCount": 2,
        "MemorySize": 8.0,
        "LocalStorageCategory": "",
        "GPUSpec": "",
        "GPUAmount": 0,
        "PhysicalProcessorModel": "",
        "InstanceFamilyLevel": "EnterpriseLevel",
    }


def test_alicloud_instance_category_is_family_and_logged_once():
    _warn_unknown_category.cache_clear()
    with patch("sc_crawler.vendors._alicloud.logger") as logger:
        assert (
            _instance_category(
                _instance_type("ecs.g7.large", "ecs.g7", "General-purpose")
            )
            == "General Purpose"
        )
        # spelling unified with the other vendors: no hyphens
        assert (
            _instance_category(
                _instance_type("ecs.c7.large", "ecs.c7", "Compute-optimized")
            )
            == "Compute Optimized"
        )
        assert (
            _instance_category(
                _instance_type("ecs.hfc6.large", "ecs.hfc6", "High Performance Compute")
            )
            == "High Performance Computing"
        )
        # retired family without category in the API: category of the docs
        assert (
            _instance_category(_instance_type("ecs.n1.small", "ecs.n1", "")) == "Shared"
        )
        missing = _instance_type("ecs.new.large", "ecs.new", "")
        assert _instance_category(missing) is None
        assert _instance_category(missing) is None
    logger.warning.assert_not_called()
    messages = [call.args[0] for call in logger.debug.call_args_list]
    assert len(messages) == 1
    assert "ecs.new.large" in messages[0]


def test_alicloud_inventory_servers_sets_family_and_series():
    instance_types = [
        _instance_type("ecs.g7.large", "ecs.g7", "General-purpose"),
        _instance_type("ecs.gn5-c4g1.xlarge", "ecs.gn5", "Compute-optimized with GPU"),
        _instance_type("ecs.hfg5.large", "ecs.hfg5", "General-purpose"),
        # no docs entry: the API answer only
        _instance_type("ecs.s2.small", "ecs.s2", "General-purpose"),
        _instance_type("ecs.s2.large", "ecs.s2", "General-purpose"),
    ]
    with (
        patch(
            "sc_crawler.vendors._alicloud._get_instance_types",
            return_value=instance_types,
        ),
        patch(
            "sc_crawler.vendors._alicloud._get_region_availability_info",
            return_value={},
        ),
        patch(
            "sc_crawler.vendors._alicloud._get_instance_type_disk_categories",
            return_value={
                "ecs.g7.large": ["cloud_auto", "cloud_essd", "cloud_ssd"],
                "ecs.s2.small": ["cloud_efficiency", "cloud_ssd"],
            },
        ),
    ):
        vendor = Mock(vendor_id="alicloud")
        rows = inventory_servers(vendor)
    by_id = {row["server_id"]: row for row in rows}
    assert by_id["ecs.g7.large"]["compatible_storage_ids"] == [
        "cloud_essd-pl0",
        "cloud_essd-pl1",
        "cloud_essd-pl2",
        "cloud_essd-pl3",
        "cloud_auto",
        "cloud_ssd",
    ]
    # not in the API answer: the docs list of its series
    assert by_id["ecs.gn5-c4g1.xlarge"]["compatible_storage_ids"] == [
        "cloud_ssd",
        "cloud_efficiency",
    ]
    assert by_id["ecs.s2.small"]["compatible_storage_ids"] == [
        "cloud_ssd",
        "cloud_efficiency",
    ]
    # neither API nor docs: unknown (None) and one summary warning
    assert by_id["ecs.hfg5.large"]["compatible_storage_ids"] is None
    assert by_id["ecs.s2.large"]["compatible_storage_ids"] is None
    vendor.log.assert_called_once()
    assert "2 instance types" in vendor.log.call_args.args[0]
    assert "ecs.hfg5.large" in vendor.log.call_args.args[0]
    assert by_id["ecs.g7.large"]["family"] == "General Purpose"
    assert by_id["ecs.g7.large"]["series"] == "ecs.g7"
    assert by_id["ecs.gn5-c4g1.xlarge"]["family"] == "Compute Optimized with GPU"
    assert by_id["ecs.gn5-c4g1.xlarge"]["series"] == "ecs.gn5"
    # description still shows the series
    assert by_id["ecs.g7.large"]["description"].startswith("ecs.g7 family (")


def test_alicloud_inventory_servers_bootable_storage_ids_from_system_disks():
    instance_types = [
        _instance_type("ecs.g7.large", "ecs.g7", "General-purpose"),
        _instance_type("ecs.g8.large", "ecs.g8", "General-purpose"),
        # compatible storage from the docs only (no API answer)
        _instance_type("ecs.gn5-c4g1.xlarge", "ecs.gn5", "Compute-optimized with GPU"),
        # neither data nor system disks known
        _instance_type("ecs.hfg5.large", "ecs.hfg5", "General-purpose"),
    ]
    categories = {
        "DataDisk": {
            "ecs.g7.large": ["cloud_auto", "cloud_essd"],
            "ecs.g8.large": ["cloud_essd"],
        },
        # a system disk category that is not a data disk one is left out, so the
        # bootable storages stay within the compatible ones
        "SystemDisk": {"ecs.g7.large": ["cloud_essd", "cloud_ssd"]},
    }
    with (
        patch(
            "sc_crawler.vendors._alicloud._get_instance_types",
            return_value=instance_types,
        ),
        patch(
            "sc_crawler.vendors._alicloud._get_region_availability_info",
            return_value={},
        ),
        patch(
            "sc_crawler.vendors._alicloud._get_instance_type_disk_categories",
            side_effect=lambda vendor, type_ids, destination="DataDisk": categories[
                destination
            ],
        ),
    ):
        rows = inventory_servers(Mock(vendor_id="alicloud"))
    by_id = {row["server_id"]: row for row in rows}
    assert by_id["ecs.g7.large"]["bootable_storage_ids"] == [
        "cloud_essd-pl0",
        "cloud_essd-pl1",
        "cloud_essd-pl2",
        "cloud_essd-pl3",
    ]
    # no SystemDisk answer: unknown, even if the data disks are known
    assert by_id["ecs.g8.large"]["compatible_storage_ids"] is not None
    assert by_id["ecs.g8.large"]["bootable_storage_ids"] is None
    assert by_id["ecs.gn5-c4g1.xlarge"]["compatible_storage_ids"] is not None
    assert by_id["ecs.gn5-c4g1.xlarge"]["bootable_storage_ids"] is None
    assert by_id["ecs.hfg5.large"]["bootable_storage_ids"] is None


def _instance_type_with_disks(type_id, family, disks, gib):
    return {
        "InstanceTypeId": type_id,
        "InstanceTypeFamily": family,
        "LocalStorageAmount": disks,
        "LocalStorageCapacity": gib,
    }


@pytest.mark.parametrize(
    "instance_type,expected",
    [
        # no local disk
        (
            _instance_type_with_disks("ecs.g7.large", "ecs.g7", 0, 0),
            (None, None, None, None),
        ),
        # per instance type table: read IOPS only, GB/s -> MB/s
        (
            _instance_type_with_disks("ecs.i4.large", "ecs.i4", 1, 447),
            (112_500, None, 750, 375),
        ),
        # shared column of two families
        (
            _instance_type_with_disks("ecs.i4r.4xlarge", "ecs.i4r", 1, 894),
            (250_000, None, 1_500, 1_000),
        ),
        (
            _instance_type_with_disks("ecs.i2gne.2xlarge", "ecs.i2gne", 1, 894),
            (250_000, None, 1_500, 1_000),
        ),
        # i2 with more disks: throughput per disk x count, IOPS not published
        (
            _instance_type_with_disks("ecs.i2.8xlarge", "ecs.i2", 4, 1788),
            (None, None, 8_000, 4_000),
        ),
        # i2 largest size: published overall IOPS (not 8 x 300k)
        (
            _instance_type_with_disks("ecs.i2.16xlarge", "ecs.i2", 8, 1788),
            (1_500_000, None, 16_000, 8_000),
        ),
        # i1 formula by capacity, x 2 disks, rounded
        (
            _instance_type_with_disks("ecs.i1.xlarge", "ecs.i1", 2, 104),
            (34_320, 34_320, 291, 177),
        ),
        # i1 caps: same as the published overall speed of the largest size
        (
            _instance_type_with_disks("ecs.i1.14xlarge", "ecs.i1", 2, 1456),
            (480_000, 480_000, 4_000, 2_400),
        ),
        # HDD: single throughput figure per disk, stored as read
        (
            _instance_type_with_disks("ecs.d1.14xlarge", "ecs.d1", 28, 5500),
            (None, None, 5_320, None),
        ),
        (
            _instance_type_with_disks("ecs.d3s.16xlarge", "ecs.d3s", 32, 11100),
            (None, None, 8_320, None),
        ),
        # per disk figure also covers variants of the family
        (
            _instance_type_with_disks("ecs.d1-c14d3.14xlarge", "ecs.d1", 12, 5500),
            (None, None, 2_280, None),
        ),
    ],
)
def test_alicloud_local_disk_speed(instance_type, expected):
    assert _local_disk_speed(instance_type) == expected


@pytest.mark.parametrize(
    "instance_type",
    [
        # same API family as ecs.i2, but other disks and not in the docs
        _instance_type_with_disks("ecs.i2d.21xlarge", "ecs.i2", 4, 3570),
        # same API family as ecs.i5e, but not in the docs
        _instance_type_with_disks("ecs.i5e-grds-4t.2xlarge", "ecs.i5e", 1, 3576),
        # larger than the largest listed size
        _instance_type_with_disks("ecs.d3c.28xlarge", "ecs.d3c", 8, 12800),
        # no figures in the docs at all
        _instance_type_with_disks("ecs.gn5-c4g1.xlarge", "ecs.gn5", 1, 440),
        # i1 formula without a disk capacity: empty, not 0
        _instance_type_with_disks("ecs.i1.xlarge", "ecs.i1", 2, 0),
    ],
)
def test_alicloud_local_disk_speed_unknown_is_empty_and_logged_once(instance_type):
    _warn_unknown_local_disk_speed.cache_clear()
    with patch("sc_crawler.vendors._alicloud.logger") as logger:
        assert _local_disk_speed(instance_type) == (None, None, None, None)
        assert _local_disk_speed(instance_type) == (None, None, None, None)
    logger.warning.assert_not_called()
    messages = [call.args[0] for call in logger.debug.call_args_list]
    assert len(messages) == 1
    assert instance_type["InstanceTypeId"] in messages[0]


def test_alicloud_inventory_servers_hypervisor():
    instance_types = [
        _instance_type("ecs.g7.large", "ecs.g7", "General-purpose"),
        _instance_type("ecs.ebmg7.32xlarge", "ecs.ebmg7", "ECS Bare Metal"),
        _instance_type(
            "ecs.ebmgn7.26xlarge", "ecs.ebmgn7", "Compute-optimized with GPU"
        ),
        _instance_type("ecs.sccg7.32xlarge", "ecs.sccg7", "Super Computing Cluster"),
    ]
    with (
        patch(
            "sc_crawler.vendors._alicloud._get_instance_types",
            return_value=instance_types,
        ),
        patch(
            "sc_crawler.vendors._alicloud._get_region_availability_info",
            return_value={},
        ),
        patch(
            "sc_crawler.vendors._alicloud._get_instance_type_disk_categories",
            return_value={},
        ),
    ):
        rows = inventory_servers(Mock(vendor_id="alicloud"))
    assert {row["server_id"]: row["hypervisor"] for row in rows} == {
        "ecs.g7.large": Hypervisor.KVM,
        "ecs.ebmg7.32xlarge": Hypervisor.BARE_METAL,
        "ecs.ebmgn7.26xlarge": Hypervisor.BARE_METAL,
        "ecs.sccg7.32xlarge": Hypervisor.BARE_METAL,
    }


def test_alicloud_inventory_servers_bundled_storage_speed():
    with_disk = {
        **_instance_type("ecs.i4.large", "ecs.i4", "Local SSD"),
        "LocalStorageCategory": "local_ssd_pro",
        "LocalStorageAmount": 1,
        "LocalStorageCapacity": 447,
    }
    # disks with an unknown (empty) category: no disk entries, so no speed
    unknown_category = {
        **_instance_type("ecs.d1.2xlarge", "ecs.d1", "Big Data"),
        "LocalStorageAmount": 4,
        "LocalStorageCapacity": 5500,
    }
    instance_types = [
        with_disk,
        _instance_type("ecs.g7.large", "ecs.g7", "General-purpose"),
        unknown_category,
    ]
    with (
        patch(
            "sc_crawler.vendors._alicloud._get_instance_types",
            return_value=instance_types,
        ),
        patch(
            "sc_crawler.vendors._alicloud._get_region_availability_info",
            return_value={},
        ),
        patch(
            "sc_crawler.vendors._alicloud._get_instance_type_disk_categories",
            return_value={},
        ),
    ):
        rows = inventory_servers(Mock(vendor_id="alicloud"))
    speeds = {
        row["server_id"]: (
            row["storage_read_iops_max"],
            row["storage_write_iops_max"],
            row["storage_read_throughput_max"],
            row["storage_write_throughput_max"],
        )
        for row in rows
    }
    assert speeds == {
        "ecs.i4.large": (112_500, None, 750, 375),
        "ecs.g7.large": (None, None, None, None),
        "ecs.d1.2xlarge": (None, None, None, None),
    }
    storages = {row["server_id"]: row["storages"] for row in rows}
    assert storages["ecs.g7.large"] == []
    assert storages["ecs.d1.2xlarge"] == []
    assert storages["ecs.i4.large"] == [
        Disk(
            size=round(447 * 1024**3 / 1000**3),
            storage_type=StorageType.SSD,
            read_iops_max=112_500,
            read_throughput_max=750,
            write_throughput_max=375,
        )
    ]


@pytest.mark.parametrize(
    "amount,speed,expected",
    [
        # docs totals split evenly over the identical disks
        (
            4,
            (1_500_000, None, 16_000, 8_000),
            (375_000, None, 4_000, 2_000),
        ),
        # HDD: read throughput only
        (12, (None, None, 12 * 190, None), (None, None, 190, None)),
        # unknown speed: disks listed without speed
        (2, (None, None, None, None), (None, None, None, None)),
    ],
)
def test_alicloud_local_disks(amount, speed, expected):
    instance_type = {"LocalStorageAmount": amount, "LocalStorageCapacity": 1788}
    disks = _local_disks(instance_type, StorageType.SSD, speed)
    assert len(disks) == amount
    assert {
        (
            d.size,
            d.read_iops_max,
            d.write_iops_max,
            d.read_throughput_max,
            d.write_throughput_max,
        )
        for d in disks
    } == {(round(1788 * 1024**3 / 1000**3), *expected)}


@pytest.mark.parametrize(
    "family,amount,gib,speed,expected",
    [
        # documented per-disk speed, not the instance total / 8 (187,500 IOPS)
        (
            "ecs.i2",
            8,
            1788,
            (1_500_000, None, 16_000, 8_000),
            (300_000, None, 2_000, 1_000),
        ),
        # instance IOPS not published, per-disk IOPS is
        (
            "ecs.i2",
            4,
            1788,
            (None, None, 8_000, 4_000),
            (300_000, None, 2_000, 1_000),
        ),
        ("ecs.i2g", 1, 894, (150_000, None, 1_000, 500), (150_000, None, 1_000, 500)),
        # other disk size: falls back to the split
        ("ecs.i2", 2, 100, (None, None, 400, 200), (None, None, 200, 100)),
    ],
)
def test_alicloud_local_disks_i2_per_disk_speed(family, amount, gib, speed, expected):
    instance_type = {
        "InstanceTypeFamily": family,
        "LocalStorageAmount": amount,
        "LocalStorageCapacity": gib,
    }
    disks = _local_disks(instance_type, StorageType.SSD, speed)
    assert len(disks) == amount
    assert {
        (
            d.read_iops_max,
            d.write_iops_max,
            d.read_throughput_max,
            d.write_throughput_max,
        )
        for d in disks
    } == {expected}


def test_alicloud_local_disks_none():
    speed = (100, 100, 100, 100)
    # no local disk
    assert _local_disks({}, StorageType.SSD, speed) == []
    assert _local_disks({"LocalStorageAmount": 0}, StorageType.SSD, speed) == []
    # unknown category (empty LocalStorageCategory maps to None)
    assert _local_disks({"LocalStorageAmount": 2}, None, speed) == []


def _api_error(code):
    return TeaException({"code": code, "message": code})


def _availability_zone(zone_id, resource_type, values):
    """A zone of a DescribeAvailableResource response: (value, status) pairs."""
    return {
        "ZoneId": zone_id,
        "AvailableResources": {
            "AvailableResource": [
                {
                    "Type": resource_type,
                    "SupportedResources": {
                        "SupportedResource": [
                            {"Value": value, "StatusCategory": status}
                            for value, status in values
                        ]
                    },
                }
            ]
        },
    }


def test_alicloud_supported_resources():
    essd = {"Value": "cloud_essd", "StatusCategory": "WithStock"}
    ssd = {"Value": "cloud_ssd", "StatusCategory": "WithStock"}
    g6 = {"Value": "ecs.g6.large", "StatusCategory": "WithStock"}

    def zone(type_, *supported):
        return {
            "AvailableResources": {
                "AvailableResource": [
                    {
                        "Type": type_,
                        "SupportedResources": {"SupportedResource": list(supported)},
                    }
                ]
            }
        }

    zones = [zone("DataDisk", essd), zone("InstanceType", g6), zone("DataDisk", ssd)]
    # other types are skipped, zones are concatenated in order
    assert _supported_resources(zones, "DataDisk") == [essd, ssd]
    assert _supported_resources(zones, "InstanceType") == [g6]
    assert _supported_resources(zones, "SystemDisk") == []
    # empty input and missing levels
    assert _supported_resources([], "DataDisk") == []
    assert _supported_resources([{}], "DataDisk") == []
    assert _supported_resources([{"AvailableResources": {}}], "DataDisk") == []
    assert _supported_resources([zone("DataDisk")], "DataDisk") == []
    assert (
        _supported_resources(
            [{"AvailableResources": {"AvailableResource": [{"Type": "DataDisk"}]}}],
            "DataDisk",
        )
        == []
    )


def test_alicloud_instance_type_disk_categories_parses_responses():
    availability = {
        "r1": [
            _availability_zone(
                "r1a",
                "InstanceType",
                [("ecs.g7.large", "WithStock"), ("ecs.n4.large", "WithoutStock")],
            ),
            # listed in two zones: still one call for the region
            _availability_zone("r1b", "InstanceType", [("ecs.g7.large", "WithStock")]),
            # other resource types are ignored
            _availability_zone("r1c", "DataDisk", [("ecs.x.large", "WithStock")]),
        ],
        "r2": [],
    }
    zones = [
        _availability_zone("a", "DataDisk", [("cloud_essd", "WithStock")]),
        _availability_zone(
            "b",
            "DataDisk",
            [("cloud_auto", "WithStock"), ("cloud_essd", "WithoutStock")],
        ),
        # system disks are not data disks
        _availability_zone("c", "SystemDisk", [("cloud_ssd", "WithStock")]),
        {},
    ]
    calls = []

    def describe(request, runtime):
        calls.append((request.region_id, request.instance_type))
        return SimpleNamespace(
            body=SimpleNamespace(
                to_map=lambda: {"AvailableZones": {"AvailableZone": zones}}
            )
        )

    client = SimpleNamespace(describe_available_resource_with_options=describe)
    clients = {"r1": client, "r2": client}
    with patch("sc_crawler.vendors._alicloud._ecs_clients", return_value=clients):
        result = _get_instance_type_disk_categories(
            Mock(vendor_id="alicloud"), availability
        )
    # union over zones; the sold out n4 is asked as well
    assert result == {
        "ecs.g7.large": ["cloud_auto", "cloud_essd"],
        "ecs.n4.large": ["cloud_auto", "cloud_essd"],
    }
    assert sorted(calls) == [("r1", "ecs.g7.large"), ("r1", "ecs.n4.large")]
    # the boot disks: the SystemDisk entries of the same kind of answer
    calls.clear()
    with patch("sc_crawler.vendors._alicloud._ecs_clients", return_value=clients):
        result = _get_instance_type_disk_categories(
            Mock(vendor_id="alicloud"), availability, "SystemDisk"
        )
    assert result == {
        "ecs.g7.large": ["cloud_ssd"],
        "ecs.n4.large": ["cloud_ssd"],
    }
    assert sorted(calls) == [("r1", "ecs.g7.large"), ("r1", "ecs.n4.large")]
    # no regions: no calls, nothing known
    with patch("sc_crawler.vendors._alicloud._ecs_clients", return_value={}):
        assert _get_instance_type_disk_categories(Mock(), {}) == {}


def _data_disk_response(categories):
    zones = [
        _availability_zone("z", "DataDisk", [(c, "WithStock") for c in categories])
    ]
    return SimpleNamespace(
        body=SimpleNamespace(
            to_map=lambda: {"AvailableZones": {"AvailableZone": zones}}
        )
    )


def test_alicloud_instance_type_disk_categories_per_type_and_region():
    def listed(region, type_ids):
        return {
            region: [
                _availability_zone(
                    f"{region}a", "InstanceType", [(t, "WithStock") for t in type_ids]
                )
            ]
        }

    availability = {
        **listed("r1", ["ecs.g7.large", "ecs.n4.large", "ecs.e.large", "ecs.x.large"]),
        **listed("r2", ["ecs.g7.large", "ecs.e.large"]),
        # ecs.u.large is listed only here, and answers only in r1
        **listed("r3", ["ecs.u.large"]),
    }
    answers = {
        ("r1", "ecs.g7.large"): ["cloud_essd"],
        ("r2", "ecs.g7.large"): ["cloud", "cloud_essd"],
        ("r1", "ecs.n4.large"): ["cloud_efficiency", "cloud_ssd"],
        # failed in r1, answered in r2
        ("r1", "ecs.e.large"): _api_error("InternalError"),
        ("r2", "ecs.e.large"): ["cloud_essd_entry"],
        # empty answer where listed: second pass asks the other regions too
        ("r1", "ecs.x.large"): [],
        ("r2", "ecs.x.large"): [],
        ("r3", "ecs.x.large"): [],
        ("r3", "ecs.u.large"): [],
        ("r1", "ecs.u.large"): ["cloud_ssd"],
        ("r2", "ecs.u.large"): [],
    }
    calls = []

    def client(region_id):
        def describe(request, runtime):
            calls.append((region_id, request.instance_type))
            assert request.destination_resource == "DataDisk"
            answer = answers[(region_id, request.instance_type)]
            if isinstance(answer, Exception):
                raise answer
            return _data_disk_response(answer)

        return SimpleNamespace(describe_available_resource_with_options=describe)

    vendor = Mock(vendor_id="alicloud")
    with patch(
        "sc_crawler.vendors._alicloud._ecs_clients",
        return_value={r: client(r) for r in ("r1", "r2", "r3")},
    ):
        result = _get_instance_type_disk_categories(vendor, availability)
    assert result == {
        "ecs.g7.large": ["cloud", "cloud_essd"],
        "ecs.n4.large": ["cloud_efficiency", "cloud_ssd"],
        "ecs.e.large": ["cloud_essd_entry"],
        "ecs.u.large": ["cloud_ssd"],
    }
    # first pass: the listed pairs (7); second pass: the types without an answer
    # (x, u) in their other regions (x: r2 and r3, u: r1 and r2); answered types are not
    # asked again
    assert len(calls) == len(set(calls)) == 7 + 4
    assert sorted(calls[7:]) == [
        ("r1", "ecs.u.large"),
        ("r2", "ecs.u.large"),
        ("r2", "ecs.x.large"),
        ("r3", "ecs.x.large"),
    ]
    vendor.log.assert_called_once()
    assert "1 of 7" in vendor.log.call_args.args[0]


def _listed(type_id):
    return {"r1": [_availability_zone("r1a", "InstanceType", [(type_id, "WithStock")])]}


def test_alicloud_instance_type_disk_categories_raises_non_api_errors():
    def describe(request, runtime):
        raise AttributeError("changed SDK")

    with patch(
        "sc_crawler.vendors._alicloud._ecs_clients",
        return_value={
            "r1": SimpleNamespace(describe_available_resource_with_options=describe)
        },
    ):
        with pytest.raises(AttributeError):
            _get_instance_type_disk_categories(
                Mock(vendor_id="alicloud"), _listed("ecs.g7.large")
            )


def test_alicloud_instance_type_disk_categories_raises_on_missing_instance_type():
    zone = _availability_zone("r1a", "InstanceType", [("ecs.g7.large", "WithStock")])
    # a listed item without the instance type: fail loudly, never ask for None
    supported = zone["AvailableResources"]["AvailableResource"][0]["SupportedResources"]
    supported["SupportedResource"].append({"StatusCategory": "WithoutStock"})
    with patch(
        "sc_crawler.vendors._alicloud._ecs_clients",
        return_value={"r1": SimpleNamespace()},
    ):
        with pytest.raises(KeyError, match="Value"):
            _get_instance_type_disk_categories(
                Mock(vendor_id="alicloud"), {"r1": [zone]}
            )


def test_alicloud_instance_type_disk_categories_retries_transient_errors():
    responses = [
        _api_error("Throttling.User"),
        _network_error("Read timed out."),
        _data_disk_response(["cloud_essd"]),
    ]

    def describe(request, runtime):
        response = responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response

    vendor = Mock(vendor_id="alicloud")
    with (
        patch(
            "sc_crawler.vendors._alicloud._ecs_clients",
            return_value={
                "r1": SimpleNamespace(describe_available_resource_with_options=describe)
            },
        ),
        patch("sc_crawler.vendors._alicloud.sleep") as sleep,
    ):
        result = _get_instance_type_disk_categories(vendor, _listed("ecs.g7.large"))
    assert result == {"ecs.g7.large": ["cloud_essd"]}
    assert sleep.call_count == 2
    vendor.log.assert_not_called()


def _price_client(prices):
    """DescribePrice client returning hourly prices of 100 GB disks, by category."""

    def describe(request, runtime):
        assert request.resource_type == "disk"
        assert request.price_unit == "Hour"
        disk = request.data_disk[0]
        answer = prices[(request.region_id, disk.category)]
        if isinstance(answer, Exception):
            raise answer
        price = SimpleNamespace(original_price=answer * disk.size / 100, currency="USD")
        return SimpleNamespace(
            body=SimpleNamespace(price_info=SimpleNamespace(price=price))
        )

    return SimpleNamespace(describe_price_with_options=describe)


def _storage_prices(clients):
    """inventory_storage_prices with DescribePrice clients and no SKU prices."""
    vendor = Mock(vendor_id="alicloud")
    with (
        patch("sc_crawler.vendors._alicloud._get_storage_sku_prices", return_value=[]),
        patch("sc_crawler.vendors._alicloud._ecs_clients", return_value=clients),
    ):
        return vendor, inventory_storage_prices(vendor)


def test_alicloud_describe_price_storage_prices():
    prices = {
        ("r1", "cloud_auto"): 0.02512,
        ("r1", "cloud_essd_entry"): 0.01063,
        # not sold in the region: skipped, no warning
        ("r2", "cloud_auto"): _api_error("PriceNotFound"),
        ("r2", "cloud_essd_entry"): 0.01,
    }
    client = _price_client(prices)
    with patch("sc_crawler.vendors._alicloud.logger") as logger:
        vendor, items = _storage_prices({"r1": client, "r2": client})
    logger.warning.assert_not_called()
    by_key = {(i["region_id"], i["storage_id"]): i for i in items}
    assert set(by_key) == {
        ("r1", "cloud_auto"),
        ("r1", "cloud_essd_entry"),
        ("r2", "cloud_essd_entry"),
    }
    # 0.02512 USD per 100 GiB and hour, 730 hours a month, per GB
    assert by_key[("r1", "cloud_auto")]["price"] == pytest.approx(0.183376 / _GIB_TO_GB)
    assert by_key[("r1", "cloud_essd_entry")]["price"] == pytest.approx(
        0.077599 / _GIB_TO_GB
    )
    assert by_key[("r1", "cloud_auto")]["unit"] == PriceUnit.GB_MONTH
    assert by_key[("r1", "cloud_auto")]["currency"] == "USD"
    vendor.log.assert_called_once()
    assert "cloud_auto in r2" in vendor.log.call_args.args[0]


def test_alicloud_describe_price_errors_retry_and_empty_answer():
    answers = {
        # throttled once, then an answer without price
        "cloud_auto": [
            _api_error("Throttling.User"),
            SimpleNamespace(body=SimpleNamespace(price_info=None)),
        ],
        # other API error
        "cloud_essd_entry": [_api_error("InternalError")],
    }

    def describe(request, runtime):
        response = answers[request.data_disk[0].category].pop(0)
        if isinstance(response, Exception):
            raise response
        return response

    client = SimpleNamespace(describe_price_with_options=describe)
    with (
        patch("sc_crawler.vendors._alicloud.sleep") as sleep,
        patch("sc_crawler.vendors._alicloud.logger") as logger,
    ):
        _, items = _storage_prices({"r1": client})
    assert items == []
    sleep.assert_called_once()
    # empty answer and other API error: warned
    assert logger.warning.call_count == 2


def test_alicloud_compatible_storage_ids():
    assert _compatible_storage_ids(["cloud_efficiency", "ephemeral_ssd"]) == [
        "cloud_efficiency"
    ]
    assert _compatible_storage_ids(["ephemeral_ssd"]) == []
    # temporary and undocumented categories are left out without warning, unknown
    # ones with a warning once
    _warn_unknown_disk_category.cache_clear()
    with patch("sc_crawler.vendors._alicloud.logger") as logger:
        assert _compatible_storage_ids(["cloud_new", "cloud_new"]) == []
        assert _compatible_storage_ids(["cloud_new"]) == []
    logger.warning.assert_called_once()
    assert "cloud_new" in logger.warning.call_args.args[0]
    assert _compatible_storage_ids(
        [
            "cloud_auto",
            "cloud_essd_entry",
            "elastic_ephemeral_disk_standard",
            "cloud_xssd",
        ]
    ) == ["cloud_auto", "cloud_essd_entry"]
    assert _compatible_storage_ids([]) == []


def test_alicloud_disk_category_mapping_matches_storage_ids():
    storage_ids = {s["storage_id"] for s in inventory_storages(Mock(vendor_id="a"))}
    mapped = {i for ids in _DISK_CATEGORY_TO_STORAGE_IDS.values() for i in ids}
    assert mapped == storage_ids


def test_alicloud_autopl_and_entry_storages():
    by_id = {s["storage_id"]: s for s in inventory_storages(Mock(vendor_id="a"))}
    auto, entry = by_id["cloud_auto"], by_id["cloud_essd_entry"]
    # GiB in the docs, GB here
    assert (auto["min_size"], auto["max_size"]) == (1, 70369)
    assert (entry["min_size"], entry["max_size"]) == (11, 35184)
    assert auto["storage_type"].value == "ssd"
    # the price covers the baseline only
    assert auto["max_iops"] == 50000
    assert "not included in the price" in auto["description"]


def test_alicloud_essd_descriptions_name_the_api_values():
    by_id = {s["storage_id"]: s for s in inventory_storages(Mock(vendor_id="a"))}
    for pl in range(4):
        description = by_id[f"cloud_essd-pl{pl}"]["description"]
        assert f"DiskCategory cloud_essd, PerformanceLevel PL{pl}" in description
    # other categories are the API value as is
    assert "PerformanceLevel" not in by_id["cloud_ssd"]["description"]


def test_alicloud_gpu_memory_by_spec_only_when_unambiguous():
    instance_types = [
        {"InstanceTypeId": "ecs.gn7s-c8g1.2xlarge", "GPUSpec": "NVIDIA A30"},
        {"InstanceTypeId": "x", "GPUSpec": "NVIDIA A30", "GPUMemorySize": 24},
        {"InstanceTypeId": "y", "GPUSpec": "NVIDIA V100", "GPUMemorySize": 16},
        {"InstanceTypeId": "z", "GPUSpec": "NVIDIA V100", "GPUMemorySize": 32.0},
        {"InstanceTypeId": "ecs.gn4.8xlarge", "GPUSpec": "NVIDIA M40"},
        {"InstanceTypeId": "ecs.g7nex.large", "GPUSpec": ""},
    ]
    assert _gpu_memory_by_spec(instance_types) == {"NVIDIA A30": 24.0}


def test_alicloud_server_lifecycle_keeps_out_of_stock_types_active():
    lifecycle = _ALICLOUD_STATUS_CATEGORY_TO_SERVER_LIFECYCLE
    assert (
        server_status_from_availability_categories({"WithoutStock"}, lifecycle)
        == Status.ACTIVE
    )
    assert (
        server_status_from_availability_categories({"ClosedWithoutStock"}, lifecycle)
        == Status.RETIRED
    )
    assert server_status_from_availability_categories(set(), lifecycle) == (
        Status.INACTIVE
    )
    # per-zone prices still follow the stock
    assert not _ALICLOUD_STATUS_CATEGORY_TO_SERVER_STATUS["WithoutStock"].is_orderable


@pytest.mark.parametrize(
    "gpu_model,gpu_count,expected",
    [
        ("T4", 1, AcceleratorType.GPU),
        (None, 1, AcceleratorType.GPU),
        ("VG1000", 1, AcceleratorType.GPU),
        ("T4", 0, None),
        ("VU9P", 1, AcceleratorType.FPGA),
        ("Arria 10 GX 1150", 1, AcceleratorType.FPGA),
        ("AGF027", 1, AcceleratorType.FPGA),
        ("T408", 12, AcceleratorType.VPU),
        ("ALINPU 800", 4, AcceleratorType.NPU),
        ("PPU 810", 1, AcceleratorType.NPU),
        ("A910E", 8, AcceleratorType.NPU),
        ("A910X", 8, AcceleratorType.NPU),
        ("A910Z", 8, AcceleratorType.NPU),
    ],
)
def test_accelerator_type(gpu_model, gpu_count, expected):
    """GPUSpec models map to their accelerator type, defaulting to GPU."""
    assert _accelerator_type(gpu_model, gpu_count) == expected


@pytest.mark.parametrize(
    "family,expected",
    [
        ("ecs.gn8v", "NVIDIA"),
        ("ecs.ebmgn7t", "NVIDIA"),
        ("ecs.ebmgp7", None),
        ("ecs.av8m", None),
        (None, None),
    ],
)
def test_gpu_manufacturer_of_family(family, expected):
    assert _gpu_manufacturer_of_family(family) == expected


def test_alicloud_inventory_storage_prices_per_gb():
    skus = [
        {
            "SkuFactorMap": {
                "datadisk_category": "cloud_essd",
                "datadisk_performance_level": "PL1",
                "vm_region_no": "r1",
            },
            "CskuPriceList": [
                {"Price": "0.0002", "PriceType": "hourPrice", "Currency": "USD"}
            ],
        }
    ]
    vendor = Mock(vendor_id="alicloud")
    with (
        patch(
            "sc_crawler.vendors._alicloud._get_storage_sku_prices", return_value=skus
        ),
        patch(
            "sc_crawler.vendors._alicloud.get_region_by_id",
            return_value=Mock(region_id="r1"),
        ),
        patch("sc_crawler.vendors._alicloud._ecs_clients", return_value={}),
    ):
        items = inventory_storage_prices(vendor)
    assert items[0]["storage_id"] == "cloud_essd-pl1"
    # per GiB and hour in the API, per GB and month here
    assert items[0]["price"] == pytest.approx(0.0002 * 730 / _GIB_TO_GB)
    assert len(items) == 1


def _rds_zone(zone_id, categories, version="17.0"):
    return {
        "ZoneId": zone_id,
        "SupportedEngines": [
            {
                "Engine": "PostgreSQL",
                "SupportedEngineVersions": [
                    {
                        "Version": version,
                        "SupportedCategorys": [
                            {
                                "Category": category,
                                "SupportedStorageTypes": [
                                    {"StorageType": storage_type}
                                    for storage_type in storage_types
                                ],
                            }
                            for category, storage_types in categories.items()
                        ],
                    }
                ],
            }
        ],
    }


def test_alicloud_parse_rds_available_zones():
    offers = _parse_rds_available_zones(
        [
            # pair of zones, listed on their own as well
            _rds_zone("eu-central-1MAZ1(a,b)", {"HighAvailability": ["cloud_essd"]}),
            _rds_zone(
                "eu-central-1a",
                {
                    "cluster": ["cloud_essd", "cloud_auto"],
                    # phased-out disk types are not tracked
                    "HighAvailability": ["local_ssd", "cloud_ssd", "cloud_essd"],
                    "AlwaysOn": ["cloud_essd"],
                },
            ),
            _rds_zone("eu-central-1a", {"cluster": ["cloud_essd"]}, version="14.0"),
            _rds_zone("eu-central-1b", {"Basic": ["local_ssd"]}),
        ]
    )
    assert offers == {
        "cluster": {
            "eu-central-1a": {
                "versions": ["17.0", "14.0"],
                "storage_types": ["cloud_essd", "cloud_auto"],
                # disk types of each version
                "version_storage_types": {
                    "17.0": ["cloud_essd", "cloud_auto"],
                    "14.0": ["cloud_essd"],
                },
            }
        },
        "ha": {
            "eu-central-1a": {
                "versions": ["17.0"],
                "storage_types": ["cloud_essd"],
                "version_storage_types": {"17.0": ["cloud_essd"]},
            }
        },
    }


def test_alicloud_parse_rds_price_uses_unit_fees_in_cents():
    price = _parse_rds_price(
        {
            "PriceInfo": {
                "Currency": "USD",
                "OrderLines": {
                    "0": {
                        "moduleInstance": [
                            {
                                "moduleCode": "rds_storage",
                                "pricingModule": True,
                                "originUnitFee": "0.06",
                                "standPrice": 6.0,
                            },
                            {
                                "moduleCode": "rds_class",
                                "pricingModule": True,
                                "originUnitFee": "8.27",
                                "standPrice": 8.27,
                            },
                            {
                                "moduleCode": "rds_region",
                                "pricingModule": False,
                                "standPrice": 0,
                            },
                        ]
                    }
                },
            }
        }
    )
    assert price["currency"] == "USD"
    assert price["modules"] == pytest.approx(
        {"rds_storage": 0.0006, "rds_class": 0.0827}
    )
    assert _parse_rds_price({}) == {"currency": None, "modules": {}}


@pytest.mark.parametrize(
    "memory_class,expected",
    [
        (" 4GB（通用型）", 4096),
        ("16G (Intel SGX 安全增强)", 16384),
        (" 32GB（即将停售）", 32768),
        (" 24G（通用型）", 24576),
        ("", None),
    ],
)
def test_alicloud_rds_class_memory(memory_class, expected):
    assert _rds_class_memory({"MemoryClass": memory_class}) == expected


@pytest.mark.parametrize(
    "memory_class,orderable,expected",
    [
        (" 4GB（通用型）", True, Status.ACTIVE),
        (" 4GB（即将停售）", True, Status.PLANNED_FOR_RETIREMENT),
        (" 256GB（已停售）", True, Status.PLANNED_FOR_RETIREMENT),
        (" 256GB（已停售）", False, Status.RETIRED),
        # not orderable without an end of sale note: unknown, not listed
        (" 4GB（通用型）", False, None),
    ],
)
def test_alicloud_rds_class_status(memory_class, orderable, expected):
    assert _rds_class_status({"MemoryClass": memory_class}, orderable) == expected


@pytest.mark.parametrize(
    "cpu,expected", [("2", 2), ("4 ", 4), ("N/A", None), ("", None), (None, None)]
)
def test_alicloud_rds_class_vcpus(cpu, expected):
    assert _rds_class_vcpus({"Cpu": cpu}) == expected


def test_alicloud_rds_class_editions_prefer_the_end_of_sale_note():
    """The end of sale is not noted in all regions listing the instance type."""
    plain = {"ClassCode": "pg.x", "category": "Basic", "MemoryClass": " 4GB（通用型）"}
    noted = {**plain, "MemoryClass": " 4GB（即将停售）"}
    for specs in (
        {"r1": {"pg.x": plain}, "r2": {"pg.x": noted}, "r3": None},
        {"r1": {"pg.x": noted}, "r2": {"pg.x": plain}},
    ):
        assert _rds_class_editions(specs) == {"pg.x": ("basic", noted)}


def _rds_spec(class_code, category, group="通用型", cpu="2", memory=" 4GB", **kwargs):
    spec = {
        "ClassCode": class_code,
        "ClassGroup": group,
        "Cpu": cpu,
        "MemoryClass": memory,
        **kwargs,
    }
    if category:
        spec["category"] = category
    return spec


_RDS_PARAMS = {
    "zones": [
        {
            "zone_id": "eu-central-1a",
            "engine_version": "17.0",
            "storage_type": "cloud_essd",
        }
    ],
    "versions": ["14.0", "17.0"],
    "zone_versions": {"eu-central-1a": ["17.0", "14.0"]},
    "storage_ranges": {},
}
_RDS_PARAMS_MULTI_ZONE = {
    **_RDS_PARAMS,
    "zones": [
        *_RDS_PARAMS["zones"],
        {**_RDS_PARAMS["zones"][0], "zone_id": "eu-central-1b"},
    ],
    "zone_versions": {"eu-central-1a": ["17.0"], "eu-central-1b": ["17.0"]},
}
_RDS_STORAGE_TYPES_OFFERED = ["cloud_essd", "cloud_auto", "cloud_essd2", "cloud_essd3"]
_RDS_ZONE_OFFER = {
    "versions": ["14.0", "17.0"],
    "storage_types": _RDS_STORAGE_TYPES_OFFERED,
    "version_storage_types": {
        "14.0": _RDS_STORAGE_TYPES_OFFERED,
        "17.0": _RDS_STORAGE_TYPES_OFFERED,
    },
}
_RDS_OFFERS = {
    "eu-central-1": {
        "complete": True,
        "zones": {
            "basic": {"eu-central-1a": _RDS_ZONE_OFFER},
            "ha": {
                "eu-central-1a": _RDS_ZONE_OFFER,
                "eu-central-1b": _RDS_ZONE_OFFER,
            },
            "cluster": {
                "eu-central-1a": _RDS_ZONE_OFFER,
                "eu-central-1b": _RDS_ZONE_OFFER,
            },
        },
        "classes": {
            "basic": {"pg.n2.2c.1m": _RDS_PARAMS, "pg.n2.medium.1": _RDS_PARAMS},
            "ha": {
                # not orderable with the older engine version
                "pg.x4.large.2c": {**_RDS_PARAMS_MULTI_ZONE, "versions": ["17.0"]},
                # orderable in a single zone of the two offering the edition
                "pg.n2.2c.2m": _RDS_PARAMS,
            },
            "cluster": {
                "pg.x2e.medium.xc": _RDS_PARAMS_MULTI_ZONE,
                # orderable, but not listed by ListClasses
                "pg.n2.small.xc": _RDS_PARAMS,
            },
        },
    },
    # region without RDS for PostgreSQL
    "cn-nanjing": {"complete": True, "zones": {}, "classes": {}},
}
_RDS_SPECS = {
    "eu-central-1": {
        "pg.n2.2c.1m": _rds_spec(
            "pg.n2.2c.1m", "Basic", memory=" 4G（通用型）", ReferencePrice="8.27"
        ),
        "pg.n2.medium.1": _rds_spec(
            "pg.n2.medium.1", "Basic", memory=" 4GB（即将停售）", ReferencePrice="8.27"
        ),
        "pg.n8.8xlarge.1": _rds_spec(
            "pg.n8.8xlarge.1", "Basic", cpu="64", memory=" 512GB（已停售）"
        ),
        "pg.n2.2c.2m": _rds_spec("pg.n2.2c.2m", "HighAvailability"),
        "pg.x4.large.2c": _rds_spec(
            "pg.x4.large.2c",
            "HighAvailability",
            group="独享套餐",
            cpu="4 ",
            memory=" 16GB（独享）",
            ReferencePrice="76.34",
        ),
        "pg.x2e.medium.xc": _rds_spec(
            "pg.x2e.medium.xc",
            "Cluster",
            group="独享套餐",
            memory=" 4GB（独享型）",
            InstructionSetArch="arm",
        ),
        # not orderable and no end of sale note: skipped
        "pg.x4t.large.2c": _rds_spec(
            "pg.x4t.large.2c", "HighAvailability", group="Intel SGX 安全增强"
        ),
        # legacy instance type without an edition: skipped
        "rds.pg.s1.small": _rds_spec("rds.pg.s1.small", None, ReferencePrice="8.1"),
    },
    # ListClasses also returns instance types in regions without RDS
    "cn-nanjing": {
        "pg.n2.2c.1m": _rds_spec("pg.n2.2c.1m", "Basic", ReferencePrice="5.1"),
    },
}


def _rds_patches(rds_offers=_RDS_OFFERS, rds_specs=_RDS_SPECS):
    return (
        patch("sc_crawler.vendors._alicloud._get_rds_offers", return_value=rds_offers),
        patch(
            "sc_crawler.vendors._alicloud._get_rds_class_specs",
            return_value=rds_specs,
        ),
        patch(
            "sc_crawler.vendors._alicloud._rds_clients",
            return_value={region_id: Mock() for region_id in _RDS_OFFERS},
        ),
    )


def _inventory_rds_databases(rds_offers=_RDS_OFFERS, rds_specs=_RDS_SPECS):
    vendor = Mock(vendor_id="alicloud", session=None)
    offers, specs, clients = _rds_patches(rds_offers, rds_specs)
    with offers, specs, clients:
        rows = inventory_databases(vendor)
    return vendor, {row["database_id"]: row for row in rows}


def test_alicloud_inventory_databases_maps_editions_and_lifecycle():
    vendor, rows = _inventory_rds_databases()
    assert sorted(rows) == [
        "pg.n2.2c.1m",
        "pg.n2.2c.2m",
        "pg.n2.medium.1",
        "pg.n8.8xlarge.1",
        "pg.x2e.medium.xc",
        "pg.x4.large.2c",
    ]
    # orderable instance type without specs is reported once
    vendor.log.assert_called_once()
    assert "pg.n2.small.xc" in vendor.log.call_args.args[0]

    basic = rows["pg.n2.2c.1m"]
    assert basic["status"] == Status.ACTIVE
    assert basic["family"] == "General Purpose"
    # the series is the edition, as in the "Series" column of the docs
    assert basic["series"] == "Basic"
    assert basic["vcpus"] == 2
    assert basic["memory_amount"] == 4096
    assert basic["description"] == (
        "General Purpose Basic Edition (2 vCPUs, 4 GiB RAM)"
    )
    assert basic["api_reference_object"] == {
        "engine": "PostgreSQL",
        "instance_type": "pg.n2.2c.1m",
        "category": "Basic",
    }
    assert basic["engine_versions"] == ["14", "17"]
    assert basic["ha"] == [DatabaseHaLevel.NONE]
    assert basic["ha_strategy"] == [DatabaseHaStrategy.NONE]
    assert basic["max_read_replicas"] == 0
    # no log backups, so no point-in-time restore
    assert basic["scheduled_backups"] is True
    assert basic["continuous_backups"] == 0
    assert basic["sla"] is None
    assert basic["compatible_storage_ids"] == [
        "cloud_essd-basic",
        "cloud_essd2-basic",
        "cloud_essd3-basic",
        "cloud_auto-basic",
    ]
    # 10 GiB (Premium ESSD) to 64000 GiB, in GB
    assert basic["storage_extra_min"] == 11
    assert basic["storage_extra_max"] == 68719
    # service key only on general-purpose instance types
    assert (
        DatabaseSecurityFeature.CUSTOMER_MANAGED_KEYS not in basic["security_features"]
    )

    assert rows["pg.n2.medium.1"]["status"] == Status.PLANNED_FOR_RETIREMENT
    assert rows["pg.n8.8xlarge.1"]["status"] == Status.RETIRED

    ha = rows["pg.x4.large.2c"]
    assert ha["family"] == "Dedicated"
    assert ha["series"] == "High-availability"
    assert ha["vcpus"] == 4
    assert ha["memory_amount"] == 16384
    assert ha["ha"] == [DatabaseHaLevel.MULTI_ZONE, DatabaseHaLevel.SINGLE_ZONE]
    assert ha["ha_strategy"] == [DatabaseHaStrategy.PASSIVE_STANDBY]
    assert ha["max_read_replicas"] == 32
    assert ha["continuous_backups"] == 730
    # only the engine versions the instance type is orderable with
    assert ha["engine_versions"] == ["17"]
    assert rows["pg.n8.8xlarge.1"]["engine_versions"] == []
    assert ha["sla"] == 99.99
    assert DatabaseSecurityFeature.CUSTOMER_MANAGED_KEYS in ha["security_features"]
    assert rows["pg.n2.2c.2m"]["sla"] == 99.95

    cluster = rows["pg.x2e.medium.xc"]
    assert cluster["series"] == "Cluster"
    assert cluster["ha_strategy"] == [DatabaseHaStrategy.READABLE_CLUSTER]
    assert cluster["max_read_replicas"] == 8
    assert cluster["description"] == (
        "Dedicated Cluster Edition (2 vCPUs, 4 GiB RAM, ARM)"
    )
    assert cluster["api_reference_object"]["category"] == "cluster"
    assert cluster["compatible_storage_ids"][0] == "cloud_essd-cluster"


def test_alicloud_inventory_database_prices_by_edition():
    vendor, rows = _inventory_rds_databases()
    vendor.databases = [
        Mock(
            database_id=row["database_id"],
            status=row["status"],
            api_reference_object=row["api_reference_object"],
        )
        for row in rows.values()
    ]

    def fetch_price(class_code, **kwargs):
        # pg.n2.2c.2m is listed as available, but has no pricing plan
        if class_code == "pg.n2.2c.2m":
            return None
        # matching the reference prices
        price = {"pg.n2.2c.1m": 0.0827, "pg.x4.large.2c": 0.7634}.get(class_code)
        return {"currency": "USD", "modules": {"rds_class": price or 0.071}}

    offers, specs, clients = _rds_patches()
    with (
        offers,
        specs,
        clients,
        patch(
            "sc_crawler.vendors._alicloud._fetch_rds_price", side_effect=fetch_price
        ) as fetch,
    ):
        prices = inventory_database_prices(vendor)
    # for the orderable instance types without a reference price, and the first
    # one with a reference price in each edition to check it
    assert sorted(call.kwargs["class_code"] for call in fetch.call_args_list) == [
        "pg.n2.2c.1m",
        "pg.n2.2c.2m",
        "pg.x2e.medium.xc",
        "pg.x4.large.2c",
    ]
    assert {price["region_id"] for price in prices} == {"eu-central-1"}
    by_key = {
        (price["database_id"], price["ha"], price["ha_strategy"]): price["price"]
        for price in prices
    }
    assert by_key == pytest.approx(
        {
            # single zone offering the Basic Edition
            ("pg.n2.2c.1m", DatabaseHaLevel.NONE, DatabaseHaStrategy.NONE): 0.0827,
            ("pg.n2.medium.1", DatabaseHaLevel.NONE, DatabaseHaStrategy.NONE): 0.0827,
            # both nodes are covered by the price, in one or two zones
            (
                "pg.x4.large.2c",
                DatabaseHaLevel.MULTI_ZONE,
                DatabaseHaStrategy.PASSIVE_STANDBY,
            ): 0.7634,
            (
                "pg.x4.large.2c",
                DatabaseHaLevel.SINGLE_ZONE,
                DatabaseHaStrategy.PASSIVE_STANDBY,
            ): 0.7634,
            # billed per node, stored for 2 nodes
            (
                "pg.x2e.medium.xc",
                DatabaseHaLevel.MULTI_ZONE,
                DatabaseHaStrategy.READABLE_CLUSTER,
            ): 0.142,
            (
                "pg.x2e.medium.xc",
                DatabaseHaLevel.SINGLE_ZONE,
                DatabaseHaStrategy.READABLE_CLUSTER,
            ): 0.142,
        }
    )


def test_alicloud_inventory_database_storages_and_prices():
    vendor = Mock(vendor_id="alicloud")
    storages = {
        storage["database_storage_id"]: storage
        for storage in inventory_database_storages(vendor)
    }
    assert len(storages) == 12
    assert storages["cloud_essd-ha"]["name"] == "ESSD PL1 (High-availability Edition)"
    assert storages["cloud_essd-ha"]["min_size"] == 21
    assert storages["cloud_essd3-basic"]["min_size"] == 1611
    assert "2 nodes" in storages["cloud_auto-cluster"]["description"]
    vendor.database_storages = [
        Mock(database_storage_id=storage_id) for storage_id in storages
    ]

    unit_prices = {"basic": 0.0006, "ha": 0.001, "cluster": 0.0004}

    def fetch_price(edition_id, storage_type, **kwargs):
        if storage_type != "cloud_essd":
            return None
        return {"currency": "USD", "modules": {"rds_storage": unit_prices[edition_id]}}

    offers, specs, clients = _rds_patches()
    with (
        offers,
        specs,
        clients,
        patch("sc_crawler.vendors._alicloud._fetch_rds_price", side_effect=fetch_price),
    ):
        prices = inventory_database_storage_prices(vendor)
    assert {
        price["database_storage_id"]: price["price"] for price in prices
    } == pytest.approx(
        {
            "cloud_essd-basic": 0.0006 * 730,
            "cloud_essd-ha": 0.001 * 730,
            # per node, stored for 2 nodes
            "cloud_essd-cluster": 0.0004 * 2 * 730,
        }
    )
    assert {price["region_id"] for price in prices} == {"eu-central-1"}


@pytest.mark.parametrize(
    "rds_offers,rds_specs",
    [
        (
            {
                **_RDS_OFFERS,
                "eu-west-1": {"complete": False, "zones": {}, "classes": {}},
            },
            {**_RDS_SPECS, "eu-west-1": _RDS_SPECS["eu-central-1"]},
        ),
        (_RDS_OFFERS, {**_RDS_SPECS, "eu-west-1": None}),
    ],
)
def test_alicloud_inventory_databases_skip_the_failed_regions(rds_offers, rds_specs):
    """A region failing to be looked up does not drop the instance types
    found in the other regions."""
    _, complete_rows = _inventory_rds_databases()
    vendor, rows = _inventory_rds_databases(rds_offers, rds_specs)
    assert rows == complete_rows
    assert any(
        "not known in the regions eu-west-1," in call.args[0]
        for call in vendor.log.call_args_list
    )


def test_alicloud_inventory_databases_features_by_edition_and_family():
    vendor, rows = _inventory_rds_databases()
    assert rows["pg.n2.2c.1m"]["connection_pool"] is True
    assert rows["pg.x4.large.2c"]["connection_pool"] is True
    # no PgBouncer in the Cluster Edition
    assert rows["pg.x2e.medium.xc"]["connection_pool"] is False
    for family in ("General Purpose", None, "Unknown"):
        assert (
            DatabaseSecurityFeature.CUSTOMER_MANAGED_KEYS
            not in _rds_security_features(family)
        )
    for family in ("Dedicated", "Security Enhanced"):
        assert DatabaseSecurityFeature.CUSTOMER_MANAGED_KEYS in _rds_security_features(
            family
        )


def test_alicloud_rds_region_prices_try_more_zones():
    params = [
        {"zone_id": zone_id, "engine_version": "17.0", "storage_type": "cloud_essd"}
        for zone_id in ("a", "b", "c", "d")
    ]
    offer = {"classes": {"ha": {"pg.x": {"zones": params, "versions": ["17.0"]}}}}

    def fetch_price(zone_id, **kwargs):
        if zone_id == "b":
            return {"currency": "USD", "modules": {"rds_class": 0.5}}
        return None

    with patch(
        "sc_crawler.vendors._alicloud._fetch_rds_price", side_effect=fetch_price
    ) as fetch:
        prices = _rds_region_prices(Mock(), "r", offer, {}, {"pg.x": "ha"})
    assert prices == ({"pg.x": (0.5, "USD")}, set())
    assert [call.kwargs["zone_id"] for call in fetch.call_args_list] == ["a", "b"]

    with patch(
        "sc_crawler.vendors._alicloud._fetch_rds_price", return_value=None
    ) as fetch:
        # not sold
        assert _rds_region_prices(Mock(), "r", offer, {}, {"pg.x": "ha"}) == ({}, set())
    # bounded
    assert fetch.call_count == 3

    def fetch_unavailable(zone_id, **kwargs):
        if zone_id == "a":
            raise _RdsPriceUnavailable("Throttling.User")
        return None

    with patch(
        "sc_crawler.vendors._alicloud._fetch_rds_price", side_effect=fetch_unavailable
    ):
        # not priced due to transient errors
        assert _rds_region_prices(Mock(), "r", offer, {}, {"pg.x": "ha"}) == (
            {},
            {"pg.x"},
        )


def test_alicloud_rds_region_prices_check_the_reference_prices():
    params = [{"zone_id": "a", "engine_version": "17.0", "storage_type": "cloud_essd"}]
    available = {"zones": params, "versions": ["17.0"]}
    offer = {"classes": {"cluster": {"pg.x": available, "pg.y": available}}}
    editions = {"pg.x": "cluster", "pg.y": "cluster"}
    specs = {"pg.x": {"ReferencePrice": "13.8"}, "pg.y": {"ReferencePrice": "20"}}
    unit_prices = {"pg.x": 0.069, "pg.y": 0.1}

    def fetch_price(class_code, **kwargs):
        return {"currency": "USD", "modules": {"rds_class": unit_prices[class_code]}}

    # the reference price is for both nodes, not per node: not used
    with (
        patch(
            "sc_crawler.vendors._alicloud._fetch_rds_price", side_effect=fetch_price
        ) as fetch,
        patch("sc_crawler.vendors._alicloud.logger") as logger,
    ):
        assert _rds_region_prices(Mock(), "r", offer, specs, editions) == (
            {"pg.x": (0.069, "USD"), "pg.y": (0.1, "USD")},
            set(),
        )
    assert fetch.call_count == 2
    logger.warning.assert_called_once()

    # matching: used for the rest of the edition
    specs = {"pg.x": {"ReferencePrice": "6.9"}, "pg.y": {"ReferencePrice": "10.5"}}
    with patch(
        "sc_crawler.vendors._alicloud._fetch_rds_price", side_effect=fetch_price
    ) as fetch:
        assert _rds_region_prices(Mock(), "r", offer, specs, editions) == (
            {"pg.x": (0.069, "USD"), "pg.y": (0.105, "USD")},
            set(),
        )
    assert [call.kwargs["class_code"] for call in fetch.call_args_list] == ["pg.x"]


def test_alicloud_rds_region_prices_stop_when_the_endpoint_is_unavailable():
    params = [{"zone_id": "a", "engine_version": "17.0", "storage_type": "cloud_essd"}]
    available = {"zones": params, "versions": ["17.0"]}
    offer = {"classes": {"ha": {"pg.x": available, "pg.y": available}}}
    editions = {"pg.x": "ha", "pg.y": "ha"}
    with patch(
        "sc_crawler.vendors._alicloud._fetch_rds_price",
        side_effect=_RdsEndpointUnavailable("Read timed out"),
    ) as fetch:
        assert _rds_region_prices(Mock(), "r", offer, {}, editions) == (
            {},
            {"pg.x", "pg.y"},
        )
    assert fetch.call_count == 1


def test_alicloud_inventory_databases_unknown_family():
    rds_specs = {
        "eu-central-1": {
            class_code: _rds_spec(class_code, "HighAvailability", group="新型")
            for class_code in ("pg.n2.2c.2m", "pg.x4.large.2c")
        }
    }
    vendor, rows = _inventory_rds_databases(rds_specs=rds_specs)
    for row in rows.values():
        assert row["family"] is None
        assert row["sla"] is None
        assert row["description"].startswith("High-availability Edition (")
    warnings = [c.args[0] for c in vendor.log.call_args_list if "新型" in c.args[0]]
    assert len(warnings) == 1


def test_alicloud_inventory_databases_storage_range_of_the_api():
    ranges = {"cloud_essd": (5, 128000)}
    rds_offers = {
        "eu-central-1": {
            **_RDS_OFFERS["eu-central-1"],
            "classes": {
                "basic": {"pg.n2.2c.1m": {**_RDS_PARAMS, "storage_ranges": ranges}}
            },
        }
    }
    _, rows = _inventory_rds_databases(rds_offers=rds_offers)
    assert rows["pg.n2.2c.1m"]["storage_extra_min"] == round(5 * _GIB_TO_GB)
    assert rows["pg.n2.2c.1m"]["storage_extra_max"] == round(128000 * _GIB_TO_GB)


def test_alicloud_inventory_database_prices_none_in_failed_regions():
    """A region failing to be looked up gets no prices, the others are priced."""
    vendor, rows = _inventory_rds_databases()
    vendor.databases = [
        Mock(
            database_id=row["database_id"],
            status=row["status"],
            api_reference_object=row["api_reference_object"],
        )
        for row in rows.values()
    ]
    rds_offers = {
        **_RDS_OFFERS,
        "eu-west-1": {"complete": False, "zones": {}, "classes": {}},
    }
    offers, specs, clients = _rds_patches(rds_offers)
    with (
        offers,
        specs,
        patch(
            "sc_crawler.vendors._alicloud._rds_clients",
            return_value={region_id: Mock() for region_id in rds_offers},
        ),
        patch(
            "sc_crawler.vendors._alicloud._fetch_rds_price",
            return_value={"currency": "USD", "modules": {"rds_class": 0.0827}},
        ),
    ):
        prices = inventory_database_prices(vendor)
    assert {price["region_id"] for price in prices} == {"eu-central-1"}
    assert "eu-west-1" in vendor.log.call_args.args[0]


def test_alicloud_inventory_databases_unknown_vcpus():
    rds_specs = {
        "eu-central-1": {
            "pg.n2.2c.1m": _rds_spec("pg.n2.2c.1m", "Basic", cpu="N/A"),
        }
    }
    vendor, rows = _inventory_rds_databases(rds_specs=rds_specs)
    assert rows["pg.n2.2c.1m"]["vcpus"] is None
    assert rows["pg.n2.2c.1m"]["description"] == (
        "General Purpose Basic Edition (4 GiB RAM)"
    )


def _rds_offers_client(zone_versions, orderable):
    """RDS client mock with the `{zone_id: [versions]}` of the Basic Edition,
    and the `{(zone_id, version): [class codes]}` orderable."""

    def engine(versions):
        return {
            "Engine": "PostgreSQL",
            "SupportedEngineVersions": [
                {
                    "Version": version,
                    "SupportedCategorys": [
                        {
                            "Category": "Basic",
                            "SupportedStorageTypes": [{"StorageType": "cloud_essd"}],
                        }
                    ],
                }
                for version in versions
            ],
        }

    client = Mock()
    client.describe_available_zones_with_options.return_value.body.to_map.return_value = {
        "AvailableZones": [
            {"ZoneId": zone_id, "SupportedEngines": [engine(versions)]}
            for zone_id, versions in zone_versions.items()
        ]
    }
    probes = []

    def available_classes(request, runtime):
        probes.append((request.zone_id, request.engine_version))
        found = orderable.get((request.zone_id, request.engine_version))
        if found is None:
            raise Exception(
                "Error: InvalidCondition.NotFound code: 404, No class found"
            )
        return Mock(
            body=Mock(
                to_map=Mock(
                    return_value={
                        "DBInstanceClasses": [
                            {
                                "DBInstanceClass": c,
                                # a smaller range in the zone z-b
                                "DBInstanceStorageRange": {
                                    "MinValue": 50 if request.zone_id == "z-b" else 20,
                                    "MaxValue": 32000
                                    if request.zone_id == "z-b"
                                    else 64000,
                                    "Step": 5,
                                },
                            }
                            for c in found
                        ]
                    }
                )
            )
        )

    client.describe_available_classes_with_options.side_effect = available_classes
    return client, probes


def test_alicloud_fetch_rds_offers_probes_each_older_version_once():
    """The newest and oldest versions in all zones, the rest once in any zone."""
    client, probes = _rds_offers_client(
        {
            "z-a": ["13.0", "14.0", "15.0", "16.0", "17.0"],
            "z-b": ["13.0", "14.0", "17.0"],
            "z-c": ["15.0", "16.0", "17.0"],
        },
        {
            ("z-a", "17.0"): ["pg.a"],
            ("z-b", "17.0"): ["pg.a"],
            ("z-c", "17.0"): ["pg.a"],
            # only orderable with a middle version not probed in its zone
            ("z-c", "16.0"): ["pg.missed"],
        },
    )
    classes = _fetch_rds_offers(client, "r")["classes"]["basic"]
    # known limitation of the compromise
    assert "pg.missed" not in classes
    assert sorted(probes) == [
        ("z-a", "13.0"),
        ("z-a", "14.0"),
        ("z-a", "16.0"),
        ("z-a", "17.0"),
        ("z-b", "13.0"),
        ("z-b", "17.0"),
        ("z-c", "15.0"),
        ("z-c", "17.0"),
    ]
    # the newest versions first
    assert probes[:3] == [("z-a", "17.0"), ("z-b", "17.0"), ("z-c", "17.0")]
    # the widest storage range of the zones, by the disk type probed
    assert classes["pg.a"]["storage_ranges"] == {"cloud_essd": (20, 64000)}


def test_alicloud_fetch_rds_offers_middle_versions_in_a_single_zone():
    """As in cn-shanghai: the Intel SGX instance types with PostgreSQL 13-15
    in 2 of the zones offering PostgreSQL 10-18."""
    versions = [f"{v}.0" for v in range(10, 19)]
    orderable = {(zone, "18.0"): ["pg.a"] for zone in ("z-b", "z-c", "z-l")}
    for version in ("13.0", "14.0", "15.0"):
        orderable[("z-b", version)] = ["pg.x4t.large.2c"]
        orderable[("z-l", version)] = ["pg.x4t.large.2c", "pg.x4t.2xlarge.2c"]
    client, probes = _rds_offers_client(
        {"z-b": versions, "z-c": versions, "z-l": versions}, orderable
    )
    classes = _fetch_rds_offers(client, "r")["classes"]["basic"]
    # the middle versions are only probed in the first zone offering the most
    # versions, then the newest one found in the other zones as well
    assert classes["pg.x4t.large.2c"]["zone_versions"] == {
        "z-b": ["15.0", "14.0", "13.0"],
        "z-l": ["15.0"],
    }
    assert _rds_multi_zone(classes["pg.x4t.large.2c"])
    # without its other versions in the other zones
    assert classes["pg.x4t.2xlarge.2c"]["zone_versions"] == {"z-l": ["15.0"]}
    assert not _rds_multi_zone(classes["pg.x4t.2xlarge.2c"])
    assert _rds_multi_zone(classes["pg.a"])
    # 3 newest, 3 oldest, 7 middle versions and 2 follow-ups instead of 27 calls
    assert len(probes) == 15
    assert probes[-2:] == [("z-c", "15.0"), ("z-l", "15.0")]


def test_alicloud_fetch_rds_offers_middle_versions_missed():
    """Known limitation: not orderable in the zone the version was probed in."""
    versions = [f"{v}.0" for v in range(10, 19)]
    orderable = {(zone, "18.0"): ["pg.a"] for zone in ("z-b", "z-l")}
    orderable[("z-l", "13.0")] = ["pg.x4t.2xlarge.2c"]
    client, probes = _rds_offers_client({"z-b": versions, "z-l": versions}, orderable)
    classes = _fetch_rds_offers(client, "r")["classes"]["basic"]
    assert "pg.x4t.2xlarge.2c" not in classes


def test_alicloud_fetch_rds_offers_finds_classes_of_the_oldest_version_in_all_zones():
    """E.g. the Intel SGX instance types with PostgreSQL 13 only in some zones."""
    versions = ["13.0", "17.0", "18.0"]
    client, probes = _rds_offers_client(
        {"z-b": versions, "z-c": versions, "z-l": versions},
        {
            ("z-b", "18.0"): ["pg.a"],
            ("z-b", "17.0"): ["pg.a"],
            ("z-l", "18.0"): ["pg.a"],
            ("z-b", "13.0"): ["pg.a", "pg.x4t.large.2c"],
            ("z-l", "13.0"): ["pg.a", "pg.x4t.large.2c", "pg.x4t.2xlarge.2c"],
        },
    )
    classes = _fetch_rds_offers(client, "r")["classes"]["basic"]

    def zones(class_code):
        return [
            (params["zone_id"], params["engine_version"])
            for params in classes[class_code]["zones"]
        ]

    # orderable in multiple zones with the oldest version
    assert zones("pg.x4t.large.2c") == [("z-b", "13.0"), ("z-l", "13.0")]
    assert classes["pg.x4t.large.2c"]["versions"] == ["13.0"]
    # not orderable with the oldest version in the zone probed for 17.0
    assert zones("pg.x4t.2xlarge.2c") == [("z-l", "13.0")]
    # the newest version found in a zone is kept for the price queries
    assert zones("pg.a") == [("z-b", "18.0"), ("z-l", "18.0")]
    assert sorted(classes["pg.a"]["versions"], key=float) == versions
    assert _rds_multi_zone(classes["pg.x4t.large.2c"])
    assert not _rds_multi_zone(classes["pg.x4t.2xlarge.2c"])


def test_alicloud_rds_multi_zone_needs_a_shared_engine_version():
    assert _rds_multi_zone({"zone_versions": {"a": ["13.0"], "b": ["13.0", "18.0"]}})
    # orderable in two zones, but with different engine versions
    assert not _rds_multi_zone({"zone_versions": {"a": ["13.0"], "b": ["18.0"]}})
    assert not _rds_multi_zone({"zone_versions": {"a": ["13.0", "18.0"]}})


def test_alicloud_fetch_rds_price_warns_when_throttled():
    client = Mock()
    client.describe_price_with_options.side_effect = _tea_error("Throttling.User", 400)
    with (
        patch("sc_crawler.vendors._alicloud.sleep"),
        patch("sc_crawler.vendors._alicloud.logger") as logger,
        patch("sc_crawler.vendors._alicloud._logged_error_codes", set()),
        pytest.raises(_RdsEndpointUnavailable),
    ):
        _fetch_rds_price(client, "r", "pg.x", "basic", "z", "17.0", "cloud_essd", 20)
    logger.warning.assert_called_once()

    # other errors (e.g. a missing permission): no price, not "not sold" either
    client.describe_price_with_options.side_effect = _tea_error("InvalidParameter", 400)
    with (
        patch("sc_crawler.vendors._alicloud.logger") as logger,
        patch("sc_crawler.vendors._alicloud._logged_error_codes", set()),
        pytest.raises(_RdsPriceUnavailable) as error,
    ):
        _fetch_rds_price(client, "r", "pg.x", "basic", "z", "17.0", "cloud_essd", 20)
    assert not isinstance(error.value, _RdsEndpointUnavailable)
    logger.warning.assert_called_once()


def test_alicloud_rds_map_regions_results_are_kept_for_the_session():
    vendor = Mock(session=Mock())
    fetch = Mock(return_value={"x": 1})
    with (
        patch(
            "sc_crawler.vendors._alicloud._rds_clients",
            return_value={"r1": Mock()},
        ),
        patch("sc_crawler.vendors._alicloud._rds_region_results", {}),
        # no disk cache of the API calls
        patch("sc_crawler.vendors._alicloud.cachier", lambda **kwargs: lambda f: f),
    ):
        name = "test lookup kept for the session"
        assert _rds_map_regions(vendor, name, fetch, None) == {"r1": {"x": 1}}
        _rds_map_regions(vendor, name, fetch, None)
        assert fetch.call_count == 1
        # a new run with a new session
        vendor.session = Mock()
        _rds_map_regions(vendor, name, fetch, None)
        assert fetch.call_count == 2


def test_alicloud_rds_map_regions_retries_only_the_failed_regions():
    vendor = Mock(session=Mock())
    calls = []

    def fetch(client, region_id):
        calls.append(region_id)
        if region_id == "r2" and calls.count("r2") == 1:
            raise _tea_error("ServiceUnavailable", 503)
        return {"region": region_id}

    with (
        patch(
            "sc_crawler.vendors._alicloud._rds_clients",
            return_value={"r1": Mock(), "r2": Mock()},
        ),
        patch("sc_crawler.vendors._alicloud._rds_region_results", {}),
        patch("sc_crawler.vendors._alicloud.cachier", lambda **kwargs: lambda f: f),
    ):
        name = "test lookup retried per region"
        assert _rds_map_regions(vendor, name, fetch, "failed") == {
            "r1": {"region": "r1"},
            "r2": "failed",
        }
        assert _rds_map_regions(vendor, name, fetch, "failed") == {
            "r1": {"region": "r1"},
            "r2": {"region": "r2"},
        }
        assert sorted(calls) == ["r1", "r2", "r2"]


def test_alicloud_rds_map_regions_falls_back_on_network_errors():
    def fetch(client, region_id):
        raise _network_error("Connection reset by peer")

    with (
        patch("sc_crawler.vendors._alicloud._rds_clients", return_value={"r": Mock()}),
        patch("sc_crawler.vendors._alicloud._rds_region_results", {}),
        patch("sc_crawler.vendors._alicloud.cachier", lambda **kwargs: lambda f: f),
    ):
        name = "test lookup with a network error"
        assert _rds_map_regions(Mock(), name, fetch, "failed") == {"r": "failed"}


def test_alicloud_rds_map_regions_raises_on_bugs(monkeypatch):
    monkeypatch.delenv("SENTRY_DSN", raising=False)
    with (
        patch("sc_crawler.vendors._alicloud._rds_clients", return_value={"r1": Mock()}),
        patch("sc_crawler.vendors._alicloud._rds_region_results", {}),
        patch("sc_crawler.vendors._alicloud.cachier", lambda **kwargs: lambda f: f),
        pytest.raises(KeyError),
    ):
        _rds_map_regions(
            Mock(session=Mock()), "test bug", Mock(side_effect=KeyError), {}
        )


def test_alicloud_storage_price_uses_a_zone_offering_the_disk_type():
    """Premium ESSD is only offered in the second zone of the instance type."""
    params_a = {"zone_id": "a", "engine_version": "17.0", "storage_type": "cloud_essd"}
    params_b = {**params_a, "zone_id": "b"}
    offer = {
        "zones": {
            "ha": {
                "a": {
                    "versions": ["17.0"],
                    "storage_types": ["cloud_essd"],
                    "version_storage_types": {"17.0": ["cloud_essd"]},
                },
                "b": {
                    "versions": ["17.0"],
                    "storage_types": ["cloud_essd", "cloud_auto"],
                    "version_storage_types": {"17.0": ["cloud_essd", "cloud_auto"]},
                },
            }
        },
        "classes": {
            "ha": {
                "pg.n2.2c.2m": {
                    "zones": [params_a, params_b],
                    "versions": ["17.0"],
                    "zone_versions": {"a": ["17.0"], "b": ["17.0"]},
                }
            }
        },
    }
    with patch(
        "sc_crawler.vendors._alicloud._fetch_rds_price",
        return_value={"currency": "USD", "modules": {"rds_storage": 0.001}},
    ) as fetch:
        prices, failed = _rds_region_storage_prices(Mock(), "eu-central-1", offer, {})
    assert sorted(prices) == ["cloud_auto-ha", "cloud_essd-ha"]
    assert failed == set()
    zones = {
        call.kwargs["storage_type"]: call.kwargs["zone_id"]
        for call in fetch.call_args_list
    }
    assert zones == {"cloud_essd": "a", "cloud_auto": "b"}


def test_alicloud_call_with_retries_on_transient_errors():
    call = Mock(
        side_effect=[
            _network_error("Connection to ecs.cn-chengdu.aliyuncs.com timed out."),
            _network_error("('Connection aborted.', ConnectionResetError(54))"),
            "ok",
        ]
    )
    with patch("sc_crawler.vendors._alicloud.sleep") as sleep:
        assert _call_with_retries(call) == "ok"
    assert [c.args[0] for c in sleep.call_args_list] == [2, 3]

    # not transient, or out of attempts
    for error, calls in (
        (_tea_error("InvalidParameter", 400), 1),
        (_network_error("Read timed out"), 5),
    ):
        call = Mock(side_effect=error)
        with patch("sc_crawler.vendors._alicloud.sleep"), pytest.raises(Exception):
            _call_with_retries(call)
        assert call.call_count == calls


def test_alicloud_get_zones_retries_timeouts():
    client = Mock()
    response = Mock()
    response.body.to_map.return_value = {"Zones": {"Zone": [{"ZoneId": "a"}]}}
    client.describe_zones.side_effect = [_network_error("Read timed out."), response]
    with patch("sc_crawler.vendors._alicloud.sleep"):
        assert _get_zones(client, "cn-chengdu") == [{"ZoneId": "a"}]


def test_alicloud_storage_price_uses_an_older_engine_version_offering_the_disk_type():
    """Premium ESSD is only offered with the older engine version of the zone."""
    offer = {
        "zones": {
            "ha": {
                "a": {
                    "versions": ["17.0", "14.0"],
                    "storage_types": ["cloud_essd", "cloud_essd3"],
                    "version_storage_types": {
                        "17.0": ["cloud_essd"],
                        "14.0": ["cloud_essd3"],
                    },
                }
            }
        },
        "classes": {
            "ha": {
                "pg.x": {
                    "zones": [
                        {
                            "zone_id": "a",
                            "engine_version": "17.0",
                            "storage_type": "cloud_essd",
                        }
                    ],
                    "versions": ["17.0", "14.0"],
                    "zone_versions": {"a": ["17.0", "14.0"]},
                }
            }
        },
    }
    with patch(
        "sc_crawler.vendors._alicloud._fetch_rds_price",
        return_value={"currency": "USD", "modules": {"rds_storage": 0.001}},
    ) as fetch:
        prices, failed = _rds_region_storage_prices(Mock(), "r", offer, {})
    assert sorted(prices) == ["cloud_essd-ha", "cloud_essd3-ha"]
    versions = {
        call.kwargs["storage_type"]: call.kwargs["engine_version"]
        for call in fetch.call_args_list
    }
    assert versions == {"cloud_essd": "17.0", "cloud_essd3": "14.0"}

    # not priced due to transient errors
    with patch(
        "sc_crawler.vendors._alicloud._fetch_rds_price",
        side_effect=_RdsPriceUnavailable("Read timed out"),
    ):
        assert _rds_region_storage_prices(Mock(), "r", offer, {}) == (
            {},
            {"cloud_essd-ha", "cloud_essd3-ha"},
        )


def _tea_error(code, status_code):
    """An API error, as raised by `do_rpcrequest` of the SDK."""
    if code.startswith("Throttling"):
        error_class = ThrottlingException
    elif status_code >= 500:
        error_class = ServerException
    else:
        error_class = ClientException
    return error_class(
        status_code=status_code,
        code=code,
        message=f"{code} message",
        data={"Code": code},
    )


def _network_error(message):
    """A network error, as raised by `do_rpcrequest` of the SDK."""
    return UnretryableException(None, RetryError(message))


def test_alicloud_server_errors_are_transient():
    assert _is_transient_error(_tea_error("RequestMetaDataFailed", 500))
    assert _is_transient_error(_tea_error("ExternalFailure", 500))
    assert not _is_transient_error(_tea_error("Price.PricingPlanResultNotFound", 400))
    assert _is_transient_error(_tea_error("Throttling.User", 400))
    assert not _is_transient_error(_tea_error("InvalidParameter", 400))
    # not matched in the message
    assert not _is_transient_error(_tea_error("InvalidParameter.Throttling", 400))
    assert _is_transient_error(_network_error("Read timed out."))
    # other errors wrapped by the SDK, or not raised by it
    assert not _is_transient_error(
        UnretryableException(None, ValueError("Read timed out."))
    )
    assert not _is_transient_error(Exception("Throttling.User"))


def test_alicloud_fetch_rds_price_not_sold_and_errors_logged_once():
    client = Mock()
    # an instance type not purchasable in the zone: no price, no warning
    client.describe_price_with_options.side_effect = _tea_error(
        "Commodity.InvalidComponent", 400
    )
    with patch("sc_crawler.vendors._alicloud.logger") as logger:
        assert (
            _fetch_rds_price(
                client, "r", "pg.x", "basic", "z", "17.0", "cloud_essd", 20
            )
            is None
        )
    logger.warning.assert_not_called()

    # other errors: a warning only for the first one of each error code
    client.describe_price_with_options.side_effect = _tea_error("Forbidden.RAM", 403)
    with (
        patch("sc_crawler.vendors._alicloud.logger") as logger,
        patch("sc_crawler.vendors._alicloud._logged_error_codes", set()),
    ):
        for _ in range(3):
            with pytest.raises(_RdsPriceUnavailable):
                _fetch_rds_price(
                    client, "r", "pg.x", "basic", "z", "17.0", "cloud_essd", 20
                )
    logger.warning.assert_called_once()
    assert "Forbidden.RAM" in logger.warning.call_args.args[0]
    assert logger.debug.call_count == 2


def test_alicloud_fetch_rds_price_retries_service_failures():
    client = Mock()
    client.describe_price_with_options.side_effect = _tea_error(
        "RequestMetaDataFailed", 500
    )
    with (
        patch("sc_crawler.vendors._alicloud.sleep"),
        pytest.raises(_RdsPriceUnavailable),
    ):
        _fetch_rds_price(client, "r", "pg.x", "basic", "z", "17.0", "cloud_essd", 20)
    assert client.describe_price_with_options.call_count == 15

    # no pricing plan: not retried, no price
    client = Mock()
    client.describe_price_with_options.side_effect = _tea_error(
        "Price.PricingPlanResultNotFound", 400
    )
    assert (
        _fetch_rds_price(client, "r", "pg.x", "basic", "z", "17.0", "cloud_essd", 20)
        is None
    )
    assert client.describe_price_with_options.call_count == 1


def test_alicloud_fetch_rds_offers_keeps_the_newest_version_found_in_a_zone():
    """Probed with the oldest version before the middle ones."""
    versions = ["13.0", "14.0", "15.0", "16.0", "17.0"]
    orderable = {
        ("z-a", "17.0"): ["pg.a"],
        ("z-a", "13.0"): ["pg.b"],
        ("z-a", "15.0"): ["pg.b"],
    }
    client, _ = _rds_offers_client({"z-a": versions}, orderable)
    classes = _fetch_rds_offers(client, "r")["classes"]["basic"]
    assert classes["pg.b"]["zones"] == [
        {"zone_id": "z-a", "engine_version": "15.0", "storage_type": "cloud_essd"}
    ]
    assert classes["pg.a"]["zones"][0]["engine_version"] == "17.0"


def test_alicloud_inventory_databases_compatible_storage_of_the_class():
    """Premium ESSD only offered with an engine version the class is not orderable with."""
    zone_offer = {
        **_RDS_ZONE_OFFER,
        "version_storage_types": {
            "14.0": _RDS_STORAGE_TYPES_OFFERED,
            "17.0": ["cloud_essd", "cloud_essd2"],
        },
    }
    region = _RDS_OFFERS["eu-central-1"]
    rds_offers = {
        **_RDS_OFFERS,
        "eu-central-1": {
            **region,
            "zones": {
                **region["zones"],
                "ha": {"eu-central-1a": zone_offer, "eu-central-1b": zone_offer},
            },
        },
    }
    _, rows = _inventory_rds_databases(rds_offers)
    # orderable with 17.0 only
    ha = rows["pg.x4.large.2c"]
    assert ha["compatible_storage_ids"] == ["cloud_essd-ha", "cloud_essd2-ha"]
    assert ha["storage_extra_min"] == round(20 * 1024**3 / 1000**3)
    # orderable with 14.0 as well
    assert rows["pg.n2.2c.2m"]["compatible_storage_ids"] == [
        "cloud_essd-ha",
        "cloud_essd2-ha",
        "cloud_essd3-ha",
        "cloud_auto-ha",
    ]
    # not orderable: unknown
    assert rows["pg.n8.8xlarge.1"]["status"] == Status.RETIRED
    assert rows["pg.n8.8xlarge.1"]["compatible_storage_ids"] is None
    assert rows["pg.n8.8xlarge.1"]["storage_extra_min"] is None


def test_alicloud_inventory_databases_retries_the_failed_lookups():
    incomplete = {
        **_RDS_OFFERS,
        "eu-west-1": {"complete": False, "zones": {}, "classes": {}},
    }
    recovered = {
        **_RDS_OFFERS,
        "eu-west-1": {
            "complete": True,
            "zones": {"basic": {"eu-west-1a": _RDS_ZONE_OFFER}},
            "classes": {"basic": {"pg.n4.2c.1m": _RDS_PARAMS}},
        },
    }
    specs = {
        **_RDS_SPECS,
        "eu-west-1": {"pg.n4.2c.1m": _rds_spec("pg.n4.2c.1m", "Basic")},
    }
    _, other_specs, clients = _rds_patches(rds_specs=specs)
    with (
        patch(
            "sc_crawler.vendors._alicloud._get_rds_offers",
            side_effect=[incomplete, recovered],
        ) as offers,
        other_specs,
        clients,
    ):
        rows = inventory_databases(Mock(vendor_id="alicloud", session=None))
    assert offers.call_count == 2
    assert "pg.n4.2c.1m" in {row["database_id"] for row in rows}


def test_alicloud_inventory_database_prices_none_for_failed_quotes():
    """The instance types failing to be priced get no prices, the others do."""
    vendor, rows = _inventory_rds_databases()
    vendor.databases = [
        Mock(
            database_id=row["database_id"],
            status=row["status"],
            api_reference_object=row["api_reference_object"],
        )
        for row in rows.values()
    ]

    def fetch_price(class_code, **kwargs):
        if class_code in ("pg.n2.2c.2m", "pg.x2e.medium.xc"):
            raise _RdsPriceUnavailable("Forbidden.RAM")
        price = {"pg.n2.2c.1m": 0.0827, "pg.x4.large.2c": 0.7634}[class_code]
        return {"currency": "USD", "modules": {"rds_class": price}}

    offers, specs, clients = _rds_patches()
    with (
        offers,
        specs,
        clients,
        patch("sc_crawler.vendors._alicloud._fetch_rds_price", side_effect=fetch_price),
    ):
        prices = inventory_database_prices(vendor)
    assert sorted((price["database_id"], price["price"]) for price in prices) == [
        ("pg.n2.2c.1m", 0.0827),
        ("pg.n2.medium.1", 0.0827),
        ("pg.x4.large.2c", 0.7634),
        ("pg.x4.large.2c", 0.7634),
    ]
    assert "2 instance type and region pairs" in vendor.log.call_args.args[0]


def test_alicloud_storage_price_tries_other_zones_of_the_same_class():
    """The quote in the first zone has no storage price, the second one has."""
    zone_offer = {
        "versions": ["17.0"],
        "storage_types": ["cloud_essd"],
        "version_storage_types": {"17.0": ["cloud_essd"]},
    }
    offer = {
        "zones": {"ha": {"a": zone_offer, "b": zone_offer}},
        "classes": {
            "ha": {
                "pg.n2.2c.2m": {
                    "zones": [],
                    "versions": ["17.0"],
                    "zone_versions": {"a": ["17.0"], "b": ["17.0"]},
                }
            }
        },
    }

    def fetch_price(zone_id, **kwargs):
        if zone_id == "a":
            return {"currency": "USD", "modules": {}}
        return {"currency": "USD", "modules": {"rds_storage": 0.001}}

    with patch(
        "sc_crawler.vendors._alicloud._fetch_rds_price", side_effect=fetch_price
    ) as fetch:
        prices, failed = _rds_region_storage_prices(Mock(), "eu-central-1", offer, {})
    assert prices == {"cloud_essd-ha": (0.001, "USD")}
    assert [call.kwargs["zone_id"] for call in fetch.call_args_list] == ["a", "b"]


def test_alicloud_inventory_regions_closed_down_are_inactive():
    regions = [
        {"RegionId": "eu-central-1", "LocalName": "Germany (Frankfurt)"},
        {
            "RegionId": "cn-nanjing",
            "LocalName": "China (Nanjing - Local Region) Closed Down",
        },
    ]
    with patch("sc_crawler.vendors._alicloud._get_regions", return_value=regions):
        items = inventory_regions(Mock(vendor_id="alicloud"))
    assert {item["region_id"]: item["status"] for item in items} == {
        "eu-central-1": Status.ACTIVE,
        "cn-nanjing": Status.INACTIVE,
    }


def test_alicloud_inventory_server_prices_spot_keeps_the_ones_not_sampled():
    from sc_crawler.table_fields import Allocation

    def server_price(server_id, allocation, price=None):
        row = {
            "region_id": "r1",
            "zone_id": "r1a",
            "server_id": server_id,
            "allocation": allocation,
            "status": Status.ACTIVE,
            "price": price,
        }
        return Mock(**row, model_dump=Mock(return_value=row))

    vendor = Mock(
        vendor_id="alicloud",
        regions=[Mock(region_id="r1", status=Status.ACTIVE)],
        zones=[Mock(region_id="r1", zone_id="r1a", status=Status.ACTIVE)],
        server_prices=[
            *(
                server_price(server_id, Allocation.ONDEMAND)
                for server_id in (
                    "ecs.spot",
                    "ecs.nospot",
                    "ecs.unknown",
                    "ecs.unsupported",
                )
            ),
            # resampled
            server_price("ecs.spot", Allocation.SPOT, 0.5),
            # sampled without a spot price
            server_price("ecs.nospot", Allocation.SPOT, 0.5),
            # not sampled (failed lookup)
            server_price("ecs.unknown", Allocation.SPOT, 0.5),
            # cannot be priced in the zone
            server_price("ecs.unsupported", Allocation.SPOT, 0.5),
            # not sold on-demand anymore
            server_price("ecs.gone", Allocation.SPOT, 0.5),
        ],
        # cannot boot from the default system disk of DescribePrice
        servers=[Mock(server_id="ecs.spot", bootable_storage_ids=["cloud_essd-pl0"])],
    )

    def instance_price(instance_type, system_disk, **kwargs):
        assert system_disk == ("cloud_essd" if instance_type == "ecs.spot" else None)
        if instance_type == "ecs.unknown":
            raise _tea_error("Throttling.User", 400)
        if instance_type == "ecs.unsupported":
            return None
        discount = (
            "Preemptible Instance discount" if instance_type == "ecs.spot" else ""
        )
        body = Mock()
        body.price_info.rules.rule = [Mock(description=discount)]
        body.price_info.price.detail_infos.detail_info = [
            Mock(resource="instanceType", trade_price=0.1)
        ]
        body.price_info.price.currency = "USD"
        return body

    with (
        patch("sc_crawler.vendors._alicloud._ecs_clients", return_value={"r1": Mock()}),
        patch(
            "sc_crawler.vendors._alicloud._get_instance_price",
            side_effect=instance_price,
        ),
    ):
        items = inventory_server_prices_spot(vendor)
    assert {(item["server_id"], item["price"]) for item in items} == {
        ("ecs.spot", 0.1),
        ("ecs.unknown", 0.5),
    }
    vendor.set_table_rows_inactive.assert_not_called()
    logs = [call.args[0] for call in vendor.log.call_args_list]
    assert logs[0].startswith("Spot price samples: ")
    assert set(logs[0].removeprefix("Spot price samples: ").split(", ")) == {
        "1 priced",
        "1 error Throttling.User",
        "1 cannot be priced",
        "1 no spot discount",
    }
    assert "dropped 1 not sold on-demand" in logs[1]
    assert "2 sampled without a spot price" in logs[1]


def _spot_vendor(*rows, inactive_regions=(), inactive_zones=()):
    def server_price(region_id, server_id, allocation, price=None):
        row = {
            "region_id": region_id,
            "zone_id": f"{region_id}a",
            "server_id": server_id,
            "allocation": allocation,
            "status": Status.ACTIVE,
            "price": price,
        }
        return Mock(**row, model_dump=Mock(return_value=row))

    regions = [
        Mock(
            region_id=region_id,
            status=Status.INACTIVE if region_id in inactive_regions else Status.ACTIVE,
        )
        for region_id in sorted({row[0] for row in rows})
    ]
    zones = [
        Mock(
            region_id=region.region_id,
            zone_id=f"{region.region_id}a",
            status=Status.INACTIVE
            if f"{region.region_id}a" in inactive_zones
            else Status.ACTIVE,
        )
        for region in regions
    ]
    return Mock(
        vendor_id="alicloud",
        regions=regions,
        zones=zones,
        servers=[],
        server_prices=[server_price(*row) for row in rows],
    )


def _spot_instance_price(spot_prices):
    def instance_price(instance_type, region_id, **kwargs):
        if (region_id, instance_type) not in spot_prices:
            raise _tea_error("Throttling.User", 400)
        price = spot_prices[(region_id, instance_type)]
        if price is None:
            return None
        body = Mock()
        body.price_info.rules.rule = [
            Mock(description="Preemptible Instance discount" if price else "")
        ]
        body.price_info.price.detail_infos.detail_info = [
            Mock(resource="instanceType", trade_price=price)
        ]
        body.price_info.price.currency = "USD"
        return body

    return instance_price


def test_alicloud_inventory_server_prices_spot_without_ondemand_prices():
    """The active regions without on-demand prices sample the previous spot prices."""
    from sc_crawler.table_fields import Allocation

    vendor = _spot_vendor(
        ("r1", "ecs.a", Allocation.ONDEMAND),
        ("r1", "ecs.a", Allocation.SPOT, 0.5),
        # no on-demand prices in the region, e.g. a failed lookup in the last
        # full run: resampled, or kept when not sampled
        ("r2", "ecs.a", Allocation.SPOT, 0.5),
        ("r2", "ecs.b", Allocation.SPOT, 0.5),
        ("r2", "ecs.c", Allocation.SPOT, 0.5),
        # inactive (closed down) region, failing all lookups: not sampled, dropped
        ("r3", "ecs.a", Allocation.ONDEMAND),
        ("r3", "ecs.a", Allocation.SPOT, 0.5),
        ("r4", "ecs.a", Allocation.SPOT, 0.5),
        # inactive zone in an active region without on-demand prices: dropped
        ("r5", "ecs.a", Allocation.SPOT, 0.5),
        # on-demand price left active in an inactive zone: not sampled, dropped
        ("r6", "ecs.a", Allocation.ONDEMAND),
        ("r6", "ecs.a", Allocation.SPOT, 0.5),
        inactive_regions={"r3", "r4"},
        inactive_zones={"r5a", "r6a"},
    )
    spot_prices = {
        ("r1", "ecs.a"): 0.1,
        ("r2", "ecs.a"): 0.2,
        ("r2", "ecs.c"): 0,
        ("r5", "ecs.a"): 0.3,
        ("r6", "ecs.a"): 0.4,
    }
    with (
        patch(
            "sc_crawler.vendors._alicloud._ecs_clients",
            # clients are created for all regions, also the inactive ones
            return_value={
                region_id: Mock() for region_id in ("r1", "r2", "r3", "r4", "r5", "r6")
            },
        ),
        patch(
            "sc_crawler.vendors._alicloud._get_instance_price",
            side_effect=_spot_instance_price(spot_prices),
        ),
    ):
        items = inventory_server_prices_spot(vendor)
    assert {
        (item["region_id"], item["server_id"], item["price"]) for item in items
    } == {("r1", "ecs.a", 0.1), ("r2", "ecs.a", 0.2), ("r2", "ecs.b", 0.5)}
    vendor.set_table_rows_inactive.assert_not_called()


def test_alicloud_inventory_server_prices_spot_none_found():
    """All the previous spot prices are dropped, so these are marked inactive."""
    from sc_crawler.table_fields import Allocation

    vendor = _spot_vendor(
        ("r1", "ecs.a", Allocation.ONDEMAND),
        ("r1", "ecs.a", Allocation.SPOT, 0.5),
        ("r1", "ecs.b", Allocation.ONDEMAND),
        ("r1", "ecs.b", Allocation.SPOT, 0.5),
        # inactive region, not sampled
        ("r3", "ecs.a", Allocation.SPOT, 0.5),
        inactive_regions={"r3"},
    )
    with (
        patch(
            "sc_crawler.vendors._alicloud._ecs_clients",
            return_value={"r1": Mock(), "r3": Mock()},
        ),
        patch(
            "sc_crawler.vendors._alicloud._get_instance_price",
            # no spot price, and cannot be priced
            side_effect=_spot_instance_price(
                {("r1", "ecs.a"): 0, ("r1", "ecs.b"): None}
            ),
        ),
    ):
        assert inventory_server_prices_spot(vendor) == []
    vendor.set_table_rows_inactive.assert_called_once()
    # all spot prices, also the ones of the regions not sampled
    assert len(vendor.set_table_rows_inactive.call_args.args) == 2


def test_alicloud_inventory_server_prices_spot_nothing_to_sample():
    """With nothing to sample, the previous spot prices are marked inactive."""
    from sc_crawler.table_fields import Allocation

    vendor = _spot_vendor(
        ("r1", "ecs.a", Allocation.ONDEMAND),
        ("r1", "ecs.a", Allocation.SPOT, 0.5),
        inactive_zones={"r1a"},
    )
    with patch(
        "sc_crawler.vendors._alicloud._ecs_clients", return_value={"r1": Mock()}
    ):
        assert inventory_server_prices_spot(vendor) == []
    vendor.set_table_rows_inactive.assert_called_once()


def test_alicloud_inventory_database_storage_prices_none_for_failed_quotes():
    """The database storages failing to be priced get no prices, the others do."""
    vendor = Mock(vendor_id="alicloud")
    vendor.database_storages = [
        Mock(database_storage_id=storage["database_storage_id"])
        for storage in inventory_database_storages(vendor)
    ]

    def fetch_price(edition_id, storage_type, **kwargs):
        if storage_type != "cloud_essd":
            return None
        if edition_id != "basic":
            raise _RdsPriceUnavailable("Forbidden.RAM")
        return {"currency": "USD", "modules": {"rds_storage": 0.0006}}

    offers, specs, clients = _rds_patches()
    with (
        offers,
        specs,
        clients,
        patch("sc_crawler.vendors._alicloud._fetch_rds_price", side_effect=fetch_price),
    ):
        prices = inventory_database_storage_prices(vendor)
    assert {
        price["database_storage_id"]: price["price"] for price in prices
    } == pytest.approx({"cloud_essd-basic": 0.0006 * 730})
    assert "2 storage and region pairs" in vendor.log.call_args.args[0]


def test_alicloud_get_instance_price_not_sold_or_failed():
    client = Mock()
    # cannot be priced in the zone
    client.describe_price_with_options.side_effect = _tea_error(
        "InvalidInstanceType.ValueNotSupported", 400
    )
    assert _get_instance_price(client, "r", "z", "ecs.x", "SpotAsPriceGo") is None
    # no price in the region: no warning
    client.describe_price_with_options.side_effect = _tea_error("PriceNotFound", 400)
    with patch("sc_crawler.vendors._alicloud.logger") as logger:
        assert _get_instance_price(client, "r", "z", "ecs.x", "NoSpot") is None
    logger.warning.assert_not_called()
    # other errors are raised, so the price is unknown, not missing
    client.describe_price_with_options.side_effect = _tea_error("Throttling.User", 400)
    with (
        patch("sc_crawler.vendors._alicloud._logged_error_codes", set()),
        pytest.raises(ThrottlingException),
    ):
        _get_instance_price(client, "r", "z", "ecs.x", "SpotAsPriceGo")


def _instance_price_client(answers):
    """DescribePrice client of `(region, type)` answers, and the requests it got.

    An answer is the list price of the instance type, an error code, or a list of
    these for the subsequent calls.
    """
    requests = []

    def describe(request, runtime):
        # copied, as the same request is changed for the next try
        requests.append(request.to_map())
        answer = answers[(request.region_id, request.instance_type)]
        if isinstance(answer, list):
            answer = answer.pop(0)
        if isinstance(answer, str):
            raise _tea_error(answer, 400)
        details = [
            SimpleNamespace(
                resource="systemDisk", original_price=0.005, trade_price=0.005
            ),
            # the trade price has the discounts of the account
            SimpleNamespace(
                resource="instanceType", original_price=answer, trade_price=answer / 2
            ),
        ]
        price = SimpleNamespace(
            currency="USD",
            original_price=answer + 0.005,
            trade_price=answer / 2 + 0.005,
            detail_infos=SimpleNamespace(detail_info=details),
        )
        return SimpleNamespace(
            body=SimpleNamespace(price_info=SimpleNamespace(price=price))
        )

    return SimpleNamespace(describe_price_with_options=describe), requests


def test_alicloud_get_instance_price_is_io_optimized():
    """The API defaults to the other price for the oldest types (e.g. ecs.s3.medium)."""
    client, requests = _instance_price_client({("r", "ecs.s3.medium"): [0.152]})
    assert _get_instance_price(client, "r", "z", "ecs.s3.medium", "NoSpot")
    assert [request["IoOptimized"] for request in requests] == ["optimized"]


def test_alicloud_get_instance_price_retries_with_other_disks():
    system_disk_error = "InvalidSystemDiskCategory.ValueNotSupported"
    data_disk_error = "InvalidDataDiskCategory.ValueNotSupported"

    def disks(system_disk, *answers):
        """System and data disks sent, and whether it was priced."""
        client, requests = _instance_price_client({("r", "ecs.x"): [*answers]})
        body = _get_instance_price(
            client, "r", "z", "ecs.x", "NoSpot", system_disk=system_disk
        )
        return [
            (
                request.get("SystemDisk", {}).get("Category"),
                [disk["Category"] for disk in request["DataDisk"]],
            )
            for request in requests
        ], body is not None

    # the default system disk of the API first, unless known to be refused
    assert disks(None, 0.1) == ([(None, [])], True)
    assert disks(None, system_disk_error, 0.1) == (
        [(None, []), ("cloud_essd", [])],
        True,
    )
    assert disks("cloud_essd", 0.1) == ([("cloud_essd", [])], True)
    assert disks("cloud_essd", system_disk_error) == ([("cloud_essd", [])], False)
    # the data disk is sent in the second call
    assert disks("cloud_essd", data_disk_error, 0.1) == (
        [("cloud_essd", []), ("cloud_essd", ["cloud_essd"])],
        True,
    )
    assert disks("cloud_essd", data_disk_error, data_disk_error) == (
        [("cloud_essd", []), ("cloud_essd", ["cloud_essd"])],
        False,
    )


def _server_prices(skus, stock, answers, inactive=()):
    """inventory_server_prices with SKU prices, stock by zone, and DescribePrice answers.

    Args:
        skus: `{(region, type): price}` of the price list.
        stock: `{region: {zone: {type: StatusCategory}}}`.
        answers: See `_instance_price_client`.
        inactive: Ids of the inactive regions and zones.
    """

    def status(resource_id):
        return Status.INACTIVE if resource_id in inactive else Status.ACTIVE

    vendor = Mock(
        vendor_id="alicloud",
        regions=[
            Mock(
                region_id=region_id,
                api_reference=region_id,
                aliases=[],
                status=status(region_id),
                zones=[Mock(zone_id=z, status=status(z)) for z in zones],
            )
            for region_id, zones in stock.items()
        ],
        servers=[
            Mock(server_id="ecs.old", bootable_storage_ids=["cloud_efficiency"]),
            Mock(server_id="ecs.new", bootable_storage_ids=["cloud_essd-pl0"]),
            Mock(server_id="ecs.new2", bootable_storage_ids=None),
        ],
    )
    client, requests = _instance_price_client(answers)
    with (
        patch(
            "sc_crawler.vendors._alicloud._get_server_sku_prices",
            return_value=[
                {
                    "SkuFactorMap": {
                        "vm_region_no": region_id,
                        "instance_type": server_id,
                        "vm_os_kind": "linux",
                    },
                    "CskuPriceList": [{"Price": str(price), "Currency": "USD"}],
                }
                for (region_id, server_id), price in skus.items()
            ],
        ),
        patch(
            "sc_crawler.vendors._alicloud._get_region_availability_info",
            return_value={
                region_id: [
                    _availability_zone(zone_id, "InstanceType", types.items())
                    for zone_id, types in zones.items()
                ]
                for region_id, zones in stock.items()
            },
        ),
        patch(
            "sc_crawler.vendors._alicloud._ecs_clients",
            return_value={region_id: client for region_id in stock},
        ),
        patch("sc_crawler.vendors._alicloud._logged_error_codes", set()),
        patch("sc_crawler.vendors._alicloud.logger") as logger,
        patch("sc_crawler.vendors._alicloud.sleep") as sleep,
    ):
        items = inventory_server_prices(vendor)
    prices = {
        (item["zone_id"], item["server_id"]): (item["price"], item["status"])
        for item in items
    }
    assert len(prices) == len(items)
    log = next(
        call.args[0]
        for call in vendor.log.call_args_list
        if call.args[0].startswith("DescribePrice")
    )
    return SimpleNamespace(
        items=items,
        prices=prices,
        requests=requests,
        log=log,
        warnings=logger.warning.call_count,
        sleeps=[call.args[0] for call in sleep.call_args_list],
    )


def test_alicloud_inventory_server_prices_missing_from_the_price_list():
    result = _server_prices(
        skus={("r1", "ecs.old"): 0.2},
        stock={
            "r1": {
                "r1a": {"ecs.old": "WithStock", "ecs.new": "WithoutStock"},
                "r1b": {"ecs.new": "WithStock"},
                "r1c": {"ecs.new": "ClosedWithStock"},
                # inactive zone: no rows, and not enough to ask for a price
                "r1d": {"ecs.new": "WithStock", "ecs.new2": "WithStock"},
            },
            # not in the price list of this region
            "r2": {"r2a": {"ecs.old": "WithStock", "ecs.new": "WithoutStock"}},
            # inactive region
            "r3": {"r3a": {"ecs.new": "WithStock"}},
        },
        answers={("r1", "ecs.new"): 0.1026, ("r2", "ecs.old"): 0.3},
        inactive=("r1d", "r3"),
    )
    assert result.prices == {
        # the price of the list is kept
        ("r1a", "ecs.old"): (0.2, Status.ACTIVE),
        ("r1b", "ecs.old"): (0.2, Status.INACTIVE),
        ("r1c", "ecs.old"): (0.2, Status.INACTIVE),
        # list price of the instance type only, active in the zones with stock
        ("r1a", "ecs.new"): (0.1026, Status.INACTIVE),
        ("r1b", "ecs.new"): (0.1026, Status.ACTIVE),
        ("r1c", "ecs.new"): (0.1026, Status.ACTIVE),
        ("r2a", "ecs.old"): (0.3, Status.ACTIVE),
    }
    # one call per region and type, none for the listed or out of stock types, with
    # the system disk for the type that cannot boot from the default one
    assert sorted(
        (
            request["RegionId"],
            request["InstanceType"],
            request["SpotStrategy"],
            request.get("SystemDisk", {}).get("Category"),
        )
        for request in result.requests
    ) == [("r1", "ecs.new", "NoSpot", "cloud_essd"), ("r2", "ecs.old", "NoSpot", None)]
    # paced to stay below the limit of the API
    assert len(result.sleeps) == 2
    assert max(result.sleeps) <= _DESCRIBE_PRICE_INTERVAL
    assert "2 priced, 0 without a price, and 0 failed" in result.log
    # the same product for both sources
    assert {
        (item["operating_system"], item["allocation"], item["unit"], item["currency"])
        for item in result.items
    } == {("linux", Allocation.ONDEMAND, PriceUnit.HOUR, "USD")}


def test_alicloud_inventory_server_prices_unknown_server():
    """No price is asked for the types without a server."""
    result = _server_prices(
        skus={}, stock={"r1": {"r1a": {"ecs.unknown": "WithStock"}}}, answers={}
    )
    assert result.items == result.requests == []


def test_alicloud_inventory_server_prices_without_a_price():
    """PriceNotFound is not a failure, and is not logged for each type."""
    result = _server_prices(
        skus={},
        stock={"r1": {"r1a": {"ecs.new": "WithStock", "ecs.new2": "WithStock"}}},
        answers={("r1", "ecs.new"): "PriceNotFound", ("r1", "ecs.new2"): 0.1},
    )
    assert result.prices == {("r1a", "ecs.new2"): (0.1, Status.ACTIVE)}
    assert "1 priced, 1 without a price, and 0 failed" in result.log
    assert result.warnings == 0


def test_alicloud_inventory_server_prices_throttled():
    # retried until the next minute
    result = _server_prices(
        skus={},
        stock={"r1": {"r1a": {"ecs.new": "WithStock"}}},
        answers={("r1", "ecs.new"): ["Throttling.User"] * 14 + [0.1]},
    )
    assert result.prices == {("r1a", "ecs.new"): (0.1, Status.ACTIVE)}
    assert sum(result.sleeps) > 60
    assert result.warnings == 0

    # still failing: the rest of the region is skipped, other regions are priced
    result = _server_prices(
        skus={},
        stock={
            "r1": {"r1a": {"ecs.new": "WithStock", "ecs.new2": "WithStock"}},
            "r2": {"r2a": {"ecs.new": "WithStock"}},
        },
        answers={("r1", "ecs.new"): "Throttling.User", ("r2", "ecs.new"): 0.1},
    )
    assert result.prices == {("r2a", "ecs.new"): (0.1, Status.ACTIVE)}
    assert "1 priced, 0 without a price, and 2 failed" in result.log
    assert result.warnings == 1


def test_alicloud_inventory_server_prices_other_errors():
    """Not transient errors are not retried, and the other types are priced."""
    result = _server_prices(
        skus={},
        stock={"r1": {"r1a": {"ecs.new": "WithStock", "ecs.new2": "WithStock"}}},
        answers={("r1", "ecs.new"): "InvalidParameter", ("r1", "ecs.new2"): 0.1},
    )
    assert result.prices == {("r1a", "ecs.new2"): (0.1, Status.ACTIVE)}
    assert len(result.requests) == 2
    assert "1 priced, 0 without a price, and 1 failed" in result.log


def test_alicloud_region_availability_info_retries_transient_errors():
    zone = _availability_zone("r1a", "InstanceType", [("ecs.g7.large", "WithStock")])
    available_zones = SimpleNamespace(
        available_zone=[SimpleNamespace(to_map=lambda: zone)]
    )
    client = Mock()
    client.describe_available_resource_with_options.side_effect = [
        _network_error("Read timed out."),
        SimpleNamespace(body=SimpleNamespace(available_zones=available_zones)),
    ]
    vendor = Mock(vendor_id="alicloud", regions=[Mock(region_id="r1")])
    with (
        patch("sc_crawler.vendors._alicloud._ecs_clients", return_value={"r1": client}),
        patch("sc_crawler.vendors._alicloud.sleep"),
    ):
        assert _get_region_availability_info(vendor) == {"r1": [zone]}


def test_alicloud_inventory_database_storage_prices_none_in_failed_regions():
    """A region failing to be looked up gets no prices, the others are priced."""
    vendor = Mock(vendor_id="alicloud")
    vendor.database_storages = [
        Mock(database_storage_id=storage["database_storage_id"])
        for storage in inventory_database_storages(vendor)
    ]
    rds_offers = {
        **_RDS_OFFERS,
        "eu-west-1": {"complete": False, "zones": {}, "classes": {}},
    }
    offers, specs, _ = _rds_patches(rds_offers)
    with (
        offers,
        specs,
        patch(
            "sc_crawler.vendors._alicloud._rds_clients",
            return_value={region_id: Mock() for region_id in rds_offers},
        ),
        patch(
            "sc_crawler.vendors._alicloud._fetch_rds_price",
            return_value={"currency": "USD", "modules": {"rds_storage": 0.001}},
        ),
    ):
        prices = inventory_database_storage_prices(vendor)
    assert {price["region_id"] for price in prices} == {"eu-central-1"}
    assert "eu-west-1" in vendor.log.call_args.args[0]
