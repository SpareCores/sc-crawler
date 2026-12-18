from datetime import date, datetime
from os import environ

import pytest
from sqlalchemy import JSON, Enum, inspect, text, update
from sqlmodel import Field, Session, create_engine, select
from typer.testing import CliRunner

from sc_crawler.cli import cli, supported_vendors
from sc_crawler.content_hash import (
    CONTENT_HASH_VERSION,
    VERSION_ROW,
    ContentHashError,
    canonical_json,
    check_table_versions,
    content_hash,
    current_table_versions,
    hashed_columns,
    read_table_versions,
    table_fingerprint,
)
from sc_crawler.insert import insert_items
from sc_crawler.table_bases import ScModel
from sc_crawler.table_fields import Allocation, Cpu, HashableJSON, Status
from sc_crawler.tables import (
    ArchiveRule,
    Benchmark,
    BenchmarkScore,
    Country,
    Region,
    Server,
    ServerDescription,
    ServerPrice,
    StoragePrice,
    TableVersion,
    TrafficPrice,
    tables,
)
from sc_crawler.tables_scd import BenchmarkScoreScd, RegionScd, StorageScd, tables_scd
from sc_crawler.utils import HashLevels, create_sc_engine, hash_database

runner = CliRunner()


def _invoke(*args):
    return runner.invoke(cli, [str(arg) for arg in args])


def _upgrade(connection_string, *args):
    result = _invoke(
        "schemas", "upgrade", "--connection-string", connection_string, *args
    )
    assert result.exit_code == 0, result.output


def _region(region_id, status=Status.ACTIVE, display_name=None):
    return Region(
        vendor_id="hcloud",
        region_id=region_id,
        name=region_id,
        api_reference=region_id,
        display_name=display_name or region_id,
        country_id="DE",
        status=status,
    )


# ##############################################################################
# serialization and test vectors


class _JsonValue:
    def __json__(self):
        return {"b": date(2026, 1, 2), "a": (1, 2.0)}


def test_canonical_json_vector():
    """Pins the serialization of each value type: any change needs a new hash version."""
    values = {
        "str": "foo",
        "int": 1,
        "float": 1.0,
        "bool": True,
        "none": None,
        "list": [1, "a"],
        "tuple": (1, 2),
        "dict": {"b": 1, "a": {"d": 2, "c": 3}},
        "date": date(2026, 12, 16),
        "enum": Allocation.SPOT,
        "json": _JsonValue(),
        "model": Cpu(manufacturer="AMD", cores=4),
    }
    assert canonical_json(values) == (
        '{"bool": true, "date": "2026-12-16", "dict": {"a": {"c": 3, "d": 2}, "b": 1}, '
        '"enum": "spot", "float": 1.0, "int": 1, '
        '"json": {"a": [1, 2.0], "b": "2026-01-02"}, "list": [1, "a"], '
        '"model": {"bogomips": null, "bugs": [], "capabilities": [], "cores": 4, '
        '"family": null, "l1_cache_size": null, "l2_cache_size": null, '
        '"l3_cache_size": null, "manufacturer": "AMD", "microcode": null, '
        '"model": null, "threads": null}, "none": null, "str": "foo", "tuple": [1, 2]}'
    )
    assert CONTENT_HASH_VERSION == 1


@pytest.mark.parametrize(
    "value", [datetime(2026, 1, 1), object(), {1, 2}, b"foo"], ids=type
)
def test_canonical_json_rejects_other_types(value):
    with pytest.raises(TypeError, match="Cannot hash"):
        canonical_json({"a": value})


@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf")])
def test_canonical_json_rejects_nan_and_infinity(value):
    with pytest.raises(ValueError):
        canonical_json({"a": value})


VECTORS = [
    (Country, {"country_id": "DE", "continent": "Europe"}, "2cbe94de7be7dd7b"),
    (
        Server,
        dict(
            vendor_id="aws",
            server_id="m5.large",
            name="m5.large",
            api_reference="m5.large",
            display_name="m5.large",
            description="General Purpose",
            family="m5",
            vcpus=2,
            cpu_allocation="Dedicated",
            cpu_architecture="x86_64",
            cpu_cores=1,
            cpu_speed=3.1,
            memory_amount=8192,
            cpus=[{"manufacturer": "Intel", "cores": 1}],
            storages=[{"size": 100, "storage_type": "ssd"}],
            cpu_flags=["avx", "sse"],
            retirement_date=date(2027, 1, 31),
            status=Status.PLANNED_FOR_RETIREMENT,
        ),
        "e93b207d03d52561",
    ),
    (
        ServerPrice,
        dict(
            vendor_id="aws",
            region_id="us-east-1",
            zone_id="use1-az1",
            server_id="m5.large",
            allocation="spot",
            operating_system="Linux",
            unit="hour",
            price=0.0123,
            price_upfront=0,
            price_tiered=[{"lower": 0, "upper": "Infinity", "price": 0.5}],
            currency="USD",
        ),
        "7895489568e4646b",
    ),
    (
        BenchmarkScore,
        dict(
            vendor_id="aws",
            benchmark_id="stress_ng:div16",
            server_id="m5.large",
            config={"cores": 2, "a": {"z": 1, "b": 2.5}},
            score=1234.5,
            environment={"duration": 1.0},
            score_breakdown=None,
        ),
        "74235a69969f47df",
    ),
    (
        Benchmark,
        dict(
            benchmark_id="foo",
            name="Foo",
            framework="bar",
            category="cpu",
            description=None,
            unit="ops/s",
            config_fields={"cores": "Number of cores"},
            higher_is_better=True,
        ),
        "fd5159a354a511dc",
    ),
    (
        ArchiveRule,
        dict(
            table_name="region",
            match={"vendor_id": "hcloud", "region_id": "2"},
            successor={"region_id": "nbg1", "vendor_id": "hcloud"},
            reason=None,
        ),
        "d4724236f4450b53",
    ),
]


@pytest.mark.parametrize(
    "model,row,expected", VECTORS, ids=[v[0].get_table_name() for v in VECTORS]
)
def test_content_hash_vectors(model, row, expected):
    """Pins the hashes of rows: any change needs a new hash version."""
    assert content_hash(model, row) == expected
    # the same for the SCD table, also without the left out columns
    assert content_hash(model.get_scd(), row) == expected
    row = {**row, "status": Status.INACTIVE, "observed_at": datetime(2026, 1, 1)}
    assert content_hash(model, {**row, "content_hash": "foo"}) == expected


def test_hashed_columns_leave_out_keys_and_meta_columns():
    for model in tables:
        columns = hashed_columns(model)
        assert columns == hashed_columns(model.get_scd())
        assert not set(columns) & set(model.get_columns()["primary_keys"])
        assert not set(columns) & {"status", "observed_at", "content_hash"}
        assert len(columns) == len(model.get_columns()["attributes"]) - 3


def test_fingerprints():
    # tables with the same hashed columns have the same fingerprint
    assert table_fingerprint(Country) != table_fingerprint(Region)
    assert table_fingerprint(StoragePrice) == table_fingerprint(TrafficPrice)
    for model in tables:
        assert table_fingerprint(model) == table_fingerprint(model.get_scd())
    versions = current_table_versions()
    assert versions[VERSION_ROW] == str(CONTENT_HASH_VERSION)
    assert len(versions) == len(tables) + 1


def test_content_hash_is_the_last_column_and_not_dumped():
    for model in tables + tables_scd:
        assert "content_hash" in model.__table__.columns
    server = Server.model_validate(VECTORS[1][1])
    server.content_hash = "foo"
    assert "content_hash" not in server.model_dump()
    # API response schemas
    schema = Server.model_json_schema(mode="serialization")
    assert "content_hash" not in schema["properties"]


# ##############################################################################
# writes


def _sample_value(table, column):
    """A non-null value for the scalar column types used in the schema."""
    if isinstance(column.type, (JSON, HashableJSON)):
        # loaded rows validate their JSON columns, so use null or an empty value
        if column.nullable:
            return None
        field = table.model_fields[column.name]
        if field.default_factory:
            return field.default_factory().model_dump()
        return []
    if isinstance(column.type, Enum):
        return column.type.enum_class[column.type.enums[0]]
    try:
        python_type = column.type.python_type
    except NotImplementedError:  # AutoString
        python_type = str
    return {
        bool: True,
        date: date(2026, 1, 1),
        datetime: datetime(2026, 1, 1, 12),
        float: 1.5,
        int: 1,
        str: "foo",
    }[python_type]


def _sample_row(table) -> dict:
    """A row of a table with a valid non-null value in each column."""
    row = {c.name: _sample_value(table, c) for c in table.__table__.columns}
    for column in table.__table__.columns:
        if isinstance(column.type, HashableJSON) and not column.nullable:
            row[column.name] = {"foo": "bar"}
        if table.model_fields[column.name].annotation is dict:
            row[column.name] = {"foo": "bar"}
    if table is ServerDescription:
        row.update(
            page=["word " * 50],
            description="word " * 100,
            og_description="x" * 200,
            meta_description="x" * 150,
            tagline="word " * 20,
            bullet_points=["a", "b", "c", "d"],
            categories=["General Purpose"],
        )
    row["content_hash"] = None
    return row


@pytest.mark.parametrize("table", tables, ids=lambda t: t.get_table_name())
def test_insert_items_hashes_all_column_types(table):
    """Hashing must serialize every column type, incl. the non-null optional ones."""
    engine = create_sc_engine("sqlite://")
    table.__table__.create(engine)
    row = _sample_row(table)
    with Session(engine) as session:
        insert_items(table, [dict(row)], session=session)
        session.commit()
        stored = session.exec(select(table.content_hash)).one()
    assert stored == content_hash(table, row)
    assert len(stored) == 16


def test_writes_set_the_content_hash():
    engine = create_sc_engine("sqlite://")
    Country.__table__.create(engine)
    with Session(engine) as session:
        # through the ORM
        session.add(Country(country_id="DE", continent="Europe"))
        session.commit()
        country = session.get(Country, "DE")
        assert country.content_hash == content_hash(
            Country, {"country_id": "DE", "continent": "Europe"}
        )
        country.continent = "Asia"
        session.commit()
        session.refresh(country)
        asia = content_hash(Country, {"country_id": "DE", "continent": "Asia"})
        assert country.content_hash == asia
        # merging a new object
        session.merge(Country(country_id="DE", continent="Europe", status="inactive"))
        session.commit()
        session.refresh(country)
        assert country.content_hash == VECTORS[0][2]
        # status-only updates keep the hash
        session.exec(update(Country).values(status=Status.ARCHIVED))
        session.commit()
        session.refresh(country)
        assert country.content_hash == VECTORS[0][2]
        # the bulk insert helpers keep a given hash, and compute a missing one
        insert_items(
            Country,
            [
                {"country_id": "DE", "continent": "Europe", "content_hash": "given"},
                {"country_id": "HU", "continent": "Europe"},
            ],
            session=session,
        )
        session.commit()
        hashes = dict(
            session.exec(select(Country.country_id, Country.content_hash)).all()
        )
        assert hashes == {
            "DE": "given",
            "HU": content_hash(Country, {"continent": "Europe", "country_id": "HU"}),
        }


# ##############################################################################
# zzz_table_versions and the rehash command


def test_upgrade_of_a_new_database_records_the_table_versions(tmp_path):
    connection_string = f"sqlite:///{tmp_path / 'db.sqlite'}"
    _upgrade(connection_string)
    engine = create_engine(connection_string)
    with engine.connect() as connection:
        assert read_table_versions(connection) == current_table_versions()
    check_table_versions(engine, tables)
    # an existing database is not changed
    with create_engine(connection_string).begin() as connection:
        connection.execute(TableVersion.__table__.delete())
    _upgrade(connection_string)
    with create_engine(connection_string).connect() as connection:
        assert read_table_versions(connection) == {}


def test_check_table_versions(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'db.sqlite'}")
    with pytest.raises(ContentHashError, match="sc-crawler schemas upgrade"):
        check_table_versions(engine, tables)
    TableVersion.__table__.create(engine)
    with pytest.raises(ContentHashError, match="sc-crawler rehash"):
        check_table_versions(engine, tables)
    versions = current_table_versions()
    with engine.begin() as connection:
        connection.execute(
            TableVersion.__table__.insert(),
            [{"name": k, "value": v} for k, v in versions.items() if k != "server"],
        )
    check_table_versions(engine, [Country, Region])
    with pytest.raises(ContentHashError, match="out of date in server:"):
        check_table_versions(engine, [Country, Server])
    with engine.begin() as connection:
        connection.execute(
            TableVersion.__table__.update()
            .where(TableVersion.name == VERSION_ROW)
            .values(value="0")
        )
    with pytest.raises(ContentHashError, match="out of date in country, region:"):
        check_table_versions(engine, [Country, Region])


def _stored(connection_string, model=Region) -> dict:
    """Stored hashes by region or country id."""
    key = model.region_id if hasattr(model, "region_id") else model.country_id
    with create_engine(connection_string).connect() as connection:
        return dict(connection.execute(select(key, model.content_hash)).tuples().all())


def _rows(connection_string, model) -> list:
    with create_engine(connection_string).connect() as connection:
        return connection.execute(select(model.__table__).order_by(text("1"))).all()


def test_rehash_after_the_migration(tmp_path):
    connection_string = f"sqlite:///{tmp_path / 'db.sqlite'}"
    _upgrade(connection_string, "--revision", "009420e30e28")
    with create_engine(connection_string).begin() as connection:
        connection.execute(
            text(
                "INSERT INTO country (country_id, continent, status, observed_at) "
                "VALUES ('DE', 'Europe', 'ACTIVE', '2026-01-01 00:00:00.000000'), "
                "('HU', 'Europe', 'INACTIVE', '2026-01-02 00:00:00.000000')"
            )
        )
    _upgrade(connection_string)
    with create_engine(connection_string).connect() as connection:
        assert read_table_versions(connection) == {}
        assert set(_stored(connection_string, Country).values()) == {None}

    # the other commands stop until rehashed
    result = _invoke("hash", "--connection-string", connection_string)
    assert result.exit_code == 1
    assert "run `sc-crawler rehash` first" in result.output
    result = _invoke(
        "copy",
        "--source",
        connection_string,
        "--target",
        f"sqlite:///{tmp_path / 'copy.sqlite'}",
    )
    assert result.exit_code == 1
    assert "run `sc-crawler rehash` first" in result.output
    result = _invoke("rehash", "--connection-string", connection_string, "--check")
    assert result.exit_code == 1
    assert "country (null)" in result.output

    observed_at = _rows(connection_string, Country)
    result = _invoke("rehash", "--connection-string", connection_string)
    assert result.exit_code == 0, result.output
    assert "Rehashed 20 table(s)" in result.output
    assert _stored(connection_string, Country) == {
        "DE": VECTORS[0][2],
        "HU": VECTORS[0][2],
    }
    # only content_hash changed
    assert [r[:-1] for r in _rows(connection_string, Country)] == [
        r[:-1] for r in observed_at
    ]
    with create_engine(connection_string).connect() as connection:
        assert read_table_versions(connection) == current_table_versions()
    result = _invoke("rehash", "--connection-string", connection_string, "--check")
    assert result.exit_code == 0, result.output
    result = _invoke("rehash", "--connection-string", connection_string)
    assert "are up to date" in result.output
    assert _invoke("hash", "--connection-string", connection_string).exit_code == 0

    # downgrade drops the column and the table
    result = _invoke("schemas", "downgrade", "--connection-string", connection_string)
    assert result.exit_code == 0, result.output
    engine = create_engine(connection_string)
    assert not inspect(engine).has_table(TableVersion.__tablename__)
    assert "content_hash" not in [
        c["name"] for c in inspect(engine).get_columns("country")
    ]


def test_rehash_tables_and_scd_tables(tmp_path):
    connection_string = f"sqlite:///{tmp_path / 'db.sqlite'}"
    _upgrade(connection_string)
    # an SCD database in SQLite, also with the standard tables
    _upgrade(connection_string, "--scd")
    engine = create_sc_engine(connection_string)
    for model in tables_scd:
        model.__table__.create(engine, checkfirst=True)
    with Session(engine) as session:
        session.add_all([_region("nbg1"), _region("fsn1")])
        for i, status in enumerate([Status.ACTIVE, Status.INACTIVE]):
            session.add(
                RegionScd(
                    **_region("nbg1", status, f"v{i}").model_dump(
                        exclude={"observed_at"}
                    ),
                    observed_at=datetime(2026, 1, 1 + i),
                )
            )
        session.commit()
    good = _stored(connection_string)
    scd_before = {
        r.observed_at: r.content_hash for r in _rows(connection_string, RegionScd)
    }
    # a hash out of date, one missing, and one of the SCD table
    with engine.begin() as connection:
        connection.execute(
            update(Region).where(Region.region_id == "nbg1").values(content_hash="x")
        )
        connection.execute(
            update(Region).where(Region.region_id == "fsn1").values(content_hash=None)
        )
        # observed_at is set to itself, or its onupdate would change it
        connection.execute(
            update(RegionScd).values(
                content_hash="x", observed_at=RegionScd.observed_at
            )
        )

    result = _invoke("rehash", "--connection-string", connection_string, "--check")
    assert result.exit_code == 1
    assert "region (differ)" in result.output
    assert "region (null)" in result.output
    assert "region_scd (differ)" in result.output
    # up-to-date tables are not rehashed by default
    result = _invoke("rehash", "--connection-string", connection_string)
    assert "are up to date" in result.output
    # a missing hash stops the commands reading it, naming the table
    with pytest.raises(ContentHashError, match="rehash --tables region"):
        hash_database(connection_string)

    result = _invoke(
        "rehash", "--connection-string", connection_string, "--tables", "region"
    )
    assert result.exit_code == 0, result.output
    assert _stored(connection_string) == good
    # only the latest version of the SCD table is rehashed, and observed_at,
    # which is part of its key, is kept
    scd_after = {
        r.observed_at: r.content_hash for r in _rows(connection_string, RegionScd)
    }
    latest = datetime(2026, 1, 2)
    assert scd_after == {datetime(2026, 1, 1): "x", latest: scd_before[latest]}
    # the older versions are not checked either
    result = _invoke("rehash", "--connection-string", connection_string, "--check")
    assert result.exit_code == 0, result.output

    # a missing table row or another hash version
    with engine.begin() as connection:
        connection.execute(
            TableVersion.__table__.delete().where(TableVersion.name == "region")
        )
    result = _invoke("rehash", "--connection-string", connection_string)
    assert "Rehashed 1 table(s)" in result.output
    with engine.begin() as connection:
        connection.execute(
            TableVersion.__table__.update()
            .where(TableVersion.name == VERSION_ROW)
            .values(value="0")
        )
    result = _invoke(
        "rehash", "--connection-string", connection_string, "--tables", "zone"
    )
    assert "Rehashed 1 table(s)" in result.output
    with engine.connect() as connection:
        versions = read_table_versions(connection)
    # rows of the other version are dropped, so the others are still out of date
    assert set(versions) == {VERSION_ROW, "zone"}
    result = _invoke("rehash", "--connection-string", connection_string)
    assert "Rehashed 19 table(s)" in result.output
    with engine.connect() as connection:
        assert read_table_versions(connection) == current_table_versions()


def test_rehash_needs_the_latest_schema(tmp_path):
    connection_string = f"sqlite:///{tmp_path / 'db.sqlite'}"
    _upgrade(connection_string, "--revision", "009420e30e28")
    result = _invoke("rehash", "--connection-string", connection_string)
    assert result.exit_code == 1
    assert "run `sc-crawler schemas upgrade` first" in result.output


def test_pull_stops_on_outdated_hashes(tmp_path):
    connection_string = f"sqlite:///{tmp_path / 'db.sqlite'}"
    _upgrade(connection_string)
    with create_engine(connection_string).begin() as connection:
        connection.execute(
            TableVersion.__table__.delete().where(TableVersion.name == "zone")
        )
    args = ["pull", "--connection-string", connection_string]
    for vendor in supported_vendors:
        args += ["--exclude-vendor", vendor.vendor_id]
    result = _invoke(*args, "--include-records", "regions")
    assert result.exit_code == 1
    assert "out of date in zone: run `sc-crawler rehash` first" in result.output


# ##############################################################################
# copy and sync


def test_copy_and_sync_keep_the_stored_hashes(tmp_path):
    source = f"sqlite:///{tmp_path / 'source.sqlite'}"
    target = f"sqlite:///{tmp_path / 'target.sqlite'}"
    copied = f"sqlite:///{tmp_path / 'copy.sqlite'}"
    _upgrade(source)
    _upgrade(target)
    with Session(create_sc_engine(source)) as session:
        session.add_all([_region("nbg1"), _region("fsn1")])
        session.commit()
    # a hash that does not match the row is copied as-is
    with create_engine(source).begin() as connection:
        connection.execute(
            update(Region).where(Region.region_id == "fsn1").values(content_hash="x")
        )

    result = _invoke("copy", "--source", source, "--target", copied)
    assert result.exit_code == 0, result.output
    assert _stored(copied) == _stored(source)
    assert _stored(copied)["fsn1"] == "x"
    with create_engine(copied).connect() as connection:
        assert read_table_versions(connection) == current_table_versions()

    result = _invoke("sync", "--source", source, "--target", target)
    assert result.exit_code == 0, result.output
    assert _stored(target) == _stored(source)
    # a status change is synced even with the same content hash
    with create_engine(source).begin() as connection:
        connection.execute(
            update(Region)
            .where(Region.region_id == "nbg1")
            .values(status=Status.INACTIVE)
        )
    result = _invoke(
        "sync", "--source", source, "--target", target, "--sync-tables", "region"
    )
    assert result.exit_code == 0, result.output
    with Session(create_engine(target)) as session:
        statuses = dict(session.exec(select(Region.region_id, Region.status)).all())
        assert statuses == {"nbg1": Status.INACTIVE, "fsn1": Status.ACTIVE}

    # a missing hash stops the sync, naming the table
    with create_engine(target).begin() as connection:
        connection.execute(update(Region).values(content_hash=None))
    result = _invoke("sync", "--source", source, "--target", target)
    assert result.exit_code == 1
    assert "run `sc-crawler rehash --tables region` first" in result.output


# ##############################################################################
# round trip in SQLite and PostgreSQL


def _round_trip_rows() -> dict:
    """Rows of each column type, also with JSON and enum primary keys."""
    rows = {table: [_sample_row(table)] for table in tables}
    for model, row, _ in VECTORS:
        row = {
            **_sample_row(model),
            **model.__validator__.model_validate(row).model_dump(),
        }
        # reference the sample rows, as PostgreSQL checks the foreign keys
        for constraint in model.__table__.foreign_key_constraints:
            for column in constraint.column_keys:
                row[column] = "foo"
        if model is Benchmark:
            row["benchmark_id"] = "bar"
        rows[model].append(row)
    return rows


@pytest.mark.parametrize(
    "connection_string",
    [
        pytest.param("sqlite", id="sqlite"),
        pytest.param(
            environ.get("SC_CRAWLER_TEST_POSTGRESQL"),
            id="postgresql",
            marks=pytest.mark.skipif(
                not environ.get("SC_CRAWLER_TEST_POSTGRESQL"),
                reason="SC_CRAWLER_TEST_POSTGRESQL is not set to an empty database",
            ),
        ),
    ],
)
def test_round_trip(tmp_path, connection_string):
    """Rows written and read back, then copied, have up-to-date hashes."""
    if connection_string == "sqlite":
        connection_string = f"sqlite:///{tmp_path / 'db.sqlite'}"
    _upgrade(connection_string)
    try:
        with Session(create_sc_engine(connection_string)) as session:
            for table, rows in _round_trip_rows().items():
                insert_items(table, rows, session=session)
            session.commit()
        result = _invoke("rehash", "--connection-string", connection_string, "--check")
        assert result.exit_code == 0, result.output
        hashes = hash_database(connection_string, level=HashLevels.ROW)

        # rehash every table after removing the hashes, keeping observed_at
        engine = create_sc_engine(connection_string)
        with engine.begin() as connection:
            observed_at = {
                table: sorted(connection.execute(select(table.observed_at)).scalars())
                for table in tables
            }
            for table in tables:
                connection.execute(
                    update(table).values(
                        content_hash=None, observed_at=table.observed_at
                    )
                )
        result = _invoke("rehash", "--connection-string", connection_string, "--all")
        assert result.exit_code == 0, result.output
        assert hash_database(connection_string, level=HashLevels.ROW) == hashes
        with engine.connect() as connection:
            for table in tables:
                assert (
                    sorted(connection.execute(select(table.observed_at)).scalars())
                    == observed_at[table]
                )

        copied = f"sqlite:///{tmp_path / 'copy.sqlite'}"
        result = _invoke("copy", "--source", connection_string, "--target", copied)
        assert result.exit_code == 0, result.output
        result = _invoke("rehash", "--connection-string", copied, "--check")
        assert result.exit_code == 0, result.output
        assert hash_database(copied) == hash_database(connection_string)
    finally:
        if not connection_string.startswith("sqlite"):
            result = _invoke(
                "schemas",
                "downgrade",
                "--connection-string",
                connection_string,
                "--revision",
                "base",
            )
            assert result.exit_code == 0, result.output


def test_rehash_reads_only_the_latest_scd_versions(tmp_path):
    """Older versions are not read, so they can have values removed from the code since."""
    connection_string = f"sqlite:///{tmp_path / 'db.sqlite'}"
    _upgrade(connection_string)
    _upgrade(connection_string, "--scd")
    engine = create_sc_engine(connection_string)
    for model in tables_scd:
        model.__table__.create(engine, checkfirst=True)
    storage = StorageScd.__validator__.model_validate(
        dict(
            vendor_id="aws",
            storage_id="gp2",
            name="gp2",
            description=None,
            storage_type="ssd",
        )
    ).model_dump()
    score = BenchmarkScoreScd.__validator__.model_validate(
        dict(VECTORS[3][1], benchmark_id="foo")
    ).model_dump()
    old, new = datetime(2026, 1, 1), datetime(2026, 1, 2)
    with engine.begin() as connection:
        connection.execute(
            StorageScd.__table__.insert(),
            [
                # an enum value removed since
                {**storage, "storage_type": "NETWORK", "observed_at": old},
                {**storage, "observed_at": new},
            ],
        )
        connection.execute(
            BenchmarkScoreScd.__table__.insert(),
            [
                # a JSON column not valid anymore, with a JSON primary key
                {**score, "environment": "foo", "observed_at": old},
                {**score, "observed_at": new},
            ],
        )
    result = _invoke("rehash", "--connection-string", connection_string, "--all")
    assert result.exit_code == 0, result.output
    for model in (StorageScd, BenchmarkScoreScd):
        with engine.connect() as connection:
            hashes = dict(
                connection.execute(select(model.observed_at, model.content_hash)).all()
            )
        assert hashes[old] is None
        assert hashes[new] == content_hash(
            model, storage if model is StorageScd else score
        )
    result = _invoke("rehash", "--connection-string", connection_string, "--check")
    assert result.exit_code == 0, result.output


class _UnhashedBase(ScModel):
    """A table defined outside sc-crawler, e.g. in sc-keeper."""

    unhashed_id: str = Field(primary_key=True)
    value: float


class _Unhashed(_UnhashedBase, table=True):
    """A table defined outside sc-crawler, without content_hash."""

    pass


def test_insert_items_into_tables_without_content_hash():
    engine = create_sc_engine("sqlite://")
    _Unhashed.__table__.create(engine)
    with Session(engine) as session:
        insert_items(_Unhashed, [{"unhashed_id": "a", "value": 1.5}], session=session)
        session.add(_Unhashed(unhashed_id="b", value=2))
        session.commit()
        assert len(session.exec(select(_Unhashed)).all()) == 2


def test_columns_added_outside_sc_crawler_are_not_hashed():
    """e.g. sc-keeper adds a computed price_monthly column to server_price."""
    for model in tables:
        assert set(hashed_columns(model)) <= set(model.model_fields)
    model, row, expected = VECTORS[2]
    assert content_hash(model, {**row, "price_monthly": 1.0}) == expected
