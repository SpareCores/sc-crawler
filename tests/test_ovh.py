"""Unit tests for OVHcloud vendor module."""

from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
from cachier import get_global_params, set_global_params

from sc_crawler.table_fields import (
    Allocation,
    DatabaseEngine,
    DatabaseHaLevel,
    DatabaseHaStrategy,
    DatabaseSecurityFeature,
    DatabaseStorageScope,
    DatabaseWireProtocol,
    Hypervisor,
    PriceUnit,
    Status,
    StorageType,
)
from sc_crawler.vendors._ovh import (
    _client,
    _get_catalog,
    _get_database_availability,
    _get_database_capabilities,
    _get_flavors,
    _get_gpu_info,
    _get_project_id,
    _get_region,
    _get_regions,
    _get_server_family,
    _get_server_series,
    _get_volume_types,
    inventory_compliance_frameworks,
    inventory_database_prices,
    inventory_database_storage_prices,
    inventory_database_storages,
    inventory_databases,
    inventory_ipv4_prices,
    inventory_regions,
    inventory_server_prices,
    inventory_servers,
    inventory_storage_prices,
    inventory_traffic_prices,
    inventory_zones,
)

_MIB_PER_GIB = 1024


@pytest.fixture(autouse=True)
def no_disk_cache():
    """Never read or write the cachier disk cache in tests."""
    enabled = get_global_params().caching_enabled
    set_global_params(caching_enabled=False)
    yield
    set_global_params(caching_enabled=enabled)


@pytest.fixture(autouse=True)
def mock_ovh_client():
    """Mock OVH client and most common API endpoints for all tests."""
    _client.cache_clear()
    _get_project_id.cache_clear()
    _get_regions.cache_clear()
    _get_region.cache_clear()
    _get_flavors.cache_clear()
    _get_catalog.cache_clear()
    _get_database_availability.cache_clear()
    _get_database_capabilities.cache_clear()
    _get_volume_types.cache_clear()

    with (
        patch("sc_crawler.vendors._ovh._client") as mock_client_factory,
        patch("sc_crawler.vendors._ovh.getenv") as mock_getenv,
    ):
        mock = Mock()
        mock_client_factory.return_value = mock

        def mock_env_side_effect(key, default=None):
            if key == "OVH_PROJECT_ID":
                return None
            if key == "OVH_SUBSIDIARY":
                return default if default else "IE"
            return default

        mock_getenv.side_effect = mock_env_side_effect

        def default_fake_get(path, *args, **kwargs):
            if path == "/cloud/project":
                return ["test-project"]
            # mock 2 regions: 3AZ in EU + 1AZ in AP
            if path == "/cloud/project/test-project/region":
                return ["EU-WEST-PAR", "AP-SOUTH-MUM"]
            if path == "/cloud/project/test-project/region/EU-WEST-PAR":
                return {
                    "datacenterLocation": "PAR",
                    "services": [{"name": "instance"}],
                    "availabilityZones": [
                        "eu-west-par-a",
                        "eu-west-par-b",
                        "eu-west-par-c",
                    ],
                }
            if path == "/cloud/project/test-project/region/AP-SOUTH-MUM":
                return {
                    "datacenterLocation": "YNM",
                    "services": [{"name": "instance"}, {"name": "volume"}],
                    "availabilityZones": ["ap-south-mum-a"],
                }
            raise RuntimeError(f"Unmocked OVH API call: {path}")

        mock.get.side_effect = default_fake_get
        yield mock


def test_mock_ovh_client():
    """Test mock OVH client API endpoints."""
    # direct API call
    from sc_crawler.vendors._ovh import _client

    assert _client().get("/cloud/project") == ["test-project"]
    # helpers
    assert _get_project_id() == "test-project"
    assert len(_get_regions()) == 2
    assert _get_regions()[0] == "EU-WEST-PAR"
    assert len(_get_region("EU-WEST-PAR")["availabilityZones"]) == 3
    assert _get_regions()[1] == "AP-SOUTH-MUM"
    assert len(_get_region("AP-SOUTH-MUM")["availabilityZones"]) == 1


class TestGetServerFamily:
    """Tests for _get_server_family function (values from the public OVH catalog)."""

    @pytest.mark.parametrize(
        "brick,subtype,family",
        [
            ("guaranteed-resources", "general-purpose", "General Purpose"),
            ("guaranteed-resources", "cpu", "Compute Optimized"),
            ("guaranteed-resources", "ram", "Memory Optimized"),
            ("guaranteed-resources", "iops", "Storage Optimized"),
            ("guaranteed-resources", "discovery", "Discovery"),
            ("guaranteed-resources", "metal", "Metal"),
            # GPU flavors have no subtype
            ("gpu", None, "Cloud GPU"),
        ],
    )
    def test_family_from_brick(self, brick, subtype, family):
        commercial = {"brick": brick, "brickSubtype": subtype}
        assert _get_server_family(commercial) == family

    def test_legacy_and_unknown_family_is_none(self):
        """Legacy flavors have no commercial data, unknown subtypes are not guessed."""
        assert _get_server_family({}) is None
        assert (
            _get_server_family(
                {"brick": "guaranteed-resources", "brickSubtype": "brand-new"}
            )
            is None
        )


class TestGetServerSeries:
    """Tests for _get_server_series function."""

    @pytest.mark.parametrize(
        "server_id,series",
        [
            ("b3-16", "b3"),
            ("c3-64", "c3"),
            ("r2-120", "r2"),
            ("d2-8", "d2"),
            ("i1-90", "i1"),
            ("bm-s1", "bm"),
            ("l40s-90", "l40s"),
            ("h200-1920", "h200"),
            ("rtx5000-28", "rtx5000"),
            # legacy flavors
            ("eg-7", "eg"),
            ("sp-30", "sp"),
            ("vps-ssd-1", "vps"),
            # flavors of the same prefix are kept in one series
            ("t1-45", "t1"),
            ("t1-le-45", "t1"),
        ],
    )
    def test_series_is_flavor_prefix(self, server_id, series):
        assert _get_server_series(server_id) == series


class TestGetGpuInfo:
    """Tests for _get_gpu_info function."""

    def test_h100_instances(self):
        """Test H100 GPU instances."""
        count, memory, mfr, family, model = _get_gpu_info("h100-380")
        assert count == 1
        assert memory == 80 * _MIB_PER_GIB
        assert mfr == "NVIDIA"
        assert family == "Hopper"
        assert model == "H100"

        count, memory, _, _, _ = _get_gpu_info("h100-760")
        assert count == 2
        assert memory == 160 * _MIB_PER_GIB

    def test_a100_instances(self):
        """Test A100 GPU instances."""
        count, memory, mfr, family, model = _get_gpu_info("a100-180")
        assert count == 1
        assert memory == 80 * _MIB_PER_GIB
        assert mfr == "NVIDIA"
        assert family == "Ampere"
        assert model == "A100"

    def test_a10_instances(self):
        """Test A10 GPU instances."""
        count, memory, mfr, family, model = _get_gpu_info("a10-45")
        assert count == 1
        assert memory == 24 * _MIB_PER_GIB
        assert mfr == "NVIDIA"
        assert family == "Ampere"
        assert model == "A10"

        count, memory, _, _, _ = _get_gpu_info("a10-180")
        assert count == 4
        assert memory == 96 * _MIB_PER_GIB

    def test_l40s_instances(self):
        """Test L40S GPU instances."""
        count, memory, mfr, family, model = _get_gpu_info("l40s-90")
        assert count == 1
        assert memory == 48 * _MIB_PER_GIB
        assert mfr == "NVIDIA"
        assert family == "Ada Lovelace"
        assert model == "L40S"

    def test_l4_instances(self):
        """Test L4 GPU instances."""
        count, memory, mfr, family, model = _get_gpu_info("l4-90")
        assert count == 1
        assert memory == 24 * _MIB_PER_GIB
        assert mfr == "NVIDIA"
        assert family == "Ada Lovelace"
        assert model == "L4"

    def test_v100s_instances(self):
        """Test V100S GPU instances."""
        count, memory, mfr, family, model = _get_gpu_info("t2-45")
        assert count == 1
        assert memory == 32 * _MIB_PER_GIB
        assert mfr == "NVIDIA"
        assert family == "Volta"
        assert model == "V100S"

        # Test LE variant
        count, memory, _, _, _ = _get_gpu_info("t2-le-90")
        assert count == 2
        assert memory == 64 * _MIB_PER_GIB

    def test_v100_instances(self):
        """Test V100 GPU instances."""
        count, memory, mfr, family, model = _get_gpu_info("t1-45")
        assert count == 1
        assert memory == 16 * _MIB_PER_GIB
        assert mfr == "NVIDIA"
        assert family == "Volta"
        assert model == "V100"

        # Test LE variant
        count, memory, _, _, _ = _get_gpu_info("t1-le-180")
        assert count == 4
        assert memory == 64 * _MIB_PER_GIB

    def test_rtx5000_instances(self):
        """Test RTX 5000 GPU instances."""
        count, memory, mfr, family, model = _get_gpu_info("rtx5000-28")
        assert count == 1
        assert memory == 16 * _MIB_PER_GIB
        assert mfr == "NVIDIA"
        assert family == "Turing"
        assert model == "Quadro RTX 5000"

        count, memory, _, _, _ = _get_gpu_info("rtx5000-84")
        assert count == 3
        assert memory == 48 * _MIB_PER_GIB

    def test_non_gpu_instance(self):
        """Test non-GPU instance returns zeros and None."""
        count, memory, mfr, family, model = _get_gpu_info("b3-8")
        assert count == 0
        assert memory is None
        assert mfr is None
        assert family is None
        assert model is None

    def test_invalid_gpu_name(self):
        """Test invalid GPU instance name."""
        count, memory, mfr, family, model = _get_gpu_info("h100-invalid")
        assert count == 0
        assert memory is None


class TestInventoryComplianceFrameworks:
    """Tests for inventory_compliance_frameworks function."""

    def test_returns_list(self):
        """Test that function returns a list."""
        vendor = Mock()
        vendor.vendor_id = "ovh"
        result = inventory_compliance_frameworks(vendor)
        assert isinstance(result, list)

    @patch("sc_crawler.vendors._ovh.map_compliance_frameworks_to_vendor")
    def test_calls_mapping_function(self, mock_map):
        """Test that the function calls map_compliance_frameworks_to_vendor."""
        vendor = Mock()
        vendor.vendor_id = "ovh"
        mock_map.return_value = []

        inventory_compliance_frameworks(vendor)

        mock_map.assert_called_once_with("ovh", ["iso27001", "soc2t2"])


def test_inventory_regions():
    vendor = Mock()
    vendor.vendor_id = "ovh"
    result = inventory_regions(vendor)
    assert isinstance(result, list)
    assert len(result) == 2
    assert result[0]["region_id"] == "EU-WEST-PAR"
    assert result[0]["city"] == "Paris"


def _zone(zone_id: str):
    return SimpleNamespace(zone_id=zone_id, status=Status.ACTIVE)


def _region(region_id: str, *, zones: list[str], status=Status.ACTIVE):
    return SimpleNamespace(
        region_id=region_id,
        api_reference=region_id,
        status=status,
        zones=[_zone(z) for z in zones],
    )


def _ovh_vendor(*, regions=None, servers=None, databases=None, database_storages=None):
    vendor = Mock(vendor_id="ovh")
    vendor.regions = regions or [
        _region("GRA", zones=["gra-a"]),
        _region(
            "EU-WEST-PAR", zones=["eu-west-par-a", "eu-west-par-b", "eu-west-par-c"]
        ),
        _region("SGP", zones=["sgp-a"]),
    ]
    vendor.servers = servers or [
        SimpleNamespace(server_id="b3-8", api_reference="b3-8"),
    ]
    vendor.databases = databases or []
    vendor.database_storages = database_storages or []
    vendor.progress_tracker = Mock(
        start_task=Mock(), advance_task=Mock(), hide_task=Mock()
    )
    vendor.log = Mock()
    return vendor


def _pg_offer(
    *,
    plan="production",
    flavor="b3-8",
    region="GRA",
    version="16",
    min_nodes=2,
    max_nodes=2,
    min_disk=160,
    max_disk=480,
    retention_days=14,
    status="STABLE",
    engine="postgresql",
    network="public",
):
    plan_code = f"{engine}-{plan}-{flavor}.hour.consumption"
    return {
        "engine": engine,
        "version": version,
        "plan": plan,
        "flavor": flavor,
        "region": region,
        "planCode": plan_code,
        "planCodes": {"compute": plan_code},
        "backup": "automatic",
        "backupRetentionDays": retention_days,
        "backups": {"available": True, "retentionDays": retention_days},
        "minDiskSize": min_disk,
        "maxDiskSize": max_disk,
        "minNodeNumber": min_nodes,
        "maxNodeNumber": max_nodes,
        "network": network,
        "lifecycle": {"status": status, "startDate": "2024-01-01"},
        "status": status,
        "specifications": {
            "flavor": flavor,
            "network": network,
            "nodes": {"minimum": min_nodes, "maximum": max_nodes},
            "storage": {
                "minimum": {"unit": "GB", "value": min_disk},
                "maximum": {"unit": "GB", "value": max_disk},
            },
        },
    }


def _pg_capabilities():
    return {
        "engines": [
            {
                "name": "postgresql",
                "versions": ["14", "15", "16", "17"],
                "sslModes": ["required"],
            }
        ],
        "flavors": [
            {
                "name": "b3-8",
                "core": 2,
                "memory": 8,
                "storage": 160,
                "generation": "gen3",
                "specifications": {
                    "core": 2,
                    "memory": {"unit": "GB", "value": 8},
                    "storage": {"unit": "GB", "value": 160},
                },
            }
        ],
        "plans": [
            {
                "name": "essential",
                "backupRetention": "P2D",
                "description": "Essential",
            },
            {
                "name": "production",
                "backupRetention": "P14D",
                "description": "Production",
            },
        ],
    }


def _catalog_addon(plan_code: str, price_microcents: int):
    return {
        "planCode": plan_code,
        "pricings": [
            {
                "interval": 0,
                "capacities": ["consumption"],
                "price": price_microcents,
            }
        ],
    }


def _extend_ovh_get(mock_client, *, availability, capabilities, catalog_addons):
    original = mock_client.get.side_effect

    def fake_get(path, *args, **kwargs):
        if path.endswith("/database/availability"):
            return availability
        if path.endswith("/database/capabilities"):
            return capabilities
        if path.endswith("/flavor"):
            return []
        if path == "/order/catalog/public/cloud":
            return {
                "locale": {"currencyCode": "EUR"},
                "addons": catalog_addons,
            }
        return original(path, *args, **kwargs)

    mock_client.get.side_effect = fake_get


def _server_inventory_plan(
    server_id, *, brick_subtype=None, brick=None, disks=None, nvme_disks=None
):
    technical = {
        "os": {"family": "linux"},
        "cpu": {"cores": 2, "frequency": 2500},
        "memory": {"size": 8},
    }
    if disks is not None:
        technical["storage"] = {"disks": disks}
    if nvme_disks is not None:
        technical["nvme"] = {"disks": nvme_disks}
    return {
        "product": "publiccloud-instance",
        "planCode": f"{server_id}.hour.consumption",
        "invoiceName": server_id,
        "blobs": {
            "commercial": {
                "name": server_id,
                "brick": brick,
                "brickSubtype": brick_subtype,
            },
            "technical": technical,
            "tags": ["active"],
        },
    }


@pytest.mark.parametrize(
    "disks,nvme_disks,read_iops",
    [
        # single IOPS figure without read/write split, stored as read
        ([{"capacity": 100, "technology": "SSD", "iops": 4000}], None, 4000),
        # passthrough NVMe disks have no IOPS: known part only
        (
            [
                {"capacity": 50, "technology": "NVMe", "iops": 2000},
                {"capacity": 2000, "number": 2, "technology": "NVMe Passthrough"},
            ],
            None,
            2000,
        ),
        # extra NVMe disks (i1) have no IOPS: known part only
        (
            [{"capacity": 50, "technology": "SSD", "iops": 2000}],
            [{"capacity": 1900, "number": 2}],
            2000,
        ),
        # IOPS listed for several disks: split over them, not counted per disk
        ([{"capacity": 400, "number": 2, "iops": 4000}], None, 4000),
        # no IOPS published (e.g. b3, c3, r3)
        ([{"capacity": 100, "technology": "NVMe"}], None, None),
        # no bundled disk
        (None, None, None),
    ],
)
def test_ovh_inventory_servers_bundled_storage_speed(
    mock_ovh_client, disks, nvme_disks, read_iops
):
    _extend_ovh_get(
        mock_ovh_client,
        availability=[],
        capabilities={},
        catalog_addons=[
            _server_inventory_plan("c2-15", disks=disks, nvme_disks=nvme_disks)
        ],
    )

    (row,) = inventory_servers(_ovh_vendor())

    assert row["storage_read_iops_max"] == read_iops
    # the catalog IOPS stays on the disk(s) it is listed for
    assert (sum(d.read_iops_max or 0 for d in row["storages"]) or None) == read_iops
    # OVH publishes neither write IOPS nor throughput
    assert row["storage_write_iops_max"] is None
    assert row["storage_read_throughput_max"] is None
    assert row["storage_write_throughput_max"] is None


def test_ovh_inventory_servers_maps_plans(mock_ovh_client):
    plans = [
        _server_inventory_plan("b3-8"),
        _server_inventory_plan("d2-8", brick_subtype="discovery"),
    ]

    _extend_ovh_get(
        mock_ovh_client,
        availability=[],
        capabilities={},
        catalog_addons=plans,
    )

    rows = inventory_servers(_ovh_vendor())
    by_id = {row["server_id"]: row for row in rows}

    assert set(by_id) == {"b3-8", "d2-8"}

    expected_storage_ids = ["classic", "high-speed", "high-speed-gen2"]

    assert by_id["b3-8"]["compatible_storage_ids"] == expected_storage_ids
    assert by_id["d2-8"]["compatible_storage_ids"] == expected_storage_ids


def test_ovh_inventory_servers_metal_has_no_compatible_storage(mock_ovh_client):
    plans = [
        _server_inventory_plan(
            "bm-s1", brick="guaranteed-resources", brick_subtype="metal"
        ),
        _server_inventory_plan(
            "c3-16", brick="guaranteed-resources", brick_subtype="cpu"
        ),
    ]
    _extend_ovh_get(
        mock_ovh_client,
        availability=[],
        capabilities={},
        catalog_addons=plans,
    )

    rows = inventory_servers(_ovh_vendor())
    by_id = {row["server_id"]: row for row in rows}

    assert by_id["bm-s1"]["hypervisor"] == Hypervisor.BARE_METAL
    assert by_id["c3-16"]["hypervisor"] == Hypervisor.KVM
    # Block Storage is not available for Metal instances
    assert by_id["bm-s1"]["compatible_storage_ids"] == []
    assert by_id["c3-16"]["compatible_storage_ids"] == [
        "classic",
        "high-speed",
        "high-speed-gen2",
    ]
    # any volume can be booted from, so the same lists
    assert by_id["bm-s1"]["bootable_storage_ids"] == []
    assert by_id["c3-16"]["bootable_storage_ids"] == [
        "classic",
        "high-speed",
        "high-speed-gen2",
    ]


def test_ovh_inventory_servers_sets_family_and_series(mock_ovh_client):
    plans = [
        _server_inventory_plan(
            "b3-8", brick="guaranteed-resources", brick_subtype="general-purpose"
        ),
        _server_inventory_plan("h200-1920", brick="gpu"),
        # legacy flavor without category in the catalog
        _server_inventory_plan("eg-7"),
    ]
    _extend_ovh_get(
        mock_ovh_client,
        availability=[],
        capabilities={},
        catalog_addons=plans,
    )

    with patch("sc_crawler.vendors._ovh.logger") as logger:
        rows = inventory_servers(_ovh_vendor())
    by_id = {row["server_id"]: row for row in rows}

    assert by_id["b3-8"]["family"] == "General Purpose"
    assert by_id["b3-8"]["series"] == "b3"
    assert by_id["h200-1920"]["family"] == "Cloud GPU"
    assert by_id["h200-1920"]["series"] == "h200"
    assert by_id["eg-7"]["family"] is None
    assert by_id["eg-7"]["series"] == "eg"
    # one summary warning for the flavors without category
    warnings = [call.args[0] for call in logger.warning.call_args_list]
    assert len(warnings) == 1
    assert "1 servers" in warnings[0]
    assert "eg-7" in warnings[0]


def test_inventory_databases_collapses_versions_and_maps_fields(mock_ovh_client):
    availability = [
        _pg_offer(version="16", region="GRA"),
        _pg_offer(version="17", region="GRA"),
        _pg_offer(
            plan="essential",
            version="16",
            region="GRA",
            min_nodes=1,
            max_nodes=1,
            retention_days=2,
        ),
        _pg_offer(
            plan="discovery",
            version="16",
            region="GRA",
            min_nodes=1,
            max_nodes=1,
            retention_days=2,
        ),
        _pg_offer(engine="mysql", plan="production", version="8"),
        _pg_offer(version="16", region="GRA", status="UNAVAILABLE"),
        _pg_offer(
            plan="business",
            version="16",
            region="GRA",
            status="END_OF_LIFE",
        ),
    ]
    _extend_ovh_get(
        mock_ovh_client,
        availability=availability,
        capabilities=_pg_capabilities(),
        catalog_addons=[],
    )
    vendor = _ovh_vendor()
    rows = inventory_databases(vendor)
    by_id = {row["database_id"]: row for row in rows}
    assert set(by_id) == {
        "postgresql-production-b3-8",
        "postgresql-essential-b3-8",
        "postgresql-discovery-b3-8",
        "postgresql-business-b3-8",
    }

    production = by_id["postgresql-production-b3-8"]
    essential = by_id["postgresql-essential-b3-8"]
    discovery = by_id["postgresql-discovery-b3-8"]
    assert production["engine"] == DatabaseEngine.POSTGRESQL
    assert production["wire_protocol"] == DatabaseWireProtocol.POSTGRESQL
    assert production["engine_versions"] == ["16", "17"]
    assert production["family"] == "Production"
    # series is the flavor prefix, the family stays the service plan
    assert production["series"] == "b3"
    assert production["name"] == "postgresql-production-b3-8"
    assert production["database_id"] == "postgresql-production-b3-8"
    assert production["vcpus"] == 2
    assert production["memory_amount"] == 8 * 1024
    assert production["storage_size"] == 160
    assert production["storage_extra_min"] == 0
    assert production["storage_extra_max"] == 320
    assert production["storage_extra_autosize"] is False
    assert production["compatible_storage_ids"] == ["postgresql-production-additional"]
    assert essential["compatible_storage_ids"] == ["postgresql-essential-additional"]
    assert discovery["compatible_storage_ids"] == ["postgresql-discovery-additional"]
    assert production["server_id"] == "b3-8"
    assert production["api_reference"] == "postgresql-production-b3-8"
    assert production["api_reference_object"] == {
        "engine": "postgresql",
        "plan": "production",
        "flavor": "b3-8",
    }
    assert production["display_name"] == "Production b3-8"
    assert production["ha"] == [DatabaseHaLevel.SINGLE_ZONE]
    assert production["ha_strategy"] == [DatabaseHaStrategy.READABLE_CLUSTER]
    assert production["max_read_replicas"] == 1
    assert production["scheduled_backups"] is True
    assert production["continuous_backups"] == 14
    assert production["custom_config"] is True
    assert production["custom_extensions"] is True
    assert production["connection_pool"] is True
    assert production["disk_encryption"] is True
    assert production["sla"] == 99.9
    assert production["status"] == Status.ACTIVE
    assert DatabaseSecurityFeature.PRIVATE_NETWORK in production["security_features"]
    assert DatabaseSecurityFeature.AUDIT_LOGGING in production["security_features"]

    essential = by_id["postgresql-essential-b3-8"]
    assert essential["ha"] == [DatabaseHaLevel.NONE]
    assert essential["ha_strategy"] == [DatabaseHaStrategy.NONE]
    assert essential["max_read_replicas"] == 0
    assert essential["continuous_backups"] == 2
    assert essential["sla"] is None

    discovery = by_id["postgresql-discovery-b3-8"]
    assert discovery["ha"] == [DatabaseHaLevel.NONE]
    assert discovery["ha_strategy"] == [DatabaseHaStrategy.NONE]
    assert discovery["sla"] is None

    retired = by_id["postgresql-business-b3-8"]
    assert retired["status"] == Status.RETIRED


def test_inventory_databases_series_of_dbaas_only_flavor(mock_ovh_client):
    capabilities = _pg_capabilities()
    capabilities["flavors"].append(
        {
            "name": "db1-4",
            "core": 2,
            "memory": 4,
            "storage": 80,
            "generation": "gen3",
            "specifications": {
                "core": 2,
                "memory": {"unit": "GB", "value": 4},
                "storage": {"unit": "GB", "value": 80},
            },
        }
    )
    availability = [
        _pg_offer(
            plan="essential",
            flavor="db1-4",
            min_nodes=1,
            max_nodes=1,
            retention_days=2,
        )
    ]
    _extend_ovh_get(
        mock_ovh_client,
        availability=availability,
        capabilities=capabilities,
        catalog_addons=[],
    )
    rows = inventory_databases(_ovh_vendor())
    assert len(rows) == 1
    # the family stays the service plan, the series is the db1 flavor prefix
    assert rows[0]["family"] == "Essential"
    assert rows[0]["series"] == "db1"


def test_inventory_databases_uses_availability_storage_not_flavor_nvme(mock_ovh_client):
    # capabilities.flavors[].storage is compute NVMe (100 GB for b3-16); DBaaS usable
    # disk is availability specifications.storage.minimum (320 GiB on pricing page).
    capabilities = {
        "engines": [
            {"name": "postgresql", "versions": ["16"], "sslModes": ["required"]}
        ],
        "flavors": [
            {
                "name": "b3-16",
                "core": 4,
                "memory": 16,
                "storage": 100,
                "generation": "gen3",
                "specifications": {
                    "core": 4,
                    "memory": {"unit": "GB", "value": 16},
                    "storage": {"unit": "GB", "value": 100},
                },
            }
        ],
        "plans": [{"name": "production", "backupRetention": "P14D"}],
    }
    _extend_ovh_get(
        mock_ovh_client,
        availability=[
            _pg_offer(
                flavor="b3-16",
                min_disk=320,
                max_disk=1600,
            )
        ],
        capabilities=capabilities,
        catalog_addons=[],
    )
    vendor = _ovh_vendor(
        servers=[SimpleNamespace(server_id="b3-16", api_reference="b3-16")]
    )
    rows = inventory_databases(vendor)
    assert len(rows) == 1
    assert rows[0]["database_id"] == "postgresql-production-b3-16"
    assert rows[0]["storage_size"] == 320
    assert rows[0]["storage_extra_max"] == 1280


def test_inventory_databases_merges_multi_az_ha(mock_ovh_client):
    availability = [
        _pg_offer(region="GRA", version="16"),
        _pg_offer(region="EU-WEST-PAR", version="16"),
    ]
    _extend_ovh_get(
        mock_ovh_client,
        availability=availability,
        capabilities=_pg_capabilities(),
        catalog_addons=[],
    )
    rows = inventory_databases(_ovh_vendor())
    assert len(rows) == 1
    assert rows[0]["ha"] == [
        DatabaseHaLevel.MULTI_ZONE,
        DatabaseHaLevel.SINGLE_ZONE,
    ]
    assert rows[0]["sla"] == 99.95


def test_inventory_database_prices_use_catalog_suffix_and_node_count(mock_ovh_client):
    availability = [
        _pg_offer(region="GRA", min_nodes=2),
        _pg_offer(region="EU-WEST-PAR", min_nodes=2),
        _pg_offer(region="SGP", min_nodes=2),
        _pg_offer(region="GRA", version="17", min_nodes=2),
    ]
    catalog_addons = [
        _catalog_addon(
            "databases.postgresql-production-b3-8.hour.consumption",
            10_000_000,
        ),
        _catalog_addon(
            "databases.postgresql-production-b3-8.hour.consumption.3az",
            12_000_000,
        ),
        _catalog_addon(
            "databases.postgresql-production-b3-8.hour.consumption.apac",
            15_000_000,
        ),
    ]
    _extend_ovh_get(
        mock_ovh_client,
        availability=availability,
        capabilities=_pg_capabilities(),
        catalog_addons=catalog_addons,
    )
    vendor = _ovh_vendor(
        databases=[SimpleNamespace(database_id="postgresql-production-b3-8")]
    )
    prices = inventory_database_prices(vendor)
    by_region = {row["region_id"]: row for row in prices}
    assert set(by_region) == {"GRA", "EU-WEST-PAR", "SGP"}

    gra = by_region["GRA"]
    assert gra["allocation"] == Allocation.ONDEMAND
    assert gra["unit"] == PriceUnit.HOUR
    assert gra["currency"] == "EUR"
    assert gra["ha"] == DatabaseHaLevel.SINGLE_ZONE
    assert gra["ha_strategy"] == DatabaseHaStrategy.READABLE_CLUSTER
    assert gra["price"] == pytest.approx(0.2)

    par = by_region["EU-WEST-PAR"]
    assert par["ha"] == DatabaseHaLevel.MULTI_ZONE
    assert par["price"] == pytest.approx(0.24)

    sgp = by_region["SGP"]
    assert sgp["ha"] == DatabaseHaLevel.SINGLE_ZONE
    assert sgp["price"] == pytest.approx(0.3)


def test_inventory_database_prices_skip_unknown_region(mock_ovh_client):
    _extend_ovh_get(
        mock_ovh_client,
        availability=[_pg_offer(region="UNKNOWN")],
        capabilities=_pg_capabilities(),
        catalog_addons=[
            _catalog_addon(
                "databases.postgresql-production-b3-8.hour.consumption",
                10_000_000,
            )
        ],
    )
    vendor = _ovh_vendor(
        databases=[SimpleNamespace(database_id="postgresql-production-b3-8")]
    )
    assert inventory_database_prices(vendor) == []
    vendor.log.assert_called()


def test_inventory_database_storages_additional_disk_bounds(mock_ovh_client):
    availability = [
        _pg_offer(region="GRA", min_disk=160, max_disk=800),
        _pg_offer(region="EU-WEST-PAR", min_disk=160, max_disk=1600),
        _pg_offer(
            plan="essential",
            min_nodes=1,
            max_nodes=1,
            min_disk=80,
            max_disk=80,
        ),
        _pg_offer(engine="mysql", plan="production", min_disk=100, max_disk=500),
    ]
    _extend_ovh_get(
        mock_ovh_client,
        availability=availability,
        capabilities=_pg_capabilities(),
        catalog_addons=[],
    )
    rows = inventory_database_storages(_ovh_vendor())
    by_id = {row["database_storage_id"]: row for row in rows}
    assert set(by_id) == {"postgresql-production-additional"}
    production = by_id["postgresql-production-additional"]
    assert production["scope"] == DatabaseStorageScope.DATA
    assert production["min_size"] == 0
    assert production["max_size"] == 1440


def test_inventory_database_storage_prices_use_catalog_suffix(mock_ovh_client):
    availability = [
        _pg_offer(region="GRA"),
        _pg_offer(region="EU-WEST-PAR"),
        _pg_offer(region="SGP"),
        _pg_offer(region="GRA", version="17"),
    ]
    catalog_addons = [
        _catalog_addon(
            "databases.postgresql-production-additionnal-storage-gb.hour.consumption",
            60_000,
        ),
        _catalog_addon(
            "databases.postgresql-production-additionnal-storage-gb.hour.consumption.3az",
            60_000,
        ),
        _catalog_addon(
            "databases.postgresql-production-additionnal-storage-gb.hour.consumption.apac",
            70_000,
        ),
    ]
    _extend_ovh_get(
        mock_ovh_client,
        availability=availability,
        capabilities=_pg_capabilities(),
        catalog_addons=catalog_addons,
    )
    vendor = _ovh_vendor(
        database_storages=[
            SimpleNamespace(database_storage_id="postgresql-production-additional")
        ]
    )
    prices = inventory_database_storage_prices(vendor)
    by_region = {row["region_id"]: row for row in prices}
    assert set(by_region) == {"GRA", "EU-WEST-PAR", "SGP"}
    gra = by_region["GRA"]
    assert gra["database_storage_id"] == "postgresql-production-additional"
    assert gra["unit"] == PriceUnit.GB_MONTH
    assert gra["currency"] == "EUR"
    assert gra["price"] == pytest.approx(0.0006 * 730)
    assert by_region["EU-WEST-PAR"]["price"] == pytest.approx(0.0006 * 730)
    assert by_region["SGP"]["price"] == pytest.approx(0.0007 * 730)


if __name__ == "__main__":
    pytest.main([__file__, "-v"])


def _server_addon(plan_code: str, price_microcents: int):
    return {
        **_catalog_addon(plan_code, price_microcents),
        "invoiceName": plan_code.split(".")[0],
        "blobs": {"technical": {"os": {"family": "linux"}}},
    }


def _flavor_offer(
    region: str,
    plan_code: str,
    available: bool = True,
    *,
    name=None,
    disk: int = 50,
):
    return {
        "name": name or plan_code.split(".")[0],
        "region": region,
        "disk": disk,
        "osType": "linux",
        "planCodes": {"hourly": plan_code},
        "available": available,
    }


def test_inventory_server_prices_skip_duplicates_and_unknown_plans(mock_ovh_client):
    catalog_addons = [
        _server_addon("b3-8.consumption", 10_000_000),
        _server_addon("b3-8.consumption.3AZ", 12_000_000),
    ]
    flavors = [
        _flavor_offer("GRA", "b3-8.consumption"),
        _flavor_offer("EU-WEST-PAR", "b3-8.consumption.3AZ"),
        # duplicated listing
        _flavor_offer("GRA", "b3-8.consumption"),
        # no addon in the public catalog
        _flavor_offer("GRA", "h200-1920-eph.consumption"),
    ]
    original = mock_ovh_client.get.side_effect

    def fake_get(path, *args, **kwargs):
        if path == "/cloud/project/test-project/flavor":
            return flavors
        if path == "/order/catalog/public/cloud":
            return {"locale": {"currencyCode": "EUR"}, "addons": catalog_addons}
        return original(path, *args, **kwargs)

    mock_ovh_client.get.side_effect = fake_get
    prices = inventory_server_prices(_ovh_vendor())
    by_region = {}
    for row in prices:
        by_region.setdefault(row["region_id"], []).append(row)

    assert set(by_region) == {"GRA", "EU-WEST-PAR"}
    assert [r["zone_id"] for r in by_region["GRA"]] == ["gra-a"]
    # 50 GB Gen3 local storage at the announced price
    assert by_region["GRA"][0]["price"] == pytest.approx(0.1 + 50 * 0.0001458)
    assert len(by_region["EU-WEST-PAR"]) == 3
    assert all(
        r["price"] == pytest.approx(0.12 + 50 * 0.0001458)
        for r in by_region["EU-WEST-PAR"]
    )


def _patch_servers_api(mock_client, *, flavors, catalog_addons):
    original = mock_client.get.side_effect

    def fake_get(path, *args, **kwargs):
        if path == "/cloud/project/test-project/flavor":
            return flavors
        if path == "/order/catalog/public/cloud":
            return {"locale": {"currencyCode": "EUR"}, "addons": catalog_addons}
        return original(path, *args, **kwargs)

    mock_client.get.side_effect = fake_get


def test_inventory_server_prices_inactive_where_flavor_is_unavailable(
    mock_ovh_client,
):
    _patch_servers_api(
        mock_ovh_client,
        flavors=[
            _flavor_offer("GRA", "t1-45.consumption", available=False),
            # duplicated listing, available
            _flavor_offer("GRA", "t1-45.consumption"),
            _flavor_offer("EU-WEST-PAR", "t1-45.consumption", available=False),
        ],
        catalog_addons=[_server_addon("t1-45.consumption", 70_000_000)],
    )
    prices = inventory_server_prices(_ovh_vendor())
    assert {(row["region_id"], row["status"]) for row in prices} == {
        ("GRA", Status.ACTIVE),
        ("EU-WEST-PAR", Status.INACTIVE),
    }


def _instance_plan(plan_code: str, *, tags, disks):
    return {
        **_server_addon(plan_code, 10_000_000),
        "product": "publiccloud-instance",
        "blobs": {
            "tags": tags,
            "commercial": {"name": plan_code.split(".")[0]},
            "technical": {
                "os": {"family": "linux"},
                "cpu": {"cores": 4},
                "memory": {"size": 16},
                "storage": {"disks": disks},
            },
        },
    }


def test_inventory_servers_status_and_disk_count(mock_ovh_client):
    _patch_servers_api(
        mock_ovh_client,
        flavors=[_flavor_offer("GRA", "t1-45.consumption")],
        catalog_addons=[
            # untagged, but available in the project
            _instance_plan(
                "t1-45.consumption",
                tags=[],
                disks=[
                    {"capacity": 50, "technology": "NVMe"},
                    {"capacity": 2000, "number": 2, "technology": "NVMe Passthrough"},
                ],
            ),
            _instance_plan(
                "bm-s1.consumption",
                tags=["active"],
                disks=[{"capacity": 960, "number": 2, "interface": "NVMe"}],
            ),
            _instance_plan(
                "sp-30.consumption",
                tags=["legacy"],
                disks=[{"capacity": 200, "technology": "SSD"}],
            ),
        ],
    )
    servers = {row["server_id"]: row for row in inventory_servers(_ovh_vendor())}
    assert {k: v["status"] for k, v in servers.items()} == {
        "t1-45": Status.ACTIVE,
        "bm-s1": Status.ACTIVE,
        "sp-30": Status.INACTIVE,
    }
    assert servers["t1-45"]["storage_size"] == 50 + 2 * 2000
    assert servers["bm-s1"]["storage_size"] == 2 * 960
    assert len(servers["bm-s1"]["storages"]) == 2


def test_inventory_databases_skip_end_of_sale_versions(mock_ovh_client):
    _extend_ovh_get(
        mock_ovh_client,
        availability=[
            _pg_offer(version="14", status="END_OF_SALE"),
            _pg_offer(version="15"),
        ],
        capabilities=_pg_capabilities(),
        catalog_addons=[],
    )
    rows = inventory_databases(_ovh_vendor())
    assert rows[0]["engine_versions"] == ["15"]


def test_inventory_databases_without_versions_on_sale_are_inactive(mock_ovh_client):
    _extend_ovh_get(
        mock_ovh_client,
        availability=[
            _pg_offer(version="13", status="END_OF_SALE"),
            _pg_offer(version="14", status="END_OF_SALE"),
        ],
        capabilities=_pg_capabilities(),
        catalog_addons=[],
    )
    rows = inventory_databases(_ovh_vendor())
    assert rows[0]["engine_versions"] == []
    assert rows[0]["status"] == Status.INACTIVE


def test_get_regions_skips_regions_without_compute_or_databases(mock_ovh_client):
    services = {
        "GRA11": ["instance", "volume"],
        # 3AZ regions do not list the volume service
        "EU-WEST-PAR": ["instance", "storage-s3-standard"],
        # storage-only regions, one with managed databases
        "GRA": ["storage", "storage-s3-standard"],
        "RBX-ARCHIVE": ["storage-s3-coldarchive"],
    }
    original = mock_ovh_client.get.side_effect

    def fake_get(path, *args, **kwargs):
        if path == "/cloud/project/test-project/region":
            return list(services)
        prefix = "/cloud/project/test-project/region/"
        if path.startswith(prefix):
            region = path.removeprefix(prefix)
            return {"services": [{"name": name} for name in services[region]]}
        if path.endswith("/database/availability"):
            return [_pg_offer(region="GRA"), _pg_offer(region="EU-WEST-PAR")]
        return original(path, *args, **kwargs)

    mock_ovh_client.get.side_effect = fake_get
    assert _get_regions() == ["GRA11", "EU-WEST-PAR", "GRA"]


def test_inventory_storage_prices_skip_unavailable_storages(mock_ovh_client):
    original = mock_ovh_client.get.side_effect

    volume_types = {
        "EU-WEST-PAR": ["classic-multiattach", "high-speed-gen2-luks"],
        "AP-SOUTH-MUM": ["classic", "classic-luks"],
    }

    def fake_get(path, *args, **kwargs):
        if path == "/order/catalog/public/cloud":
            return {
                "locale": {"currencyCode": "EUR"},
                "addons": [
                    _catalog_addon(f"volume.{storage_id}.consumption{suffix}", 1_000)
                    for storage_id in ["classic", "high-speed-gen2"]
                    for suffix in ["", ".3AZ"]
                ],
            }
        if path.endswith("/volumeType"):
            region = path.split("/")[-2]
            return [{"name": name} for name in volume_types[region]]
        return original(path, *args, **kwargs)

    mock_ovh_client.get.side_effect = fake_get
    vendor = _ovh_vendor(
        regions=[
            _region(
                "EU-WEST-PAR",
                zones=["eu-west-par-a", "eu-west-par-b", "eu-west-par-c"],
            ),
            # no High Speed Gen2
            _region("AP-SOUTH-MUM", zones=["ap-south-mum-a"]),
        ]
    )
    vendor.storages = [
        SimpleNamespace(storage_id="classic"),
        SimpleNamespace(storage_id="high-speed-gen2"),
    ]
    prices = inventory_storage_prices(vendor)
    assert {(row["region_id"], row["storage_id"]) for row in prices} == {
        ("EU-WEST-PAR", "classic"),
        ("EU-WEST-PAR", "high-speed-gen2"),
        ("AP-SOUTH-MUM", "classic"),
    }


def test_inventory_storage_prices_multi_az_counts_only_active_zones(mock_ovh_client):
    original = mock_ovh_client.get.side_effect

    def fake_get(path, *args, **kwargs):
        if path == "/order/catalog/public/cloud":
            return {
                "locale": {"currencyCode": "EUR"},
                "addons": [
                    _catalog_addon("volume.classic.consumption", 1_000),
                    _catalog_addon("volume.classic.consumption.3AZ", 3_000),
                ],
            }
        if path.endswith("/volumeType"):
            return [{"name": "classic"}]
        return original(path, *args, **kwargs)

    mock_ovh_client.get.side_effect = fake_get
    mumbai = _region("AP-SOUTH-MUM", zones=["ap-south-mum-a"])
    # a zone no longer returned by the API
    mumbai.zones.append(
        SimpleNamespace(zone_id="ap-south-mum-b", status=Status.INACTIVE)
    )
    vendor = _ovh_vendor(
        regions=[
            _region(
                "EU-WEST-PAR",
                zones=["eu-west-par-a", "eu-west-par-b", "eu-west-par-c"],
            ),
            mumbai,
        ]
    )
    vendor.storages = [SimpleNamespace(storage_id="classic")]
    prices = {
        row["region_id"]: row["price"] for row in inventory_storage_prices(vendor)
    }
    assert prices["EU-WEST-PAR"] == pytest.approx(3 * prices["AP-SOUTH-MUM"])


def _fake_flavors_and_catalog(mock_client, *, flavors, catalog_addons):
    original = mock_client.get.side_effect

    def fake_get(path, *args, **kwargs):
        if path == "/cloud/project/test-project/flavor":
            return flavors
        if path == "/order/catalog/public/cloud":
            return {"locale": {"currencyCode": "EUR"}, "addons": catalog_addons}
        return original(path, *args, **kwargs)

    mock_client.get.side_effect = fake_get


@pytest.mark.parametrize(
    "local_storage_microcents, local_storage_gb_hour",
    [
        # catalog still lists the addon for free -> announced price
        (0, 0.0001458),
        (20_000, 0.0002),
    ],
)
def test_inventory_server_prices_add_gen3_local_storage(
    mock_ovh_client, local_storage_microcents, local_storage_gb_hour
):
    _fake_flavors_and_catalog(
        mock_ovh_client,
        flavors=[
            _flavor_offer("GRA", "b3-16.consumption", disk=100),
            _flavor_offer("GRA", "b3-16.consumption", name="b3-16-flex", disk=50),
            _flavor_offer("GRA", "b2-7.consumption", disk=50),
        ],
        catalog_addons=[
            _server_addon("b3-16.consumption", 10_230_000),
            _server_addon("b2-7.consumption", 7_090_000),
            _catalog_addon(
                "instance.local-storage-gen3-gb.hour.consumption",
                local_storage_microcents,
            ),
        ],
    )
    prices = {
        row["server_id"]: row["price"] for row in inventory_server_prices(_ovh_vendor())
    }
    assert prices["b3-16"] == pytest.approx(0.1023 + 100 * local_storage_gb_hour)
    assert prices["b3-16-flex"] == pytest.approx(0.1023 + 50 * local_storage_gb_hour)
    # local storage is still included for older generations
    assert prices["b2-7"] == pytest.approx(0.0709)


def test_inventory_server_prices_reject_non_eur_local_storage_fallback(
    mock_ovh_client,
):
    original = mock_ovh_client.get.side_effect

    def fake_get(path, *args, **kwargs):
        if path == "/cloud/project/test-project/flavor":
            return [_flavor_offer("GRA", "b3-8.consumption")]
        if path == "/order/catalog/public/cloud":
            return {
                "locale": {"currencyCode": "GBP"},
                "addons": [
                    _server_addon("b3-8.consumption", 5_120_000),
                    _catalog_addon(
                        "instance.local-storage-gen3-gb.hour.consumption", 0
                    ),
                ],
            }
        return original(path, *args, **kwargs)

    mock_ovh_client.get.side_effect = fake_get
    with pytest.raises(ValueError, match="GBP"):
        inventory_server_prices(_ovh_vendor())


def test_inventory_server_prices_map_flex_flavors(mock_ovh_client):
    _fake_flavors_and_catalog(
        mock_ovh_client,
        flavors=[
            _flavor_offer("GRA", "b3-8.consumption", disk=50),
            # same disk as the classic flavor -> duplicate of b3-8
            _flavor_offer("GRA", "b3-8.consumption", name="b3-8-flex", disk=50),
            _flavor_offer("GRA", "b3-16.consumption", disk=100),
            _flavor_offer("GRA", "b3-16.consumption", name="b3-16-flex", disk=50),
            _flavor_offer(
                "EU-WEST-PAR",
                "b3-16.consumption.3AZ",
                name="b3-16-flex",
                disk=50,
            ),
        ],
        catalog_addons=[
            _server_addon("b3-8.consumption", 5_120_000),
            _server_addon("b3-16.consumption", 10_230_000),
            _server_addon("b3-16.consumption.3AZ", 12_000_000),
        ],
    )
    prices = inventory_server_prices(_ovh_vendor())
    assert sorted({(r["region_id"], r["server_id"]) for r in prices}) == [
        ("EU-WEST-PAR", "b3-16-flex"),
        ("GRA", "b3-16"),
        ("GRA", "b3-16-flex"),
        ("GRA", "b3-8"),
    ]
    assert len(prices) == 6
    assert all(
        r["price"] == pytest.approx(0.12 + 50 * 0.0001458)
        for r in prices
        if r["region_id"] == "EU-WEST-PAR"
    )


def test_inventory_ipv4_prices_hourly(mock_ovh_client):
    vendor = _ovh_vendor(
        regions=[
            _region(
                "EU-WEST-PAR",
                zones=["eu-west-par-a", "eu-west-par-b", "eu-west-par-c"],
            ),
            _region("AP-SOUTH-MUM", zones=["ap-south-mum-a"]),
        ]
    )
    prices = inventory_ipv4_prices(vendor)
    assert {row["region_id"] for row in prices} == {"EU-WEST-PAR", "AP-SOUTH-MUM"}
    assert all(row["unit"] == PriceUnit.HOUR for row in prices)
    assert all(row["price"] == pytest.approx(0.0027) for row in prices)


def _instance_addon(server_id: str, disk: dict):
    return {
        **_server_addon(f"{server_id}.consumption", 1_000_000),
        "product": "publiccloud-instance",
        "blobs": {
            "commercial": {"name": server_id, "brickSubtype": "general-purpose"},
            "technical": {
                "os": {"family": "linux"},
                "cpu": {"cores": 4},
                "memory": {"size": 16},
                "storage": {"disks": [disk]},
            },
            "tags": ["active"],
        },
    }


def test_inventory_servers_gen3_ipv4_and_flex_variants(mock_ovh_client):
    _fake_flavors_and_catalog(
        mock_ovh_client,
        flavors=[
            _flavor_offer("GRA", "b3-8.consumption", disk=50),
            _flavor_offer("GRA", "b3-8.consumption", name="b3-8-flex", disk=50),
            _flavor_offer("GRA", "b3-16.consumption", disk=100),
            _flavor_offer("GRA", "b3-16.consumption", name="b3-16-flex", disk=50),
            _flavor_offer("GRA", "b2-15.consumption", disk=100),
            _flavor_offer("GRA", "b2-15.consumption", name="b2-15-flex", disk=50),
        ],
        catalog_addons=[
            _instance_addon("b3-8", {"capacity": 50, "technology": "NVMe"}),
            _instance_addon("b3-16", {"capacity": 100, "technology": "NVMe"}),
            _instance_addon(
                "b2-15", {"capacity": 100, "technology": "SSD", "iops": 4000}
            ),
        ],
    )
    servers = {s["server_id"]: s for s in inventory_servers(_ovh_vendor())}
    # the catalog IOPS belong to the classic disk, not to the smaller flex disk
    assert servers["b2-15"]["storage_read_iops_max"] == 4000
    assert servers["b2-15-flex"]["storage_read_iops_max"] is None
    # b3-8-flex has the same disk as b3-8, so it's skipped
    assert set(servers) == {"b3-8", "b3-16", "b3-16-flex", "b2-15", "b2-15-flex"}

    # IPv4 is billed separately on every instance range
    assert all(s["ipv4"] == 0 for s in servers.values())

    flex = servers["b3-16-flex"]
    assert flex["api_reference"] == "b3-16-flex"
    assert flex["display_name"] == "b3-16-flex"
    assert flex["storage_size"] == 50
    assert [(d.size, d.storage_type) for d in flex["storages"]] == [
        (50, StorageType.NVME_SSD)
    ]
    assert flex["description"] == "General Purpose (4 vCPUs, 16 GiB RAM, 50 GB NVMe)"
    assert flex["series"] == "b3"
    assert flex["compatible_storage_ids"] == [
        "classic",
        "high-speed",
        "high-speed-gen2",
    ]
    assert servers["b3-16"]["storage_size"] == 100
    assert servers["b2-15-flex"]["storages"][0].storage_type == StorageType.SSD


def test_inventory_regions_status_from_region_retirement_rules():
    from datetime import date
    from re import compile as recompile

    rules = ((recompile(r"EU-WEST-PAR"), date(2000, 1, 1)),)
    with patch("sc_crawler.vendors._ovh._OVH_REGION_RETIREMENT_RULES", rules):
        result = inventory_regions(Mock(vendor_id="ovh"))
    assert {item["region_id"]: item["status"] for item in result} == {
        "EU-WEST-PAR": Status.RETIRED,
        "AP-SOUTH-MUM": Status.ACTIVE,
    }


@pytest.fixture
def region_per_status_vendor(mock_ovh_client):
    """One region for each status, all with active zones, and still listed in the API."""
    region_ids = [status.name for status in Status]

    def fake_get(path, *args, **kwargs):
        if path == "/cloud/project":
            return ["test-project"]
        if path.endswith("/region"):
            return region_ids
        if path.endswith("/volumeType"):
            return [{"name": "classic"}]
        if "/region/" in path:
            return {
                "datacenterLocation": "PAR",
                "services": [{"name": "instance"}, {"name": "volume"}],
                "availabilityZones": [],
            }
        if path.endswith("/flavor"):
            return [_flavor_offer(region, "b2-7.consumption") for region in region_ids]
        if path.endswith("/database/availability"):
            return [_pg_offer(region=region) for region in region_ids]
        if path == "/order/catalog/public/cloud":
            storage_plan = "databases.postgresql-production-additionnal-storage-gb"
            return {
                "locale": {"currencyCode": "EUR"},
                "addons": [
                    _server_addon("b2-7.consumption", 7_090_000),
                    _catalog_addon("volume.classic.consumption", 1_000),
                    _catalog_addon(
                        "databases.postgresql-production-b3-8.hour.consumption",
                        10_000_000,
                    ),
                    _catalog_addon(f"{storage_plan}.hour.consumption", 60_000),
                ],
            }
        raise RuntimeError(f"Unmocked OVH API call: {path}")

    mock_ovh_client.get.side_effect = fake_get
    vendor = _ovh_vendor(
        regions=[
            _region(status.name, zones=[f"{status.name.lower()}-a"], status=status)
            for status in Status
        ]
    )
    vendor.storages = [SimpleNamespace(storage_id="classic")]
    return vendor


@pytest.mark.parametrize(
    "inventory",
    [
        inventory_zones,
        inventory_server_prices,
        inventory_storage_prices,
        inventory_traffic_prices,
        inventory_ipv4_prices,
        inventory_database_prices,
        inventory_database_storage_prices,
    ],
)
def test_zones_and_prices_only_in_orderable_regions(
    region_per_status_vendor, inventory
):
    items = inventory(region_per_status_vendor)
    assert {item["region_id"] for item in items} == {
        "ACTIVE",
        "PLANNED_FOR_RETIREMENT",
    }


def test_inventory_zones_ids(mock_ovh_client):
    vendor = _ovh_vendor(
        regions=[_region("EU-WEST-PAR", zones=[]), _region("AP-SOUTH-MUM", zones=[])]
    )
    assert [(row["region_id"], row["zone_id"]) for row in inventory_zones(vendor)] == [
        ("EU-WEST-PAR", "eu-west-par-a"),
        ("EU-WEST-PAR", "eu-west-par-b"),
        ("EU-WEST-PAR", "eu-west-par-c"),
        ("AP-SOUTH-MUM", "ap-south-mum-a"),
    ]


def test_inventory_server_prices_only_in_orderable_zones(mock_ovh_client):
    _patch_servers_api(
        mock_ovh_client,
        flavors=[_flavor_offer("GRA", "b2-7.consumption")],
        catalog_addons=[_server_addon("b2-7.consumption", 7_090_000)],
    )
    region = _region("GRA", zones=[])
    region.zones = [
        SimpleNamespace(zone_id=status.name, status=status) for status in Status
    ]
    prices = inventory_server_prices(_ovh_vendor(regions=[region]))
    assert {row["zone_id"] for row in prices} == {"ACTIVE", "PLANNED_FOR_RETIREMENT"}


def test_inventory_database_prices_multi_az_counts_retiring_zones(mock_ovh_client):
    _extend_ovh_get(
        mock_ovh_client,
        availability=[_pg_offer(region="EU-WEST-PAR")],
        capabilities=_pg_capabilities(),
        catalog_addons=[
            _catalog_addon(
                "databases.postgresql-production-b3-8.hour.consumption.3az",
                12_000_000,
            )
        ],
    )
    region = _region("EU-WEST-PAR", zones=["eu-west-par-a", "eu-west-par-b"])
    for zone in region.zones:
        zone.status = Status.PLANNED_FOR_RETIREMENT
    prices = inventory_database_prices(_ovh_vendor(regions=[region]))
    assert [row["ha"] for row in prices] == [DatabaseHaLevel.MULTI_ZONE]
