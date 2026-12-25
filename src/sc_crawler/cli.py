"""The `sc-crawler` CLI functions.

Check `sc-crawler --help` for more details."""

import logging
from concurrent.futures import ProcessPoolExecutor, wait
from contextlib import AbstractContextManager, nullcontext, suppress
from datetime import UTC, datetime, timedelta
from enum import Enum, StrEnum
from json import dump as json_dump
from json import dumps, loads
from logging.handlers import QueueHandler, QueueListener
from multiprocessing import Queue, active_children, get_context
from multiprocessing.managers import BaseProxy
from os import environ
from pathlib import Path
from re import sub
from signal import SIG_IGN, SIGINT, SIGTERM, default_int_handler, signal
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from typing import List, Optional

import typer
from alembic import command
from cachier import set_global_params
from rich.console import Console
from rich.live import Live
from rich.panel import Panel
from rich.progress import (
    BarColumn,
    MofNCompleteColumn,
    Progress,
    TextColumn,
    TimeElapsedColumn,
)
from rich.table import Table
from rich.text import Text
from sqlalchemy import Engine, create_mock_engine, func, inspect, text
from sqlalchemy.engine import make_url
from sqlalchemy.engine.reflection import Inspector
from sqlalchemy.sql import quoted_name
from sqlmodel import Session, create_engine, select, update
from typing_extensions import Annotated

from . import __version__
from . import vendors as vendors_module
from .alembic_helpers import alembic_cfg, get_revision
from .description_ingestor import descriptions_data_path
from .insert import _primary_key_tuple, insert_items
from .inspector import inspector_data_path, inspector_task_images
from .logger import ProgressPanel, ScRichHandler, VendorProgressTracker, logger
from .lookup import benchmarks, compliance_frameworks, countries
from .parallel import BatchedProgress, scratch_session, share_progress_panel
from .sentry import before_send, sentry_capture_or_raise
from .table_fields import HashableJSON, Status
from .tables import (
    ArchiveRule,
    Benchmark,
    BenchmarkScore,
    ComplianceFramework,
    Country,
    Metadata,
    Vendor,
    tables,
)
from .tables_scd import ArchiveRuleScd, tables_scd
from .utils import (
    HashLevels,
    create_sc_engine,
    get_row_by_pk,
    hash_database,
    table_name_to_model,
)
from .workload_profile_scores import recompute_workload_profiles

supported_vendors = [
    vendor[1]
    for vendor in vars(vendors_module).items()
    if isinstance(vendor[1], Vendor)
]
Vendors = Enum("VENDORS", {k.vendor_id: k.vendor_id for k in supported_vendors})

cli = typer.Typer()

engine_to_dialect = {
    "postgresql": "postgresql+psycopg2://",
    "mysql": "mysql+pymysql://",
    "sqlite": "sqlite://",
    "oracle": "oracle+cx_oracle://",
    "sqlserver": "mssql+pyodbc://",
}
Engines = Enum("ENGINES", {k: k for k in engine_to_dialect.keys()})

log_levels = list(logging.getLevelNamesMapping().keys())
LogLevels = StrEnum("LOGLEVELS", {k: k for k in log_levels})

supported_records = [r[10:] for r in dir(Vendor) if r.startswith("inventory_")]
Records = Enum("RECORDS", {k: k for k in supported_records})

table_names = [t.get_table_name() for t in tables]
Tables = Enum("TABLES", {k: k for k in table_names})


alembic_app = typer.Typer()
cli.add_typer(
    alembic_app, name="schemas", help="Database migration utilities using Alembic."
)

metadata_app = typer.Typer()
cli.add_typer(metadata_app, name="metadata", help="Read and write database metadata.")

options = SimpleNamespace(
    connection_string=Annotated[
        str, typer.Option(help="Database URL with SQLAlchemy dialect.")
    ],
    revision=Annotated[
        str,
        typer.Option(
            help="Target revision passed to Alembic. Use 'heads' to get to the most recent version."
        ),
    ],
    scd=Annotated[
        bool,
        typer.Option(help="Migrate the SCD tables instead of the standard tables."),
    ],
    sql=Annotated[
        bool,
        typer.Option(help="Dry-run, printing the SQL commands instead of running."),
    ],
)

if environ.get("SENTRY_DSN"):
    import sentry_sdk

    sentry_sdk.init(
        traces_sample_rate=1.0,
        profiles_sample_rate=1.0,
        before_send=before_send,
    )


@alembic_app.command()
def create(
    connection_string: Annotated[
        Optional[str], typer.Option(help="Database URL with SQLAlchemy dialect.")
    ] = None,
    dialect: Annotated[
        Optional[Engines],
        typer.Option(
            help="SQLAlchemy dialect to use for generating CREATE TABLE statements."
        ),
    ] = None,
    scd: Annotated[
        bool, typer.Option(help="If SCD Type 2 tables should be also created.")
    ] = False,
):
    """
    Print the database schema in a SQL dialect.

    Either `connection_string` or `dialect` is to be provided to decide
    what SQL dialect to use to generate the CREATE TABLE (and related)
    SQL statements.
    """
    if connection_string is None and dialect is None:
        print("Either connection_string or dialect parameters needs to be provided!")
        raise typer.Exit(code=1)
    if dialect:
        url = engine_to_dialect[dialect.value]
    else:
        url = connection_string

    def metadata_dump(sql, *_args, **_kwargs):
        typer.echo(str(sql.compile(dialect=engine.dialect)) + ";")

    engine = create_mock_engine(url, metadata_dump)
    if scd:
        for table in tables_scd:
            table.__table__.create(engine)
    else:
        for table in tables:
            table.__table__.create(engine)


@alembic_app.command()
def current(
    connection_string: options.connection_string = "sqlite:///sc-data-all.db",
    scd: options.scd = False,
):
    """
    Show current database revision.
    """
    engine = create_engine(connection_string)
    with engine.begin() as connection:
        command.current(alembic_cfg(connection, scd))


@alembic_app.command()
def upgrade(
    connection_string: options.connection_string = "sqlite:///sc-data-all.db",
    revision: options.revision = "heads",
    scd: options.scd = False,
    sql: options.sql = False,
):
    """
    Upgrade the database schema to a given (default: most recent) revision.
    """
    engine = create_engine(connection_string)
    with engine.begin() as connection:
        command.upgrade(alembic_cfg(connection, scd), revision, sql)


@alembic_app.command()
def downgrade(
    connection_string: options.connection_string = "sqlite:///sc-data-all.db",
    revision: options.revision = "-1",
    scd: options.scd = False,
    sql: options.sql = False,
):
    """
    Downgrade the database schema to a given (default: previous) revision.
    """
    engine = create_engine(connection_string)
    with engine.begin() as connection:
        command.downgrade(alembic_cfg(connection, scd), revision, sql)


@alembic_app.command()
def stamp(
    connection_string: options.connection_string = "sqlite:///sc-data-all.db",
    revision: options.revision = "heads",
    scd: options.scd = False,
    sql: options.sql = False,
):
    """
    Set the migration revision mark in the database to a specified revision. Set to "heads" if the database schema is up-to-date.
    """
    engine = create_engine(connection_string)
    with engine.begin() as connection:
        command.stamp(alembic_cfg(connection, scd), revision, sql)


@alembic_app.command()
def autogenerate(
    connection_string: options.connection_string = "sqlite:///sc-data-all.db",
    message: Annotated[
        str,
        typer.Option(
            help="Revision message, e.g. the sparecores-crawler version number."
        ),
    ] = "empty message",
):
    """
    Autogenerate a migrations script based on the current state of a database.
    """
    engine = create_engine(connection_string)
    with engine.begin() as connection:
        command.revision(
            alembic_cfg(connection=connection), autogenerate=True, message=message
        )


@metadata_app.command(name="set")
def metadata_set(
    entries: Annotated[
        Optional[List[str]],
        typer.Argument(
            help="Metadata as key=value pairs, e.g. publisher='Spare Cores' license=BSL.",
        ),
    ] = None,
    connection_string: options.connection_string = "sqlite:///sc-data-all.db",
):
    """Write metadata key/value pairs into the database.

    Always sets `sc_crawler_version` and `published_at`. When running in a GitHub
    Actions workflow, also sets `published_by` to the GitHub Actions run URL.
    Additional key/value pairs can be passed as positional arguments.
    """
    engine = create_engine(connection_string)
    Metadata.metadata.create_all(engine, tables=[Metadata.__table__])
    now = datetime.now(UTC)
    rows = [
        Metadata(key="sc_crawler_version", value=__version__),
        Metadata(key="published_at", value=str(now)),
    ]
    gh_vars = ("GITHUB_SERVER_URL", "GITHUB_REPOSITORY", "GITHUB_RUN_ID")
    if all(v in environ for v in gh_vars):
        rows.append(
            Metadata(
                key="published_by",
                value="{}/{}/actions/runs/{}".format(*[environ[v] for v in gh_vars]),
            )
        )
    for item in entries or []:
        key, _, value = item.partition("=")
        rows.append(Metadata(key=key.strip(), value=value.strip()))
    with Session(engine) as session:
        for row in rows:
            session.merge(row)
        session.commit()


def _assert_metadata(engine: Engine):
    """Assert that the metadata table exists in the database."""
    if not inspect(engine).has_table("_metadata"):
        print("Metadata table not found in database.")
        raise typer.Exit(code=1)
    return True


@metadata_app.command(name="get")
def metadata_get(
    connection_string: options.connection_string = "sqlite:///sc-data-all.db",
):
    """Print all metadata key/value pairs stored in the database."""
    engine = create_engine(connection_string)
    _assert_metadata(engine)
    with Session(engine) as session:
        rows = session.exec(select(Metadata)).all()
    table = Table("Key", "Value")
    for row in rows:
        table.add_row(row.key, row.value)
    Console().print(table)


@metadata_app.command(name="delete")
def metadata_delete(
    keys: Annotated[List[str], typer.Argument(help="Metadata key(s) to delete.")],
    connection_string: options.connection_string = "sqlite:///sc-data-all.db",
):
    """Delete one or more metadata entries by key."""
    engine = create_engine(connection_string)
    _assert_metadata(engine)
    with Session(engine) as session:
        for key in keys:
            row = session.get(Metadata, key)
            if row is None:
                raise typer.BadParameter(f"Key {key!r} not found in metadata.")
            session.delete(row)
        session.commit()


@cli.command(name="hash")
def hash_command(
    connection_string: options.connection_string = "sqlite:///sc-data-all.db",
):
    """Print the hash of the content of a database."""
    print(hash_database(connection_string))


@cli.command()
def copy(
    source: Annotated[
        str,
        typer.Option(
            help="Database URL (SQLAlchemy connection string) that is to be copied to `target`."
        ),
    ],
    target: Annotated[
        str,
        typer.Option(
            help="Database URL (SQLAlchemy connection string) that is to be populated with the content of `source`."
        ),
    ],
    exclude_status: Annotated[
        List[Status],
        typer.Option(
            case_sensitive=False,
            help="Leave out the rows with this status, e.g. `archived`. Can be specified multiple times.",
        ),
    ] = [],
):
    """Copy the standard Crawler tables of a database into a blank database.

    All rows are copied by default. Use `--exclude-status` to leave out rows,
    e.g. the archived records that are kept only for history. Rows referencing
    a left out row (e.g. the zones of an excluded region) are also left out.
    """

    source_engine = create_engine(source, pool_pre_ping=True)
    target_engine = create_sc_engine(target, pool_pre_ping=True)

    for table in tables:
        table.__table__.create(target_engine)

    progress = Progress(
        TimeElapsedColumn(),
        TextColumn("{task.description}"),
        BarColumn(),
        MofNCompleteColumn(),
    )
    panel = Panel(progress, title="Copying tables", expand=False)

    # primary keys of the left out rows per referenced table name, to also leave
    # out the rows referencing them
    left_out = {
        fk.referred_table.name: []
        for table in tables
        for fk in table.__table__.foreign_key_constraints
    }
    # stream the rows from the source and bulk insert them into the blank
    # target in a single transaction
    with (
        Live(panel),
        source_engine.connect() as source_connection,
        target_engine.begin() as target_connection,
    ):
        # tables are ordered so that referenced tables come first
        for table in tables:
            table_name = table.get_table_name()
            pid = progress.add_task(f"Copying {table_name}(s)", total=None)
            # (referencing columns, referenced values of the left out rows)
            references = [
                (
                    fk.column_keys,
                    {
                        tuple(row[e.column.name] for e in fk.elements)
                        for row in left_out[fk.referred_table.name]
                    },
                )
                for fk in table.__table__.foreign_key_constraints
                if exclude_status
            ]
            copied = 0
            query = select(table.__table__)
            primary_keys = table.get_columns()["primary_keys"]
            # rows differing only in the key order of a JSON primary key become
            # duplicates when validated, so keep the last observed one
            dedupe = any(
                isinstance(column.type, HashableJSON)
                for column in table.__table__.primary_key
            )
            if dedupe:
                query = query.order_by(table.__table__.c.observed_at.desc())
            seen = set()
            result = source_connection.execution_options(yield_per=10_000).execute(
                query
            )
            for rows in result.mappings().partitions():
                if exclude_status:
                    kept = []
                    for row in rows:
                        if row["status"] in exclude_status or any(
                            tuple(row[c] for c in columns) in values
                            for columns, values in references
                        ):
                            if table_name in left_out:
                                left_out[table_name].append(
                                    {pk: row[pk] for pk in primary_keys}
                                )
                        else:
                            kept.append(row)
                    rows = kept
                # PostgreSQL JSONB columns lose the key order and older rows
                # might miss new JSON fields, so normalize as when inserted
                rows = [
                    table.__validator__.model_validate(dict(row)).model_dump()
                    for row in rows
                ]
                if dedupe:
                    unique = []
                    for row in rows:
                        key = _primary_key_tuple(row, primary_keys)
                        if key not in seen:
                            seen.add(key)
                            unique.append(row)
                    rows = unique
                if rows:
                    target_connection.execute(table.__table__.insert(), rows)
                copied += len(rows)
                progress.update(pid, completed=copied)
            progress.update(pid, total=copied)
        command.stamp(alembic_cfg(target_connection), "heads")


@cli.command()
def sync(
    source: Annotated[
        str,
        typer.Option(
            help="Database URL (SQLAlchemy connection string) to sync to `update` based on `target`."
        ),
    ],
    target: Annotated[
        str,
        typer.Option(
            help="Database URL (SQLAlchemy connection string) to compare with `source`."
        ),
    ],
    dry_run: Annotated[
        bool,
        typer.Option(help="Stop after comparing the databases, do NOT insert rows."),
    ] = False,
    scd: Annotated[
        bool,
        typer.Option(help="Sync the changes to the SCD tables."),
    ] = False,
    sync_tables: Annotated[
        List[Tables],
        typer.Option(help="Tables to be synced. Can be specified multiple times."),
    ] = table_names,
    log_changes_path: Annotated[
        Path,
        typer.Option(
            help="Optional file path to log the list of new/updated/deleted records."
        ),
    ] = None,
    log_changes_tables: Annotated[
        List[Tables],
        typer.Option(
            help="New/updated/deleted rows of a table to be logged. Can be specified multiple times."
        ),
    ] = table_names,
):
    """Sync a database to another one.

    Hashing both the `source` and the `target` databases, then
    comparing hashes and marking for syncing the following records:

    - new (rows with primary keys found in `source`, but not found in `target`)

    - update (rows with different values in `source` and in `target`).

    - inactive (rows with primary keys found in `target`, but not found in
      `source`). Rows already archived in `target` are left unchanged, and
      rows matching an archive rule are marked as archived instead of inactive.

    The archive rules (see `sc_crawler.archive_rules`) are also checked: the
    rules of the synced tables referring to records found in neither database
    are reported.

    The records marked for syncing are written to the `target` database's
    standard or SCD tables. When updating the SCD tables, the hashing still
    happens on the standard tables/views, which are probably based on the
    most recent records of the SCD tables.
    """

    source_engine = create_engine(source, pool_pre_ping=True)
    target_engine = create_sc_engine(target, pool_pre_ping=True)

    # compare source and target database revisions, halt if not matching
    with source_engine.connect() as connection:
        current_rev = get_revision(connection)
    with target_engine.begin() as connection:
        target_rev = get_revision(connection)
    if current_rev != target_rev:
        print(
            "Database revisions do NOT match, so not risking the sync. "
            "Upgrade the database(s) before trying again!"
        )
        raise typer.Exit(code=1)

    ps = Progress(
        TimeElapsedColumn(),
        TextColumn("{task.description}"),
        BarColumn(),
        MofNCompleteColumn(),
    )
    pt = Progress(
        TimeElapsedColumn(),
        TextColumn("{task.description}"),
        BarColumn(),
        MofNCompleteColumn(),
    )
    g = Table.grid(padding=1)
    g.add_row(
        Panel(ps, title="Hashing source database"),
        Panel(pt, title="Hashing target database"),
    )

    exclude_tables = [
        t for t in tables if t.get_table_name() not in [t.value for t in sync_tables]
    ]
    with Live(g):
        source_hash = hash_database(
            source, level=HashLevels.ROW, progress=ps, exclude_tables=exclude_tables
        )
        target_hash = hash_database(
            target, level=HashLevels.ROW, progress=pt, exclude_tables=exclude_tables
        )
    actions = {
        k: {table: [] for table in source_hash.keys()}
        for k in ["update", "new", "deleted"]
    }

    # enable logging
    channel = ScRichHandler()
    formatter = logging.Formatter("%(message)s")
    channel.setFormatter(formatter)
    logger.setLevel(logging.INFO)
    logger.addHandler(channel)

    ps = Progress(
        TimeElapsedColumn(),
        TextColumn("{task.description}"),
        BarColumn(),
        MofNCompleteColumn(),
    )
    pt = Progress(
        TimeElapsedColumn(),
        TextColumn("{task.description}"),
        BarColumn(),
        MofNCompleteColumn(),
    )
    g = Table.grid(padding=1)
    g.add_row(
        Panel(ps, title="Comparing source database with target"),
        Panel(pt, title="Comparing target database with source"),
    )
    with Live(g):
        # compare new records with old
        with Session(source_engine) as session:
            tables_task_id = ps.add_task("Comparing tables", total=len(source_hash))
            for table_name, items in source_hash.items():
                table_task_id = ps.add_task(table_name, total=len(items))
                model = table_name_to_model(table_name)
                for pks_json, item in items.items():
                    action = None
                    try:
                        if item != target_hash[table_name][pks_json]:
                            action = "update"
                    except KeyError:
                        action = "new"
                    if action:
                        # get the new version of the record from the
                        # source database and store as JSON for future update
                        obj = get_row_by_pk(session, model, loads(pks_json))
                        actions[action][table_name].append(obj.model_dump())
                    ps.update(table_task_id, advance=1)
                ps.update(tables_task_id, advance=1)

        # compare old records with new
        with Session(target_engine) as session:
            tables_task_id = pt.add_task("Comparing tables", total=len(target_hash))
            for table_name, items in target_hash.items():
                table_task_id = pt.add_task(table_name, total=len(items))
                model = table_name_to_model(table_name)
                missing = [k for k in items if k not in source_hash[table_name]]
                if missing:
                    # look up the status of all rows at once instead of
                    # loading the rows found only in the target one by one
                    pks = model.get_columns()["primary_keys"]
                    rows = session.exec(
                        select(*[getattr(model, pk) for pk in pks], model.status)
                    )
                    statuses = {
                        model.pk_key(dict(zip(pks, row[:-1]))): row[-1] for row in rows
                    }
                for key in missing:
                    # archived rows are kept as-is, the others are set to
                    # ARCHIVED or INACTIVE unless already having that status
                    if statuses[key] == Status.ARCHIVED:
                        continue
                    pk = loads(key)
                    status = Status.INACTIVE
                    if model.is_archived(pk):
                        status = Status.ARCHIVED
                    if statuses[key] != status:
                        obj = get_row_by_pk(session, model, pk).model_dump()
                        obj["status"] = status
                        obj["observed_at"] = datetime.now(UTC)
                        actions["deleted"][table_name].append(obj)
                pt.update(table_task_id, advance=len(items))
                pt.update(tables_task_id, advance=1)

    # check if the records referenced by the archive rules exist
    with Session(source_engine) as source_session:
        with Session(target_engine) as target_session:
            for message in ArchiveRule.find_unmatched(
                [source_session, target_session], list(source_hash.keys())
            ):
                logger.warning(message)

    stats = {ka: {ki: len(vi) for ki, vi in va.items()} for ka, va in actions.items()}
    table = Table(title="Sync results")
    table.add_column("Table", no_wrap=True)
    table.add_column("New rows", justify="right")
    table.add_column("Updated rows", justify="right")
    table.add_column("Deleted/archived rows", justify="right")
    for table_name in source_hash.keys():
        table.add_row(
            table_name,
            str(stats["new"][table_name]),
            str(stats["update"][table_name]),
            str(stats["deleted"][table_name]),
        )
    console = Console()
    console.print(table)

    # log changes
    if log_changes_path:
        with open(log_changes_path, "w") as log_file:
            for table_name, _ in source_hash.items():
                if table_name in [t.value for t in log_changes_tables]:
                    if (
                        actions["new"][table_name]
                        or actions["update"][table_name]
                        or actions["deleted"][table_name]
                    ):
                        model = table_name_to_model(table_name)
                        pks = model.get_columns()["primary_keys"]
                        log_file.write(f"\n### {table_name}\n\n")
                        for action_types in ["new", "update", "deleted"]:
                            for item in actions[action_types][table_name]:
                                identifier = "/".join(_primary_key_tuple(item, pks))
                                log_file.write(
                                    f"- {action_types.title()}: {identifier}\n"
                                )

    if not dry_run:
        progress = Progress(
            TimeElapsedColumn(),
            TextColumn("{task.description}"),
            BarColumn(),
            MofNCompleteColumn(),
        )
        panel = Panel(progress, title="Updating target", expand=False)
        with Live(panel), Session(target_engine) as session:
            for table_name, _ in source_hash.items():
                model = table_name_to_model(table_name)
                if scd:
                    model = model.get_scd()
                items = (
                    actions["new"][table_name]
                    + actions["update"][table_name]
                    + actions["deleted"][table_name]
                )
                if len(items):
                    insert_items(model, items, session=session, progress=progress)
                    logger.info("Updated %d %s(s) rows" % (len(items), table_name))
            session.commit()


@cli.command()
def dump(
    connection_string: Annotated[
        str,
        typer.Option(
            help="Database URL (SQLAlchemy connection string) to export from."
        ),
    ],
    output_directory: Annotated[
        Path,
        typer.Option(help="Directory path where JSON files will be written."),
    ] = Path("."),
    dump_tables: Annotated[
        Optional[List[str]],
        typer.Option(
            help="Tables to be dumped. Can be specified multiple times. Defaults to all tables."
        ),
    ] = None,
    ignored: Annotated[
        List[str],
        typer.Option(
            help="Column names to exclude from JSON output. Can be specified multiple times."
        ),
    ] = ["observed_at"],
):
    """
    Export database records to JSON files organized by primary keys.

    Each record is written as a pretty-printed JSON file in a folder
    hierarchy based on the primary key values. For example, a server
    record with vendor_id='aws' and server_id='t3.small' would be
    written to: `output_directory/server/aws/t3.small.json`
    """
    channel = ScRichHandler()
    formatter = logging.Formatter("%(message)s")
    channel.setFormatter(formatter)
    logger.setLevel(logging.INFO)
    logger.addHandler(channel)

    engine = create_engine(connection_string, pool_pre_ping=True)
    inspector = Inspector.from_engine(engine)
    available_tables = inspector.get_table_names()
    if dump_tables is None:
        tables_to_dump = available_tables
    else:
        tables_to_dump = [t for t in dump_tables if t in available_tables]
    if not tables_to_dump:
        logger.warning("No tables to dump.")
        raise typer.Exit()

    progress = Progress(
        TimeElapsedColumn(),
        TextColumn("{task.description}"),
        BarColumn(),
        MofNCompleteColumn(),
    )
    panel = Panel(progress, title="Dumping tables", expand=False)
    with Live(panel), engine.connect() as connection:
        tables_task = progress.add_task("Overall progress", total=len(tables_to_dump))
        for table_name in tables_to_dump:
            pk_constraint = inspector.get_pk_constraint(table_name)
            pk_columns = pk_constraint.get("constrained_columns", [])

            # record table schema
            table_dir = output_directory / table_name
            table_dir.mkdir(parents=True, exist_ok=True)
            schema_file = table_dir / "_schema.json"
            columns_info = inspector.get_columns(table_name)
            schema = {
                "table_name": table_name,
                "columns": [
                    {
                        "name": col["name"],
                        "type": str(col["type"]),
                        "nullable": col.get("nullable", True),
                        "default": (
                            str(col["default"])
                            if col.get("default") is not None
                            else None
                        ),
                        # no support for this in SQLite, though
                        "comment": col.get("comment"),
                    }
                    for col in columns_info
                ],
                "primary_key": pk_columns,
                "foreign_keys": [
                    {
                        "constrained_columns": fk["constrained_columns"],
                        "referred_table": fk["referred_table"],
                        "referred_columns": fk["referred_columns"],
                    }
                    for fk in inspector.get_foreign_keys(table_name)
                ],
                "unique_constraints": [
                    {"name": uc.get("name"), "columns": uc["column_names"]}
                    for uc in inspector.get_unique_constraints(table_name)
                ],
                "indexes": [
                    {
                        "name": idx["name"],
                        "columns": idx["column_names"],
                        "unique": idx.get("unique", False),
                    }
                    for idx in inspector.get_indexes(table_name)
                ],
            }
            with open(schema_file, "w") as f:
                json_dump(schema, f, indent=2)

            if not pk_columns:
                logger.warning(f"Table '{table_name}' has no primary key, skipping.")
                progress.update(tables_task, advance=1)
                continue

            count_result = connection.execute(
                text(f"SELECT COUNT(*) FROM {quoted_name(table_name, quote=True)}")
            )
            row_count = count_result.scalar()
            if row_count == 0:
                logger.warning(f"Table '{table_name}' is empty, skipping.")
                progress.update(tables_task, advance=1)
                continue

            table_task = progress.add_task(f"{table_name}", total=row_count)
            result = connection.execute(
                text(f"SELECT * FROM {quoted_name(table_name, quote=True)}")
            )
            column_names = list(result.keys())
            # SQLite stores all nested objects as JSON strings that we need to parse back to objects
            json_columns = {
                col["name"] for col in columns_info if "JSON" in str(col["type"])
            }

            for row in result:
                row_dict = dict(zip(column_names, row))
                # try to parse JSON strings back to nested objects
                for col_name in json_columns:
                    if col_name in row_dict and row_dict[col_name] is not None:
                        if isinstance(row_dict[col_name], str):
                            with suppress(Exception):
                                row_dict[col_name] = loads(row_dict[col_name])
                for ignored_col in ignored:
                    row_dict.pop(ignored_col, None)
                # sanitize PK values for safe file paths (replace non-word chars)
                pk_values = [sub(r"[^\w]", "_", str(row_dict[pk])) for pk in pk_columns]
                file_path = output_directory / table_name
                if len(pk_values) > 1:
                    file_path = file_path / Path(*pk_values[:-1])
                file_path = file_path / f"{pk_values[-1]}.json"
                file_path.parent.mkdir(parents=True, exist_ok=True)
                with open(file_path, "w") as f:
                    json_dump(row_dict, f, indent=2)
                progress.update(table_task, advance=1)
            progress.update(tables_task, advance=1)

    logger.info(f"Dumped {len(tables_to_dump)} table(s) to '{output_directory}'")


def _pull_vendor(
    vendor: Vendor,
    session_context: AbstractContextManager[Session],
    records: List[Records],
    full_run: bool,
    progress_panel: ProgressPanel,
) -> bool:
    """Pull and commit the records of a vendor.

    Returns:
        False if the vendor failed, and the error was reported to Sentry.
    """
    # the merged vendor's columns cannot be read after a failed flush,
    # nor after its session was closed
    unmerged_vendor = vendor

    def on_error():
        unmerged_vendor.log(
            f"Skipping vendor {unmerged_vendor.vendor_id} due to vendor API error.",
            logging.ERROR,
        )
        # remove the stale progress bars and stop the vendor's timer
        vendor.progress_tracker.fail_vendor()

    with sentry_capture_or_raise(vendor=vendor, on_error=on_error):
        logger.info("Starting to collect data from vendor: " + vendor.vendor_id)
        with session_context as session:
            vendor = session.merge(vendor)
            # register session to the Vendor so that dependen objects can auto-merge
            vendor.session = session
            # register progress bars so that helpers can update
            vendor.progress_tracker = VendorProgressTracker(
                vendor=vendor, progress_panel=progress_panel
            )
            vendor.progress_tracker.start_vendor(total=len(records))
            if Records.compliance_frameworks in records:
                vendor.inventory_compliance_frameworks()
            if Records.regions in records:
                vendor.inventory_regions()
            if Records.zones in records:
                vendor.inventory_zones()
            if Records.storages in records:
                vendor.inventory_storages()
            if Records.servers in records:
                vendor.inventory_servers()
            if Records.server_prices in records:
                vendor.inventory_server_prices()
            if Records.server_prices_spot in records:
                vendor.inventory_server_prices_spot()
            if Records.storage_prices in records:
                vendor.inventory_storage_prices()
            if Records.traffic_prices in records:
                vendor.inventory_traffic_prices()
            if Records.ipv4_prices in records:
                vendor.inventory_ipv4_prices()
            if Records.database_storages in records:
                vendor.inventory_database_storages()
            if Records.databases in records:
                vendor.inventory_databases()
            if Records.database_prices in records:
                vendor.inventory_database_prices()
            if Records.database_storage_prices in records:
                vendor.inventory_database_storage_prices()
            # reset current step name
            vendor.progress_tracker.update_vendor(step="✔")
            session.merge(vendor)
            session.commit()
        # Sentry alerts if a vendor had no successful full pull for 3+6 hours
        if (
            full_run
            and environ.get("SENTRY_DSN")
            and environ.get("SENTRY_ENVIRONMENT") == "production"
        ):
            from sentry_sdk.crons import MonitorStatus, capture_checkin

            capture_checkin(
                monitor_slug=f"crawler-pull-{unmerged_vendor.vendor_id}",
                status=MonitorStatus.OK,
                monitor_config={
                    "schedule": {
                        "type": "interval",
                        "value": 3,
                        "unit": "hour",
                    },
                    # minutes
                    "checkin_margin": 6 * 60,
                },
            )
        return True
    return False


def _init_vendor_process(
    log_queue: Queue, log_level: str, cache: bool, cache_ttl: int
) -> None:
    """Set up caching, and logging through the main process."""
    # the main process stops the vendor processes when interrupted
    signal(SIGINT, SIG_IGN)
    set_global_params(caching_enabled=cache, stale_after=timedelta(minutes=cache_ttl))
    logger.setLevel(log_level)
    logger.addHandler(QueueHandler(log_queue))


def _pull_vendor_in_process(
    vendor_id: str,
    database: str,
    folder: str,
    record_names: List[str],
    full_run: bool,
    vendors_progress: BaseProxy,
    tasks_progress: BaseProxy,
) -> bool:
    """Run `_pull_vendor` on a scratch copy of the vendor's rows."""
    vendor = next(v for v in supported_vendors if v.vendor_id == vendor_id)
    records = [Records(name) for name in record_names]
    models = tables
    # skip copying the benchmark scores (90% of the database) when not used, but
    # not the other tables: they are small, and the steps also use and update
    # tables other than their own, e.g. the aws spot prices the status of servers
    if Records.servers not in records and Records.databases not in records:
        models = [t for t in tables if t is not BenchmarkScore]
    try:
        return _pull_vendor(
            vendor,
            scratch_session(database, folder, vendor_id, models),
            records,
            full_run,
            SimpleNamespace(
                vendors=BatchedProgress(vendors_progress),
                tasks=BatchedProgress(tasks_progress),
                metadata=None,
            ),
        )
    except Exception:
        # not all SDK exceptions can be sent to the main process
        logger.exception("Failed to pull vendor: " + vendor_id)
        return False


@cli.command()
def pull(
    connection_string: options.connection_string = "sqlite:///sc-data-all.db",
    include_vendor: Annotated[
        List[Vendors],
        typer.Option(help="Enabled data sources. Can be specified multiple times."),
    ] = [v.vendor_id for v in supported_vendors],
    exclude_vendor: Annotated[
        List[Vendors],
        typer.Option(help="Disabled data sources. Can be specified multiple times."),
    ] = [],
    include_records: Annotated[
        List[Records],
        typer.Option(
            help="Database records to be updated. Can be specified multiple times."
        ),
    ] = supported_records,
    exclude_records: Annotated[
        List[Records],
        typer.Option(
            help="Database records NOT to be updated. Can be specified multiple times."
        ),
    ] = [],
    log_level: Annotated[
        LogLevels, typer.Option(help="Log level threshold.")
    ] = LogLevels.INFO,
    cache: Annotated[
        bool,
        typer.Option(help="Enable or disable caching of all vendor API calls on disk."),
    ] = False,
    cache_ttl: Annotated[
        int,
        typer.Option(help="Cache Time-to-live in minutes. Defaults to one day."),
    ] = 60 * 24,  # 1 day
    jobs: Annotated[
        int,
        typer.Option(
            min=1,
            help="Number of vendors to pull in parallel, each in its own process. Only SQLite files are supported when more than 1.",
        ),
    ] = 1,
):
    """
    Pull data from available vendor APIs and store in a database.

    As the last step, the archive rules (see `sc_crawler.archive_rules`) are
    stored in the database, and the records they match are marked as archived.

    Vendor API calls are optionally cached as Pickle objects in `~/.cachier`.
    """

    if jobs > 1:
        url = make_url(connection_string)
        if (
            url.get_backend_name() != "sqlite"
            or not url.database
            or ":memory:" in url.database
        ):
            raise typer.BadParameter("--jobs needs an SQLite file as the database.")

    # cachier caches by default, so need to disable explicitly
    set_global_params(
        caching_enabled=cache,
        stale_after=timedelta(minutes=cache_ttl),
    )

    # enable logging
    channel = ScRichHandler()
    formatter = logging.Formatter("%(message)s")
    channel.setFormatter(formatter)
    logger.setLevel(log_level)
    logger.addHandler(channel)

    # filter vendors
    vendors = [
        vendor
        for vendor in supported_vendors
        if (
            vendor.vendor_id in [iv.value for iv in include_vendor]
            and vendor.vendor_id not in [ev.value for ev in exclude_vendor]
        )
    ]

    # filter reocrds
    records = [r for r in include_records if r not in exclude_records]
    # spot runs pull each vendor too, so only full runs report to Sentry Crons
    full_run = len(set(records)) == len(supported_records)

    pbars = ProgressPanel()
    with Live(pbars.panels):
        # show CLI arguments in the Metadata panel
        pbars.metadata.append(Text("Data sources: ", style="bold"))
        pbars.metadata.append(Text(", ".join([x.vendor_id for x in vendors]) + " "))
        pbars.metadata.append(Text("Updating records: ", style="bold"))
        pbars.metadata.append(Text(", ".join([x.value for x in records]) + "\n"))
        pbars.metadata.append(Text("Connection type: ", style="bold"))
        pbars.metadata.append(Text(connection_string.split(":")[0]))
        pbars.metadata.append(Text(" Cache: ", style="bold"))
        if cache:
            pbars.metadata.append(Text("Enabled (" + str(cache_ttl) + "m)"))
        else:
            pbars.metadata.append(Text("Disabled"))
        pbars.metadata.append(Text(" Time: ", style="bold"))
        pbars.metadata.append(Text(str(datetime.now())))

        # alembic upgrade to ensure using the most recent version of the schemas
        engine = create_sc_engine(connection_string, pool_pre_ping=True)
        with engine.begin() as connection:
            command.upgrade(alembic_cfg(connection, force_logging=False), "heads")

        with Session(engine) as session:
            # reset status of static objects to phase out old records
            # these records can be set INACTIVE as will be all overwritten in the next lines
            static_models = [ComplianceFramework, Country, Benchmark, ArchiveRule]
            # we can only reset vendors in case of a full run
            if len(vendors) == len(supported_vendors):
                static_models.append(Vendor)
            for model in static_models:
                session.exec(
                    update(model)
                    .where(model.status != Status.ARCHIVED)
                    .values(status=Status.INACTIVE)
                )
            # add/merge static objects to database
            for compliance_framework in compliance_frameworks.values():
                session.merge(compliance_framework)
            logger.info("%d Compliance Frameworks synced." % len(compliance_frameworks))
            for country in countries.values():
                session.merge(country)
            logger.info("%d Countries synced." % len(countries))
            task_images = inspector_task_images()
            measured_benchmarks = [b for b in benchmarks if b.source.kind == "measured"]
            missing_tasks = {
                task for b in measured_benchmarks for task in b.source.inspector_tasks
            } - task_images.keys()
            if missing_tasks:
                logger.warning(
                    "Inspector tasks not found in the task catalogue: %s"
                    % ", ".join(sorted(missing_tasks))
                )
            for benchmark in measured_benchmarks:
                # dedupe, as tasks can share an image
                benchmark.source.images = (
                    list(
                        dict.fromkeys(
                            image
                            for task in benchmark.source.inspector_tasks
                            for image in task_images.get(task, [])
                        )
                    )
                    or None
                )
            for benchmark in benchmarks:
                session.merge(benchmark)
            logger.info("%d Benchmarks synced." % len(benchmarks))
            # get data for each vendor and then add/merge to database
            failed_vendors = []
            if jobs == 1:
                for vendor in vendors:
                    if not _pull_vendor(
                        vendor, nullcontext(session), records, full_run, pbars
                    ):
                        session.rollback()
                        failed_vendors.append(vendor.vendor_id)
            else:
                # the vendor processes read the static objects from the database
                session.commit()
                # download only once, the vendor processes inherit the paths
                if {Records.servers, Records.databases} & set(records):
                    task_id = pbars.tasks.add_task(
                        "Downloading sc-inspector-data", total=None
                    )
                    environ["SC_CRAWLER_INSPECTOR_DATA_PATH"] = str(
                        Path(inspector_data_path()).parents[1]
                    )
                    pbars.tasks.update(task_id, visible=False)
                if Records.servers in records:
                    task_id = pbars.tasks.add_task(
                        "Downloading sc-navigator-descriptions", total=None
                    )
                    environ["SC_CRAWLER_DESCRIPTIONS_DATA_PATH"] = str(
                        Path(descriptions_data_path()).parents[1]
                    )
                    pbars.tasks.update(task_id, visible=False)
                # not forking, as the main process has threads (e.g. progress bars)
                context = get_context("spawn")
                log_queue = context.Queue()
                log_listener = QueueListener(log_queue, channel)
                log_listener.start()
                progress_proxies = share_progress_panel(pbars)
                # stop the vendor processes on SIGTERM as well, not only on Ctrl-C
                signal(SIGTERM, default_int_handler)
                with (
                    TemporaryDirectory(prefix="sc-crawler-") as folder,
                    ProcessPoolExecutor(
                        max_workers=min(jobs, max(len(vendors), 1)),
                        mp_context=context,
                        initializer=_init_vendor_process,
                        initargs=(log_queue, log_level.value, cache, cache_ttl),
                    ) as executor,
                ):
                    try:
                        futures = {
                            vendor.vendor_id: executor.submit(
                                _pull_vendor_in_process,
                                vendor.vendor_id,
                                engine.url.database,
                                folder,
                                [r.value for r in records],
                                full_run,
                                *progress_proxies,
                            )
                            for vendor in vendors
                        }
                        wait(futures.values())
                    except KeyboardInterrupt:
                        for process in active_children():
                            process.terminate()
                        raise
                log_listener.stop()
                unfinished_vendors = [k for k, v in futures.items() if v.exception()]
                if unfinished_vendors:
                    raise RuntimeError(
                        "A vendor process was killed (e.g. out of memory), unfinished vendors: "
                        + ", ".join(unfinished_vendors)
                    )
                failed_vendors = [k for k, v in futures.items() if not v.result()]
                if failed_vendors and not environ.get("SENTRY_DSN"):
                    raise RuntimeError(
                        "Vendors failed due to errors: " + ", ".join(failed_vendors)
                    )

            if vendors and len(failed_vendors) == len(vendors):
                raise RuntimeError(
                    "All vendors failed due to errors: " + ", ".join(failed_vendors)
                )

            if Records.servers in records:
                task_id = pbars.tasks.add_task(
                    "Computing workload profile scores", total=None
                )
                n = recompute_workload_profiles(session)
                session.commit()
                pbars.tasks.update(task_id, visible=False)
                logger.info("%d Workload profile score(s) computed and inserted." % n)

            # needs to be the last step writing records, so that the status of
            # the archived records is not overwritten
            archived = ArchiveRule.apply(session)
            session.commit()
            logger.info(
                "Archive rules applied, %d record(s) archived%s."
                % (
                    sum(archived.values()),
                    "".join(f", {n} {t}(s)" for t, n in archived.items()),
                )
            )

        pbars.metadata.append(Text(" - " + str(datetime.now())))


@cli.command(name="archived-by")
def archived_by_command(
    table_name: Annotated[
        str,
        typer.Argument(
            help="Table of the record, or its SCD twin, e.g. `server_price` or `server_price_scd`."
        ),
    ],
    primary_key: Annotated[
        str,
        typer.Argument(
            help='Primary key of the record as JSON, e.g. \'{"vendor_id": "hcloud", "region_id": "2"}\'.'
        ),
    ],
    connection_string: options.connection_string = "sqlite:///sc-data-all.db",
):
    """
    List the archive rules that archive a record.

    Looks up the rules stored in the `archive_rule` table of the database,
    including the removed (inactive) rules and the rules on the parent tables
    of the record (e.g. the region of a server price). The first observation
    of each rule is read from the `archive_rule_scd` table, if that exists:
    compare it with the first archived version of the record to tell when it
    was archived.
    """
    try:
        pk = loads(primary_key)
    except ValueError as exc:
        raise typer.BadParameter(f"Not a valid JSON: {exc}") from exc
    if not isinstance(pk, dict):
        raise typer.BadParameter("The primary key must be a JSON object.")
    engine = create_sc_engine(connection_string)
    has_scd = inspect(engine).has_table(ArchiveRuleScd.get_table_name())
    with Session(engine) as session:
        try:
            model = table_name_to_model(table_name.removesuffix("_scd"))
            rules = model.archived_by(session, pk)
        except ValueError as exc:
            raise typer.BadParameter(str(exc)) from exc
        if not rules:
            print("No archive rule found for this record.")
            return
        table = Table("Table", "Match", "Successor", "Reason", "Status", "First seen")
        for rule in rules:
            first_seen = None
            if has_scd:
                first_seen = session.exec(
                    select(func.min(ArchiveRuleScd.observed_at))
                    .where(ArchiveRuleScd.table_name == rule.table_name)
                    .where(ArchiveRuleScd.match == rule.match)
                    .where(ArchiveRuleScd.successor == rule.successor)
                ).one()
            table.add_row(
                rule.table_name,
                dumps(rule.match, sort_keys=True),
                dumps(rule.successor, sort_keys=True),
                rule.reason or "",
                rule.status.value,
                str(first_seen) if first_seen else "unknown",
            )
        Console().print(table)


if __name__ == "__main__":
    pull()
