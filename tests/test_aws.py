from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

import pytest

from sc_crawler.table_fields import (
    AcceleratorType,
    Allocation,
    DatabaseEngine,
    DatabaseHaLevel,
    DatabaseHaStrategy,
    DatabaseSecurityFeature,
    DatabaseWireProtocol,
    Hypervisor,
    PriceUnit,
    Status,
    StorageType,
)
from sc_crawler.vendors import _aws
from sc_crawler.vendors._aws import (
    _boto_describe_db_major_engine_versions_first,
    _compatible_storage_ids,
    _database_compatible_storage_ids,
    _database_family,
    _describe_orderable_db_instance_options_for_class_with_progress,
    _extract_rds_bundled_storage_size,
    _get_gpu_of_instance_type,
    _get_gpus_of_instance_type,
    _get_instance_store_iops,
    _get_network_speed_gbps,
    _get_rds_instance_products_by_region,
    _get_server_products,
    _get_storage_bounds_from_orderable_options,
    _get_storage_of_instance_type,
    _get_storages_of_instance_type,
    _instance_family,
    _instance_series,
    _make_server_from_instance_type,
    _orderable_region_ids,
    _server_series_categories,
    _warn_unknown_family,
    _warn_unknown_instance_store_iops,
    storage_manual_data,
)
from sc_crawler.vendors._aws import (
    _reconcile_server_status as aws_reconcile_server_status,
)
from sc_crawler.vendors._aws import (
    inventory_database_prices as aws_database_prices,
)
from sc_crawler.vendors._aws import (
    inventory_database_storage_prices as aws_database_storage_prices,
)
from sc_crawler.vendors._aws import (
    inventory_database_storages as aws_database_storages,
)
from sc_crawler.vendors._aws import (
    inventory_databases as aws_databases,
)
from sc_crawler.vendors._aws import (
    inventory_server_prices as aws_server_prices,
)
from sc_crawler.vendors._aws import (
    inventory_storage_prices as aws_storage_prices,
)
from sc_crawler.vendors._aws import (
    inventory_storages as aws_storages,
)


def _aws_ondemand_terms(price: str = "0.1", currency: str = "USD") -> dict:
    return {
        "OnDemand": {
            "term": {
                "priceDimensions": {
                    "dim": {"pricePerUnit": {currency: price}},
                }
            }
        }
    }


def _aws_rds_instance_product(
    *,
    instance_type: str,
    region: str = "us-east-1",
    deployment: str = "Single-AZ",
    family: str = "General purpose",
    vcpu: str = "2",
    memory: str = "8 GiB",
    storage: str = "EBS Only",
    price: str = "0.145",
) -> dict:
    return {
        "product": {
            "productFamily": "Database Instance",
            "attributes": {
                "instanceType": instance_type,
                "regionCode": region,
                "deploymentOption": deployment,
                "instanceFamily": family,
                "vcpu": vcpu,
                "memory": memory,
                "storage": storage,
            },
        },
        "terms": _aws_ondemand_terms(price),
    }


def _aws_rds_storage_product(
    *,
    volume_type: str,
    region: str = "us-east-1",
    deployment: str = "Single-AZ",
    price: str = "0.115",
) -> dict:
    return {
        "product": {
            "productFamily": "Database Storage",
            "attributes": {
                "volumeType": volume_type,
                "regionCode": region,
                "deploymentOption": deployment,
            },
        },
        "terms": _aws_ondemand_terms(price),
    }


def _aws_vendor(*, regions=None, servers=None, databases=None, database_storages=None):
    vendor = Mock(vendor_id="aws")
    vendor.regions = regions or []
    vendor.servers = servers or []
    vendor.databases = databases or []
    vendor.database_storages = database_storages or []
    vendor.progress_tracker = Mock(
        start_task=Mock(), advance_task=Mock(), hide_task=Mock()
    )
    return vendor


# instance categories as returned by the Pricing API (sample of the real mapping)
_API_CATEGORIES = {
    "m5": "General Purpose",
    "m8gd": "General Purpose",
    "t1": "General Purpose",
    "t4g": "General Purpose",
    "c7i-flex": "Compute Optimized",
    "r8g": "Memory Optimized",
    "u-12tb1": "Memory Optimized",
    "i4i": "Storage Optimized",
    "p5": "Accelerated Computing",
    "p6-b200": "Accelerated Computing",
    "trn2": "Accelerated Computing",
    "f1": "Accelerated Computing",
    "g3s": "Accelerated Computing",
    "p2": "Accelerated Computing",
    "hpc7a": "High-Performance Computing",
}


@pytest.fixture(autouse=True)
def _no_pricing_api_categories():
    """Keep the tests offline: instance categories from a fake Pricing API."""
    # the cached Pricing API products must not leak between tests
    _get_server_products.cache_clear()
    with patch(
        "sc_crawler.vendors._aws._server_series_categories",
        return_value=_API_CATEGORIES,
    ):
        yield
    _get_server_products.cache_clear()


def test_aws_extract_rds_storage_size():
    assert _extract_rds_bundled_storage_size(None) is None
    assert _extract_rds_bundled_storage_size("EBS Only") is None
    assert _extract_rds_bundled_storage_size("ebs only") is None
    # GB as in the EC2 instance store specs, no GiB conversion
    assert _extract_rds_bundled_storage_size("1 x 118 NVMe SSD") == 118
    assert _extract_rds_bundled_storage_size("2 x 1425 NVMe SSD") == 2850
    assert _extract_rds_bundled_storage_size("3 X 950 NVMe SSD") == 2850
    assert _extract_rds_bundled_storage_size("not a size") is None


def test_aws_orderable_options_skips_failing_region_when_sentry_captures():
    from contextlib import contextmanager, suppress

    vendor = _aws_vendor()
    options = [{"DBInstanceClass": "db.m5.large", "MultiAZCapable": True}]

    def describe(region, db_instance_class):
        if region == "ap-southeast-7":
            raise ConnectionError(f"rds.{region}.amazonaws.com refused")
        if region == "us-east-1":
            return options
        return []

    @contextmanager
    def capture(vendor, on_error=None):
        with suppress(ConnectionError):
            yield

    with (
        patch(
            "sc_crawler.vendors._aws._boto_describe_orderable_db_instance_options",
            side_effect=describe,
        ),
        patch(
            "sc_crawler.vendors._aws.sentry_capture_or_raise",
            side_effect=capture,
        ),
    ):
        result = _describe_orderable_db_instance_options_for_class_with_progress(
            ["ap-southeast-7", "us-east-1"],
            "db.m5.large",
            vendor,
        )
    assert result == options
    vendor.progress_tracker.advance_task.assert_called_once()


def test_aws_orderable_region_ids_priority_and_orderable_only():
    vendor = _aws_vendor(
        regions=[
            Mock(region_id="ap-south-1", status=Status.ACTIVE),
            Mock(region_id="eu-west-1", status=Status.ACTIVE),
            Mock(region_id="us-east-1", status=Status.INACTIVE),
            Mock(region_id="eu-central-1", status=Status.ACTIVE),
            Mock(region_id="us-west-2", status=Status.PLANNED_FOR_RETIREMENT),
            Mock(region_id="us-west-1", status=Status.RETIRED),
        ]
    )
    assert _orderable_region_ids(vendor) == [
        "eu-west-1",
        "eu-central-1",
        "ap-south-1",
        "us-west-2",
    ]


def test_aws_major_engine_versions_try_regions_in_order():
    with patch(
        "sc_crawler.vendors._aws._boto_describe_db_major_engine_versions",
        side_effect=[[], ["15", "16"], ["14"]],
    ) as describe:
        versions = _boto_describe_db_major_engine_versions_first(
            ["eu-west-1", "us-east-1", "eu-central-1"]
        )
    assert versions == ["15", "16"]
    assert describe.call_args_list[0].args == ("eu-west-1",)
    assert describe.call_args_list[1].args == ("us-east-1",)
    assert describe.call_count == 2


def test_aws_instance_products_by_region_collects_all_deployment_options():
    products = [
        _aws_rds_instance_product(
            instance_type="db.m5.large",
            region="us-east-1",
            deployment="Multi-AZ",
            price="0.29",
            vcpu="99",  # should be overwritten by later Single-AZ attrs
        ),
        _aws_rds_instance_product(instance_type="db.m5.large", region="us-east-1"),
        _aws_rds_instance_product(
            instance_type="db.c6gd.large",
            region="us-east-1",
            deployment="Multi-AZ (readable standbys)",
            price="0.50",
            family="Compute optimized",
        ),
        _aws_rds_instance_product(instance_type="db.r6g.large", region="eu-west-1"),
        {
            "product": {
                "productFamily": "Database Storage",
                "attributes": {"volumeType": "Magnetic", "regionCode": "us-east-1"},
            },
            "terms": _aws_ondemand_terms(),
        },
    ]
    with patch(
        "sc_crawler.vendors._aws._boto_get_rds_products",
        return_value=products,
    ):
        by_region, deployment_options = (
            _get_rds_instance_products_by_region.__wrapped__()
        )
    assert set(by_region) == {"us-east-1", "eu-west-1"}
    assert set(by_region["us-east-1"]) == {"db.m5.large", "db.c6gd.large"}
    # Prefer Single-AZ attrs when both Multi-AZ and Single-AZ meters exist.
    assert by_region["us-east-1"]["db.m5.large"]["vcpu"] == "2"
    assert by_region["us-east-1"]["db.m5.large"]["deploymentOption"] == "Single-AZ"
    # Readable-standbys-only classes still enter the catalog index.
    assert (
        by_region["us-east-1"]["db.c6gd.large"]["deploymentOption"]
        == "Multi-AZ (readable standbys)"
    )
    assert by_region["eu-west-1"]["db.r6g.large"]["vcpu"] == "2"
    assert deployment_options["db.m5.large"] == frozenset({"Single-AZ", "Multi-AZ"})
    assert deployment_options["db.c6gd.large"] == frozenset(
        {"Multi-AZ (readable standbys)"}
    )
    assert deployment_options["db.r6g.large"] == frozenset({"Single-AZ"})


def test_aws_storage_bounds_from_orderable_options():
    options_by_database = {
        "db.m5.large": [
            {
                "StorageType": "gp3",
                "MinStorageSize": 20,
                "MaxStorageSize": 65536,
                "MaxIopsPerDbInstance": 40000,
                "MaxStorageThroughputPerDbInstance": 4000,
            },
            {
                "StorageType": "gp2",
                "MinStorageSize": 20,
                "MaxStorageSize": 65536,
                "MaxIopsPerDbInstance": 16000,
                "MaxStorageThroughputPerDbInstance": 250,
            },
        ],
        "db.t3.micro": [
            {
                "StorageType": "gp3",
                "MinStorageSize": 5,
                "MaxStorageSize": 16384,
                "MaxIopsPerDbInstance": 64000,
                "MaxStorageThroughputPerDbInstance": 1000,
            },
        ],
    }
    bounds = _get_storage_bounds_from_orderable_options(options_by_database)
    assert bounds["gp3"]["min_size"] == 5
    assert bounds["gp3"]["max_size"] == 70369
    assert bounds["gp3"]["max_iops"] == 64000
    assert bounds["gp3"]["max_throughput"] == 4000
    assert bounds["gp2"]["max_iops"] == 16000
    assert bounds["gp2"]["max_size"] == 70369
    assert "standard" not in bounds


def test_aws_inventory_databases_description_server_id_and_capabilities():
    vendor = _aws_vendor(
        regions=[Mock(region_id="us-east-1", status=Status.ACTIVE)],
        servers=[
            Mock(server_id="m5.large", api_reference="m5.large", memory_amount=8192),
            Mock(
                server_id="r6gd.xlarge",
                api_reference="r6gd.xlarge",
                memory_amount=32768,
                storage_size=237,
            ),
            Mock(
                server_id="m8g.12xlarge",
                api_reference="m8g.12xlarge",
                memory_amount=196608,
            ),
        ],
    )
    prices_by_region = {
        "us-east-1": {
            # the Price List memory is wrong: 192 GiB in the RDS and EC2 docs
            "db.m8g.12xlarge": {
                "instanceFamily": "General purpose",
                "vcpu": "48",
                "memory": "256 GiB",
                "storage": "EBS Only",
            },
            "db.m5.large": {
                "instanceFamily": "General purpose",
                "vcpu": "2",
                "memory": "8 GiB",
                "storage": "EBS Only",
            },
            # the Price List storage is wrong: 1 x 237 GB in the RDS and EC2 docs
            "db.r6gd.xlarge": {
                "instanceFamily": "Memory optimized",
                "vcpu": "4",
                "memory": "32 GiB",
                "storage": "1 x 118 NVMe SSD",
            },
            # no EC2 instance type: Price List storage
            "db.r5d.large": {
                "instanceFamily": "Memory optimized",
                "vcpu": "2",
                "memory": "16 GiB",
                "storage": "1 x 75 NVMe SSD",
            },
            # no orderable options: retired, storage unknown
            "db.t1.micro": {
                "instanceFamily": "General purpose",
                "vcpu": "1",
                "memory": "1 GiB",
                "storage": "EBS Only",
            },
        }
    }
    options_by_database = {
        "db.m5.large": [
            {
                "StorageType": "gp3",
                "MultiAZCapable": True,
                "SupportsStorageAutoscaling": True,
                "MinStorageSize": 20,
                "MaxStorageSize": 65536,
                "SupportsStorageEncryption": True,
                "SupportsEnhancedMonitoring": True,
                "SupportsPerformanceInsights": True,
                "ReadReplicaCapable": True,
            },
        ],
        "db.r6gd.xlarge": [
            {
                "MultiAZCapable": False,
                "SupportsStorageAutoscaling": False,
                "MinStorageSize": 100,
                "MaxStorageSize": 16384,
                "SupportsStorageEncryption": True,
                "SupportsEnhancedMonitoring": False,
                "SupportsPerformanceInsights": False,
                "ReadReplicaCapable": False,
            },
        ],
        "db.t1.micro": [],
        "db.m8g.12xlarge": [],
        "db.r5d.large": [],
    }
    with (
        patch(
            "sc_crawler.vendors._aws._get_rds_instance_products_by_region",
            return_value=(
                prices_by_region,
                {
                    "db.m5.large": frozenset({"Single-AZ", "Multi-AZ"}),
                    "db.r6gd.xlarge": frozenset({"Single-AZ"}),
                    "db.t1.micro": frozenset({"Single-AZ"}),
                    "db.m8g.12xlarge": frozenset({"Single-AZ"}),
                    "db.r5d.large": frozenset({"Single-AZ"}),
                },
            ),
        ),
        patch(
            "sc_crawler.vendors._aws._boto_describe_db_major_engine_versions_first",
            return_value=["15", "16"],
        ),
        patch(
            "sc_crawler.vendors._aws._lookup_orderable_db_instance_options",
            return_value=options_by_database,
        ),
    ):
        rows = aws_databases(vendor)
    by_id = {row["database_id"]: row for row in rows}
    assert set(by_id) == {
        "db.m5.large",
        "db.r6gd.xlarge",
        "db.t1.micro",
        "db.m8g.12xlarge",
        "db.r5d.large",
    }
    # memory of the EC2 instance type, not the wrong Price List value
    assert by_id["db.m8g.12xlarge"]["memory_amount"] == 192 * 1024
    assert by_id["db.m8g.12xlarge"]["description"] == (
        "General purpose (48 vCPU, 192.0 GiB RAM)"
    )
    # no EC2 instance type: Price List memory
    assert by_id["db.t1.micro"]["server_id"] is None
    assert by_id["db.t1.micro"]["memory_amount"] == 1024
    # no EC2 instance type: Price List storage
    assert by_id["db.r5d.large"]["server_id"] is None
    assert by_id["db.r5d.large"]["storage_size"] == 75
    assert by_id["db.m5.large"]["server_id"] == "m5.large"
    assert by_id["db.m5.large"]["family"] == "General Purpose"
    assert by_id["db.m5.large"]["series"] == "m5"
    assert by_id["db.m5.large"]["compatible_storage_ids"] == ["gp3"]
    # options without a StorageType: no recognized storage
    assert by_id["db.r6gd.xlarge"]["compatible_storage_ids"] == []
    # no orderable options at all: unknown
    assert by_id["db.t1.micro"]["status"] == Status.RETIRED
    assert by_id["db.t1.micro"]["compatible_storage_ids"] is None
    assert by_id["db.r6gd.xlarge"]["family"] == "Memory Optimized"
    assert by_id["db.r6gd.xlarge"]["series"] == "r6gd"
    assert by_id["db.m5.large"]["memory_amount"] == 8 * 1024
    assert by_id["db.m5.large"]["storage_size"] is None
    assert by_id["db.m5.large"]["description"] == (
        "General purpose (2 vCPU, 8.0 GiB RAM)"
    )
    assert by_id["db.m5.large"]["ha"] == [
        DatabaseHaLevel.MULTI_ZONE,
        DatabaseHaLevel.NONE,
    ]
    assert by_id["db.m5.large"]["ha_strategy"] == [
        DatabaseHaStrategy.PASSIVE_STANDBY,
        DatabaseHaStrategy.NONE,
    ]
    assert by_id["db.m5.large"]["api_reference_object"] == {
        "instance_class": "db.m5.large"
    }
    assert by_id["db.m5.large"]["storage_extra_autosize"] is True
    assert by_id["db.m5.large"]["storage_extra_min"] == 21
    assert by_id["db.m5.large"]["storage_extra_max"] == 70369
    assert by_id["db.m5.large"]["disk_encryption"] is True
    assert by_id["db.m5.large"]["system_monitoring"] is True
    assert by_id["db.m5.large"]["database_monitoring"] is True
    assert by_id["db.m5.large"]["custom_config"] is True
    assert by_id["db.m5.large"]["custom_extensions"] is True
    assert by_id["db.m5.large"]["auto_upgrade_versions"] is True
    assert by_id["db.m5.large"]["autotuning_advice"] is True
    assert by_id["db.m5.large"]["autotuning_apply"] is False
    assert by_id["db.m5.large"]["max_read_replicas"] == 15
    assert by_id["db.m5.large"]["connection_pool"] is True
    assert by_id["db.m5.large"]["sla"] == 99.95
    assert by_id["db.m5.large"]["engine"] == DatabaseEngine.POSTGRESQL
    assert by_id["db.m5.large"]["wire_protocol"] == DatabaseWireProtocol.POSTGRESQL
    assert by_id["db.m5.large"]["engine_versions"] == ["15", "16"]
    assert by_id["db.m5.large"]["scheduled_backups"] is True
    assert by_id["db.m5.large"]["continuous_backups"] == 35
    assert by_id["db.m5.large"]["security_features"] == [
        DatabaseSecurityFeature.IP_FILTERING,
        DatabaseSecurityFeature.PRIVATE_NETWORK,
        DatabaseSecurityFeature.NETWORK_PEERING,
        DatabaseSecurityFeature.IDENTITY_BASED_AUTH,
        DatabaseSecurityFeature.ENFORCED_TLS,
        DatabaseSecurityFeature.CUSTOMER_MANAGED_KEYS,
        DatabaseSecurityFeature.AUDIT_LOGGING,
    ]
    assert (
        DatabaseSecurityFeature.CLIENT_CERT_AUTH
        not in by_id["db.m5.large"]["security_features"]
    )
    assert by_id["db.r6gd.xlarge"]["server_id"] == "r6gd.xlarge"
    # storage of the EC2 instance type, not the wrong Price List value
    assert by_id["db.r6gd.xlarge"]["storage_size"] == 237
    assert by_id["db.r6gd.xlarge"]["description"] == (
        "Memory optimized (4 vCPU, 32.0 GiB RAM, 237 GB NVMe SSD)"
    )
    assert by_id["db.r6gd.xlarge"]["ha"] == [DatabaseHaLevel.NONE]
    assert by_id["db.r6gd.xlarge"]["ha_strategy"] == [DatabaseHaStrategy.NONE]
    assert by_id["db.r6gd.xlarge"]["sla"] == 99.5
    assert by_id["db.r6gd.xlarge"]["max_read_replicas"] == 0


def test_aws_inventory_databases_ignores_supports_global_databases_for_postgres():
    """SupportsGlobalDatabases is Aurora-only; RDS postgres falls through to Multi-AZ."""
    vendor = _aws_vendor(
        regions=[Mock(region_id="us-east-1", status=Status.ACTIVE)],
        servers=[],
    )
    prices_by_region = {
        "us-east-1": {
            "db.r5.large": {
                "instanceFamily": "Memory optimized",
                "vcpu": "2",
                "memory": "16 GiB",
                "storage": "EBS Only",
            },
        }
    }
    with (
        patch(
            "sc_crawler.vendors._aws._get_rds_instance_products_by_region",
            return_value=(
                prices_by_region,
                {"db.r5.large": frozenset({"Single-AZ", "Multi-AZ"})},
            ),
        ),
        patch(
            "sc_crawler.vendors._aws._boto_describe_db_major_engine_versions_first",
            return_value=["16"],
        ),
        patch(
            "sc_crawler.vendors._aws._lookup_orderable_db_instance_options",
            return_value={
                "db.r5.large": [
                    {
                        "MultiAZCapable": True,
                        "SupportsGlobalDatabases": True,
                        "SupportsStorageAutoscaling": True,
                        "MinStorageSize": 20,
                        "MaxStorageSize": 65536,
                        "SupportsStorageEncryption": True,
                        "SupportsEnhancedMonitoring": True,
                        "SupportsPerformanceInsights": True,
                        "ReadReplicaCapable": True,
                    }
                ]
            },
        ),
    ):
        rows = aws_databases(vendor)
    assert rows[0]["ha"] == [DatabaseHaLevel.MULTI_ZONE, DatabaseHaLevel.NONE]
    assert rows[0]["ha_strategy"] == [
        DatabaseHaStrategy.PASSIVE_STANDBY,
        DatabaseHaStrategy.NONE,
    ]
    assert rows[0]["sla"] == 99.95


def test_aws_inventory_databases_ha_readable_standbys_from_deployment_options():
    vendor = _aws_vendor(
        regions=[Mock(region_id="us-east-1", status=Status.ACTIVE)],
        servers=[],
    )
    prices_by_region = {
        "us-east-1": {
            "db.m5d.large": {
                "instanceFamily": "General purpose",
                "vcpu": "2",
                "memory": "8 GiB",
                "storage": "EBS Only",
            },
        }
    }
    with (
        patch(
            "sc_crawler.vendors._aws._get_rds_instance_products_by_region",
            return_value=(
                prices_by_region,
                {
                    "db.m5d.large": frozenset(
                        {"Single-AZ", "Multi-AZ", "Multi-AZ (readable standbys)"}
                    )
                },
            ),
        ),
        patch(
            "sc_crawler.vendors._aws._boto_describe_db_major_engine_versions_first",
            return_value=["16"],
        ),
        patch(
            "sc_crawler.vendors._aws._lookup_orderable_db_instance_options",
            return_value={
                "db.m5d.large": [
                    {
                        "MultiAZCapable": True,
                        "SupportsStorageAutoscaling": True,
                        "MinStorageSize": 20,
                        "MaxStorageSize": 65536,
                        "SupportsStorageEncryption": True,
                        "SupportsEnhancedMonitoring": True,
                        "SupportsPerformanceInsights": True,
                        "ReadReplicaCapable": True,
                    }
                ]
            },
        ),
    ):
        rows = aws_databases(vendor)
    assert rows[0]["ha"] == [DatabaseHaLevel.MULTI_ZONE, DatabaseHaLevel.NONE]
    assert rows[0]["ha_strategy"] == [
        DatabaseHaStrategy.READABLE_CLUSTER,
        DatabaseHaStrategy.PASSIVE_STANDBY,
        DatabaseHaStrategy.NONE,
    ]


def test_aws_inventory_databases_dedupes_across_regions():
    vendor = _aws_vendor(
        regions=[
            Mock(region_id="us-east-1", status=Status.ACTIVE),
            Mock(region_id="eu-west-1", status=Status.ACTIVE),
        ]
    )
    attrs = {
        "instanceFamily": "General purpose",
        "vcpu": "2",
        "memory": "8 GiB",
        "storage": "EBS Only",
    }
    with (
        patch(
            "sc_crawler.vendors._aws._get_rds_instance_products_by_region",
            return_value=(
                {
                    "us-east-1": {"db.m5.large": attrs},
                    "eu-west-1": {"db.m5.large": attrs},
                },
                {"db.m5.large": frozenset({"Single-AZ", "Multi-AZ"})},
            ),
        ),
        patch(
            "sc_crawler.vendors._aws._boto_describe_db_major_engine_versions_first",
            return_value=["16"],
        ),
        patch(
            "sc_crawler.vendors._aws._lookup_orderable_db_instance_options",
            return_value={
                "db.m5.large": [
                    {
                        "MultiAZCapable": True,
                        "SupportsStorageAutoscaling": True,
                        "MinStorageSize": 20,
                        "MaxStorageSize": 65536,
                        "SupportsStorageEncryption": True,
                        "SupportsEnhancedMonitoring": True,
                        "SupportsPerformanceInsights": True,
                        "ReadReplicaCapable": True,
                    }
                ]
            },
        ),
    ):
        rows = aws_databases(vendor)
    assert [row["database_id"] for row in rows] == ["db.m5.large"]


def test_aws_inventory_databases_status_from_orderable_options_and_end_of_support():
    vendor = _aws_vendor(
        regions=[Mock(region_id="us-east-1", status=Status.ACTIVE)],
    )
    prices_by_region = {
        "us-east-1": {
            "db.m5.large": {
                "instanceFamily": "General purpose",
                "vcpu": "2",
                "memory": "8 GiB",
                "storage": "EBS Only",
            },
            "db.m4.large": {
                "instanceFamily": "General purpose",
                "vcpu": "2",
                "memory": "8 GiB",
                "storage": "EBS Only",
            },
            "db.m6g.large": {
                "instanceFamily": "General purpose",
                "vcpu": "2",
                "memory": "8 GiB",
                "storage": "EBS Only",
            },
            "db.t2.micro": {
                "instanceFamily": "General purpose",
                "vcpu": "1",
                "memory": "1 GiB",
                "storage": "EBS Only",
            },
            "db.t1.micro": {
                "instanceFamily": "General purpose",
                "vcpu": "1",
                "memory": "1 GiB",
                "storage": "EBS Only",
            },
        }
    }
    orderable = {
        "MultiAZCapable": True,
        "SupportsStorageAutoscaling": True,
        "MinStorageSize": 20,
        "MaxStorageSize": 65536,
        "SupportsStorageEncryption": True,
        "SupportsEnhancedMonitoring": True,
        "SupportsPerformanceInsights": True,
        "ReadReplicaCapable": True,
    }
    with (
        patch(
            "sc_crawler.vendors._aws._get_rds_instance_products_by_region",
            return_value=(
                prices_by_region,
                {
                    "db.m5.large": frozenset({"Single-AZ", "Multi-AZ"}),
                    "db.m4.large": frozenset({"Single-AZ", "Multi-AZ"}),
                    "db.m6g.large": frozenset({"Single-AZ", "Multi-AZ"}),
                    "db.t2.micro": frozenset({"Single-AZ", "Multi-AZ"}),
                    "db.t1.micro": frozenset({"Single-AZ", "Multi-AZ"}),
                },
            ),
        ),
        patch(
            "sc_crawler.vendors._aws._boto_describe_db_major_engine_versions_first",
            return_value=["16"],
        ),
        patch(
            "sc_crawler.vendors._aws._lookup_orderable_db_instance_options",
            return_value={
                "db.m5.large": [orderable],
                "db.m4.large": [orderable],
                "db.m6g.large": [],
                "db.t2.micro": [],
                "db.t1.micro": [],
            },
        ),
    ):
        rows = aws_databases(vendor)
    by_id = {row["database_id"]: row for row in rows}
    assert by_id["db.m5.large"]["status"] == Status.ACTIVE
    # orderable -> ACTIVE (no end-of-support family mapping in current code)
    assert by_id["db.m4.large"]["status"] == Status.ACTIVE
    assert by_id["db.m6g.large"]["status"] == Status.RETIRED
    # not orderable wins over the end-of-support mapping
    assert by_id["db.t2.micro"]["status"] == Status.RETIRED
    # not orderable classes are retired without being mapped
    assert by_id["db.t1.micro"]["status"] == Status.RETIRED


def test_aws_inventory_server_prices_deactivates_unoffered_instance_types():
    region = Mock(
        region_id="us-east-1",
        api_reference="us-east-1",
        aliases=[],
        status=Status.ACTIVE,
    )
    region.name = "US East (N. Virginia)"
    region.zones = [
        Mock(zone_id="use1-az1", status=Status.ACTIVE),
        Mock(zone_id="use1-az2", status=Status.INACTIVE),
    ]
    m5 = _aws_server_mock("m5.large", Status.ACTIVE)
    t1 = _aws_server_mock("t1.micro", Status.ACTIVE)
    m4 = _aws_server_mock("m4.large", Status.ACTIVE)
    mac = _aws_server_mock("mac1.metal", Status.ACTIVE)
    vendor = _aws_vendor(regions=[region], servers=[m5, t1, m4, mac])
    products = [
        {
            "product": {
                "attributes": {
                    "location": "US East (N. Virginia)",
                    "instanceType": "m5.large",
                }
            },
            "terms": _aws_ondemand_terms("0.096"),
        },
        {
            "product": {
                "attributes": {
                    "location": "US East (N. Virginia)",
                    "instanceType": "t1.micro",
                }
            },
            "terms": _aws_ondemand_terms("0.02"),
        },
        {
            "product": {
                "attributes": {
                    "location": "US East (N. Virginia)",
                    "instanceType": "m4.large",
                }
            },
            "terms": {**_aws_ondemand_terms("0.1"), "Reserved": {"x": {}}},
        },
    ]
    with (
        patch(
            "sc_crawler.vendors._aws._boto_get_products",
            return_value=products,
        ),
        patch(
            "sc_crawler.vendors._aws._describe_instance_type_offerings_per_zone_with_progress",
            return_value={
                "m5.large": ["use1-az1"],
                "mac1.metal": ["use1-az1"],
            },
        ),
    ):
        prices = aws_server_prices(vendor)
        aws_reconcile_server_status(vendor)
    # not offered prices are kept as INACTIVE in the ACTIVE zones of the region
    assert {(p["server_id"], p["zone_id"], p["status"]) for p in prices} == {
        ("m5.large", "use1-az1", Status.ACTIVE),
        ("t1.micro", "use1-az1", Status.INACTIVE),
        ("m4.large", "use1-az1", Status.INACTIVE),
    }
    assert m5.status == Status.ACTIVE
    # still priced, but not offered in any zone and no Reserved terms
    assert t1.status == Status.RETIRED
    # still priced with Reserved terms, but not offered in any zone
    assert m4.status == Status.INACTIVE
    # offered, even without a Linux on-demand SKU
    assert mac.status == Status.ACTIVE


def _aws_server_mock(server_id, status, accelerator_count=0):
    return Mock(
        server_id=server_id,
        status=status,
        accelerator_count=accelerator_count,
        accelerator_type=None,
    )


def test_aws_reconcile_server_status_keeps_spot_only_instance_types_active():
    region = Mock(
        region_id="us-east-1",
        api_reference="us-east-1",
        aliases=[],
        status=Status.ACTIVE,
    )
    region.name = "US East (N. Virginia)"
    spot_only = _aws_server_mock("p4d.24xlarge", Status.INACTIVE)
    vendor = _aws_vendor(regions=[region], servers=[spot_only])
    with (
        patch("sc_crawler.vendors._aws._boto_get_products", return_value=[]),
        patch(
            "sc_crawler.vendors._aws._describe_instance_type_offerings_per_zone_with_progress",
            return_value={},
        ),
    ):
        aws_reconcile_server_status(vendor, spot_server_ids={"p4d.24xlarge"})
    assert spot_only.status == Status.ACTIVE


def test_aws_reconcile_server_status_sets_missing_accelerator_type_of_active_servers():
    region = Mock(
        region_id="us-east-1",
        api_reference="us-east-1",
        aliases=[],
        status=Status.ACTIVE,
    )
    region.name = "US East (N. Virginia)"
    # spot-only GPU server last crawled before accelerator_type was introduced
    gpu_active = _aws_server_mock("g4ad.xlarge", Status.INACTIVE, 1)
    gpu_active.accelerator_manufacturer = "AMD"
    gpu_inactive = _aws_server_mock("p3.2xlarge", Status.ACTIVE, 1)
    no_gpu = _aws_server_mock("m5.large", Status.INACTIVE)
    vendor = _aws_vendor(regions=[region], servers=[gpu_active, gpu_inactive, no_gpu])
    with (
        patch("sc_crawler.vendors._aws._boto_get_products", return_value=[]),
        patch(
            "sc_crawler.vendors._aws._describe_instance_type_offerings_per_zone_with_progress",
            return_value={"m5.large": ["use1-az1"]},
        ),
    ):
        aws_reconcile_server_status(vendor, spot_server_ids={"g4ad.xlarge"})
    assert gpu_active.status == Status.ACTIVE
    assert gpu_active.accelerator_type == AcceleratorType.GPU
    assert gpu_inactive.status == Status.INACTIVE
    assert gpu_inactive.accelerator_type is None
    assert no_gpu.status == Status.ACTIVE
    assert no_gpu.accelerator_type is None


def test_aws_reconcile_server_status_fills_family_series_and_storage_of_old_rows():
    region = Mock(
        region_id="us-east-1",
        api_reference="us-east-1",
        aliases=[],
        status=Status.ACTIVE,
    )
    region.name = "US East (N. Virginia)"
    # a1 is not returned by the API any more: its row has the old family (the series
    # name), no series and unknown storage
    a1 = _aws_server_mock("a1.large", Status.ACTIVE)
    a1.series, a1.family, a1.compatible_storage_ids = None, "a1", None
    a1.bootable_storage_ids = None
    # an old row with known storage keeps it, the boot disks come from it
    a1_known = _aws_server_mock("a1.xlarge", Status.ACTIVE)
    a1_known.series, a1_known.family = None, "a1"
    a1_known.compatible_storage_ids = ["gp3", "st1"]
    a1_known.bootable_storage_ids = None
    # an old row of a series without category in the Pricing API: no family, not the
    # old one
    unknown = _aws_server_mock("zz9.large", Status.ACTIVE)
    unknown.series, unknown.family, unknown.compatible_storage_ids = None, "zz9", None
    unknown.bootable_storage_ids = None
    # rows built from the API keep their family, series and compatible storage
    # (not even filled when empty), only a missing boot list is derived from it
    current = _aws_server_mock("m5.large", Status.ACTIVE)
    current.series, current.family = "m5", "General Purpose"
    current.compatible_storage_ids = []
    current.bootable_storage_ids = None
    # dropped by the API after its series was filled: boot list from its storage
    dropped = _aws_server_mock("m4.large", Status.ACTIVE)
    dropped.series, dropped.family = "m4", "General Purpose"
    dropped.compatible_storage_ids = ["gp2", "sc1"]
    dropped.bootable_storage_ids = None
    # a filled boot list is kept
    filled = _aws_server_mock("m5.xlarge", Status.ACTIVE)
    filled.series, filled.family = "m5", "General Purpose"
    filled.compatible_storage_ids = ["gp2", "gp3"]
    filled.bootable_storage_ids = ["gp3"]
    # not offered, no spot nor list price: INACTIVE, filled as well
    inactive = _aws_server_mock("a1.medium", Status.ACTIVE)
    inactive.series, inactive.family, inactive.compatible_storage_ids = None, "a1", None
    inactive.bootable_storage_ids = None
    vendor = _aws_vendor(
        regions=[region],
        servers=[a1, a1_known, unknown, current, dropped, filled, inactive],
    )
    with (
        patch("sc_crawler.vendors._aws._boto_get_products", return_value=[]),
        patch(
            "sc_crawler.vendors._aws._describe_instance_type_offerings_per_zone_with_progress",
            return_value={"m5.large": ["use1-az1"]},
        ),
        patch(
            "sc_crawler.vendors._aws._server_series_categories",
            return_value={"a1": "General Purpose", "m5": "General Purpose"},
        ),
    ):
        aws_reconcile_server_status(
            vendor, spot_server_ids={"a1.large", "a1.xlarge", "zz9.large"}
        )
    all_but_hdd = [s for s in storage_manual_data if s not in ("st1", "sc1")]
    assert (a1.series, a1.family) == ("a1", "General Purpose")
    assert a1.compatible_storage_ids == list(storage_manual_data)
    assert a1.bootable_storage_ids == all_but_hdd
    assert (a1_known.series, a1_known.family) == ("a1", "General Purpose")
    assert a1_known.compatible_storage_ids == ["gp3", "st1"]
    assert a1_known.bootable_storage_ids == ["gp3"]
    assert (unknown.series, unknown.family) == ("zz9", None)
    assert unknown.compatible_storage_ids == list(storage_manual_data)
    assert unknown.bootable_storage_ids == all_but_hdd
    assert (current.series, current.family) == ("m5", "General Purpose")
    assert current.compatible_storage_ids == []
    assert current.bootable_storage_ids == []
    assert dropped.bootable_storage_ids == ["gp2"]
    assert filled.bootable_storage_ids == ["gp3"]
    assert inactive.status == Status.INACTIVE
    assert (inactive.series, inactive.family) == ("a1", "General Purpose")
    assert inactive.compatible_storage_ids == list(storage_manual_data)
    assert inactive.bootable_storage_ids == all_but_hdd


def test_aws_inventory_database_prices_by_ha_deployment():
    vendor = _aws_vendor(
        regions=[Mock(region_id="us-east-1", status=Status.ACTIVE)],
        databases=[Mock(database_id="db.m5.large", status=Status.ACTIVE)],
    )
    products = [
        _aws_rds_instance_product(
            instance_type="db.m5.large", region="us-east-1", price="0.145"
        ),
        _aws_rds_instance_product(
            instance_type="db.m5.large",
            region="us-east-1",
            deployment="Multi-AZ",
            price="0.29",
        ),
        _aws_rds_instance_product(
            instance_type="db.m5.large",
            region="us-east-1",
            deployment="Multi-AZ (readable standbys)",
            price="0.435",
        ),
        _aws_rds_instance_product(
            instance_type="db.m5.large",
            region="ap-south-1",
            price="0.16",
        ),
        _aws_rds_instance_product(
            instance_type="db.t2.micro", region="us-east-1", price="0.017"
        ),
        _aws_rds_storage_product(volume_type="General Purpose-GP3"),
    ]
    with patch(
        "sc_crawler.vendors._aws._boto_get_rds_products",
        return_value=products,
    ):
        prices = aws_database_prices(vendor)
    assert len(prices) == 3
    by_ha = {(row["ha"], row["ha_strategy"]): row for row in prices}
    assert (
        by_ha[(DatabaseHaLevel.SINGLE_ZONE, DatabaseHaStrategy.NONE)]["price"] == 0.145
    )
    assert (
        by_ha[(DatabaseHaLevel.MULTI_ZONE, DatabaseHaStrategy.PASSIVE_STANDBY)]["price"]
        == 0.29
    )
    assert (
        by_ha[(DatabaseHaLevel.MULTI_ZONE, DatabaseHaStrategy.READABLE_CLUSTER)][
            "price"
        ]
        == 0.435
    )
    assert prices[0]["database_id"] == "db.m5.large"
    assert prices[0]["region_id"] == "us-east-1"
    assert prices[0]["allocation"] == Allocation.ONDEMAND
    assert prices[0]["unit"] == PriceUnit.HOUR
    assert prices[0]["currency"] == "USD"


def test_aws_inventory_database_storages_from_orderable_bounds():
    vendor = _aws_vendor(
        regions=[Mock(region_id="us-east-1", status=Status.ACTIVE)],
    )
    with (
        patch(
            "sc_crawler.vendors._aws._get_rds_instance_products_by_region",
            return_value=({"us-east-1": {"db.m5.large": {}}}, {}),
        ),
        patch(
            "sc_crawler.vendors._aws._lookup_orderable_db_instance_options",
            return_value={
                "db.m5.large": [
                    {
                        "StorageType": "gp3",
                        "MinStorageSize": 20,
                        "MaxStorageSize": 65536,
                        "MaxIopsPerDbInstance": 64000,
                        "MaxStorageThroughputPerDbInstance": 4000,
                    },
                    {
                        "StorageType": "io1",
                        "MinStorageSize": 100,
                        "MaxStorageSize": 65536,
                        "MaxIopsPerDbInstance": 80000,
                        "MaxStorageThroughputPerDbInstance": 2000,
                    },
                ]
            },
        ),
    ):
        storages = aws_database_storages(vendor)
    by_id = {row["database_storage_id"]: row for row in storages}
    assert set(by_id) == {"gp3", "io1"}
    assert by_id["gp3"]["name"] == "General Purpose-GP3"
    assert by_id["gp3"]["description"] == "SSD-backed"
    assert by_id["gp3"]["min_size"] == 21
    assert by_id["gp3"]["max_size"] == 70369
    assert by_id["gp3"]["max_iops"] == 64000
    assert by_id["gp3"]["max_throughput"] == 4000
    assert "standard" not in by_id


def test_aws_inventory_database_storage_prices_skip_missing_catalog():
    vendor = _aws_vendor(
        regions=[
            Mock(region_id="us-east-1", status=Status.ACTIVE),
            Mock(region_id="eu-west-1", status=Status.ACTIVE),
        ],
        database_storages=[
            Mock(database_storage_id="gp3"),
            Mock(database_storage_id="gp2"),
        ],
    )
    products = [
        _aws_rds_storage_product(volume_type="General Purpose-GP3", price="0.08"),
        _aws_rds_storage_product(volume_type="Magnetic", price="0.10"),
        _aws_rds_storage_product(volume_type="General Purpose", region="eu-west-1"),
        _aws_rds_storage_product(
            volume_type="General Purpose-GP3",
            region="us-east-1",
            deployment="Multi-AZ",
            price="0.16",
        ),
        _aws_rds_storage_product(
            volume_type="General Purpose-GP3", region="ap-south-1", price="0.09"
        ),
        _aws_rds_instance_product(instance_type="db.m5.large"),
    ]
    with patch(
        "sc_crawler.vendors._aws._boto_get_rds_products",
        return_value=products,
    ):
        prices = aws_database_storage_prices(vendor)
    assert len(prices) == 2
    assert {(p["database_storage_id"], p["region_id"], p["price"]) for p in prices} == {
        ("gp3", "us-east-1", 0.08),
        ("gp2", "eu-west-1", 0.115),
    }
    assert prices[0]["unit"] == PriceUnit.GB_MONTH


@pytest.mark.parametrize(
    ("instance_type", "series", "family"),
    [
        ("m5.large", "m5", "General Purpose"),
        ("t4g.micro", "t4g", "General Purpose"),
        # not in the Pricing API, categories from the docs dict
        ("mac2-m1ultra.metal", "mac2-m1ultra", "General Purpose"),
        ("trn2u.48xlarge", "trn2u", "Accelerated Computing"),
        ("u7inh-32tb.480xlarge", "u7inh-32tb", "Memory Optimized"),
        ("c7i-flex.large", "c7i-flex", "Compute Optimized"),
        ("r8g.xlarge", "r8g", "Memory Optimized"),
        ("u-12tb1.112xlarge", "u-12tb1", "Memory Optimized"),
        ("i4i.large", "i4i", "Storage Optimized"),
        ("p5.48xlarge", "p5", "Accelerated Computing"),
        ("p6-b200.48xlarge", "p6-b200", "Accelerated Computing"),
        ("trn2.48xlarge", "trn2", "Accelerated Computing"),
        ("hpc7a.96xlarge", "hpc7a", "High Performance Computing"),
        # retired types, still listed by the Pricing API
        ("f1.2xlarge", "f1", "Accelerated Computing"),
        ("g3s.xlarge", "g3s", "Accelerated Computing"),
        ("p2.xlarge", "p2", "Accelerated Computing"),
        # series not (yet) classified
        ("brandnew1.large", "brandnew1", None),
    ],
)
def test_aws_instance_series_and_family(instance_type, series, family):
    assert _instance_series(instance_type) == series
    assert _instance_family(instance_type) == family


@pytest.mark.parametrize(
    ("database_id", "pricing_family", "family"),
    [
        # same category as the EC2 instance type, even if the pricing API differs
        ("db.m5.large", "General purpose", "General Purpose"),
        ("db.m8gd.large", "Memory optimized", "General Purpose"),
        ("db.t1.micro", "Micro instances", "General Purpose"),
        # not an EC2 instance type: Title Case category of the pricing API
        ("db.x2g.large", "Memory optimized", "Memory Optimized"),
    ],
)
def test_aws_database_family(database_id, pricing_family, family):
    assert _database_family(database_id, pricing_family) == family


def _product(instance_type, category=None):
    attributes = {"instanceType": instance_type}
    if category:
        attributes["instanceFamilyCategory"] = category
    return {"product": {"attributes": attributes}}


def test_aws_server_series_categories_from_pricing_products():
    _server_series_categories.cache_clear()
    products = [
        _product("m5n.large", "General Purpose"),
        _product("m5n.xlarge", "General Purpose"),
        _product("i7ie.large", "Storage Optimized"),
        _product("p6-b200.48xlarge", "Accelerated Computing"),
        # no category: ignored
        _product("nocategory.large"),
        # no instance type, e.g. other products
        {"product": {"attributes": {"instanceFamilyCategory": "General Purpose"}}},
    ]
    with patch("sc_crawler.vendors._aws._get_server_products", return_value=products):
        categories = _server_series_categories()
    _server_series_categories.cache_clear()
    assert categories == {
        "m5n": "General Purpose",
        "i7ie": "Storage Optimized",
        "p6-b200": "Accelerated Computing",
    }


def test_aws_pricing_api_category_wins_and_docs_dict_is_the_fallback():
    categories = {"m5": "Compute Optimized", "newgen1": "Memory Optimized"}
    with patch(
        "sc_crawler.vendors._aws._server_series_categories", return_value=categories
    ):
        # the Pricing API wins over the docs dict
        assert _instance_family("m5.large") == "Compute Optimized"
        # a series missing from the docs dict gets its category from the API
        assert _instance_family("newgen1.large") == "Memory Optimized"
        # a series missing from the API falls back to the docs dict, e.g. Mac
        assert _instance_family("mac2-m2.metal") == "General Purpose"
        # RDS uses the category of the EC2 series
        assert _database_family("db.newgen1.large", "General purpose") == (
            "Memory Optimized"
        )


def test_aws_pricing_api_failure_is_raised():
    _server_series_categories.cache_clear()
    with patch(
        "sc_crawler.vendors._aws._get_server_products",
        side_effect=RuntimeError("no access"),
    ):
        with pytest.raises(RuntimeError, match="no access"):
            _server_series_categories()
    _server_series_categories.cache_clear()


def test_aws_unknown_family_is_empty_and_warned_once():
    _warn_unknown_family.cache_clear()
    with patch("sc_crawler.vendors._aws.logger") as logger:
        assert _instance_family("brandnew1.large") is None
        assert _instance_family("brandnew1.xlarge") is None
        # known series do not warn
        assert _instance_family("m5.large") == "General Purpose"
        # the RDS fallback to the pricing family does not warn
        assert _database_family("db.brandnew1.large", "Memory optimized") == (
            "Memory Optimized"
        )
    warnings = [call.args[0] for call in logger.warning.call_args_list]
    assert len(warnings) == 1
    assert "brandnew1" in warnings[0]


def test_aws_server_products_are_cached_in_memory():
    _get_server_products.cache_clear()
    with patch(
        "sc_crawler.vendors._aws._boto_get_products", return_value=[]
    ) as get_products:
        _get_server_products()
        _get_server_products()
    _get_server_products.cache_clear()
    get_products.assert_called_once()


def _aws_ebs_product(
    volume_api_name: str,
    usagetype: str,
    price: str,
    location: str = "US East (N. Virginia)",
    az_configuration: str = "single-az",
) -> dict:
    return {
        "product": {
            "attributes": {
                "volumeType": "General Purpose",
                "volumeApiName": volume_api_name,
                "usagetype": usagetype,
                "ebsAzConfiguration": az_configuration,
                "storageMedia": "SSD-backed",
                "maxIopsvolume": "80000",
                "maxThroughputvolume": "2000 MiB/s",
                "maxVolumeSize": "64 TiB",
                "location": location,
            }
        },
        "terms": _aws_ondemand_terms(price),
    }


_AWS_EBS_PRODUCTS = [
    _aws_ebs_product("gp3", "EBS:VolumeUsage.gp3", "0.08"),
    _aws_ebs_product(
        "gp3", "EBS:VolumeUsage.MULTI_AZ_1.gp3", "0.16", az_configuration="multi-az-1"
    ),
    _aws_ebs_product("gp3a", "EBS:VolumeConsumedUsage.gp3a.tier2", "0.06"),
    _aws_ebs_product("gp3a", "EBS:VolumeConsumedUsage.gp3a", "0.08"),
    _aws_ebs_product(
        "gp3a",
        "EUC1-EBS:VolumeConsumedUsage.gp3a",
        "0.0952",
        location="EU (Frankfurt)",
    ),
    _aws_ebs_product(
        "gp3a",
        "EUC1-EBS:VolumeConsumedUsage.gp3a.tier2",
        "0.0714",
        location="EU (Frankfurt)",
    ),
]


def test_aws_inventory_storages_adaptive_volume_type():
    with patch(
        "sc_crawler.vendors._aws._boto_get_products",
        side_effect=lambda service_code, filters: (
            _AWS_EBS_PRODUCTS[:4] if filters["volumeType"] == "General Purpose" else []
        ),
    ):
        storages = aws_storages(_aws_vendor())
    assert {s["storage_id"] for s in storages} == {"gp3", "gp3a"}
    gp3a = next(s for s in storages if s["storage_id"] == "gp3a")
    # minVolumeSize is not returned by the API
    assert gp3a["min_size"] == 1
    assert gp3a["max_iops"] == 80000


def test_aws_inventory_storage_prices_tiered_and_single_az():
    vendor = _aws_vendor(
        regions=[
            SimpleNamespace(
                region_id="us-east-1",
                name="US East (N. Virginia)",
                aliases=[],
                status=Status.ACTIVE,
            ),
            SimpleNamespace(
                region_id="eu-central-1",
                name="EU (Frankfurt)",
                aliases=[],
                status=Status.ACTIVE,
            ),
        ]
    )
    with patch(
        "sc_crawler.vendors._aws._boto_get_products",
        side_effect=lambda service_code, filters: (
            _AWS_EBS_PRODUCTS if filters["volumeType"] == "General Purpose" else []
        ),
    ):
        prices = aws_storage_prices(vendor)
    by_key = {(p["region_id"], p["storage_id"]): p for p in prices}
    assert set(by_key) == {
        ("us-east-1", "gp3"),
        ("us-east-1", "gp3a"),
        ("eu-central-1", "gp3a"),
    }
    # the Multi-AZ price is skipped
    assert by_key[("us-east-1", "gp3")]["price"] == 0.08
    assert by_key[("us-east-1", "gp3")]["price_tiered"] == []
    gp3a = by_key[("us-east-1", "gp3a")]
    assert gp3a["price"] == 0.08
    assert gp3a["price_tiered"] == [
        {"lower": 0, "upper": 537, "price": 0.08},
        {"lower": 537, "upper": float("inf"), "price": 0.06},
    ]
    assert by_key[("eu-central-1", "gp3a")]["price_tiered"][1]["price"] == 0.0714


def test_aws_inventory_storage_prices_skips_incomplete_tiers():
    vendor = _aws_vendor(
        regions=[
            SimpleNamespace(
                region_id="us-east-1",
                name="US East (N. Virginia)",
                aliases=[],
                status=Status.ACTIVE,
            ),
        ]
    )
    # only the tier2 product of gp3a
    products = [_AWS_EBS_PRODUCTS[0], _AWS_EBS_PRODUCTS[2]]
    with patch(
        "sc_crawler.vendors._aws._boto_get_products",
        side_effect=lambda service_code, filters: (
            products if filters["volumeType"] == "General Purpose" else []
        ),
    ):
        prices = aws_storage_prices(vendor)
    assert [p["storage_id"] for p in prices] == ["gp3"]


def test_aws_compatible_storage_ids_are_all_ebs_types_if_ebs_can_be_attached():
    all_ids = ["standard", "gp2", "gp3", "gp3a", "st1", "sc1", "io1", "io2", "io2a"]
    # an old Xen and a Nitro instance type, both can attach EBS volumes
    for ebs_info in (
        {"EbsOptimizedSupport": "unsupported", "MaximumEbsAttachments": 3},
        {"EbsOptimizedSupport": "default", "MaximumEbsAttachments": 27},
    ):
        assert _compatible_storage_ids({"EbsInfo": ebs_info}) == all_ids
    # no EBS volume can be attached
    assert _compatible_storage_ids({"EbsInfo": {"MaximumEbsAttachments": 0}}) == []
    # not reported: unknown
    assert _compatible_storage_ids({}) is None
    assert _compatible_storage_ids({"EbsInfo": {}}) is None


def test_aws_database_compatible_storage_ids_from_orderable_options():
    options = [
        {"StorageType": "io2"},
        {"StorageType": "gp3"},
        {"StorageType": "gp2"},
        {"StorageType": "gp3"},
        # not a known database storage: ignored
        {"StorageType": "aurora"},
        {},
    ]
    # in the order of the database storage mapping, without duplicates
    assert _database_compatible_storage_ids(options) == ["gp2", "gp3", "io2"]
    # options without a known storage type: none, no options at all: unknown
    assert _database_compatible_storage_ids([{"StorageType": "aurora"}]) == []
    assert _database_compatible_storage_ids([]) is None


def _network(performance, *cards):
    return {
        "NetworkInfo": {
            "NetworkPerformance": performance,
            "NetworkCards": [
                {"BaselineBandwidthInGbps": baseline, "PeakBandwidthInGbps": peak}
                for baseline, peak in cards
            ],
        }
    }


def test_aws_network_speed_single_card():
    assert _get_network_speed_gbps(_network("Up to 30 Gigabit", (6.25, 30.0))) == (
        6.25,
        30.0,
    )


def test_aws_network_speed_sums_cards():
    # c8gb.48xlarge
    assert _get_network_speed_gbps(
        _network("400 Gigabit", (200.0, 200.0), (200.0, 200.0))
    ) == (400.0, 400.0)
    # p4d.24xlarge
    assert _get_network_speed_gbps(
        _network("4x 100 Gigabit", *[(100.0, 100.0)] * 4)
    ) == (400.0, 400.0)


def test_aws_network_speed_capped_by_instance_total():
    # c6in.32xlarge reports the instance total on each card
    assert _get_network_speed_gbps(
        _network("200 Gigabit", (200.0, 200.0), (200.0, 200.0))
    ) == (200.0, 200.0)


def test_aws_network_speed_peak_is_instance_total():
    # p6-b200.48xlarge cards add up to less than the instance total
    assert _get_network_speed_gbps(_network("3200 Gigabit", *[(200.0, 200.0)] * 8)) == (
        1600.0,
        3200.0,
    )


def _storage(nvme_support, disk_type="ssd"):
    return {
        "InstanceStorageInfo": {
            "TotalSizeInGB": 32,
            "NvmeSupport": nvme_support,
            "Disks": [{"SizeInGB": 16, "Count": 2, "Type": disk_type}],
        }
    }


def test_aws_storage_type_nvme_support():
    assert _get_storage_of_instance_type(_storage("required")) == (32, "nvme ssd")
    assert _get_storage_of_instance_type(_storage("supported")) == (32, "nvme ssd")
    # c3/i2/m3/r3, x1/x1e
    assert _get_storage_of_instance_type(_storage("unsupported")) == (32, "ssd")
    assert _get_storage_of_instance_type(_storage("unsupported", "hdd")) == (32, "hdd")
    assert [
        disk.storage_type
        for disk in _get_storages_of_instance_type(_storage("unsupported"))
    ] == [StorageType.SSD, StorageType.SSD]


def test_aws_storages_split_instance_store_iops():
    # docs total over the 2 identical volumes, split evenly
    disks = _get_storages_of_instance_type(_storage("required"), (30_000, 15_001))
    assert [(d.read_iops_max, d.write_iops_max) for d in disks] == [
        (15_000, 7_500),
        (15_000, 7_500),
    ]
    assert all(
        d.read_throughput_max is None and d.write_throughput_max is None for d in disks
    )
    # unknown IOPS: disks without speed
    for disk in _get_storages_of_instance_type(_storage("required"), (None, None)):
        assert (disk.read_iops_max, disk.write_iops_max) == (None, None)
    # no instance store
    assert _get_storages_of_instance_type({}, (30_000, 15_000)) == []


@pytest.mark.parametrize(
    "instance_type,expected",
    [
        # docs rows
        ("m5d.large", (30_000, 15_000)),
        ("i3.metal", (3_300_000, 1_440_000)),
        # no instance store
        ("m5.large", (None, None)),
        # HDD and previous generation rows without IOPS in the docs
        ("d3.xlarge", (None, None)),
        ("x1e.xlarge", (None, None)),
        ("i2.xlarge", (None, None)),
        # previous generation page
        ("p3dn.24xlarge", (700_000, 340_000)),
    ],
)
def test_aws_instance_store_iops(instance_type, expected):
    _warn_unknown_instance_store_iops.cache_clear()
    it = {"InstanceType": instance_type}
    if instance_type != "m5.large":
        it |= _storage("required")
    with patch("sc_crawler.vendors._aws.logger") as logger:
        assert _get_instance_store_iops(it) == expected
    logger.warning.assert_not_called()


def test_aws_instance_store_iops_unknown_is_empty_and_warned_once():
    _warn_unknown_instance_store_iops.cache_clear()
    # new instance type not in the docs tables yet
    it = {"InstanceType": "brandnew1.xlarge"} | _storage("required")
    with patch("sc_crawler.vendors._aws.logger") as logger:
        assert _get_instance_store_iops(it) == (None, None)
        assert _get_instance_store_iops(it) == (None, None)
    warnings = [call.args[0] for call in logger.warning.call_args_list]
    assert len(warnings) == 1
    assert "brandnew1.xlarge" in warnings[0]


def test_aws_reconcile_server_status(monkeypatch):
    def _product(instance_type, reserved):
        terms = {"OnDemand": {"x": {}}}
        if reserved:
            terms["Reserved"] = {"y": {}}
        return {
            "product": {"attributes": {"instanceType": instance_type}},
            "terms": terms,
        }

    monkeypatch.setattr(
        _aws,
        "_collect_regions_servers",
        lambda vendor: {
            "us-east-1": {"m5.large": ["use1-az1"], "c8a.large": ["use1-az1"]}
        },
    )
    monkeypatch.setattr(
        _aws,
        "_get_server_products",
        lambda: [
            _product("m5.large", True),
            _product("c8a.large", False),  # new types lack Reserved terms too
            _product("g4ad.xlarge", False),
            _product("p3.2xlarge", False),
            _product("dl1.24xlarge", True),
        ],
    )
    servers = {
        server_id: SimpleNamespace(
            server_id=server_id,
            series="s",
            accelerator_count=0,
            bootable_storage_ids=[],
        )
        for server_id in (
            "m5.large",
            "c8a.large",
            "g4ad.xlarge",
            "p3.2xlarge",
            "dl1.24xlarge",
            "u-6tb1.metal",
            "t3.spotonly",
        )
    }
    _aws._reconcile_server_status(
        SimpleNamespace(servers=list(servers.values())), {"t3.spotonly"}
    )
    assert {k: v.status for k, v in servers.items()} == {
        "m5.large": Status.ACTIVE,
        "c8a.large": Status.ACTIVE,
        "g4ad.xlarge": Status.RETIRED,
        "p3.2xlarge": Status.RETIRED,
        "dl1.24xlarge": Status.INACTIVE,
        "u-6tb1.metal": Status.INACTIVE,
        "t3.spotonly": Status.ACTIVE,
    }


@pytest.mark.parametrize(
    "manufacturer, expected",
    [("NVIDIA", AcceleratorType.GPU), ("Xilinx", None), (None, None)],
)
def test_aws_reconcile_spot_only_accelerator_type(monkeypatch, manufacturer, expected):
    monkeypatch.setattr(_aws, "_collect_regions_servers", lambda vendor: {})
    monkeypatch.setattr(_aws, "_get_server_products", lambda: [])
    server = SimpleNamespace(
        server_id="x.spotonly",
        series="x",
        accelerator_count=1,
        accelerator_type=None,
        accelerator_manufacturer=manufacturer,
        bootable_storage_ids=[],
    )
    _aws._reconcile_server_status(SimpleNamespace(servers=[server]), {"x.spotonly"})
    assert server.accelerator_type == expected


def test_aws_spot_prices_inactive_for_servers_no_longer_available(monkeypatch):
    now = datetime.now(UTC)

    def _spot(instance_type, timestamp, zone="us-east-1a"):
        return {
            "AvailabilityZone": zone,
            "InstanceType": instance_type,
            "SpotPrice": "0.1",
            "Timestamp": timestamp,
        }

    monkeypatch.setattr(
        _aws,
        "_describe_spot_price_history",
        lambda region: [
            _spot("m5.large", now),
            _spot("t3.spotonly", now),
            # the last known price is returned even if it is months old
            _spot("g4ad.xlarge", now - timedelta(days=35)),
            # and in a zone no longer available
            _spot("m5.large", now, "us-east-1b"),
        ],
    )
    monkeypatch.setattr(
        _aws,
        "_collect_regions_servers",
        lambda vendor: {"us-east-1": {"m5.large": ["use1-az1"]}},
    )
    monkeypatch.setattr(
        _aws,
        "_get_server_products",
        lambda: [
            {
                "product": {"attributes": {"instanceType": "g4ad.xlarge"}},
                "terms": {"OnDemand": {"x": {}}},
            }
        ],
    )
    region = SimpleNamespace(region_id="us-east-1", status=Status.ACTIVE)
    vendor = MagicMock(
        vendor_id="aws",
        regions=[region],
        zones=[
            SimpleNamespace(
                name="us-east-1a",
                zone_id="use1-az1",
                region=region,
                status=Status.ACTIVE,
            ),
            SimpleNamespace(
                name="us-east-1b",
                zone_id="use1-az2",
                region=region,
                status=Status.INACTIVE,
            ),
        ],
        servers=[
            SimpleNamespace(
                server_id=server_id,
                series="s",
                accelerator_count=0,
                bootable_storage_ids=[],
            )
            for server_id in ("m5.large", "t3.spotonly", "g4ad.xlarge")
        ],
    )
    prices = _aws.inventory_server_prices_spot(vendor)
    assert {(row["server_id"], row["zone_id"]): row["status"] for row in prices} == {
        ("m5.large", "use1-az1"): Status.ACTIVE,
        ("t3.spotonly", "use1-az1"): Status.ACTIVE,
        ("g4ad.xlarge", "use1-az1"): Status.INACTIVE,
        ("m5.large", "use1-az2"): Status.INACTIVE,
    }


def _device(name, manufacturer, count, memory):
    """Build an accelerator device as in the DescribeInstanceTypes response."""
    device = {"Name": name, "Count": count, "MemoryInfo": {"SizeInMiB": memory}}
    if manufacturer:
        device["Manufacturer"] = manufacturer
    return device


@pytest.mark.parametrize(
    "instance_type,expected",
    [
        ({}, (0, 0, 0, None, None, None)),
        ({"FpgaInfo": {"TotalFpgaMemoryInMiB": 0}}, (0, 0, 0, None, None, None)),
        # no memory reported: unknown, not 0
        (
            {"FpgaInfo": {"Fpgas": [{"Name": "VU9P", "Count": 1}]}},
            (1, None, None, None, "VU9P", AcceleratorType.FPGA),
        ),
        (
            {
                "GpuInfo": {
                    "Gpus": [_device("A10G", "NVIDIA", 1, 24576)],
                    "TotalGpuMemoryInMiB": 24576,
                }
            },
            (1, 24576, 24576, "NVIDIA", "A10G", AcceleratorType.GPU),
        ),
        # Habana Gaudi is listed among the GPUs
        (
            {
                "GpuInfo": {
                    "Gpus": [_device("Gaudi HL-205", "Habana", 8, 32768)],
                    "TotalGpuMemoryInMiB": 262144,
                }
            },
            (8, 32768, 262144, "Habana", "Gaudi HL-205", AcceleratorType.NPU),
        ),
        # Trainium3 is listed among the GPUs, made by Annapurna Labs (AWS)
        (
            {
                "GpuInfo": {
                    "Gpus": [_device("Trainium3", "Annapurna", 16, 147456)],
                    "TotalGpuMemoryInMiB": 2359296,
                }
            },
            (16, 147456, 2359296, "AWS", "Trainium3", AcceleratorType.NPU),
        ),
        # Inferentia and Trainium have no manufacturer
        (
            {
                "NeuronInfo": {
                    "NeuronDevices": [_device("Inferentia2", None, 12, 32768)],
                    "TotalNeuronDeviceMemoryInMiB": 393216,
                }
            },
            (12, 32768, 393216, "AWS", "Inferentia2", AcceleratorType.NPU),
        ),
        # Trainium2 memory from the AWS docs instead of the API
        (
            {
                "NeuronInfo": {
                    "NeuronDevices": [_device("Trainium2", None, 16, 524288)],
                    "TotalNeuronDeviceMemoryInMiB": 8388608,
                }
            },
            (16, 98304, 1572864, "AWS", "Trainium2", AcceleratorType.NPU),
        ),
        (
            {
                "InferenceAcceleratorInfo": {
                    "Accelerators": [_device("AI 100", "Qualcomm", 8, 16384)],
                    "TotalInferenceMemoryInMiB": 131072,
                }
            },
            (8, 16384, 131072, "Qualcomm", "AI 100", AcceleratorType.NPU),
        ),
        (
            {
                "FpgaInfo": {
                    "Fpgas": [_device("Virtex UltraScale+", "Xilinx", 1, 65536)],
                    "TotalFpgaMemoryInMiB": 65536,
                }
            },
            (1, 65536, 65536, "Xilinx", "Virtex UltraScale+", AcceleratorType.FPGA),
        ),
        (
            {
                "MediaAcceleratorInfo": {
                    "Accelerators": [_device("U30", "Xilinx", 2, 8192)],
                    "TotalMediaMemoryInMiB": 16384,
                }
            },
            (2, 8192, 16384, "Xilinx", "U30", AcceleratorType.VPU),
        ),
    ],
)
def test_accelerators_of_instance_type(instance_type, expected):
    """Accelerator summary and type for each AWS accelerator info field."""
    assert _get_gpu_of_instance_type(instance_type) == expected


def test_accelerators_expanded_by_count():
    """Devices are expanded into individual accelerators by their count."""
    instance_type = {
        "NeuronInfo": {
            "NeuronDevices": [_device("Trainium", None, 16, 32768)],
            "TotalNeuronDeviceMemoryInMiB": 524288,
        }
    }
    accelerators = _get_gpus_of_instance_type(instance_type)
    assert len(accelerators) == 16
    assert accelerators[0].manufacturer == "AWS"
    assert accelerators[0].model == "Trainium"
    assert accelerators[0].memory == 32768


def test_accelerator_without_manufacturer():
    """Only Neuron devices default to AWS, others keep an unknown manufacturer."""
    instance_type = {"FpgaInfo": {"Fpgas": [{"Name": "VU9P", "Count": 1}]}}
    assert _get_gpus_of_instance_type(instance_type)[0].manufacturer is None


def test_aws_pricing_client_uses_adaptive_retries():
    with patch("sc_crawler.vendors._aws.boto3.client") as client:
        _aws._pricing_client()
    client.assert_called_once()
    assert client.call_args.args == ("pricing",)
    assert client.call_args.kwargs["region_name"] == "us-east-1"
    retries = client.call_args.kwargs["config"].retries
    assert retries["mode"] == "adaptive"
    assert retries["total_max_attempts"] == 10
    assert "max_attempts" not in retries


def test_aws_get_products_uses_the_pricing_client():
    paginator = Mock(paginate=Mock(return_value=[{"PriceList": ['{"a": 1}']}]))
    client = Mock(get_paginator=Mock(return_value=paginator))
    with patch("sc_crawler.vendors._aws._pricing_client", return_value=client):
        products = _aws._boto_get_products.__wrapped__("AmazonEC2", {"x": "y"})
    assert products == [{"a": 1}]
    client.get_paginator.assert_called_once_with("get_products")


def _raw_instance_type(instance_type):
    return {
        "InstanceType": instance_type,
        "VCpuInfo": {"DefaultVCpus": 2, "DefaultCores": 1},
        "ProcessorInfo": {"SupportedArchitectures": ["x86_64"]},
        "MemoryInfo": {"SizeInMiB": 8192},
        "NetworkInfo": {"NetworkPerformance": "Up to 10 Gigabit", "NetworkCards": []},
    }


@pytest.mark.parametrize(
    ("instance_type", "bare_metal", "api_hypervisor", "hypervisor"),
    [
        ("m5.metal", True, None, Hypervisor.BARE_METAL),
        ("m5.large", False, "nitro", Hypervisor.NITRO),
        ("m4.large", False, "xen", Hypervisor.XEN),
        # not reported by the API: unknown
        ("m9.large", False, None, None),
        # BareMetal not reported by the API: the reported hypervisor
        ("m5.xlarge", None, "nitro", Hypervisor.NITRO),
    ],
)
def test_aws_hypervisor(instance_type, bare_metal, api_hypervisor, hypervisor):
    raw = _raw_instance_type(instance_type)
    if bare_metal is not None:
        raw["BareMetal"] = bare_metal
    if api_hypervisor:
        raw["Hypervisor"] = api_hypervisor
    with patch.object(_aws, "_instance_family", return_value="General Purpose"):
        server = _make_server_from_instance_type(raw, Mock(vendor_id="aws"))
    assert server["hypervisor"] == hypervisor


@pytest.mark.parametrize(
    ("ebs_info", "compatible", "bootable"),
    [
        (
            {"MaximumEbsAttachments": 27},
            ["standard", "gp2", "gp3", "gp3a", "st1", "sc1", "io1", "io2", "io2a"],
            ["standard", "gp2", "gp3", "gp3a", "io1", "io2", "io2a"],
        ),
        # no EBS volume can be attached: no boot volume either
        ({"MaximumEbsAttachments": 0}, [], []),
        # not reported: unknown
        ({}, None, None),
    ],
)
def test_aws_bootable_storage_ids_leave_out_hdd_volumes(ebs_info, compatible, bootable):
    raw = _raw_instance_type("m5.large") | {"EbsInfo": ebs_info}
    with patch.object(_aws, "_instance_family", return_value="General Purpose"):
        server = _make_server_from_instance_type(raw, Mock(vendor_id="aws"))
    assert server["compatible_storage_ids"] == compatible
    assert server["bootable_storage_ids"] == bootable


def test_aws_hypervisor_unknown_raises_without_sentry(monkeypatch):
    monkeypatch.delenv("SENTRY_DSN", raising=False)
    raw = _raw_instance_type("m9.large") | {"Hypervisor": "foo"}
    with patch.object(_aws, "_instance_family", return_value="General Purpose"):
        with pytest.raises(ValueError, match="Unknown hypervisor 'foo' for m9.large"):
            _make_server_from_instance_type(raw, Mock(vendor_id="aws"))


def test_aws_hypervisor_unknown_captured_with_sentry(monkeypatch):
    monkeypatch.setenv("SENTRY_DSN", "https://key@example.invalid/1")
    raw = _raw_instance_type("m9.large") | {"Hypervisor": "foo"}
    sentry_sdk = MagicMock()
    with (
        patch.object(_aws, "_instance_family", return_value="General Purpose"),
        patch.dict("sys.modules", {"sentry_sdk": sentry_sdk}),
    ):
        server = _make_server_from_instance_type(raw, Mock(vendor_id="aws"))
    assert server["hypervisor"] is None
    sentry_sdk.capture_exception.assert_called_once()


def test_aws_inventory_regions_status_from_region_retirement_rules():
    from datetime import date
    from re import compile as recompile

    from sc_crawler.vendors._aws import inventory_regions

    rules = (
        (recompile(r"us-east-1"), date(2999, 1, 1)),
        (recompile(r"eu-west-1"), date(2000, 1, 1)),
    )
    with (
        patch.object(
            _aws,
            "_boto_describe_regions",
            return_value=[{"RegionName": "us-east-1"}, {"RegionName": "us-west-2"}],
        ),
        patch.object(_aws, "_AWS_REGION_RETIREMENT_RULES", rules),
    ):
        statuses = {
            item["region_id"]: item["status"]
            for item in inventory_regions(Mock(vendor_id="aws"))
        }
    # the rules replace the status from the API, which is kept otherwise
    assert statuses["us-east-1"] == Status.PLANNED_FOR_RETIREMENT
    assert statuses["eu-west-1"] == Status.RETIRED
    assert statuses["us-west-2"] == Status.ACTIVE
    assert statuses["eu-central-1"] == Status.INACTIVE


def _vendor_with_a_region_per_status():
    """One region for each status, all with an active zone."""
    regions = [
        SimpleNamespace(
            name=status.name,
            region_id=status.name,
            api_reference=status.name,
            aliases=[],
            status=status,
            zones=[SimpleNamespace(zone_id=f"{status.name}-az1", status=Status.ACTIVE)],
        )
        for status in Status
    ]
    return _aws_vendor(
        regions=regions,
        servers=[_aws_server_mock("m5.large", Status.ACTIVE)],
        databases=[Mock(database_id="db.m5.large")],
        database_storages=[Mock(database_storage_id="gp3")],
    )


_ORDERABLE = {"ACTIVE", "PLANNED_FOR_RETIREMENT"}


def test_aws_inventory_zones_only_in_orderable_regions(monkeypatch):
    monkeypatch.setattr(
        _aws,
        "_boto_describe_availability_zones",
        lambda region: [{"ZoneId": f"{region}-az1", "ZoneName": f"{region}a"}],
    )
    zones = _aws.inventory_zones(_vendor_with_a_region_per_status())
    assert {zone["region_id"] for zone in zones} == _ORDERABLE


@pytest.mark.parametrize("offered", [True, False])
def test_aws_server_prices_only_in_orderable_regions(monkeypatch, offered):
    vendor = _vendor_with_a_region_per_status()
    # not offered servers also have (inactive) prices in the retiring zones
    vendor.regions[0].zones[0].status = Status.PLANNED_FOR_RETIREMENT
    monkeypatch.setattr(
        _aws,
        "_describe_instance_type_offerings_per_zone",
        lambda region: {"m5.large": [f"{region}-az1"]} if offered else {},
    )
    products = [
        {
            "product": {
                "attributes": {"location": s.name, "instanceType": "m5.large"},
            },
            "terms": _aws_ondemand_terms(),
        }
        for s in Status
    ]
    monkeypatch.setattr(_aws, "_get_server_products", lambda: products)
    prices = aws_server_prices(vendor)
    assert {price["region_id"] for price in prices} == _ORDERABLE
    assert {price["status"] for price in prices} == {
        Status.ACTIVE if offered else Status.INACTIVE
    }


def test_aws_spot_prices_only_in_orderable_regions_and_zones(monkeypatch):
    vendor = _vendor_with_a_region_per_status()
    vendor.zones = [
        SimpleNamespace(
            name=f"{region.region_id}-{status.name}",
            zone_id=f"{region.region_id}-{status.name}",
            region=region,
            status=status,
        )
        for region in vendor.regions
        for status in Status
    ]
    monkeypatch.setattr(
        _aws,
        "_describe_spot_price_history",
        lambda region: [
            {
                "AvailabilityZone": f"{region}-{status.name}",
                "InstanceType": "m5.large",
                "SpotPrice": "0.1",
                "Timestamp": datetime.now(UTC),
            }
            for status in Status
        ],
    )
    monkeypatch.setattr(_aws, "_reconcile_server_status", lambda *args: None)
    prices = _aws.inventory_server_prices_spot(vendor)
    assert {price["region_id"] for price in prices} == _ORDERABLE
    active = {p["zone_id"] for p in prices if p["status"] == Status.ACTIVE}
    assert active == {
        f"{region}-{zone}" for region in _ORDERABLE for zone in _ORDERABLE
    }


def test_aws_region_level_prices_not_in_retired_regions(monkeypatch):
    products = [
        {
            "product": {
                "attributes": {
                    "location": s.name,
                    "fromLocation": s.name,
                    "toLocation": s.name,
                    "volumeApiName": "gp3",
                    "usagetype": "EBS:VolumeUsage.gp3",
                }
            },
            "terms": {},
        }
        for s in Status
    ]
    monkeypatch.setattr(
        _aws,
        "_search_storage",
        lambda storage_type, vendor: products if storage_type == "Magnetic" else [],
    )
    monkeypatch.setattr(_aws, "_get_traffic_products", lambda direction: products)
    monkeypatch.setattr(_aws, "_get_ipv4_products", lambda: products)
    monkeypatch.setattr(_aws, "_extract_ondemand_price", lambda terms: (0.1, "USD"))
    monkeypatch.setattr(
        _aws,
        "_extract_ondemand_prices",
        lambda terms, fix_1024: ([{"lower": 0, "upper": 1, "price": 0.1}], "USD"),
    )
    for inventory in [
        _aws.inventory_storage_prices,
        _aws.inventory_traffic_prices,
        _aws.inventory_ipv4_prices,
    ]:
        prices = inventory(_vendor_with_a_region_per_status())
        # INACTIVE: not enabled for our account, but listed in the price list
        assert {p["region_id"] for p in prices} == _ORDERABLE | {"INACTIVE"}


def test_aws_database_prices_only_in_orderable_regions():
    products = [
        product
        for s in Status
        for product in [
            _aws_rds_instance_product(instance_type="db.m5.large", region=s.name),
            _aws_rds_storage_product(volume_type="General Purpose-GP3", region=s.name),
        ]
    ]
    vendor = _vendor_with_a_region_per_status()
    with patch("sc_crawler.vendors._aws._boto_get_rds_products", return_value=products):
        prices = aws_database_prices(vendor)
        storage_prices = aws_database_storage_prices(vendor)
    assert {price["region_id"] for price in prices} == _ORDERABLE
    assert {price["region_id"] for price in storage_prices} == _ORDERABLE
