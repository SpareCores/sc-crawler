"""Stored content hashes of the table rows, used to detect changes.

Every table has a `content_hash` column with the hash of the row's content:
all columns except the primary key, `status`, `observed_at` and
`content_hash` itself, serialized by [canonical_json][sc_crawler.content_hash.canonical_json].
The hash is computed only in Python, whenever sc-crawler writes a row.

The `zzz_table_versions` table ([TableVersion][sc_crawler.tables.TableVersion])
of each database records what its hashes were computed with: the
[CONTENT_HASH_VERSION][sc_crawler.content_hash.CONTENT_HASH_VERSION], and the
[fingerprint][sc_crawler.content_hash.table_fingerprint] of each table's
hashed columns. Commands comparing or writing `content_hash` check it first
with [check_table_versions][sc_crawler.content_hash.check_table_versions],
and `sc-crawler rehash` recomputes the tables that are out of date.
"""

from datetime import date
from functools import cache
from hashlib import sha1
from json import dumps
from typing import TYPE_CHECKING, Iterable, List, Sequence, get_args

from pydantic import BaseModel
from rich.progress import Progress
from sqlalchemy import (
    Column,
    Engine,
    MetaData,
    String,
    Table,
    and_,
    bindparam,
    delete,
    exists,
    func,
    inspect,
    literal_column,
    select,
)
from sqlalchemy.engine import Connection
from sqlalchemy.schema import CreateTable, DropTable

if TYPE_CHECKING:
    from .table_bases import ScModel

CONTENT_HASH_VERSION = 1
"""Version of the rule for the hashed columns, their serialization and the hash algorithm.

Increase it on any change to [hashed_columns][sc_crawler.content_hash.hashed_columns],
[canonical_json][sc_crawler.content_hash.canonical_json] or
[hash_values][sc_crawler.content_hash.hash_values], also when updating the
test vectors pinning them."""

CONTENT_HASH_LENGTH = 16
"""Number of hexadecimal characters of SHA-1 stored in `content_hash`."""

VERSION_ROW = "content_hash_version"
"""Name of the `zzz_table_versions` row holding the hash version."""

NOT_HASHED = ("status", "observed_at", "content_hash")
"""Columns left out of the hash besides the primary key columns."""


class ContentHashError(ValueError):
    """The stored content hashes cannot be used, e.g. they are missing or out of date."""


def _json_default(value):
    # plain dates only, so a datetime (a date subclass) is not silently truncated
    if type(value) is date:
        return value.isoformat()
    if hasattr(value, "__json__"):
        return value.__json__()
    raise TypeError(f"Cannot hash {type(value).__name__} value: {value!r}")


def canonical_json(values: dict) -> str:
    """Serialize the hashed columns of a row as the input of the content hash.

    Object keys are sorted, numbers are written as by the `json` module (so
    `1` and `1.0` differ), tuples as lists, plain dates as `YYYY-MM-DD`,
    and other values through their `__json__` method. Any other type, and
    `NaN` or infinite floats, raise an error.

    Examples:
        >>> from datetime import date
        >>> canonical_json({"b": (1, 1.0), "a": date(2026, 1, 2), "c": None})
        '{"a": "2026-01-02", "b": [1, 1.0], "c": null}'
        >>> from datetime import datetime
        >>> canonical_json({"a": datetime(2026, 1, 2)})  # doctest: +ELLIPSIS
        Traceback (most recent call last):
        ...
        TypeError: Cannot hash datetime value: datetime.datetime(2026, 1, 2, 0, 0)...
    """
    return dumps(values, sort_keys=True, default=_json_default, allow_nan=False)


@cache
def standard_table(model: "ScModel") -> "ScModel":
    """The standard table of a table: itself, or the table of an SCD table.

    Examples:
        >>> from sc_crawler.tables_scd import ServerScd
        >>> standard_table(ServerScd).get_table_name()
        'server'
    """
    from .utils import table_name_to_model

    return table_name_to_model(model.get_table_name().removesuffix("_scd"))


@cache
def hashed_columns(model: "ScModel") -> tuple:
    """Names of the columns covered by the content hash, sorted.

    All columns of the standard table except the primary key columns and
    [NOT_HASHED][sc_crawler.content_hash.NOT_HASHED], so an SCD table has the
    same hashed columns as its standard table. Taken from the fields of the
    model, so that columns added to the table outside sc-crawler (e.g. the
    computed columns of sc-keeper) are not hashed.

    Examples:
        >>> from sc_crawler.tables import Country
        >>> hashed_columns(Country)
        ('continent',)
    """
    table = standard_table(model)
    primary_keys = set(table.get_columns()["primary_keys"])
    return tuple(
        sorted(
            column
            for column in table.model_fields
            if column not in primary_keys and column not in NOT_HASHED
        )
    )


def hash_values(model: "ScModel", values: dict) -> str:
    """Content hash of a row already validated through its table's model.

    Args:
        model: Table (standard or SCD) of the row.
        values: The `model_dump()` of the row validated through the
            table's `__validator__`, e.g. as returned by
            [validate_items][sc_crawler.insert.validate_items].

    Examples:
        >>> from sc_crawler.tables import Country
        >>> hash_values(Country, {"country_id": "DE", "continent": "Europe"})
        '2cbe94de7be7dd7b'
    """
    content = {column: values[column] for column in hashed_columns(model)}
    digest = sha1(canonical_json(content).encode()).hexdigest()
    return digest[:CONTENT_HASH_LENGTH]


def content_hash(model: "ScModel", row: dict) -> str:
    """Validate a row through its table's model, then compute its content hash.

    Args:
        model: Table (standard or SCD) of the row.
        row: Column values of the row, e.g. as read from the database.

    Examples:
        >>> from sc_crawler.tables import Country
        >>> content_hash(Country, {"country_id": "DE", "continent": "Europe"})
        '2cbe94de7be7dd7b'
    """
    # copy, as some validators update the dict in place
    values = model.__validator__.model_validate(dict(row)).model_dump()
    return hash_values(model, values)


def _model_fields(annotation) -> list:
    """Field names of the pydantic models in a type annotation, nested models included."""
    models = {}

    def collect(item):
        if isinstance(item, type) and issubclass(item, BaseModel):
            models[item] = None
        for arg in get_args(item):
            collect(arg)

    collect(annotation)
    return sorted(
        (
            {
                name: _model_fields(field.annotation)
                for name, field in model.model_fields.items()
            }
            for model in models
        ),
        key=lambda fields: dumps(fields, sort_keys=True),
    )


@cache
def table_fingerprint(model: "ScModel") -> str:
    """SHA-1 of the names and types of the hashed columns of a table.

    Covers the name and SQLAlchemy type class of each
    [hashed column][sc_crawler.content_hash.hashed_columns], and for the
    columns storing pydantic models as JSON, the field names of those
    models, nested models included. An SCD table has the same fingerprint as
    its standard table.

    Examples:
        >>> from sc_crawler.tables import Server
        >>> from sc_crawler.tables_scd import ServerScd
        >>> table_fingerprint(Server) == table_fingerprint(ServerScd)
        True
        >>> len(table_fingerprint(Server))
        40
    """
    table = standard_table(model)
    columns = []
    for name in hashed_columns(table):
        column = {
            "name": name,
            "type": type(table.__table__.columns[name].type).__name__,
        }
        fields = _model_fields(table.model_fields[name].annotation)
        if fields:
            column["fields"] = fields
        columns.append(column)
    return sha1(dumps(columns, sort_keys=True).encode()).hexdigest()


def current_table_versions(models: Iterable["ScModel"] = None) -> dict:
    """The `zzz_table_versions` rows describing hashes computed by this sc-crawler.

    Args:
        models: Tables to include. Defaults to all tables.

    Returns:
        Dict of the hash version row and the fingerprint of each table by name.
    """
    if models is None:
        from .tables import tables as models
    versions = {VERSION_ROW: str(CONTENT_HASH_VERSION)}
    for model in models:
        versions[standard_table(model).get_table_name()] = table_fingerprint(model)
    return versions


def read_table_versions(connection: Connection) -> dict:
    """Read the `zzz_table_versions` rows of a database by name."""
    from .tables import TableVersion

    return dict(connection.execute(select(TableVersion.name, TableVersion.value)).all())


def write_table_versions(connection: Connection, versions: dict) -> None:
    """Insert or replace rows of the `zzz_table_versions` table."""
    from .tables import TableVersion

    if not versions:
        return
    table = TableVersion.__table__
    connection.execute(delete(table).where(table.c.name.in_(list(versions))))
    connection.execute(
        table.insert(), [{"name": k, "value": v} for k, v in versions.items()]
    )


def outdated_tables(stored: dict, models: Sequence["ScModel"]) -> List["ScModel"]:
    """Tables whose stored hashes were computed with another version or fingerprint.

    Args:
        stored: The `zzz_table_versions` rows of a database by name.
        models: Tables to check.

    Returns:
        The given tables that are out of date, all of them if the hash version differs.
    """
    current = current_table_versions(models)
    if stored.get(VERSION_ROW) != current[VERSION_ROW]:
        return list(models)
    return [
        model
        for model in models
        if stored.get(model.get_table_name()) != current[model.get_table_name()]
    ]


def check_table_versions(engine: Engine, models: Sequence["ScModel"]) -> None:
    """Check that the stored hashes of the tables are up to date.

    Args:
        engine: Database engine.
        models: Standard tables to be read or written, also covering their SCD tables.

    Raises:
        ContentHashError: If `zzz_table_versions` is missing, or a table is out of date.
    """
    from .tables import TableVersion
    from .utils import database_name

    database = database_name(engine)
    if not inspect(engine).has_table(TableVersion.__tablename__):
        raise ContentHashError(
            f"No {TableVersion.__tablename__} table found in {database}: "
            "run `sc-crawler schemas upgrade` first."
        )
    with engine.connect() as connection:
        stored = read_table_versions(connection)
    outdated = outdated_tables(stored, models)
    if outdated:
        raise ContentHashError(
            f"The content hashes of {database} are out of date in "
            f"{', '.join(m.get_table_name() for m in outdated)}: "
            "run `sc-crawler rehash` first."
        )


def null_hash_error(
    model: "ScModel", database: str = "the database"
) -> ContentHashError:
    """Error for a row without a stored content hash."""
    table_name = standard_table(model).get_table_name()
    return ContentHashError(
        f"Found a row without content_hash in {model.get_table_name()} of "
        f"{database}: run `sc-crawler rehash --tables {table_name}` first."
    )


def set_content_hash(mapper, connection, target) -> None:
    """ORM event setting the content hash of rows inserted or updated through a session.

    A `content_hash` set on the object in the same flush is kept, otherwise it is
    computed from the object's columns.
    """
    if "content_hash" not in mapper.columns:
        return
    history = inspect(target).attrs.content_hash.history
    if history.added and target.content_hash is not None:
        return
    row = {attr.key: getattr(target, attr.key) for attr in mapper.column_attrs}
    target.content_hash = content_hash(type(target), row)


def _changed_hashes(model: "ScModel", rows: list, mismatches: dict) -> list:
    """Compare the stored hashes of rows with the computed ones.

    Args:
        model: Table (standard or SCD) of the rows.
        rows: Rows read with all columns of the table.
        mismatches: Primary keys of the rows with a missing or different hash
            are appended to its `null` and `differ` lists.

    Returns:
        The rows with a missing or different hash, with their computed hash.
    """
    pks = model.get_columns()["primary_keys"]
    changed = []
    for row in rows:
        new_hash = content_hash(model, row)
        if row["content_hash"] != new_hash:
            kind = "null" if row["content_hash"] is None else "differ"
            mismatches[kind].append({pk: row[pk] for pk in pks})
            changed.append((row, new_hash))
    return changed


def rehash_table(
    engine: Engine,
    model,
    write: bool,
    batch_size: int,
    progress: Progress,
) -> dict:
    """Recompute the content hashes of a table (standard or SCD) in batches.

    In an SCD table, only the latest version of each row is read and
    rehashed, as returned by the views over the SCD tables: only these are
    compared by their hashes. The older versions keep their stored hash, as
    written at the time, or `NULL`.

    Only the rows with a missing or different hash are updated, setting
    `observed_at` to itself, so that its `onupdate` default does not change it.

    Returns:
        Primary keys of the rows with a missing (`null`) or different (`differ`) hash.
    """
    table = model.__table__
    query = select(table)
    if standard_table(model) is not model:
        newer = table.alias("_newer")
        pks = standard_table(model).get_columns()["primary_keys"]
        query = query.where(
            ~exists().where(
                *[newer.c[pk] == table.c[pk] for pk in pks],
                newer.c.observed_at > table.c.observed_at,
            )
        )
    # the rows to be read, i.e. the rows of the view over an SCD table
    with engine.connect() as connection:
        total = connection.execute(
            select(func.count()).select_from(query.subquery())
        ).scalar()
    task_id = progress.add_task(model.get_table_name(), total=total)
    mismatches = {"null": [], "differ": []}
    if engine.dialect.name not in ("sqlite", "postgresql"):
        raise NotImplementedError(
            f"Unsupported database engine dialect: {engine.dialect.name}"
        )
    if engine.dialect.name == "sqlite":
        # page by rowid, as SQLite cannot write while a cursor reads the table
        # qualified, as the subquery of the newer versions has a rowid too
        rowid = literal_column(f"{table.name}.rowid")
        last = 0
        while True:
            with engine.begin() as connection:
                rows = (
                    connection.execute(
                        query.add_columns(rowid.label("_rowid"))
                        .where(rowid > last)
                        .order_by(rowid)
                        .limit(batch_size)
                    )
                    .mappings()
                    .all()
                )
                if not rows:
                    break
                changed = _changed_hashes(model, rows, mismatches)
                if write and changed:
                    connection.execute(
                        table.update()
                        .where(literal_column("rowid") == bindparam("_rowid"))
                        .values(
                            content_hash=bindparam("_hash"),
                            observed_at=table.c.observed_at,
                        ),
                        [{"_rowid": r["_rowid"], "_hash": h} for r, h in changed],
                    )
            last = rows[-1]["_rowid"]
            progress.update(task_id, advance=len(rows))
    elif engine.dialect.name == "postgresql":
        # stream the rows on a connection, and update them on another one by
        # joining a temporary table of the primary keys and new hashes
        pks = model.get_columns()["primary_keys"]
        new_hashes = Table(
            f"_rehash_{table.name}",
            MetaData(),
            *[Column(pk, table.c[pk].type) for pk in pks],
            Column("_hash", String),
            prefixes=["TEMPORARY"],
        )
        statement = (
            table.update()
            .where(and_(*[table.c[pk] == new_hashes.c[pk] for pk in pks]))
            .values(content_hash=new_hashes.c._hash, observed_at=table.c.observed_at)
        )
        with engine.connect() as read_connection, engine.connect() as connection:
            if write:
                # DDL constructs, as Table.create/drop would also create/drop the enum types
                with connection.begin():
                    connection.execute(CreateTable(new_hashes))
            result = read_connection.execution_options(
                stream_results=True, yield_per=batch_size
            ).execute(query)
            for rows in result.mappings().partitions():
                changed = _changed_hashes(model, rows, mismatches)
                if write and changed:
                    with connection.begin():
                        connection.execute(
                            new_hashes.insert(),
                            [
                                {**{pk: r[pk] for pk in pks}, "_hash": h}
                                for r, h in changed
                            ],
                        )
                        connection.execute(statement)
                        connection.execute(new_hashes.delete())
                progress.update(task_id, advance=len(rows))
            if write:
                # temporary tables are dropped only at the end of the session,
                # which the connection pool keeps open
                with connection.begin():
                    connection.execute(DropTable(new_hashes))
    return mismatches
