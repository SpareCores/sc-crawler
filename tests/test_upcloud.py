from unittest.mock import Mock, patch

import pytest

from sc_crawler.table_fields import (
    Allocation,
    DatabaseEngine,
    DatabaseHaLevel,
    DatabaseHaStrategy,
    DatabaseStorageScope,
    PriceUnit,
    Status,
    StorageType,
)
from sc_crawler.utils import _GIB_TO_GB
from sc_crawler.vendors._upcloud import (
    _parse_gpu_model,
    _server_family,
    _upcloud_server_status,
    _warn_unknown_database_family,
    _warn_unknown_family,
    _warn_unknown_storage_tier,
    inventory_database_prices,
    inventory_database_storage_prices,
    inventory_database_storages,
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


def test_upcloud_server_status_from_current_offering():
    vendor = Mock(regions=[])
    assert (
        _upcloud_server_status(
            vendor,
            {
                "name": "HIMEM-2xCPU-16GB",
                "family": "general_purpose",
                "current_offering": "no",
            },
        )
        == Status.RETIRED
    )
    assert (
        _upcloud_server_status(
            vendor,
            {
                "name": "PREMIUM-2xCPU-4GB",
                "family": "premium",
                "current_offering": "yes",
            },
        )
        == Status.ACTIVE
    )


def test_upcloud_server_status_gpu_stock():
    vendor = Mock(regions=[Mock(region_id="de-fra1", status=Status.ACTIVE)])
    server = {
        "name": "GPU-8xCPU-64GB-1xL40S",
        "family": "gpu",
        "current_offering": "yes",
    }
    with patch(
        "sc_crawler.vendors._upcloud._get_gpu_region_availability",
        return_value={"GPU-8xCPU-64GB-1xL40S": {"amount": 2}},
    ):
        assert _upcloud_server_status(vendor, server) == Status.ACTIVE
    with patch(
        "sc_crawler.vendors._upcloud._get_gpu_region_availability",
        return_value={"GPU-8xCPU-64GB-1xL40S": {"amount": 0}},
    ):
        assert _upcloud_server_status(vendor, server) == Status.INACTIVE


def test_upcloud_server_status_gpu_without_regions_is_inactive():
    vendor = Mock(regions=[])
    assert (
        _upcloud_server_status(
            vendor,
            {
                "name": "GPU-8xCPU-64GB-1xL40S",
                "family": "gpu",
                "current_offering": "yes",
            },
        )
        == Status.INACTIVE
    )


def test_upcloud_inventory_servers_maps_plans():
    vendor = Mock(vendor_id="upcloud")
    server = {
        "name": "PREMIUM-1xCPU-2GB",
        "core_number": 1,
        "memory_amount": 2048,
        "storage_size": 25,
        "storage_tier": "maxiops",
        "public_traffic_out": 1024,
        "current_offering": "yes",
        "family": "premium",
    }
    with patch(
        "sc_crawler.vendors._upcloud._get_server_plans",
        return_value={"plans": {"plan": [server]}},
    ):
        rows = inventory_servers(vendor)
    assert rows[0]["compatible_storage_ids"] == ["maxiops", "standard", "hdd"]
    # the API gives the plan disk in GiB: 25 GiB is 26.8 GB
    assert rows[0]["storage_size"] == 27
    assert [disk.size for disk in rows[0]["storages"]] == [27]
    # the OS disk is on the plan's tier or a slower one
    assert rows[0]["bootable_storage_ids"] == ["maxiops", "standard", "hdd"]


def test_upcloud_inventory_servers_without_plan_disk():
    vendor = Mock(vendor_id="upcloud")
    vendor.regions = []
    # GPU plans come without a plan disk
    server = {
        "name": "GPU-8xCPU-64GB-1xL40S",
        "core_number": 8,
        "gpu_amount": 1,
        "gpu_model": "NVIDIA L40S",
        "memory_amount": 65536,
        "storage_size": 0,
        "storage_tier": None,
        "public_traffic_out": 12288,
        "current_offering": "yes",
        "family": "gpu",
    }
    with patch(
        "sc_crawler.vendors._upcloud._get_server_plans",
        return_value={"plans": {"plan": [server]}},
    ):
        rows = inventory_servers(vendor)
    assert rows[0]["storage_size"] == 0
    assert rows[0]["storages"] == []


@pytest.mark.parametrize(
    ("name", "family", "storage_size", "storage_tier", "bootable"),
    [
        # Starter plans include a Standard OS disk, MaxIOPS is refused
        ("STARTER-1xCPU-1GB", "starter", 10, "standard", ["standard", "hdd"]),
        ("STARTER-1xCPU-1GB", "starter", 10, "hdd", ["hdd"]),
        # unknown tier: unknown boot disks, not a storage id we do not have
        ("PREMIUM-1xCPU-1GB", "premium", 25, "maxiops_v2", None),
        # plans without included storage boot from any tier
        (
            "CLOUDNATIVE-1xCPU-4GB",
            "cloud_native",
            0,
            None,
            ["maxiops", "standard", "hdd"],
        ),
    ],
)
def test_upcloud_inventory_servers_bootable_storage_ids(
    name, family, storage_size, storage_tier, bootable
):
    vendor = Mock(vendor_id="upcloud")
    server = {
        "name": name,
        "core_number": 1,
        "memory_amount": 1024,
        "storage_size": storage_size,
        "storage_tier": storage_tier,
        "public_traffic_out": 1024,
        "current_offering": "yes",
        "family": family,
    }
    with patch(
        "sc_crawler.vendors._upcloud._get_server_plans",
        return_value={"plans": {"plan": [server]}},
    ):
        rows = inventory_servers(vendor)
    assert rows[0]["compatible_storage_ids"] == ["maxiops", "standard", "hdd"]
    assert rows[0]["bootable_storage_ids"] == bootable


def test_upcloud_inventory_databases_maps_pg_service_plans():
    vendor = Mock(vendor_id="upcloud")
    vendor.servers = [Mock(server_id="2xCPU-4GB"), Mock(server_id="4xCPU-16GB")]
    payload = {
        "properties": {
            "version": {"enum": ["16", "17"]},
            "pgbouncer": {"type": "object"},
            "pgaudit": {"type": "object"},
            "service_log": {"type": "boolean"},
            "pg_stat_monitor_enable": {"type": "boolean"},
            "ip_filter": {"type": "array"},
        },
        "service_plans": [
            {
                "plan": "2xCPU-4GB-50GB",
                "core_number": 2,
                "memory_amount": 4096,
                "storage_size": 51200,
                "storage_step_size": 10240,
                "storage_cap_size": 204800,
                "node_count": 1,
                "components": {
                    "compute": {"name": "2CPU-4GB", "cpu": 2, "memory_gb": 4},
                    "storage": {"included_gib": 50, "dynamic_storage_supported": True},
                },
                "backup_config_pg": {
                    "interval": 24,
                    "max_count": 7,
                    "recovery_mode": "pitr",
                },
                "zones": {"zone": [{"name": "fi-hel1"}]},
            },
            {
                "plan": "4xCPU-16GB-200GB-ha",
                "core_number": 4,
                "memory_amount": 16384,
                "storage_size": 204800,
                "storage_step_size": 10240,
                "storage_cap_size": 819200,
                "node_count": 2,
                "components": {
                    "compute": {"name": "4CPU-16GB", "cpu": 4, "memory_gb": 16},
                    "storage": {"included_gib": 200, "dynamic_storage_supported": True},
                },
                "backup_config_pg": {
                    "interval": 24,
                    "max_count": 14,
                    "recovery_mode": "pitr",
                },
                "zones": {"zone": [{"name": "fi-hel1"}]},
            },
        ],
    }
    with (
        patch(
            "sc_crawler.vendors._upcloud._get_pg_service_type",
            return_value=payload,
        ),
        patch(
            "sc_crawler.vendors._upcloud._get_database_plans",
            return_value={"service_types": []},
        ),
    ):
        rows = inventory_databases(vendor)
    by_id = {row["database_id"]: row for row in rows}
    assert by_id["2xCPU-4GB-50GB"]["engine"] == DatabaseEngine.POSTGRESQL
    assert by_id["2xCPU-4GB-50GB"]["family"] == "Legacy"
    assert by_id["2xCPU-4GB-50GB"]["display_name"] == (
        "Legacy: 2 vCPUs, 4 GiB RAM, 54 GB storage, 1 node"
    )
    assert by_id["2xCPU-4GB-50GB"]["server_id"] == "2xCPU-4GB"
    assert by_id["2xCPU-4GB-50GB"]["ha"] == [DatabaseHaLevel.NONE]
    assert by_id["2xCPU-4GB-50GB"]["ha_strategy"] == [DatabaseHaStrategy.NONE]
    assert by_id["2xCPU-4GB-50GB"]["scheduled_backups"] is True
    assert by_id["2xCPU-4GB-50GB"]["continuous_backups"] == 7
    assert by_id["2xCPU-4GB-50GB"]["memory_amount"] == 4096
    # 50 GiB / 150 GiB extra / 10 GiB step → decimal GB.
    assert by_id["2xCPU-4GB-50GB"]["storage_size"] == round(50 * _GIB_TO_GB)
    assert by_id["2xCPU-4GB-50GB"]["storage_extra_min"] == round(10 * _GIB_TO_GB)
    assert by_id["2xCPU-4GB-50GB"]["storage_extra_max"] == round(150 * _GIB_TO_GB)
    assert by_id["2xCPU-4GB-50GB"]["compatible_storage_ids"] == ["standard"]
    assert by_id["2xCPU-4GB-50GB"]["connection_pool"] is True
    assert by_id["2xCPU-4GB-50GB"]["sla"] == 99.999
    assert by_id["2xCPU-4GB-50GB"]["status"] == Status.ACTIVE
    assert by_id["4xCPU-16GB-200GB-ha"]["family"] == "Legacy"
    assert by_id["4xCPU-16GB-200GB-ha"]["server_id"] == "4xCPU-16GB"
    # 200 GiB on each node → decimal GB.
    assert by_id["4xCPU-16GB-200GB-ha"]["storage_size"] == round(200 * _GIB_TO_GB)
    assert by_id["4xCPU-16GB-200GB-ha"]["storage_extra_max"] == round(600 * _GIB_TO_GB)
    assert by_id["4xCPU-16GB-200GB-ha"]["ha"] == [DatabaseHaLevel.SINGLE_ZONE]
    assert by_id["4xCPU-16GB-200GB-ha"]["ha_strategy"] == [
        DatabaseHaStrategy.READABLE_CLUSTER
    ]
    assert by_id["4xCPU-16GB-200GB-ha"]["storage_extra_autosize"] is False
    assert by_id["4xCPU-16GB-200GB-ha"]["continuous_backups"] == 14


def test_upcloud_inventory_databases_maps_flexible_plans():
    vendor = Mock(vendor_id="upcloud")
    vendor.servers = [
        Mock(server_id="2xCPU-8GB"),
        Mock(server_id="HIMEM-64xCPU-512GB"),
        Mock(server_id="DEV-1xCPU-1GB"),
    ]
    with (
        patch(
            "sc_crawler.vendors._upcloud._get_pg_service_type",
            return_value={
                "properties": {
                    "version": {"enum": ["16", "17"]},
                    "pgbouncer": {"type": "object"},
                    "service_log": {"type": "boolean"},
                    "pg_stat_monitor_enable": {"type": "boolean"},
                },
                "service_plans": [],
            },
        ),
        patch(
            "sc_crawler.vendors._upcloud._get_database_plans",
            return_value={
                "service_types": [
                    {
                        "type": "pg",
                        "zones": ["fi-hel1"],
                        "compute_shapes": [
                            {
                                "compute": "rdb.development.1CPU-1GB",
                                "family": "development",
                                "cpu": 1,
                                "memory_gb": 1,
                                "dynamic_storage_supported": True,
                                "node_counts": [1],
                                "backups": ["mini"],
                                "storage": {
                                    "step_gib": 10,
                                    "options": [{"base_gib": 10, "max_gib": 40}],
                                },
                            },
                            {
                                "compute": "rdb.standard.2CPU-8GB",
                                "family": "standard",
                                "cpu": 2,
                                "memory_gb": 8,
                                "dynamic_storage_supported": True,
                                "node_counts": [1, 2, 3],
                                "backups": ["regular", "extended"],
                                "storage": {
                                    "step_gib": 10,
                                    "options": [
                                        {"base_gib": 80, "max_gib": 320},
                                        {"base_gib": 160, "max_gib": 640},
                                    ],
                                },
                            },
                            {
                                "compute": "rdb.memory.64CPU-512GB",
                                "family": "memory",
                                "cpu": 64,
                                "memory_gb": 512,
                                "dynamic_storage_supported": True,
                                "node_counts": [1, 2, 3],
                                "backups": ["regular"],
                                "storage": {
                                    "step_gib": 10,
                                    "options": [{"base_gib": 1000, "max_gib": 4000}],
                                },
                            },
                        ],
                    }
                ]
            },
        ),
    ):
        rows = inventory_databases(vendor)
    by_id = {row["database_id"]: row for row in rows}
    assert by_id["rdb.development.1CPU-1GB"]["family"] == "Developer"
    assert by_id["rdb.development.1CPU-1GB"]["ha"] == [DatabaseHaLevel.NONE]
    assert by_id["rdb.development.1CPU-1GB"]["ha_strategy"] == [DatabaseHaStrategy.NONE]
    assert by_id["rdb.development.1CPU-1GB"]["server_id"] == "DEV-1xCPU-1GB"
    assert by_id["rdb.development.1CPU-1GB"]["continuous_backups"] == 3
    assert by_id["rdb.development.1CPU-1GB"]["max_read_replicas"] == 0
    assert by_id["rdb.development.1CPU-1GB"]["compatible_storage_ids"] == ["standard"]
    assert by_id["rdb.standard.2CPU-8GB"]["family"] == "Standard"
    assert (
        by_id["rdb.standard.2CPU-8GB"]["display_name"] == "Standard: 2 vCPU, 8 GiB RAM"
    )
    assert by_id["rdb.standard.2CPU-8GB"]["ha"] == [
        DatabaseHaLevel.SINGLE_ZONE,
        DatabaseHaLevel.NONE,
    ]
    assert by_id["rdb.standard.2CPU-8GB"]["ha_strategy"] == [
        DatabaseHaStrategy.READABLE_CLUSTER,
        DatabaseHaStrategy.PASSIVE_STANDBY,
        DatabaseHaStrategy.NONE,
    ]
    assert by_id["rdb.standard.2CPU-8GB"]["server_id"] == "2xCPU-8GB"
    assert by_id["rdb.standard.2CPU-8GB"]["storage_size"] is None
    assert by_id["rdb.standard.2CPU-8GB"]["storage_extra_min"] == round(80 * _GIB_TO_GB)
    assert by_id["rdb.standard.2CPU-8GB"]["storage_extra_max"] == round(
        640 * _GIB_TO_GB
    )
    # extended tier
    assert by_id["rdb.standard.2CPU-8GB"]["continuous_backups"] == 31
    assert by_id["rdb.standard.2CPU-8GB"]["max_read_replicas"] == 2
    assert by_id["rdb.standard.2CPU-8GB"]["api_reference_object"] == {
        "service_type": "pg",
        "plan_compute": "rdb.standard.2CPU-8GB",
        "plan_node_counts": [1, 2, 3],
        "plan_backups": ["regular", "extended"],
        "plan_storage": {
            "step_gib": 10,
            "options": [
                {"base_gib": 80, "max_gib": 320},
                {"base_gib": 160, "max_gib": 640},
            ],
        },
    }
    assert by_id["rdb.development.1CPU-1GB"]["api_reference_object"] == {
        "service_type": "pg",
        "plan_compute": "rdb.development.1CPU-1GB",
        "plan_node_counts": [1],
        "plan_backups": ["mini"],
        "plan_storage": {
            "step_gib": 10,
            "options": [{"base_gib": 10, "max_gib": 40}],
        },
    }
    assert by_id["rdb.standard.2CPU-8GB"]["compatible_storage_ids"] == ["maxiops"]
    assert by_id["rdb.memory.64CPU-512GB"]["family"] == "High Memory"
    assert by_id["rdb.memory.64CPU-512GB"]["server_id"] == "HIMEM-64xCPU-512GB"
    assert by_id["rdb.memory.64CPU-512GB"]["memory_amount"] == 512 * 1024
    assert by_id["rdb.memory.64CPU-512GB"]["storage_size"] is None
    assert by_id["rdb.memory.64CPU-512GB"]["compatible_storage_ids"] == ["maxiops"]
    assert by_id["rdb.memory.64CPU-512GB"]["api_reference_object"]["plan_storage"] == {
        "step_gib": 10,
        "options": [{"base_gib": 1000, "max_gib": 4000}],
    }


def test_upcloud_inventory_databases_keeps_server_id_none_when_no_match():
    vendor = Mock(vendor_id="upcloud")
    vendor.servers = [Mock(server_id="8xCPU-32GB")]
    payload = {
        "properties": {"version": {"enum": ["16"]}},
        "service_plans": [
            {
                "plan": "2xCPU-4GB-50GB",
                "core_number": 2,
                "memory_amount": 4096,
                "storage_size": 51200,
                "storage_step_size": 10240,
                "storage_cap_size": 204800,
                "node_count": 1,
                "components": {
                    "compute": {"name": "2CPU-4GB", "cpu": 2, "memory_gb": 4},
                    "storage": {"included_gib": 50, "dynamic_storage_supported": False},
                },
                "backup_config_pg": {
                    "interval": 24,
                    "max_count": 7,
                    "recovery_mode": "pitr",
                },
                "zones": {"zone": [{"name": "fi-hel1"}]},
            }
        ],
    }
    with (
        patch(
            "sc_crawler.vendors._upcloud._get_pg_service_type",
            return_value=payload,
        ),
        patch(
            "sc_crawler.vendors._upcloud._get_database_plans",
            return_value={"service_types": []},
        ),
    ):
        rows = inventory_databases(vendor)
    assert rows[0]["server_id"] is None
    assert rows[0]["storage_extra_min"] == 0
    assert rows[0]["storage_extra_max"] == 0
    assert rows[0]["storage_extra_autosize"] is False
    assert rows[0]["compatible_storage_ids"] == []


def test_upcloud_inventory_databases_legacy_storage_support_missing_is_unknown():
    vendor = Mock(vendor_id="upcloud")
    vendor.servers = []
    payload = {
        "properties": {"version": {"enum": ["16"]}},
        "service_plans": [
            {
                "plan": "2xCPU-4GB-50GB",
                "core_number": 2,
                "memory_amount": 4096,
                "storage_size": 51200,
                "storage_step_size": 10240,
                "storage_cap_size": 204800,
                "node_count": 1,
                # no dynamic_storage_supported reported
                "components": {
                    "compute": {"name": "2CPU-4GB", "cpu": 2, "memory_gb": 4},
                    "storage": {"included_gib": 50},
                },
                "zones": {"zone": [{"name": "fi-hel1"}]},
            }
        ],
    }
    with (
        patch(
            "sc_crawler.vendors._upcloud._get_pg_service_type",
            return_value=payload,
        ),
        patch(
            "sc_crawler.vendors._upcloud._get_database_plans",
            return_value={"service_types": []},
        ),
    ):
        rows = inventory_databases(vendor)
    assert rows[0]["compatible_storage_ids"] is None


def test_upcloud_inventory_database_prices_from_price_list():
    vendor = Mock(vendor_id="upcloud")
    vendor.regions = [Mock(region_id="fi-hel1", status=Status.ACTIVE)]
    vendor.databases = [
        Mock(
            database_id="1x2xCPU-4GB-50GB",
            ha=[DatabaseHaLevel.NONE],
            ha_strategy=[DatabaseHaStrategy.NONE],
        ),
        Mock(
            database_id="2x4xCPU-8GB-100GB",
            ha=[DatabaseHaLevel.SINGLE_ZONE],
            ha_strategy=[DatabaseHaStrategy.READABLE_CLUSTER],
        ),
        Mock(
            database_id="rdb.standard.2CPU-8GB",
            ha=[DatabaseHaLevel.SINGLE_ZONE, DatabaseHaLevel.NONE],
            ha_strategy=[
                DatabaseHaStrategy.READABLE_CLUSTER,
                DatabaseHaStrategy.PASSIVE_STANDBY,
                DatabaseHaStrategy.NONE,
            ],
        ),
        Mock(
            database_id="rdb.development.1CPU-1GB",
            ha=[DatabaseHaLevel.NONE],
            ha_strategy=[DatabaseHaStrategy.NONE],
        ),
    ]
    mock_client = Mock()
    mock_client.get_prices.return_value = {
        "prices": {
            "currency": "EUR",
            "zone": [
                {
                    "name": "fi-hel1",
                    "managed_database_1x2xCPU-4GB-50GB": {"price": 500, "amount": 1},
                    "managed_database_2x4xCPU-8GB-100GB": {
                        "price": 1800,
                        "amount": 1,
                    },
                    "managed_database_compute_rdb.standard.2CPU-8GB": {
                        "price": 819.44,
                        "amount": 1,
                    },
                    "managed_database_compute_rdb.development.1CPU-1GB": {
                        "price": 125,
                        "amount": 1,
                    },
                    "managed_database_tiered_storage_standard": {"price": 1},
                }
            ],
        }
    }
    with patch("sc_crawler.vendors._upcloud._client", return_value=mock_client):
        prices = inventory_database_prices(vendor)
    by_key = {(p["database_id"], p["ha"], p["ha_strategy"]): p for p in prices}
    assert (
        by_key[("1x2xCPU-4GB-50GB", DatabaseHaLevel.NONE, DatabaseHaStrategy.NONE)][
            "allocation"
        ]
        == Allocation.ONDEMAND
    )
    assert (
        by_key[("1x2xCPU-4GB-50GB", DatabaseHaLevel.NONE, DatabaseHaStrategy.NONE)][
            "unit"
        ]
        == PriceUnit.HOUR
    )
    assert (
        by_key[("1x2xCPU-4GB-50GB", DatabaseHaLevel.NONE, DatabaseHaStrategy.NONE)][
            "price"
        ]
        == 5
    )
    assert (
        by_key[
            (
                "2x4xCPU-8GB-100GB",
                DatabaseHaLevel.SINGLE_ZONE,
                DatabaseHaStrategy.READABLE_CLUSTER,
            )
        ]["ha_strategy"]
        == DatabaseHaStrategy.READABLE_CLUSTER
    )
    # Per-node: 1x NONE, 1.9x 2-node standby, 2.6x 3-node readable.
    assert (
        by_key[
            ("rdb.standard.2CPU-8GB", DatabaseHaLevel.NONE, DatabaseHaStrategy.NONE)
        ]["price"]
        == 8.1944
    )
    assert (
        by_key[
            (
                "rdb.standard.2CPU-8GB",
                DatabaseHaLevel.SINGLE_ZONE,
                DatabaseHaStrategy.PASSIVE_STANDBY,
            )
        ]["price"]
        == 8.1944 * 1.9
    )
    assert (
        by_key[
            (
                "rdb.standard.2CPU-8GB",
                DatabaseHaLevel.SINGLE_ZONE,
                DatabaseHaStrategy.READABLE_CLUSTER,
            )
        ]["price"]
        == 8.1944 * 2.6
    )
    assert (
        by_key[
            ("rdb.development.1CPU-1GB", DatabaseHaLevel.NONE, DatabaseHaStrategy.NONE)
        ]["price"]
        == 1.25
    )
    assert (
        "rdb.development.1CPU-1GB",
        DatabaseHaLevel.SINGLE_ZONE,
        DatabaseHaStrategy.PASSIVE_STANDBY,
    ) not in by_key


def test_upcloud_inventory_database_storages_from_service_plans():
    vendor = Mock(vendor_id="upcloud")
    with (
        patch(
            "sc_crawler.vendors._upcloud._get_pg_service_type",
            return_value={
                "service_plans": [
                    {
                        "plan": "2xCPU-4GB-50GB",
                        "node_count": 1,
                        "storage_size": 51200,
                        "storage_step_size": 10240,
                        "storage_cap_size": 204800,
                    },
                    {
                        "plan": "4xCPU-16GB-200GB-ha",
                        "node_count": 2,
                        "storage_size": 204800,
                        "storage_step_size": 10240,
                        "storage_cap_size": 819200,
                    },
                ]
            },
        ),
        patch(
            "sc_crawler.vendors._upcloud._get_database_plans",
            return_value={
                "service_types": [
                    {
                        "type": "pg",
                        "compute_shapes": [
                            {
                                "compute": "rdb.standard.2CPU-8GB",
                                "storage": {
                                    "options": [
                                        {"base_gib": 80, "max_gib": 320},
                                        {"base_gib": 160, "max_gib": 640},
                                    ],
                                },
                            }
                        ],
                    }
                ]
            },
        ),
    ):
        rows = inventory_database_storages(vendor)
    by_id = {row["database_storage_id"]: row for row in rows}
    assert set(by_id) == {"standard", "maxiops"}
    assert by_id["standard"]["scope"] == DatabaseStorageScope.DATA
    assert by_id["standard"]["max_iops"] == 10000
    assert by_id["maxiops"]["max_iops"] == 100000
    # Standard: legacy only in this fixture (50–800 GiB per node).
    assert by_id["standard"]["min_size"] == round(50 * _GIB_TO_GB)
    assert by_id["standard"]["max_size"] == round(800 * _GIB_TO_GB)
    # MaxIOPS: rdb.standard shape options (80–640 GiB).
    assert by_id["maxiops"]["min_size"] == round(80 * _GIB_TO_GB)
    assert by_id["maxiops"]["max_size"] == round(640 * _GIB_TO_GB)
    assert by_id["maxiops"]["max_throughput"] == 400


def test_upcloud_database_storage_bounds_keep_per_node_sizes_of_multi_node_plans():
    vendor = Mock(vendor_id="upcloud")
    with (
        patch(
            "sc_crawler.vendors._upcloud._get_pg_service_type",
            return_value={
                "service_plans": [
                    {
                        "plan": "3x2xCPU-4GB-100GB",
                        "node_count": 3,
                        "storage_size": 102400,
                        "storage_cap_size": 512000,
                        "components": {"storage": {"included_gib": 100}},
                    },
                ]
            },
        ),
        patch(
            "sc_crawler.vendors._upcloud._get_database_plans",
            return_value={"service_types": []},
        ),
    ):
        rows = inventory_database_storages(vendor)
    assert len(rows) == 1
    assert rows[0]["database_storage_id"] == "standard"
    assert rows[0]["min_size"] == round(100 * _GIB_TO_GB)
    assert rows[0]["max_size"] == round(500 * _GIB_TO_GB)


def test_upcloud_inventory_database_storage_prices_from_zone_list():
    vendor = Mock(vendor_id="upcloud")
    vendor.regions = [
        Mock(region_id="fi-hel1", status=Status.ACTIVE),
        Mock(region_id="de-fra1", status=Status.ACTIVE),
    ]
    vendor.database_storages = [
        Mock(database_storage_id="standard"),
        Mock(database_storage_id="maxiops"),
    ]
    mock_client = Mock()
    mock_client.get_prices.return_value = {
        "prices": {
            "currency": "EUR",
            "zone": [
                {
                    "name": "fi-hel1",
                    "managed_database_tiered_storage_standard": {"price": 0.55},
                    "managed_database_tiered_storage_maxiops": {"price": 1.38},
                },
                {
                    "name": "de-fra1",
                    "managed_database_tiered_storage_standard": {"price": 0.55},
                    "managed_database_tiered_storage_maxiops": {"price": 1.38},
                },
            ],
        }
    }
    with patch("sc_crawler.vendors._upcloud._client", return_value=mock_client):
        rows = inventory_database_storage_prices(vendor)
    assert len(rows) == 4
    by_key = {(row["region_id"], row["database_storage_id"]): row for row in rows}
    assert set(by_key) == {
        ("fi-hel1", "standard"),
        ("fi-hel1", "maxiops"),
        ("de-fra1", "standard"),
        ("de-fra1", "maxiops"),
    }
    assert by_key[("fi-hel1", "standard")]["unit"] == PriceUnit.GB_MONTH
    assert round(by_key[("fi-hel1", "standard")]["price"], 4) == round(0.0055 * 730, 4)
    assert round(by_key[("fi-hel1", "maxiops")]["price"], 4) == round(0.0138 * 730, 4)


def test_upcloud_parse_gpu_model_standardizes_rtx_pro_6000():
    gpu = _parse_gpu_model("NVIDIA RTX PRO 6000 Blackwell Server Edition", 2)
    assert gpu["accelerator_model"] == "RTX PRO 6000"
    assert gpu["accelerator_manufacturer"] == "NVIDIA"
    assert gpu["accelerator_memory_min"] == 96 * 1024
    assert gpu["accelerator_memory_total"] == 2 * 96 * 1024


def _plan(name, family, **extra):
    return {
        "name": name,
        "core_number": 2,
        "memory_amount": 4096,
        "storage_size": 25,
        "storage_tier": "maxiops",
        "public_traffic_out": 1024,
        "current_offering": "yes",
        "family": family,
        **extra,
    }


def test_upcloud_server_family_from_api_family():
    # values from a live GET /1.3/plan response
    for api_family, family in [
        ("starter", "Starter"),
        ("developer", "Developer"),
        ("premium", "Premium"),
        ("cloud_native", "Cloud Native"),
        ("general_purpose", "General Purpose"),
        ("gpu", "GPU"),
    ]:
        assert _server_family({"name": "x", "family": api_family}) == family
    # retired plans reported as general_purpose keep the family of the name prefix
    for name, family in [
        ("HICPU-8xCPU-16GB", "High CPU"),
        ("HIMEM-2xCPU-16GB", "High Memory"),
    ]:
        assert _server_family({"name": name, "family": "general_purpose"}) == family


def test_upcloud_missing_family_is_empty_and_warned_once():
    _warn_unknown_family.cache_clear()
    with patch("sc_crawler.vendors._upcloud.logger") as logger:
        assert _server_family({"name": "NEW-1xCPU-1GB"}) is None
        assert _server_family({"name": "NEW-1xCPU-1GB", "family": ""}) is None
        assert _server_family({"name": "PREMIUM-1xCPU-1GB", "family": "premium"})
    warnings = [call.args[0] for call in logger.warning.call_args_list]
    assert len(warnings) == 1
    assert "NEW-1xCPU-1GB" in warnings[0]


def test_upcloud_inventory_servers_sets_family_and_series():
    plans = [
        _plan("STARTER-1xCPU-4GB", "starter"),
        # the API puts the HIMEM/HICPU plans into general_purpose
        _plan("HIMEM-2xCPU-8GB", "general_purpose"),
        _plan("HICPU-2xCPU-4GB", "general_purpose"),
        _plan("CLOUDNATIVE-2xCPU-8GB", "cloud_native"),
        _plan(
            "GPU-8xCPU-64GB-1xL40S",
            "gpu",
            gpu_amount=1,
            gpu_model="NVIDIA L40S",
        ),
    ]
    with (
        patch(
            "sc_crawler.vendors._upcloud._get_server_plans",
            return_value={"plans": {"plan": plans}},
        ),
        patch(
            "sc_crawler.vendors._upcloud._upcloud_server_status",
            return_value=Status.ACTIVE,
        ),
    ):
        rows = inventory_servers(Mock(vendor_id="upcloud"))
    by_id = {row["server_id"]: row for row in rows}
    assert by_id["STARTER-1xCPU-4GB"]["family"] == "Starter"
    assert by_id["HIMEM-2xCPU-8GB"]["family"] == "High Memory"
    assert by_id["HICPU-2xCPU-4GB"]["family"] == "High CPU"
    assert by_id["CLOUDNATIVE-2xCPU-8GB"]["family"] == "Cloud Native"
    assert by_id["GPU-8xCPU-64GB-1xL40S"]["family"] == "GPU"
    # series is only set for GPU plans, as the GPU model
    assert by_id["GPU-8xCPU-64GB-1xL40S"]["series"] == "L40S"
    for name in ["STARTER-1xCPU-4GB", "HIMEM-2xCPU-8GB", "CLOUDNATIVE-2xCPU-8GB"]:
        assert by_id[name]["series"] is None

    # Cloud Native plans do not include a public IPv4 address, the others do
    assert by_id["CLOUDNATIVE-2xCPU-8GB"]["ipv4"] == 0
    for name in ["STARTER-1xCPU-4GB", "HIMEM-2xCPU-8GB", "GPU-8xCPU-64GB-1xL40S"]:
        assert by_id[name]["ipv4"] == 1
    assert by_id["HIMEM-2xCPU-8GB"]["description"] == "High Memory (2 vCPUs, 8 GiB RAM)"
    assert by_id["GPU-8xCPU-64GB-1xL40S"]["description"] == (
        "GPU (8 vCPUs, 64 GiB RAM, 1x L40S)"
    )


def test_upcloud_inventory_databases_unknown_flexible_family_is_unknown_and_warned():
    _warn_unknown_database_family.cache_clear()
    vendor = Mock(vendor_id="upcloud")
    vendor.servers = []
    shape = {
        "compute": "rdb.future.2CPU-8GB",
        "family": "future",
        "cpu": 2,
        "memory_gb": 8,
        "dynamic_storage_supported": True,
        "node_counts": [1],
        "backups": ["regular"],
        "storage": {"step_gib": 10, "options": [{"base_gib": 80, "max_gib": 320}]},
    }
    with (
        patch(
            "sc_crawler.vendors._upcloud._get_pg_service_type",
            return_value={"properties": {"version": {"enum": ["17"]}}, "zones": []},
        ),
        patch(
            "sc_crawler.vendors._upcloud._get_database_plans",
            return_value={
                "service_types": [
                    {"type": "pg", "zones": ["fi-hel1"], "compute_shapes": [shape]}
                ]
            },
        ),
        patch("sc_crawler.vendors._upcloud.logger") as logger,
    ):
        rows = inventory_databases(vendor)
    row = next(r for r in rows if r["database_id"] == "rdb.future.2CPU-8GB")
    assert row["family"] is None
    # UpCloud has no series, the column stays at its empty default
    assert row.get("series") is None
    assert row["compatible_storage_ids"] is None
    # the text still tells the plan family
    assert "future" in row["description"]
    warnings = [call.args[0] for call in logger.warning.call_args_list]
    assert len(warnings) == 1
    assert "database family future" in warnings[0]


def test_upcloud_inventory_storages_converts_gib_to_gb():
    # docs: "1 GiB – 4 TiB" per volume, stored in GB like the other vendors
    items = inventory_storages(Mock(vendor_id="upcloud"))
    assert {s["storage_id"] for s in items} == {"hdd", "maxiops", "standard"}
    for storage in items:
        assert storage["min_size"] == 1  # 1 GiB = 1.07 GB
        assert storage["max_size"] == 4398  # 4096 GiB


def test_upcloud_inventory_storage_prices_per_gb_month():
    vendor = Mock(vendor_id="upcloud")
    vendor.regions = [Mock(region_id="fi-hel1", status=Status.ACTIVE)]
    mock_client = Mock()
    mock_client.get_prices.return_value = {
        "prices": {
            "zone": [
                {
                    "name": "fi-hel1",
                    "storage_maxiops": {"price": 0.031},
                    "server_plan_x": {"price": 1},
                }
            ]
        }
    }
    with patch("sc_crawler.vendors._upcloud._client", return_value=mock_client):
        rows = inventory_storage_prices(vendor)
    assert len(rows) == 1
    assert rows[0]["storage_id"] == "maxiops"
    assert rows[0]["unit"] == PriceUnit.GB_MONTH
    # cents per GiB and hour -> EUR per GB and month (24 x 30 hours)
    assert rows[0]["price"] == pytest.approx(0.031 / 100 * 720 / _GIB_TO_GB)


@pytest.mark.parametrize(
    "storage_tier,expected",
    [
        ("maxiops", (100_000, 30_000, 400, None)),
        ("standard", (10_000, 10_000, None, None)),
        # Archive tier
        ("hdd", (600, 600, None, None)),
        # plans without bundled storage
        (None, (None, None, None, None)),
    ],
)
def test_upcloud_inventory_servers_bundled_storage_speed(storage_tier, expected):
    plan = _plan("2xCPU-4GB", "general_purpose", storage_tier=storage_tier)
    with (
        patch(
            "sc_crawler.vendors._upcloud._get_server_plans",
            return_value={"plans": {"plan": [plan]}},
        ),
        patch(
            "sc_crawler.vendors._upcloud._upcloud_server_status",
            return_value=Status.ACTIVE,
        ),
    ):
        (row,) = inventory_servers(Mock(vendor_id="upcloud"))
    assert (
        row["storage_read_iops_max"],
        row["storage_write_iops_max"],
        row["storage_read_throughput_max"],
        row["storage_write_throughput_max"],
    ) == expected
    expected_type = {"hdd": StorageType.HDD, None: None}.get(
        storage_tier, StorageType.SSD
    )
    assert row["storage_type"] == expected_type
    assert [d.storage_type for d in row["storages"]] == (
        [expected_type] if storage_tier else []
    )
    # the single plan disk carries the same speed
    assert [
        (
            d.read_iops_max,
            d.write_iops_max,
            d.read_throughput_max,
            d.write_throughput_max,
        )
        for d in row["storages"]
    ] == ([expected] if storage_tier else [])


def test_upcloud_storage_tier_without_disk_has_no_speed():
    plan = _plan("2xCPU-4GB", "general_purpose", storage_tier="maxiops")
    plan["storage_size"] = 0
    with (
        patch(
            "sc_crawler.vendors._upcloud._get_server_plans",
            return_value={"plans": {"plan": [plan]}},
        ),
        patch(
            "sc_crawler.vendors._upcloud._upcloud_server_status",
            return_value=Status.ACTIVE,
        ),
    ):
        (row,) = inventory_servers(Mock(vendor_id="upcloud"))
    assert row["storages"] == []
    assert (
        row["storage_read_iops_max"],
        row["storage_write_iops_max"],
        row["storage_read_throughput_max"],
        row["storage_write_throughput_max"],
    ) == (None, None, None, None)


def test_upcloud_unknown_storage_tier_is_empty_and_warned_once():
    _warn_unknown_storage_tier.cache_clear()
    plans = [
        _plan("2xCPU-4GB", "general_purpose", storage_tier="new-tier"),
        _plan("4xCPU-8GB", "general_purpose", storage_tier="new-tier"),
    ]
    with (
        patch(
            "sc_crawler.vendors._upcloud._get_server_plans",
            return_value={"plans": {"plan": plans}},
        ),
        patch(
            "sc_crawler.vendors._upcloud._upcloud_server_status",
            return_value=Status.ACTIVE,
        ),
        patch("sc_crawler.vendors._upcloud.logger") as logger,
    ):
        rows = inventory_servers(Mock(vendor_id="upcloud"))
    assert {row["server_id"] for row in rows} == {"2xCPU-4GB", "4xCPU-8GB"}
    for row in rows:
        assert (
            row["storage_read_iops_max"],
            row["storage_write_iops_max"],
            row["storage_read_throughput_max"],
            row["storage_write_throughput_max"],
        ) == (None, None, None, None)
        # the disk is listed without speed
        assert [(d.size, d.read_iops_max) for d in row["storages"]] == [
            (row["storage_size"], None)
        ]
    warnings = [call.args[0] for call in logger.warning.call_args_list]
    assert len(warnings) == 1
    assert "new-tier" in warnings[0]


def test_inventory_regions_status_from_region_retirement_rules():
    from datetime import date
    from re import compile as recompile

    from sc_crawler.vendors._upcloud import inventory_regions

    zones = {
        "zones": {
            "zone": [
                {"id": "au-syd1", "description": "Sydney #1", "public": "yes"},
                {"id": "de-fra1", "description": "Frankfurt #1", "public": "yes"},
            ]
        }
    }
    rules = ((recompile(r"au-syd1"), date(2000, 1, 1)),)
    with (
        patch("sc_crawler.vendors._upcloud._get_zones", return_value=zones),
        patch("sc_crawler.vendors._upcloud._UPCLOUD_REGION_RETIREMENT_RULES", rules),
    ):
        items = inventory_regions(Mock(vendor_id="upcloud"))
    assert {item["region_id"]: item["status"] for item in items} == {
        "au-syd1": Status.RETIRED,
        "de-fra1": Status.ACTIVE,
    }


def _vendor_with_a_region_per_status():
    """One region for each status, using the name of the status as the region id."""
    vendor = Mock(vendor_id="upcloud")
    vendor.regions = [Mock(region_id=status.name, status=status) for status in Status]
    vendor.databases = [
        Mock(
            database_id="db",
            ha=[DatabaseHaLevel.NONE],
            ha_strategy=[DatabaseHaStrategy.NONE],
        )
    ]
    vendor.database_storages = [Mock(database_storage_id="standard")]
    return vendor


@pytest.mark.parametrize(
    "inventory",
    [
        inventory_zones,
        inventory_server_prices,
        inventory_server_prices_spot,
        inventory_storage_prices,
        inventory_traffic_prices,
        inventory_ipv4_prices,
        inventory_database_prices,
        inventory_database_storage_prices,
    ],
)
def test_upcloud_zones_and_prices_only_in_orderable_regions(inventory):
    # the price list still has all regions, and one that is not in our data
    zones = [
        {
            "name": name,
            "server_plan_1xCPU-1GB": {"price": 1},
            "server_plan_SPOT-1xCPU-1GB": {"price": 1},
            "storage_maxiops": {"price": 1},
            "public_ipv4_bandwidth_out": {"price": 1},
            "ipv4_address": {"price": 1},
            "managed_database_db": {"price": 1},
            "managed_database_tiered_storage_standard": {"price": 1},
        }
        for name in [status.name for status in Status] + ["unknown"]
    ]
    with (
        patch(
            "sc_crawler.vendors._upcloud._get_prices",
            return_value={"prices": {"currency": "EUR", "zone": zones}},
        ),
        patch(
            "sc_crawler.vendors._upcloud._get_gpu_region_availability", return_value={}
        ),
    ):
        items = inventory(_vendor_with_a_region_per_status())
    assert {item["region_id"] for item in items} == {
        "ACTIVE",
        "PLANNED_FOR_RETIREMENT",
    }


@pytest.mark.parametrize(
    "in_stock,expected",
    [
        ("ACTIVE", Status.ACTIVE),
        ("PLANNED_FOR_RETIREMENT", Status.ACTIVE),
        ("RETIRED", Status.INACTIVE),
        ("INACTIVE", Status.INACTIVE),
    ],
)
def test_upcloud_gpu_server_stock_counts_only_in_orderable_regions(in_stock, expected):
    server = {"name": "GPU-x", "family": "gpu", "current_offering": "yes"}
    with patch(
        "sc_crawler.vendors._upcloud._get_gpu_region_availability",
        side_effect=lambda region_id: (
            {"GPU-x": {"amount": 2}} if region_id == in_stock else {}
        ),
    ):
        status = _upcloud_server_status(_vendor_with_a_region_per_status(), server)
    assert status == expected
