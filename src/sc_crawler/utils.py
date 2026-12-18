"""Utility functions, e.g. for hashing, database engines, and looking up tables and rows."""

from collections import defaultdict
from enum import Enum
from hashlib import sha1
from json import dumps, loads
from math import isinf
from typing import Any, Dict, Iterable, List, Optional, Union

from rich.progress import Progress
from sqlalchemy import tuple_
from sqlmodel import Session, create_engine, select

from .table_bases import ScModel

_HOURS_PER_MONTH = 730
"""Approximate number of hours in a month used for hourly-to-monthly price conversions."""

_GIB_TO_GB = (1024**3) / (1000**3)
"""Conversion factor from a size in GiB to a size in GB."""

_MIB_TO_MB = (1024**2) / (1000**2)
"""Conversion factor from MiB to MB (also applies to MiB/s to MB/s)."""

_MIB_PER_GIB = 1024
"""Number of mebibytes (MiB) in one gibibyte (GiB)."""

_MICROCENTS_PER_CURRENCY_UNIT = 100_000_000
"""Number of microcents in one currency unit (e.g. 1 USD = 100,000,000 microcents)."""


def jsoned_hash(*args, **kwargs):
    """Hash the JSON-dump of all positional and keyword arguments.

    Examples:
        >>> jsoned_hash(42)
        '0211c62419aece235ba19582d3cf7fd8e25f837c'
        >>> jsoned_hash(everything=42)
        '8f8a7fcade8cb632b856f46fc64c1725ee387617'
        >>> jsoned_hash(42, 42, everything=42)
        'f04a77f000d85929b13de04b436c60a1272dfbf5'
    """
    return sha1(
        dumps({"args": args, "kwargs": kwargs}, sort_keys=True).encode()
    ).hexdigest()


class HashLevels(Enum):
    """Granularity of [sc_crawler.utils.hash_database][]: one hash for the database, or one per table or row."""

    DATABASE = "database"
    TABLE = "table"
    ROW = "row"


def sc_json_serializer(x):
    """JSON serializer for SQLAlchemy engines writing Crawler JSON columns."""
    return dumps(x, default=lambda o: o.__json__(), allow_nan=False)


def create_sc_engine(connection_string: str, **kwargs):
    """Create a SQLAlchemy engine that can persist typed JSON model fields."""
    kwargs.setdefault("json_serializer", sc_json_serializer)
    return create_engine(connection_string, **kwargs)


def database_name(engine) -> str:
    """URL of the database without its password, for messages."""
    return engine.url.render_as_string(hide_password=True)


def hash_database(
    connection_string: str,
    level: HashLevels = HashLevels.DATABASE,
    progress: Optional[Progress] = None,
    exclude_tables: List[ScModel] = [],
) -> Union[str, dict]:
    """Hash the content of a database by the stored content hashes.

    The hash of a row combines its `content_hash` and `status`, so
    `observed_at` is not hashed. The table and database hashes are computed
    from the primary keys and row hashes of their rows.

    Args:
        connection_string: SQLAlchemy connection string to connect to the database.
        level: The level at which to apply hashing. Possible values are 'DATABASE' (default), 'TABLE', or 'ROW'.
        progress: Optional progress bar to track the status of the hashing.
        exclude_tables: Optional list of tables not to be hashed.

    Returns:
        A single SHA1 hash or dict of hashes, depending on the level.

    Raises:
        ContentHashError: If the stored hashes are out of date or missing.
    """
    from .content_hash import check_table_versions
    from .tables import tables as alltables

    tables_to_sync = [t for t in alltables if t not in exclude_tables]

    if progress:
        tables_task_id = progress.add_task("Hashing tables", total=len(tables_to_sync))

    engine = create_engine(connection_string)
    check_table_versions(engine, tables_to_sync)

    with Session(engine) as session:
        hashes = {}
        for table in tables_to_sync:
            table_name = table.get_table_name()
            hashes[table_name] = table.hash(session, progress=progress)
            if progress:
                progress.update(tables_task_id, advance=1)

    if level == HashLevels.TABLE:
        hashes = {k: jsoned_hash(v) for k, v in hashes.items()}

    if level == HashLevels.DATABASE:
        hashes = jsoned_hash(hashes)

    return hashes


def read_rows_by_keys(
    session: Session,
    model: ScModel,
    keys: List[str],
    progress: Progress,
    description: str,
) -> List[dict]:
    """Read full rows of a table by the JSON dump of their primary keys, in batches.

    Args:
        session: Database connection.
        model: Table of the rows.
        keys: Primary keys of the rows, as dumped by [pk_key][sc_crawler.table_bases.ScModel.pk_key].
        progress: Progress bar to track the reading.
        description: Name of the progress bar task.

    Returns:
        The rows as dicts, with their stored `content_hash` (left out of `model_dump`).
    """
    if not keys:
        return []
    pks = model.get_columns()["primary_keys"]
    key_columns = tuple_(*[getattr(model, pk) for pk in pks])
    task_id = progress.add_task(description, total=len(keys))
    rows = []
    for chunk in chunk_list(keys, 500):
        pk_values = [tuple(loads(key)[pk] for pk in pks) for key in chunk]
        found = session.exec(select(model).where(key_columns.in_(pk_values))).all()
        if len(found) != len(chunk):
            raise RuntimeError(
                f"Found {len(found)} of {len(chunk)} {model.get_table_name()} rows "
                "by their primary keys."
            )
        rows += [
            {**obj.model_dump(), "content_hash": obj.content_hash} for obj in found
        ]
        progress.update(task_id, advance=len(chunk))
    return rows


def chunk_list(items: List[Any], size: int) -> Iterable[List[Any]]:
    """Split a list into chunks of a specified size.

    Examples:
        >>> [len(x) for x in chunk_list(range(10), 3)]
        [3, 3, 3, 1]
    """
    for i in range(0, len(items), size):
        yield items[i : i + size]


def scmodels_to_dict(scmodels: List[ScModel], keys: List[str]) -> Dict[str, ScModel]:
    """Creates a dict indexed by key(s) of the ScModels of the list.

    When multiple keys are provided, each ScModel instance will be stored in
    the dict with all keys. If a key is a list, then each list element is
    considered (not recursively, only at first level) as a key.
    Conflict of keys is not checked.

    Args:
        scmodels: list of ScModel instances
        keys: a list of strings referring to ScModel fields to be used as keys

    Examples:
        >>> from sc_crawler.vendors import aws
        >>> scmodels_to_dict([aws], keys=["vendor_id", "name"])
        {'aws': Vendor...
    """
    data = {}
    for key in keys:
        for scmodel in scmodels:
            data_keys = getattr(scmodel, key)
            if not isinstance(data_keys, list):
                data_keys = [data_keys]
            for data_key in data_keys:
                data[data_key] = scmodel
    return data


def is_sqlite(session: Session) -> bool:
    """Checks if a SQLModel session is binded to a SQLite database."""
    return session.bind.dialect.name == "sqlite"


def is_postgresql(session: Session) -> bool:
    """Checks if a SQLModel session is binded to a PostgreSQL-like database.

    Dialect name is checked for PostgreSQL or CockroachDB."""
    return session.bind.dialect.name in ["postgresql", "cockroachdb"]


def float_inf_to_str(x: float) -> Union[float, str]:
    """Transform to string if a float is inf."""
    return "Infinity" if isinf(x) else x


def table_name_to_model(table_name: str) -> ScModel:
    """Return the ScModel schema for a table name."""
    from .tables import tables

    for table in tables:
        if table.get_table_name() == table_name:
            return table
    raise ValueError(f"Unknown table: {table_name}")


def get_row_by_pk(session: Session, model: ScModel, pks: dict) -> ScModel:
    """Get a row from a table definition by primary keys.

    Args:
        session: Connection for database connections.
        model: An ScModel schema definition with table reference.
        pks: Dictionary of all the primary keys for the row,.

    Returns:
        ScModel object read from the database.
    """
    q = select(model)
    for k, v in pks.items():
        q = q.where(getattr(model, k) == v)
    return session.exec(statement=q).one()


def nesteddefaultdict():
    """Recursive defaultdict.

    Examples:
        >>> foo = nesteddefaultdict()
        >>> foo["bar"]["baz"] = 43
        >>> from json import dumps
        >>> dumps(foo)
        '{"bar": {"baz": 43}}'
    """
    return defaultdict(nesteddefaultdict)


def list_search(items: List[dict], key: str, values: Union[Any, List[Any]]) -> dict:
    """Search for a dict in a list with the given key/value pair.

    When multiple values are provided, it will use the first field with a
    matching name with either keys.
    """
    if not isinstance(values, list):
        values = [values]
    return next((item for item in items if item[key] in values), None)


def convert_gb_to_mib(gb: int) -> int:
    """Convert gigabytes to mebibytes.

    Args:
        gb: Size in gigabytes (GB, decimal: 10^9 bytes).

    Returns:
        Size in mebibytes (MiB, binary: 2^20 bytes).
    """
    return int(gb * 1_000_000_000 / 1_048_576)
