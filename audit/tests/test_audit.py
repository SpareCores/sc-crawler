from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sc_crawler_audit.compare import compare_vendor
from sc_crawler_audit.export import Ours, sku_keys
from sc_crawler_audit.fetch import import_page
from sc_crawler_audit.parsers import (
    _aws_network,
    _aws_storage,
    _oci_usd_prices,
    oci_estimator_shapes,
)
from sc_crawler_audit.schema import DbSpec, Extraction, SourcePage, VendorSources
from sc_crawler_audit.sources import extracted_dir, is_allowed, page_slug, pages_dir


def _server(server_id, vcpus, memory_mib, status="ACTIVE", **kwargs):
    return {
        "server_id": server_id,
        "name": server_id,
        "api_reference": server_id,
        "display_name": server_id,
        "family": None,
        "series": None,
        "status": status,
        "vcpus": vcpus,
        "cpu_manufacturer": None,
        "cpu_family": None,
        "cpu_model": None,
        "cpu_speed": None,
        "cpu_allocation": None,
        "memory_amount": memory_mib,
        "accelerator_count": 0,
        "accelerator_model": None,
        "accelerator_memory_total": 0,
        "storage_size": 40,
        "storage_type": "NVME_SSD",
        "network_speed_baseline": None,
        "network_speed_max": None,
        "compatible_storage_ids": ["block"],
        **kwargs,
    }


def _price(server_id, region_id, price, allocation="ONDEMAND", currency="EUR"):
    return {
        "server_id": server_id,
        "region_id": region_id,
        "zone_id": region_id,
        "operating_system": "Linux",
        "allocation": allocation,
        "unit": "HOUR",
        "price": price,
        "currency": currency,
    }


def _region(region_id, name, status="ACTIVE"):
    return {
        "region_id": region_id,
        "name": name,
        "api_reference": region_id,
        "display_name": name,
        "aliases": [],
        "status": status,
    }


def _ours(extra_regions=()):
    return Ours(
        vendor="hcloud",
        servers=[
            _server("cx23", 2, 4096),
            _server("cx33", 4, 8000),  # memory stored as GB * 1000
            _server("cx99", 8, 16384),  # not listed by the vendor
            _server("ccx13", 2, 8192),  # outside the page's `covers`
            _server("cpx11", 2, 2048, status="INACTIVE"),
        ],
        server_prices=[
            _price("cx23", "fsn1", 0.0096),
            _price("cx33", "fsn1", 0.0200),
            _price("cx23", "ash", 0.0110),
        ],
        databases=[],
        database_prices=[],
        regions=[
            _region("fsn1", "Falkenstein"),
            _region("ash", "Ashburn", status="INACTIVE"),
            *extra_regions,
        ],
        zones=[],
    )


def _vendor(complete=True):
    page = SourcePage(
        id="cost-optimized",
        url="https://www.hetzner.com/cloud/cost-optimized/",
        kinds=["server_specs", "server_prices"],
        covers="^cx\\d",
        complete=complete,
        currency="EUR",
    )
    return VendorSources(allowed_domains=["hetzner.com"], pages=[page])


def _write_extraction(out_dir, **rows):
    extraction = Extraction(
        vendor="hcloud",
        page_id="cost-optimized",
        extracted_at=datetime.now(UTC),
        extracted_by="test",
        **rows,
    )
    target = extracted_dir(out_dir, "hcloud")
    target.mkdir(parents=True)
    (target / f"{page_slug('cost-optimized')}.json").write_text(
        extraction.model_dump_json()
    )


SPECS = [
    {"sku": "CX23", "vcpus": 2, "memory_gib": 4, "evidence_quote": "CX23 2 vCPU 4 GB"},
    {"sku": "CX33", "vcpus": 4, "memory_gib": 8, "evidence_quote": "CX33 4 vCPU 8 GB"},
]


def _by(findings, type_, field=None):
    return [
        f for f in findings if f.type == type_ and (field is None or f.field == field)
    ]


def test_sku_keys_strip_vendor_prefixes():
    assert "d4sv5" in sku_keys("azure", "Standard_D4s_v5")
    assert "g7xlarge" in sku_keys("alicloud", "ecs.g7.xlarge")
    assert sku_keys("aws", "m5.large") == {"m5large"}


def test_memory_unit_mismatch(tmp_path):
    _write_extraction(tmp_path, servers=SPECS)
    findings, _ = compare_vendor("hcloud", _vendor(), _ours(), tmp_path)
    memory = _by(findings, "SPEC_MISMATCH", "memory_gib")
    assert [f.our_id for f in memory] == ["cx33"]
    assert memory[0].severity == "high"
    assert round(memory[0].diff_pct, 2) == -2.34


def test_not_at_vendor_only_for_complete_pages_and_covered_skus(tmp_path):
    _write_extraction(tmp_path, servers=SPECS)
    findings, _ = compare_vendor("hcloud", _vendor(complete=True), _ours(), tmp_path)
    assert [f.our_id for f in _by(findings, "NOT_AT_VENDOR")] == ["cx99"]

    other = tmp_path / "incomplete"
    _write_extraction(other, servers=SPECS)
    findings, _ = compare_vendor("hcloud", _vendor(complete=False), _ours(), other)
    assert not _by(findings, "NOT_AT_VENDOR")


def test_missing_in_db_and_status(tmp_path):
    specs = SPECS + [
        {"sku": "CX53", "vcpus": 16, "memory_gib": 32, "evidence_quote": "CX53"},
        {"sku": "CPX11", "vcpus": 2, "memory_gib": 2, "evidence_quote": "CPX11"},
    ]
    _write_extraction(tmp_path, servers=specs)
    findings, _ = compare_vendor("hcloud", _vendor(), _ours(), tmp_path)
    assert [f.sku for f in _by(findings, "MISSING_IN_DB")] == ["CX53"]
    assert [f.our_id for f in _by(findings, "STATUS_MISMATCH")] == ["cpx11"]


def test_region_status_from_the_vendor_page(tmp_path):
    regions = [
        # closing, without a date: ours is ACTIVE
        {"region": "fsn1", "name": "Falkenstein", "status": "retiring",
         "evidence_quote": "Falkenstein Closing Down"},
        # closed with a date: ours is INACTIVE
        {"region": "ash", "name": "Ashburn", "status": "retired",
         "retirement_date": "2026-07-14", "evidence_quote": "Ashburn closed"},
        # retiring at the vendor, already retired in our data: fine
        {"region": "hel1", "name": "Helsinki", "status": "retiring",
         "evidence_quote": "Helsinki closing"},
        # closed at the vendor, archived on purpose in our data: fine
        {"region": "sin", "name": "Singapore", "status": "retired",
         "retirement_date": "2026-07-14", "evidence_quote": "Singapore closed"},
        # no status stated: no finding
        {"region": "nbg1", "name": "Nuremberg", "evidence_quote": "Nuremberg"},
    ]  # fmt: skip
    _write_extraction(tmp_path, regions=regions)
    ours = _ours(
        extra_regions=[
            _region("hel1", "Helsinki", status="RETIRED"),
            _region("sin", "Singapore", status="ARCHIVED"),
            _region("nbg1", "Nuremberg"),
        ]
    )
    findings, _ = compare_vendor("hcloud", _vendor(), ours, tmp_path)
    # all regions are matched with ours, so their status is really compared
    missing = {f.region for f in _by(findings, "MISSING_IN_DB")}
    assert not missing & {"fsn1", "ash", "hel1", "sin", "nbg1"}
    status = {f.region: f for f in _by(findings, "STATUS_MISMATCH", "status")}
    assert sorted(status) == ["ash", "fsn1"]
    assert status["fsn1"].ours == "ACTIVE"
    assert status["fsn1"].theirs == "retiring, retirement date: not stated"
    assert "No retirement date stated" in status["fsn1"].note
    assert status["ash"].ours == "INACTIVE"
    assert status["ash"].theirs == "retired, retirement date: 2026-07-14"
    assert "_<VENDOR>_REGION_RETIREMENT_RULES" in status["ash"].note


def test_prices_monthly_conversion_tolerance_and_inactive_regions(tmp_path):
    prices = [
        # 7.008 / 730 = 0.0096 -> matches
        {"sku": "CX23", "region": "fsn1", "price": 7.008, "unit": "month",
         "currency": "EUR", "evidence_quote": "€ 7.008 per month"},
        # 10% cheaper than ours
        {"sku": "CX33", "region": "fsn1", "price": 0.018, "unit": "hour",
         "currency": "EUR", "evidence_quote": "€ 0.018 per hour"},
        # region inactive in our data: skipped
        {"sku": "CX23", "region": "ash", "price": 1, "unit": "hour",
         "currency": "EUR", "evidence_quote": "ash"},
    ]  # fmt: skip
    _write_extraction(tmp_path, servers=SPECS, server_prices=prices)
    findings, stats = compare_vendor("hcloud", _vendor(), _ours(), tmp_path)
    mismatches = _by(findings, "PRICE_MISMATCH")
    assert [(f.our_id, f.severity) for f in mismatches] == [("cx33", "high")]
    assert stats["skipped_inactive_region"] == 1


@pytest.mark.parametrize(
    ("status", "compared"),
    [("PLANNED_FOR_RETIREMENT", True), ("RETIRED", False), ("ARCHIVED", False)],
)
def test_prices_are_compared_in_retiring_regions(tmp_path, status, compared):
    prices = [
        {"sku": "CX33", "region": "fsn1", "price": 0.018, "unit": "hour",
         "currency": "EUR", "evidence_quote": "€ 0.018 per hour"},
    ]  # fmt: skip
    _write_extraction(tmp_path, servers=SPECS, server_prices=prices)
    ours = _ours()
    ours.regions[0]["status"] = status
    findings, _ = compare_vendor("hcloud", _vendor(), ours, tmp_path)
    assert bool(_by(findings, "PRICE_MISMATCH")) == compared


def test_spec_signature_matching(tmp_path):
    specs = [
        {"sku": "Shared 2 vCPU", "vcpus": 2, "memory_gib": 4, "storage_gb": 40,
         "evidence_quote": "2 vCPU 4 GB 40 GB"},
    ]  # fmt: skip
    prices = [
        {"sku": "Shared 2 vCPU", "region": "fsn1", "price": 0.0096, "unit": "hour",
         "currency": "EUR", "evidence_quote": "€ 0.0096"},
    ]  # fmt: skip
    _write_extraction(tmp_path, servers=specs, server_prices=prices)
    findings, stats = compare_vendor(
        "hcloud", _vendor(complete=False), _ours(), tmp_path
    )
    assert not _by(findings, "MISSING_IN_DB")
    assert not _by(findings, "PRICE_MISMATCH")
    assert stats["server_prices"] == 1


def test_aws_parsers():
    assert _aws_storage("EBS only") == (0, None)
    assert _aws_storage("4 X 940 GB NVMe SSD") == (3760, "nvme ssd")
    assert _aws_storage("2 x 1900 NVMe SSD") == (3800, "nvme ssd")
    assert _aws_storage("8 x 3840 GB SSD") == (30720, "ssd")
    assert _aws_storage("1 x 2000 HDD") == (2000, "hdd")
    assert _aws_network("Up to 12.5 Gigabit") == 12.5
    assert _aws_network("100 Gigabit") == 100
    assert _aws_network("Low to Moderate") is None


def test_oci_cost_estimator_parser():
    def product(kind, part, qty, minimum=None, maximum=None):
        return {
            "type": {"value": kind},
            "partNumber": part,
            "qty": qty,
            "min": minimum,
            "max": maximum,
        }

    def shape(name, products, **kwargs):
        return {"name": name, "status": "ACTIVE", "products": products, **kwargs}

    shapes = {
        "buildId": {"buildNumber": "1"},
        "items": [
            shape("VM.Standard2.4", [product("ocpu", "X7", 4)], bundleMemoryQty=60),
            shape(
                "VM.DenseIO2.8",
                [product("ocpu", "X7D", 8)],
                bundleMemoryQty=120,
                localDisk="6.4 TB NVMe SSD and Block Storage",
            ),
            shape(
                "BM.DenseIO.E5.128",
                [
                    product("ocpu", "E5O", 128),
                    product("memory", "E5M", 1536),
                    product("disk", "E5D", 81.6),
                ],
                bundleMemoryQty=1536,
            ),
            shape(
                "BM.GPU.GB200.4 (NVL72)",
                [product("ocpu", "GB200", 128)],
                bundleMemoryQty=960,
                gpuQty=4,
                gpuMemoryQty=756,
            ),
            shape("BM.Standard.A1.160", [product("ocpu", "A1O", 160)]),
            shape(
                "VM.Standard.E5.Flex",
                [
                    product("ocpu", "E5O", 0, 1, 94),
                    product("memory", "E5M", 0, 1, 1049),
                ],
            ),
            shape(
                "VM.DenseIO.E5.Flex",
                [
                    product("ocpu", "E5O", 8, 8, 48),
                    product("memory", "E5M", 96, 96, 576),
                    product("disk", "E5D", 6.8, 6.8, 40.8),
                ],
            ),
            shape(
                "PostgreSQL.VM.Standard.E5.Flex.2.32GB",
                [product("ocpu", "E5O", 2), product("memory", "E5M", 32)],
                bundleMemoryQty=32,
            ),
            shape(
                "PostgreSQL.VM.Standard.E5.Flex",
                [
                    product("ocpu", "E5O", 0, 1, 64),
                    product("memory", "E5M", 0, 16, 1024),
                ],
            ),
            # container, dedicated host and inactive shapes are skipped
            shape("CI.Standard.E4.Flex", [product("ocpu", "E5O", 0, 1, 64)]),
            shape("DVH.Standard2.52", [product("ocpu", "X7", 52)]),
            {
                **shape("VM.Standard1.1", [product("ocpu", "X7", 1)]),
                "status": "RETIRED",
            },
            # unknown part
            shape("VM.Standard9.1", [product("ocpu", "X99", 1)]),
        ],
    }
    products = {
        "items": [
            {
                "partNumber": part,
                "currencyCodeLocalizations": [
                    {
                        "currencyCode": "EUR",
                        "prices": [{"model": "PAY_AS_YOU_GO", "value": 9}],
                    },
                    {"currencyCode": "USD", "prices": prices},
                ],
            }
            for part, prices in {
                "X7": [{"model": "PAY_AS_YOU_GO", "value": 0.0638}],
                "X7D": [{"model": "PAY_AS_YOU_GO", "value": 0.1275}],
                "E5O": [{"model": "PAY_AS_YOU_GO", "value": 0.03}],
                "E5M": [{"model": "PAY_AS_YOU_GO", "value": 0.002}],
                "E5D": [{"model": "PAY_AS_YOU_GO", "value": 0.0612}],
                "GB200": [{"model": "PAY_AS_YOU_GO", "value": 16}],
                # free tier first, then the paid rate
                "A1O": [
                    {"model": "PAY_AS_YOU_GO", "value": 0.01, "rangeMin": 3000},
                    {"model": "PAY_AS_YOU_GO", "value": 0, "rangeMin": 0},
                ],
                "B99060": [{"model": "PAY_AS_YOU_GO", "value": 0.098}],
            }.items()
        ]
    }
    page = SourcePage(
        id="estimator", url="https://x/shapes.json", kinds=["server_prices"]
    )
    extraction = oci_estimator_shapes(shapes, _oci_usd_prices(products), page, "oci")

    servers = {s.sku: s for s in extraction.servers}
    prices = {p.sku: p.price for p in extraction.server_prices}
    assert (
        set(servers)
        == set(prices)
        == {
            "VM.Standard2.4",
            "VM.DenseIO2.8",
            "BM.DenseIO.E5.128",
            "BM.GPU.GB200.4",
            "BM.Standard.A1.160",
        }
    )
    assert (servers["VM.Standard2.4"].vcpus, servers["VM.Standard2.4"].memory_gib) == (
        8,
        60,
    )
    assert prices["VM.Standard2.4"] == pytest.approx(4 * 0.0638)
    # bundled local disk from the description, so not matched to a diskless SKU
    assert servers["VM.DenseIO2.8"].storage_gb == 6400
    assert servers["BM.DenseIO.E5.128"].storage_gb == 81600
    assert prices["BM.DenseIO.E5.128"] == pytest.approx(
        128 * 0.03 + 1536 * 0.002 + 81.6 * 0.0612
    )
    # per GPU price, one vCPU per OCPU on Grace and A1
    assert prices["BM.GPU.GB200.4"] == 4 * 16
    assert servers["BM.GPU.GB200.4"].vcpus == 128
    assert servers["BM.Standard.A1.160"].vcpus == 160
    assert prices["BM.Standard.A1.160"] == pytest.approx(160 * 0.01)

    rates = {
        (r.target, r.sku_prefix, r.component): r.price
        for r in extraction.component_rates
    }
    assert rates == {
        ("server", "VM.Standard.E5.Flex.", "vcpu"): pytest.approx(0.015),
        ("server", "VM.Standard.E5.Flex.", "memory_gib"): 0.002,
        ("server", "VM.DenseIO.E5.Flex.", "vcpu"): pytest.approx(0.015),
        ("server", "VM.DenseIO.E5.Flex.", "memory_gib"): 0.002,
        ("server", "VM.DenseIO.E5.Flex.", "local_ssd_gib"): pytest.approx(0.0000612),
        # the PostgreSQL fee per OCPU is added to the compute shape
        ("database", "PostgreSQL.VM.Standard.E5.Flex.", "vcpu"): pytest.approx(0.064),
        ("database", "PostgreSQL.VM.Standard.E5.Flex.", "memory_gib"): 0.002,
    }
    (db_spec,) = extraction.db_specs
    assert (db_spec.sku, db_spec.vcpus, db_spec.memory_gib) == (
        "PostgreSQL.VM.Standard.E5.Flex.2.32GB",
        4,
        32,
    )
    assert [
        (p.ha_level, p.ha_strategy, p.nodes, round(p.price, 4))
        for p in extraction.db_prices
    ] == [
        (None, "none", 1, 0.32),
        ("single_zone", "readable_cluster", 2, 0.64),
        ("multi_zone", "readable_cluster", 2, 0.64),
    ]


def test_import_page_keeps_json_feeds(tmp_path):
    source = tmp_path / "shapes.json"
    source.write_text('{"items": []}')
    page = SourcePage(
        id="feed", url="https://x/data/shapes.json", kinds=["server_specs"]
    )
    result = import_page("oci", page, source, tmp_path / "out")
    assert result.manual and result.content_type == "application/json"
    assert not result.js_suspect and not result.no_tables
    pages = pages_dir(tmp_path / "out", "oci")
    assert (pages / "feed.json").read_text() == '{"items": []}'
    assert not (pages / "feed.md").exists()


def test_import_page_rejects_invalid_json_feeds(tmp_path):
    source = tmp_path / "shapes.json"
    source.write_text("<html>Access Denied</html>")
    page = SourcePage(
        id="feed", url="https://x/data/shapes.json", kinds=["server_specs"]
    )
    with pytest.raises(ValueError, match=r"shapes\.json is not valid JSON: "):
        import_page("oci", page, source, tmp_path / "out")
    # nothing is stored as parser input
    assert not pages_dir(tmp_path / "out", "oci").exists()
    # non-JSON pages are imported as before
    html = SourcePage(id="page", url="https://x/pricing/", kinds=["db_features"])
    assert (
        import_page("oci", html, source, tmp_path / "out").content_type == "text/html"
    )


def test_is_allowed():
    domains = ["hetzner.com"]
    assert is_allowed("https://www.hetzner.com/cloud/", domains)
    assert is_allowed("https://docs.hetzner.com/cloud/", domains)
    assert not is_allowed("http://www.hetzner.com/cloud/", domains)
    assert not is_allowed("https://hetzner.com.example.org/", domains)
    assert not is_allowed("https://nothetzner.com/", domains)


def test_retired_series_flags_active_family_members(tmp_path):
    ours = Ours(
        vendor="azure",
        servers=[
            _server("Standard_NC6s_v3", 6, 114688, family="NCSv3"),
            _server("Standard_D2s_v5", 2, 8192, family="Dsv5"),
        ],
        server_prices=[],
        databases=[],
        database_prices=[],
        regions=[],
        zones=[],
    )
    page = SourcePage(
        id="retired",
        url="https://learn.microsoft.com/en-us/azure/virtual-machines/sizes/lifecycle/retired-sizes-list",
        kinds=["lifecycle"],
    )
    vendor = VendorSources(allowed_domains=["learn.microsoft.com"], pages=[page])
    extraction = Extraction(
        vendor="azure",
        page_id="retired",
        extracted_at=datetime.now(UTC),
        extracted_by="test",
        servers=[
            {"sku": "NCsv3-series", "status": "retired", "evidence_quote": "NCsv3"},
            {"sku": "Av1-series", "status": "retired", "evidence_quote": "Av1"},
        ],
    )
    target = extracted_dir(tmp_path, "azure")
    target.mkdir(parents=True)
    (target / "retired.json").write_text(extraction.model_dump_json())
    findings, _ = compare_vendor("azure", vendor, ours, tmp_path)
    assert [(f.type, f.our_id) for f in findings] == [
        ("STATUS_MISMATCH", "Standard_NC6s_v3")
    ]


def test_retired_plans_expect_retired_status(tmp_path):
    ours = _ours()
    ours.servers.append(_server("cx11", 1, 2048, status="INACTIVE"))
    ours.__post_init__()
    page = SourcePage(
        id="deprecated-plans",
        url="https://docs.hetzner.com/cloud/servers/deprecated-plans/",
        kinds=["lifecycle"],
    )
    vendor = VendorSources(allowed_domains=["hetzner.com"], pages=[page])
    extraction = Extraction(
        vendor="hcloud",
        page_id="deprecated-plans",
        extracted_at=datetime.now(UTC),
        extracted_by="test",
        servers=[
            {"sku": "CX11", "status": "retired", "evidence_quote": "CX11"},
            {"sku": "CX23", "status": "retiring", "evidence_quote": "CX23"},
        ],
    )
    target = extracted_dir(tmp_path, "hcloud")
    target.mkdir(parents=True)
    (target / "deprecated-plans.json").write_text(extraction.model_dump_json())
    findings, _ = compare_vendor("hcloud", vendor, ours, tmp_path)
    assert sorted((f.our_id, f.ours, f.severity) for f in findings) == [
        ("cx11", "INACTIVE", "low"),
        ("cx23", "ACTIVE", "medium"),
    ]


def test_source_conflict_when_another_page_agrees(tmp_path):
    vendor = VendorSources(
        allowed_domains=["hetzner.com"],
        pages=[
            SourcePage(
                id="docs", url="https://docs.hetzner.com/a", kinds=["server_specs"]
            ),
            SourcePage(
                id="feed", url="https://www.hetzner.com/b", kinds=["server_specs"]
            ),
        ],
    )
    target = extracted_dir(tmp_path, "hcloud")
    target.mkdir(parents=True)
    for page_id, vcpus in [("docs", 2), ("feed", 4)]:
        extraction = Extraction(
            vendor="hcloud",
            page_id=page_id,
            extracted_at=datetime.now(UTC),
            extracted_by="test",
            servers=[{"sku": "cx23", "vcpus": vcpus, "evidence_quote": "cx23"}],
        )
        (target / f"{page_id}.json").write_text(extraction.model_dump_json())
    findings, _ = compare_vendor("hcloud", vendor, _ours(), tmp_path)
    assert [(f.type, f.page_id, f.severity) for f in findings] == [
        ("SOURCE_CONFLICT", "feed", "low")
    ]


def test_secondary_source_mismatch_is_low_until_confirmed(tmp_path):
    feed = SourcePage(
        id="feed",
        url="https://www.hetzner.com/feed.json",
        kinds=["server_specs"],
        spec_authority=False,
    )
    docs = SourcePage(
        id="docs", url="https://docs.hetzner.com/a", kinds=["server_specs"]
    )
    target = extracted_dir(tmp_path, "hcloud")
    target.mkdir(parents=True)

    def write(page_id, vcpus):
        extraction = Extraction(
            vendor="hcloud",
            page_id=page_id,
            extracted_at=datetime.now(UTC),
            extracted_by="test",
            servers=[{"sku": "cx23", "vcpus": vcpus, "evidence_quote": "cx23"}],
        )
        (target / f"{page_id}.json").write_text(extraction.model_dump_json())

    # only the feed disagrees, no authoritative page: low, unconfirmed
    write("feed", 4)
    vendor = VendorSources(allowed_domains=["hetzner.com"], pages=[feed, docs])
    findings, _ = compare_vendor("hcloud", vendor, _ours(), tmp_path)
    assert [(f.type, f.severity) for f in findings] == [("SPEC_MISMATCH", "low")]
    assert "secondary source" in findings[0].note

    # the docs page confirms the vendor value: a real mismatch, found on both pages
    write("docs", 4)
    findings, _ = compare_vendor("hcloud", vendor, _ours(), tmp_path)
    assert [(f.type, f.severity) for f in findings] == [("SPEC_MISMATCH", "high")]
    assert {findings[0].page_id, *findings[0].also_on_pages} == {"docs", "feed"}


def test_iter_pages_ids_match_fetch_order(tmp_path):
    """A page linked from two parents gets the id of its first (breadth-first) parent."""
    import json

    from sc_crawler_audit.sources import discovered_path, iter_pages, pages_dir

    base = "https://learn.microsoft.com/sizes/"
    vendor = VendorSources(
        allowed_domains=["learn.microsoft.com"],
        pages=[
            SourcePage(
                id="sizes",
                url=base + "overview",
                kinds=["server_specs"],
                follow={
                    "pattern": "sizes/",
                    "kinds": ["server_specs"],
                    "recursive": True,
                },
            )
        ],
    )
    pages_dir(tmp_path, "azure").mkdir(parents=True)
    discovered_path(tmp_path, "azure").write_text(
        json.dumps(
            {
                "sizes": [base + "d-family", base + "dpdsv6-series"],
                "sizes/d-family": [base + "dpsv6-series", base + "dpdsv6-series"],
                "sizes/dpdsv6-series": [],
            }
        )
    )
    ids = {p.url: p.id for p in iter_pages(vendor.model_copy(), "azure", tmp_path)}
    assert ids[base + "dpdsv6-series"] == "sizes/dpdsv6-series"
    assert ids[base + "dpsv6-series"] == "sizes/d-family/dpsv6-series"


def test_triage_matching_pins_and_stale():
    from sc_crawler_audit.compare import Finding
    from sc_crawler_audit.triage import TriageEntry, apply_triage, load_triage

    def finding(our_id, ours, theirs):
        return Finding(
            vendor="gcp", type="SPEC_MISMATCH", severity="high", page_id="docs",
            url="https://cloud.google.com/x", independent=True, sku=our_id,
            our_id=our_id, field="memory_gib", ours=ours, theirs=theirs,
        )  # fmt: skip

    entries = [
        # pinned: applies only while both values are unchanged
        TriageEntry(
            vendor="gcp", type="SPEC_MISMATCH", field="memory_gib",
            match="db-f1-micro", ours="0.6", theirs="0.614",
            verdict="false_positive", note="GB vs GiB",
        ),
        TriageEntry(vendor="gcp", match="e2-.*", verdict="confirmed", note="bug"),
        TriageEntry(vendor="gcp", match="n9-.*", verdict="to_verify", note="gone"),
        TriageEntry(vendor="aws", match=".*", verdict="expected", note="other vendor"),
    ]  # fmt: skip
    findings = [
        finding("db-f1-micro", 0.6, 0.614),
        finding("db-g1-small", 1.7, 1.8),
        finding("e2-micro", 1.0, 2.0),
    ]
    findings, stale = apply_triage(findings, entries, vendors=["gcp"])
    assert [f.verdict for f in findings] == ["false_positive", None, "confirmed"]
    # only entries of compared vendors can be stale
    assert [e.match for e in stale] == ["n9-.*"]

    # changed value: the pinned verdict no longer applies, the finding is back
    findings, _ = apply_triage([finding("db-f1-micro", 0.5, 0.614)], entries, ["gcp"])
    assert findings[0].verdict is None

    # the bundled triage file is valid
    assert load_triage()


def test_archive_roundtrip(tmp_path):
    import tarfile

    from sc_crawler_audit.archive import create_archive, verify_archive

    run = tmp_path / "2026-01-01"
    (run / "pages" / "hcloud").mkdir(parents=True)
    (run / "pages" / "hcloud" / "cloud.md").write_text("# Hetzner\n")
    (run / "pages" / "hcloud" / "cloud.meta.json").write_text("{}")
    (run / "findings.jsonl").write_text("{}\n{}\n")

    path, manifest = create_archive(run)
    assert path == tmp_path / "2026-01-01.tar.xz"
    assert (tmp_path / "2026-01-01.manifest.json").exists()
    assert manifest["counts"] == {"pages": 1, "extractions": 0, "findings": 2}
    assert {f["path"] for f in manifest["files"]} == {
        "pages/hcloud/cloud.md",
        "pages/hcloud/cloud.meta.json",
        "findings.jsonl",
    }
    assert verify_archive(path) == []
    with tarfile.open(path) as tar:
        names = tar.getnames()
    assert "2026-01-01/manifest.json" in names
    assert "2026-01-01/config/sources.yaml" in names


def test_archive_of_extracted_run_has_unique_members(tmp_path):
    import json
    import tarfile

    from sc_crawler_audit.archive import create_archive, verify_archive

    run = tmp_path / "2026-01-01"
    (run / "config").mkdir(parents=True)
    (run / "config" / "sources.yaml").write_text("old\n")
    (run / "manifest.json").write_text("{}")
    (run / "findings.jsonl").write_text("{}\n")
    # same name below the top level is regular run content
    (run / "pages" / "config").mkdir(parents=True)
    (run / "pages" / "config" / "cloud.md").write_text("# Hetzner\n")

    path, manifest = create_archive(run)
    assert {f["path"] for f in manifest["files"]} == {
        "findings.jsonl",
        "pages/config/cloud.md",
    }
    assert verify_archive(path) == []
    with tarfile.open(path) as tar:
        names = tar.getnames()
        assert json.load(tar.extractfile("2026-01-01/manifest.json"))["run"]
        assert tar.extractfile("2026-01-01/config/sources.yaml").read() != b"old\n"
    assert len(names) == len(set(names))


def test_archive_ignores_parent_dirs_and_nested_manifests(tmp_path):
    from sc_crawler_audit.archive import create_archive, verify_archive

    run = tmp_path / "extracted" / "2026-01-01"
    (run / "pages" / "hcloud").mkdir(parents=True)
    # a page with the same name as the manifest of the archive
    (run / "pages" / "hcloud" / "manifest.json").write_text("{}")

    path, manifest = create_archive(run)
    assert manifest["counts"]["extractions"] == 0
    assert verify_archive(path) == []


def test_failed_fetch_keeps_raw_snapshot_and_reports_error(tmp_path):
    import json
    from unittest.mock import Mock

    from sc_crawler_audit.fetch import fetch_page

    def response(status, content):
        return Mock(
            url="https://www.vultr.com/pricing/",
            status_code=status,
            content=content,
            text=content.decode(),
            headers={"content-type": "text/html"},
        )

    vendor = VendorSources(allowed_domains=["vultr.com"], pages=[])
    page = SourcePage(
        id="pricing", url="https://www.vultr.com/pricing/", kinds=["db_prices"]
    )
    session = Mock()
    good = "<html><body><main>árlista</main></body></html>".encode()
    session.get.return_value = response(200, good)
    fetch_page("vultr", vendor, page, tmp_path, session=session)
    pages = tmp_path / "pages" / "vultr"
    assert "árlista" in (pages / "pricing.md").read_bytes().decode("utf-8")

    session.get.return_value = response(503, b"<html>Unavailable</html>")
    meta_path = pages / "pricing.meta.json"
    meta = json.loads(meta_path.read_text())
    meta["fetched_at"] = "2020-01-01T00:00:00+00:00"
    meta_path.write_text(json.dumps(meta))
    result = fetch_page("vultr", vendor, page, tmp_path, session=session)
    assert result.error == "HTTP 503"
    assert (pages / "pricing.html").read_bytes() == good
    # the metadata still describes the kept snapshot, the failure is stored next to it
    kept = json.loads(meta_path.read_text())
    assert kept["status"] == 200 and not kept["error"]
    failed_path = pages / "pricing.failed.json"
    assert json.loads(failed_path.read_text())["error"] == "HTTP 503"

    session.get.return_value = response(200, good)
    assert not fetch_page("vultr", vendor, page, tmp_path, session=session).error
    assert not failed_path.exists()


def test_first_failed_fetch_is_stored_in_metadata(tmp_path):
    import json
    from unittest.mock import Mock

    from sc_crawler_audit.fetch import fetch_page

    vendor = VendorSources(allowed_domains=["vultr.com"], pages=[])
    page = SourcePage(
        id="pricing", url="https://www.vultr.com/pricing/", kinds=["db_prices"]
    )
    session = Mock()
    session.get.return_value = Mock(
        url=page.url,
        status_code=503,
        content=b"<html>Unavailable</html>",
        text="<html>Unavailable</html>",
        headers={"content-type": "text/html"},
    )
    fetch_page("vultr", vendor, page, tmp_path, session=session)
    meta = json.loads((tmp_path / "pages" / "vultr" / "pricing.meta.json").read_text())
    assert meta["error"] == "HTTP 503"


def test_seed_urls_skip_audit_only_below_root(tmp_path):
    from sc_crawler_audit.schema import Sources
    from sc_crawler_audit.seed import collect_urls

    root = tmp_path / "audit" / "checkout"
    (root / "src" / "audit").mkdir(parents=True)
    (root / "src" / "a.py").write_text("# https://www.vultr.com/kept/\n")
    (root / "src" / "audit" / "b.py").write_text("# https://www.vultr.com/skipped/\n")
    sources = Sources(
        vendors={"vultr": VendorSources(allowed_domains=["vultr.com"], pages=[])}
    )
    urls = [entry["url"] for entry in collect_urls(root, sources)["vultr"]]
    assert urls == ["https://www.vultr.com/kept/"]


def test_db_series_row_covers_family(tmp_path):
    def db(database_id, family):
        return {
            "database_id": database_id, "name": database_id, "api_reference": database_id,
            "display_name": database_id, "family": family, "series": None,
            "server_id": None, "status": "ACTIVE", "vcpus": 2, "memory_amount": 8192,
            "storage_size": None, "storage_extra_max": None, "engine_versions": [],
            "ha": [], "ha_strategy": [], "max_read_replicas": 5,
            "continuous_backups": 35, "scheduled_backups": 1, "sla": 99.99,
            "compatible_storage_ids": ["gp3"],
        }  # fmt: skip

    ours = Ours(
        vendor="azure",
        servers=[],
        server_prices=[],
        databases=[
            db("Standard_DC2ads_v5", "DCadsv5"),
            db("Standard_DC2as_v5", "DCasv5"),
        ],
        database_prices=[],
        regions=[],
        zones=[],
    )
    page = SourcePage(
        id="confidential",
        url="https://learn.microsoft.com/x",
        kinds=["db_specs"],
        covers="^Standard_(DC|EC)",
        complete=True,
    )
    vendor = VendorSources(allowed_domains=["learn.microsoft.com"], pages=[page])
    extraction = Extraction(
        vendor="azure",
        page_id="confidential",
        extracted_at=datetime.now(UTC),
        extracted_by="test",
        db_specs=[{"sku": "Dcadsv5", "evidence_quote": "| **Dcadsv5** | 2-96 |"}],
    )
    target = extracted_dir(tmp_path, "azure")
    target.mkdir(parents=True)
    (target / "confidential.json").write_text(extraction.model_dump_json())
    findings, _ = compare_vendor("azure", vendor, ours, tmp_path)
    assert [(f.type, f.our_id) for f in findings] == [
        ("NOT_AT_VENDOR", "Standard_DC2as_v5")
    ]


def test_db_not_at_vendor_only_counts_complete_pages(tmp_path):
    ours = Ours(
        vendor="aws",
        servers=[],
        server_prices=[],
        databases=[
            {
                "database_id": sku,
                "name": sku,
                "api_reference": sku,
                "display_name": sku,
                "family": None,
                "series": None,
                "server_id": None,
                "status": "ACTIVE",
                "vcpus": 2,
                "memory_amount": 8192,
                "storage_size": None,
                "storage_extra_max": None,
                "engine_versions": [],
                "ha": [],
                "ha_strategy": [],
                "max_read_replicas": 15,
                "continuous_backups": 35,
                "scheduled_backups": 1,
                "sla": 99.95,
                "compatible_storage_ids": ["gp3"],
            }  # fmt: skip
            for sku in ["db.m6i.large", "db.m8i.large"]
        ],
        database_prices=[],
        regions=[],
        zones=[],
    )
    pages = [
        # all engines: lists both classes, but is not authoritative for PostgreSQL
        SourcePage(id="classes", url="https://docs.aws.amazon.com/a", kinds=["db_specs"]),
        # PostgreSQL support: complete, lists only one of them
        SourcePage(
            id="support", url="https://docs.aws.amazon.com/b", kinds=["db_specs"],
            covers="^db\\.", complete=True,
        ),
    ]  # fmt: skip
    target = extracted_dir(tmp_path, "aws")
    target.mkdir(parents=True)
    for page_id, skus in [
        ("classes", ["db.m6i.large", "db.m8i.large"]),
        ("support", ["db.m6i.large"]),
    ]:
        extraction = Extraction(
            vendor="aws",
            page_id=page_id,
            extracted_at=datetime.now(UTC),
            extracted_by="test",
            db_specs=[{"sku": s, "evidence_quote": s} for s in skus],
        )
        (target / f"{page_id}.json").write_text(extraction.model_dump_json())
    vendor = VendorSources(allowed_domains=["docs.aws.amazon.com"], pages=pages)
    findings, _ = compare_vendor("aws", vendor, ours, tmp_path)
    assert [(f.type, f.our_id) for f in findings] == [("NOT_AT_VENDOR", "db.m8i.large")]


def test_import_page(tmp_path):
    import json

    from sc_crawler_audit.fetch import import_page

    saved = tmp_path / "saved.html"
    saved.write_text(
        "<html><body><main><table><tr><th>Plan</th><th>Price</th></tr>"
        + "".join(f"<tr><td>p{i}</td><td>${i}</td></tr>" for i in range(5))
        + "</table>"
        + "<p>text</p>" * 200
        + "</main></body></html>"
    )
    page = SourcePage(
        id="pricing", url="https://www.vultr.com/pricing/", kinds=["db_prices"]
    )
    result = import_page("vultr", page, saved, tmp_path)
    assert result.manual and not result.no_tables
    md = (tmp_path / "pages" / "vultr" / "pricing.md").read_text()
    assert md.startswith(
        "<!-- source: https://www.vultr.com/pricing/ | manually saved:"
    )
    meta = json.loads((tmp_path / "pages" / "vultr" / "pricing.meta.json").read_text())
    assert meta["manual"] is True and meta["status"] == 200


def test_find_servers_prefers_exact_name():
    ours = Ours(
        vendor="alicloud",
        servers=[
            # same normalized key, active first otherwise
            _server("ecs.g7ne.xlarge", 4, 16384),
            _server("ecs.g7nex.large", 2, 8192, status="INACTIVE"),
        ],
        server_prices=[], databases=[], database_prices=[], regions=[], zones=[],
    )  # fmt: skip
    assert ours.find_servers("ecs.g7nex.large")[0]["server_id"] == "ecs.g7nex.large"
    assert ours.find_servers("g7nex.large")[0]["server_id"] == "ecs.g7nex.large"
    assert ours.find_servers("ecs.g7ne.xlarge")[0]["server_id"] == "ecs.g7ne.xlarge"
    # no exact name: active first
    assert ours.find_servers("G7NE XLARGE")[0]["server_id"] == "ecs.g7ne.xlarge"


def test_db_feature_rejects_invalid_applies_to_regex():
    from pydantic import ValidationError
    from sc_crawler_audit.schema import DbFeature

    common = dict(feature="sla", value=99.9, evidence_quote="99.9%")
    assert DbFeature(**common).applies_to is None
    assert DbFeature(**common, applies_to="^db-").applies_to == "^db-"
    with pytest.raises(ValidationError, match="invalid regex"):
        DbFeature(**common, applies_to="(")


def test_db_spec_mismatch_of_secondary_page_confirmed_by_authority(tmp_path):
    from sc_crawler_audit.compare import Comparer

    ours = Ours(
        vendor="aws",
        servers=[], server_prices=[],
        databases=[{
            "database_id": "db.m8g.large", "name": "db.m8g.large",
            "api_reference": "db.m8g.large", "status": "ACTIVE", "family": None,
            "vcpus": 2, "memory_amount": 8192, "storage_size": None,
            "compatible_storage_ids": ["gp3"],
        }],
        database_prices=[], regions=[], zones=[],
    )  # fmt: skip
    url = "https://aws.amazon.com/a"
    docs = SourcePage(id="docs", url=url, kinds=["db_specs"])
    feed = SourcePage(id="feed", url=url, kinds=["db_specs"], spec_authority=False)
    spec = DbSpec(sku="db.m8g.large", vcpus=4, evidence_quote="db.m8g.large")
    comparer = Comparer("aws", VendorSources(allowed_domains=[], pages=[]), ours)
    comparer.authoritative_pages = {"docs"}
    comparer.compare_db_spec(feed, spec)
    comparer.compare_db_spec(docs, spec)
    comparer.flag_source_conflicts()
    assert {f.severity for f in comparer.findings} == {"high"}


def test_report_splits_groups_by_severity(tmp_path):
    from sc_crawler_audit.compare import Finding
    from sc_crawler_audit.report import write_report

    def finding(severity, sku):
        return Finding(
            vendor="hcloud", type="STATUS_MISMATCH", severity=severity, page_id="docs",
            url="https://docs.hetzner.com/a", independent=True, sku=sku, field="status",
            code_hint="vendors/_hcloud.py:inventory_servers",
        )  # fmt: skip

    path = write_report(
        [finding("low", "a"), finding("medium", "b")],
        {"hcloud": {}},
        tmp_path,
        tmp_path / "missing.db",
        datetime.now(UTC),
    )
    report = path.read_text(encoding="utf-8")
    assert "| medium | STATUS_MISMATCH | status | 1 " in report
    assert "| low | STATUS_MISMATCH | status | 1 " in report
    assert "### medium: STATUS_MISMATCH status (1)" in report
    assert "### low: STATUS_MISMATCH status (1)" in report


def test_load_triage_rejects_duplicate_keys(tmp_path):
    import yaml
    from sc_crawler_audit.triage import load_triage

    path = tmp_path / "triage.yaml"
    path.write_text(
        "entries:\n"
        "  - vendor: aws\n"
        "    verdict: expected\n"
        "    note: first\n"
        "    note: second\n"
    )
    with pytest.raises(yaml.constructor.ConstructorError, match="duplicate key 'note'"):
        load_triage(path)


def test_load_triage_keeps_yaml_merges(tmp_path):
    from sc_crawler_audit.triage import load_triage

    path = tmp_path / "triage.yaml"
    path.write_text(
        "defaults: &defaults\n"
        "  vendor: aws\n"
        "  verdict: expected\n"
        "  note: inherited\n"
        "entries:\n"
        "  - <<: *defaults\n"
        "    note: overridden\n"
    )
    entries = load_triage(path)
    assert [(e.vendor, e.note) for e in entries] == [("aws", "overridden")]


@pytest.mark.parametrize("corrupt", ["{truncated", "[]"])
def test_fetch_replaces_unreadable_metadata(tmp_path, corrupt):
    import json
    from unittest.mock import Mock

    from sc_crawler_audit.fetch import fetch_page

    vendor = VendorSources(allowed_domains=["vultr.com"], pages=[])
    page = SourcePage(
        id="pricing", url="https://www.vultr.com/pricing/", kinds=["db_prices"]
    )
    pages = tmp_path / "pages" / "vultr"
    pages.mkdir(parents=True)
    meta_path = pages / "pricing.meta.json"
    meta_path.write_text(corrupt)
    session = Mock()
    session.get.return_value = Mock(
        url=page.url,
        status_code=200,
        content=b"<html><body><main>prices</main></body></html>",
        text="<html><body><main>prices</main></body></html>",
        headers={"content-type": "text/html"},
    )
    result = fetch_page("vultr", vendor, page, tmp_path, session=session)
    assert not result.error and not result.cached
    assert json.loads(meta_path.read_text())["status"] == 200


AZURE_SERIES_PAGE = r"""
# Ev3 and Esv3-series

| Host | Value |
| --- | --- |
| Processor | Intel |

## Ev3-series

| Size | vCPU |
| --- | --- |
| Standard\_E2\_v31 | 2 |
| Standard\_E64i\_v3 2 | 64 |

| Size | Max NICs |
| --- | --- |
| Standard\_E2\_v3 | 2 |
| Standard\_E4\_v3 | 2 |

## Esv3-series

| Size | vCPU |
| --- | --- |
| Standard\_E2s\_v3 | 2 |

## Size table definitions

| Standard\_E99\_v3 | 1 |
"""


def test_azure_size_series_parser():
    from sc_crawler_audit.parsers import azure_size_series

    url = "https://learn.microsoft.com/en-us/azure/virtual-machines/sizes/memory-optimized/ev3-esv3-series"
    page = SourcePage(id="sizes-toc/ev3-esv3-series", url=url, kinds=["server_specs"])
    extraction = azure_size_series(AZURE_SERIES_PAGE, page, "azure")
    assert [(s.sku, s.series) for s in extraction.servers] == [
        ("Standard_E2_v3", "Ev3"),  # footnote marker dropped
        ("Standard_E64i_v3", "Ev3"),
        ("Standard_E2s_v3", "Esv3"),
    ]
    # sizes only in a later table are typos in the docs, not sizes of the series
    assert "Standard_E4_v3" in extraction.notes
    family = page.model_copy(update={"url": url.replace("ev3-esv3-series", "e-family")})
    assert azure_size_series(AZURE_SERIES_PAGE, family, "azure").servers == []


def test_series_split_merged_and_name(tmp_path):
    ours = Ours(
        vendor="azure",
        servers=[
            _server("Standard_M64", 64, 1024, series="M"),
            _server("Standard_M8ms", 8, 1024, series="Ms"),  # split from M
            _server("Standard_D2ds_v5", 2, 8192, series="Ddsv5"),
            _server("Standard_D2lds_v5", 2, 4096, series="Ddsv5"),  # merged
            _server("Standard_B1ms", 1, 2048, series="Bs"),  # name differs
            _server("Standard_E2s_v5", 2, 16384, series="Esv5"),  # matches
            # retired, still listed: a SKU-only listing implies no status
            _server("Standard_A1", 1, 1024, status="RETIRED", series="A"),
        ],
        server_prices=[],
        databases=[],
        database_prices=[],
        regions=[],
        zones=[],
    )
    page = SourcePage(
        id="sizes", url="https://learn.microsoft.com/sizes", kinds=["server_specs"],
        listing_parser="azure_size_series",
    )  # fmt: skip
    vendor = VendorSources(allowed_domains=["learn.microsoft.com"], pages=[page])

    def rows(*pairs):
        return [{"sku": k, "series": v, "evidence_quote": k} for k, v in pairs]

    listing = Extraction(
        vendor="azure", page_id="sizes", extracted_at=datetime.now(UTC),
        extracted_by="parser:azure_size_series",
        servers=rows(("Standard_M64", "M"), ("Standard_M8ms", "M"),
                     ("Standard_D2ds_v5", "Ddsv5"), ("Standard_D2lds_v5", "Dldsv5"),
                     ("Standard_B1ms", "Bv1"), ("Standard_E2s_v5", "Esv5"),
                     ("Standard_X2_v9", "Xv9"), ("Standard_A1", "A")),
    )  # fmt: skip
    # the LLM extraction of the same page disagrees: the parser wins
    llm = Extraction(
        vendor="azure", page_id="sizes", extracted_at=datetime.now(UTC),
        extracted_by="claude-code",
        servers=rows(("Standard_M8ms", "Ms"))
        + [{"sku": "Standard_X2_v9", "vcpus": 2, "evidence_quote": "X2"}],
    )  # fmt: skip
    target = extracted_dir(tmp_path, "azure")
    target.mkdir(parents=True)
    (target / "sizes.json").write_text(llm.model_dump_json())
    (target / "sizes.listing.json").write_text(listing.model_dump_json())
    findings, stats = compare_vendor("azure", vendor, ours, tmp_path)
    series = [(f.type, f.ours, f.theirs) for f in findings if f.field == "series"]
    assert sorted(series, key=str) == sorted(
        [
            ("SERIES_SPLIT", ["M", "Ms"], "M"),
            ("SERIES_MERGED", "Ddsv5", ["Ddsv5", "Dldsv5"]),
            ("SERIES_NAME", "Bs", "Bv1"),
        ],
        key=str,
    )
    assert stats["series_checked"] == 7
    # a SKU we don't have is reported once, with the specs of the LLM extraction
    missing = _by(findings, "MISSING_IN_DB")
    assert [(f.sku, f.theirs["vcpus"]) for f in missing] == [("Standard_X2_v9", 2)]
    assert not _by(findings, "STATUS_MISMATCH")

    # a stale listing is ignored when the page has no listing parser
    page.listing_parser = None
    findings, stats = compare_vendor("azure", vendor, ours, tmp_path)
    assert not [f for f in findings if f.field == "series"]
    assert stats["series_checked"] == 1  # Standard_M8ms from the LLM only


def test_missing_server_and_database_not_merged():
    from sc_crawler_audit.compare import Finding

    common = dict(vendor="x", type="MISSING_IN_DB", severity="medium", page_id="p",
                  url="u", independent=True, sku="small")  # fmt: skip
    server = Finding(code_hint="vendors/_x.py:inventory_servers", **common)
    database = Finding(code_hint="vendors/_x.py:inventory_databases", **common)
    assert server.key() != database.key()
    # payloads still don't matter for the same resource
    assert (
        server.key()
        == Finding(code_hint=server.code_hint, theirs={"vcpus": 2}, **common).key()
    )


def _db(database_id, status="ACTIVE", **kwargs):
    return {
        "database_id": database_id, "name": database_id, "api_reference": database_id,
        "display_name": database_id, "family": None, "series": None,
        "server_id": None, "status": status, "vcpus": 2, "memory_amount": 8192,
        "storage_size": None, "storage_extra_max": None, "engine_versions": [],
        "ha": [], "ha_strategy": [], "max_read_replicas": None,
        "continuous_backups": None, "scheduled_backups": None, "sla": None,
        "compatible_storage_ids": ["gp3"], **kwargs,
    }  # fmt: skip


def test_storage_ids_missing_and_empty_without_vendor_pages(tmp_path):
    ours = Ours(
        vendor="hcloud",
        servers=[
            _server("cx23", 2, 4096),  # has storage ids
            _server("cx33", 4, 8192, compatible_storage_ids=None),
            _server("cax11", 2, 4096, compatible_storage_ids=[]),
            _server("cpx11", 2, 2048, status="INACTIVE", compatible_storage_ids=None),
            _server("cpx21", 3, 4096, status="RETIRED", compatible_storage_ids=[]),
        ],
        server_prices=[],
        databases=[
            _db("db-ok"),
            _db("db-null", compatible_storage_ids=None),
            _db("db-empty", compatible_storage_ids=[]),
            _db("db-old", status="INACTIVE", compatible_storage_ids=None),
        ],
        database_prices=[],
        regions=[],
        zones=[],
    )
    # no extraction written: the check needs no vendor page
    findings, stats = compare_vendor("hcloud", _vendor(), ours, tmp_path)
    missing = {f.our_id: f for f in _by(findings, "STORAGE_IDS_MISSING")}
    empty = {f.our_id: f for f in _by(findings, "STORAGE_IDS_EMPTY")}
    assert set(missing) == {"cx33", "db-null"}
    assert set(empty) == {"cax11", "db-empty"}
    assert {f.severity for f in missing.values()} == {"medium"}
    assert {f.severity for f in empty.values()} == {"low"}
    assert missing["cx33"].ours is None and empty["cax11"].ours == []
    assert missing["cx33"].code_hint == "vendors/_hcloud.py:inventory_servers"
    assert missing["db-null"].code_hint == "vendors/_hcloud.py:inventory_databases"
    assert {f.page_id for f in findings if f.type.startswith("STORAGE")} == {"our-data"}
    assert all(f.field == "compatible_storage_ids" for f in missing.values())
    # active rows only: 3 servers, 3 databases
    assert stats["storage_ids_checked"] == 6


def test_bootable_storage_ids_not_compatible(tmp_path):
    ours = Ours(
        vendor="vultr",
        servers=[
            _server("ok", 2, 4096, compatible_storage_ids=["a", "b"],
                    bootable_storage_ids=["a"]),
            _server("none", 2, 4096, compatible_storage_ids=["a"],
                    bootable_storage_ids=[]),
            _server("unknown", 2, 4096, compatible_storage_ids=None,
                    bootable_storage_ids=None),
            _server("extra", 2, 4096, compatible_storage_ids=["a"],
                    bootable_storage_ids=["a", "c"]),
            _server("old", 2, 4096, status="INACTIVE", compatible_storage_ids=["a"],
                    bootable_storage_ids=["c"]),
            # older dumps have no bootable_storage_ids column
            _server("dump", 2, 4096),
        ],
        server_prices=[], databases=[], database_prices=[], regions=[], zones=[],
    )  # fmt: skip
    findings, _ = compare_vendor("vultr", _vendor(), ours, tmp_path)
    (finding,) = _by(findings, "BOOTABLE_NOT_COMPATIBLE")
    assert finding.our_id == "extra"
    assert finding.field == "bootable_storage_ids"
    assert finding.ours == ["a", "c"]
    assert "['c']" in finding.note


def test_active_records_in_retired_regions_are_flagged(tmp_path):
    ours = _ours()
    findings, _ = compare_vendor("hcloud", _vendor(), ours, tmp_path)
    assert _by(findings, "ACTIVE_IN_RETIRED_REGION") == []
    ours.active_in_retired_regions = {"ash": {"zone": 1, "ipv4_price": 1}}
    findings, _ = compare_vendor("hcloud", _vendor(), ours, tmp_path)
    (finding,) = _by(findings, "ACTIVE_IN_RETIRED_REGION")
    assert finding.region == "ash"
    assert finding.ours == {"zone": 1, "ipv4_price": 1}


def test_load_ours_decodes_storage_ids(tmp_path):
    import sqlite3

    from sc_crawler_audit.export import DATABASE_COLUMNS, SERVER_COLUMNS, load_ours

    def columns(text):
        return [c.strip() for c in text.split(",") if c.strip()]

    path = tmp_path / "data.db"
    with sqlite3.connect(path) as conn:
        tables = {
            "server": ["vendor_id"] + columns(SERVER_COLUMNS),
            "database": ["vendor_id"] + columns(DATABASE_COLUMNS),
            "server_price": "vendor_id server_id region_id zone_id operating_system "
            "allocation unit price price_tiered currency status".split(),
            "database_price": "vendor_id database_id region_id allocation ha "
            "ha_strategy unit price currency status".split(),
            "region": "vendor_id region_id name api_reference display_name aliases "
            "status".split(),
            "ipv4_price": "vendor_id region_id unit price currency status".split(),
            "zone": "vendor_id region_id zone_id name status".split(),
            "storage_price": "vendor_id region_id status".split(),
            "traffic_price": "vendor_id region_id status".split(),
            "database_storage_price": "vendor_id region_id status".split(),
        }
        for table, cols in tables.items():
            conn.execute(f'CREATE TABLE "{table}" ({", ".join(cols)})')
        for server_id, ids in [("a", '["gp3", "io2"]'), ("b", "[]"), ("c", None)]:
            conn.execute(
                "INSERT INTO server (vendor_id, server_id, status, "
                "compatible_storage_ids) VALUES ('aws', ?, 'ACTIVE', ?)",
                (server_id, ids),
            )
        conn.execute(
            "INSERT INTO database (vendor_id, database_id, status, "
            "compatible_storage_ids) VALUES ('aws', 'd', 'ACTIVE', '[\"gp3\"]')"
        )
        for region_id in ("ACTIVE", "PLANNED_FOR_RETIREMENT", "RETIRED"):
            # one region for each status, named after it
            conn.execute(
                "INSERT INTO region (vendor_id, region_id, status) "
                "VALUES ('aws', ?, ?)",
                (region_id, region_id),
            )
            for table, status in [
                ("zone", "ACTIVE"),
                ("zone", "ACTIVE"),
                ("storage_price", "ACTIVE"),
                ("traffic_price", "INACTIVE"),
            ]:
                conn.execute(
                    f"INSERT INTO {table} (vendor_id, region_id, status) "
                    "VALUES ('aws', ?, ?)",
                    (region_id, status),
                )
    ours = load_ours(path, "aws")
    assert ours.active_in_retired_regions == {
        "RETIRED": {"zone": 2, "storage_price": 1}
    }
    assert load_ours(path, "gcp").active_in_retired_regions == {}
    by_id = {s["server_id"]: s["compatible_storage_ids"] for s in ours.servers}
    assert by_id == {"a": ["gp3", "io2"], "b": [], "c": None}
    assert ours.databases[0]["compatible_storage_ids"] == ["gp3"]
    # a dump before v0.13.1 has no bootable_storage_ids column: unknown
    assert {s["bootable_storage_ids"] for s in ours.servers} == {None}
    # newer dumps have it
    with sqlite3.connect(path) as conn:
        conn.execute("ALTER TABLE server ADD COLUMN bootable_storage_ids")
        conn.execute(
            "UPDATE server SET bootable_storage_ids = '[\"gp3\"]' WHERE server_id = 'a'"
        )
    ours = load_ours(path, "aws")
    by_id = {s["server_id"]: s["bootable_storage_ids"] for s in ours.servers}
    assert by_id == {"a": ["gp3"], "b": None, "c": None}


def test_report_shows_page_without_url_as_plain_text(tmp_path):
    from sc_crawler_audit.compare import Finding
    from sc_crawler_audit.report import write_report

    finding = Finding(
        vendor="aws", type="STORAGE_IDS_MISSING", severity="medium",
        page_id="our-data", url="", independent=True, our_id="a1.large",
        field="compatible_storage_ids", code_hint="vendors/_aws.py:inventory_servers",
    )  # fmt: skip
    path = write_report(
        [finding], {"aws": {}}, tmp_path, tmp_path / "missing.db", datetime.now(UTC)
    )
    report = path.read_text(encoding="utf-8")
    assert "| our-data |" in report
    assert "[our-data]()" not in report


FIXTURES = Path(__file__).parent / "fixtures"


def test_azure_vm_pricing_parser():
    from sc_crawler_audit.parsers import azure_vm_pricing

    page = SourcePage(
        id="vm-pricing/us-east",
        url="https://azure.microsoft.com/api/v3/pricing/virtual-machines/page/linux/us-east/",
        kinds=["server_prices"],
        region="East US",
    )
    body = (FIXTURES / "azure_vm_pricing_us-east.json").read_bytes()
    prices = azure_vm_pricing(body, page, "azure").server_prices
    # SQL Server images and sizes without a price are skipped; spot-plus,
    # reserved and savings plan prices are not used
    assert [(p.sku, p.allocation, p.price) for p in prices] == [
        ("d2sv5", "ondemand", 0.096),
        ("d2sv5", "spot", 0.020266),
        ("e16-4as-v4", "ondemand", 1.008),
        ("e16-4as-v4", "spot", 0.212184),
    ]
    assert {(p.region, p.unit, p.currency) for p in prices} == {
        ("East US", "hour", "USD")
    }
    assert sku_keys("azure", prices[2].sku) & sku_keys("azure", "Standard_E16-4as_v4")


def test_azure_pricing_html_parser():
    from sc_crawler_audit.parsers import azure_pricing_html

    page = SourcePage(
        id="postgresql-pricing",
        url="https://azure.microsoft.com/en-us/pricing/details/postgresql/flexible-server/",
        kinds=["db_prices"],
    )
    body = (FIXTURES / "azure_postgresql_pricing.html").read_bytes()
    prices = azure_pricing_html(body, page, "azure").db_prices
    # pay as you go only (not the savings plan and reserved columns), one row
    # per region named as in the region selector; the storage table is skipped
    assert [(p.sku, p.region, p.price) for p in prices] == [
        ("B2ats v2", "East US", 0.036),
        ("B2ats v2", "West Europe", 0.05148),
        ("D2s v5", "East US", 0.178),
        ("D2s v5", "us-east-3", 0.178),  # not in the region selector
        ("D2s v5", "West Europe", 0.25454),
    ]
    assert {(p.ha_level, p.ha_strategy, p.nodes, p.unit) for p in prices} == {
        ("none", "none", 1, "hour")
    }
    # verbatim headings, cells and the region's entry of the data-amount attribute
    assert prices[0].evidence_quote == (
        'Burstable | B2ats v2 | 2 | 1 GiB | data-amount: "us-east":0.036'
    )
    assert prices[2].evidence_quote == (
        "General Purpose / Dsv5-series | D2s v5 | 2 | 8 GiB | "
        'data-amount: "us-east":0.178'
    )


def test_follow_url_template_builds_regional_child_pages(tmp_path):
    from unittest.mock import Mock

    from sc_crawler_audit.fetch import fetch_page
    from sc_crawler_audit.sources import iter_pages

    regions = (
        '[{"slug":"united-states","displayName":"United States","regions":['
        '{"slug":"us-east","displayName":"East US"},'
        '{"slug":"us-west","displayName":"West US"}]}]'
    )
    page = SourcePage(
        id="vm-pricing",
        url="https://azure.microsoft.com/api/v2/pricing/calculator/regions/",
        kinds=["index"],
        follow={
            "pattern": r'\{"slug":"(?P<slug>[a-z0-9-]+)","displayName":"(?P<region>[^"]+)"\}',
            "url_template": "https://azure.microsoft.com/api/v3/linux/{slug}/",
            "kinds": ["server_prices"],
            "parser": "azure_vm_pricing",
        },
    )
    vendor = VendorSources(allowed_domains=["azure.microsoft.com"], pages=[page])
    session = Mock()
    session.get.return_value = Mock(
        url=page.url,
        status_code=200,
        content=regions.encode(),
        text=regions,
        headers={"content-type": "application/json"},
    )
    fetch_page("azure", vendor, page, tmp_path, session=session)
    children = [
        (p.id, p.url, p.region, p.parser) for p in iter_pages(vendor, "azure", tmp_path)
    ][1:]
    # the geography holding the regions is not a region
    assert children == [
        (
            "vm-pricing/us-east",
            "https://azure.microsoft.com/api/v3/linux/us-east/",
            "East US",
            "azure_vm_pricing",
        ),
        (
            "vm-pricing/us-west",
            "https://azure.microsoft.com/api/v3/linux/us-west/",
            "West US",
            "azure_vm_pricing",
        ),
    ]


def test_browser_pages_are_fetched_with_the_browser(tmp_path):
    from unittest.mock import Mock

    from sc_crawler_audit.fetch import BrowserResponse, fetch_page

    page = SourcePage(
        id="price-list",
        url="https://www.oracle.com/cloud/price-list/",
        kinds=["component_rates"],
        browser=True,
    )
    vendor = VendorSources(allowed_domains=["oracle.com"], pages=[page])
    html = "<html><body><main>" + "<p>Compute - E5 - OCPU $0.03</p>" * 60
    browser = Mock()
    browser.get.return_value = BrowserResponse(
        url=page.url,
        status_code=200,
        content=(html + "</main></body></html>").encode(),
        headers={"content-type": "text/html; charset=utf-8"},
    )
    session = Mock()
    result = fetch_page("oci", vendor, page, tmp_path, session=session, browser=browser)
    browser.get.assert_called_once_with(page.url)
    session.get.assert_not_called()
    assert not result.error and not result.js_suspect
    assert "$0.03" in (pages_dir(tmp_path, "oci") / "price-list.md").read_text()

    # a snapshot in the other format is replaced, so `parse` cannot pick it up
    browser.get.return_value = BrowserResponse(
        url=page.url,
        status_code=200,
        content=b"{}",
        headers={"content-type": "application/json"},
    )
    fetch_page("oci", vendor, page, tmp_path, ttl=timedelta(0), browser=browser)
    assert (pages_dir(tmp_path, "oci") / "price-list.json").exists()
    assert not (pages_dir(tmp_path, "oci") / "price-list.html").exists()


def test_priced_pages_without_prices_are_reported(tmp_path):
    import json

    from sc_crawler_audit.sources import discovered_path

    pages = [
        SourcePage(id="specs-only", url="https://www.hetzner.com/a", kinds=["server_specs"]),
        SourcePage(id="empty", url="https://www.hetzner.com/b", kinds=["server_specs", "server_prices"]),
        SourcePage(id="priced", url="https://www.hetzner.com/c", kinds=["server_prices"]),
        SourcePage(id="not-fetched", url="https://www.hetzner.com/d", kinds=["db_prices"]),
        SourcePage(
            id="feeds", url="https://www.hetzner.com/e", kinds=["index"],
            follow={"pattern": "x", "kinds": ["server_prices"]},
        ),
    ]  # fmt: skip
    target = extracted_dir(tmp_path, "hcloud")
    target.mkdir(parents=True)
    rows = {
        "specs-only": dict(servers=SPECS),
        "empty": dict(servers=SPECS, notes="Prices are rendered by JavaScript."),
        "priced": dict(
            server_prices=[
                {
                    "sku": "CX23",
                    "price": 1,
                    "unit": "month",
                    "currency": "EUR",
                    "evidence_quote": "CX23 1 EUR",
                },
            ]  # fmt: skip
        ),
    }
    for page_id, extracted in rows.items():
        extraction = Extraction(
            vendor="hcloud",
            page_id=page_id,
            extracted_at=datetime.now(UTC),
            extracted_by="test",
            **extracted,
        )
        (target / f"{page_id}.json").write_text(extraction.model_dump_json())
    pages_dir(tmp_path, "hcloud").mkdir(parents=True)
    discovered_path(tmp_path, "hcloud").write_text(json.dumps({"feeds": []}))
    vendor = VendorSources(allowed_domains=["hetzner.com"], pages=pages)
    findings, _ = compare_vendor("hcloud", vendor, _ours(), tmp_path)
    empty = {f.page_id: f for f in _by(findings, "NO_PRICES_EXTRACTED")}
    assert sorted(empty) == ["empty", "feeds", "not-fetched"]
    assert empty["empty"].note == (
        "Extracted, but without any price. Prices are rendered by JavaScript."
    )
    assert empty["not-fetched"].note.startswith("Not extracted")
    assert empty["feeds"].field == "child pages"


def test_no_prices_findings_of_pages_are_not_merged(tmp_path):
    pages = [
        SourcePage(id=page_id, url=f"https://www.hetzner.com/{page_id}", kinds=["server_prices"])
        for page_id in ("overview", "all-prices")
    ]  # fmt: skip
    vendor = VendorSources(allowed_domains=["hetzner.com"], pages=pages)
    findings, _ = compare_vendor("hcloud", vendor, _ours(), tmp_path)
    empty = _by(findings, "NO_PRICES_EXTRACTED")
    assert sorted(f.page_id for f in empty) == ["all-prices", "overview"]
    assert all(not f.also_on_pages for f in empty)


def test_browser_follows_robots_txt():
    from unittest.mock import Mock

    from sc_crawler_audit.fetch import Browser

    robots = {
        "https://www.oracle.com": (
            200,
            "User-agent: *\nDisallow: /splash/\nAllow: /\n",
        ),
        "https://missing.example.com": (404, ""),
        "https://refused.example.com": (403, ""),
    }
    visited = []

    def new_page():
        def goto(url, timeout):
            visited.append(url)
            status, text = robots[url.removesuffix("/robots.txt")]
            return Mock(status=status, text=Mock(return_value=text))

        return Mock(goto=goto)

    context = Mock(new_page=new_page)
    browser = Browser()
    assert browser.allowed(context, "https://www.oracle.com/cloud/price-list/")
    assert not browser.allowed(context, "https://www.oracle.com/splash/x")
    assert visited == ["https://www.oracle.com/robots.txt"]  # read once per site
    assert browser.allowed(context, "https://missing.example.com/a")
    assert not browser.allowed(context, "https://refused.example.com/a")


def test_browser_restarts_after_disconnect():
    from unittest.mock import Mock

    from playwright.sync_api import Error
    from sc_crawler_audit.fetch import Browser

    browser = Browser()
    playwright = Mock()
    browser._playwright = playwright
    browser._browser = Mock(
        new_context=Mock(side_effect=Error("Browser has been closed")),
        is_connected=Mock(return_value=False),
    )
    with pytest.raises(ValueError, match="Browser has been closed"):
        browser.get("https://www.oracle.com/cloud/price-list/")
    # the next page launches a new browser
    assert browser._browser is None
    playwright.stop.assert_called_once()
