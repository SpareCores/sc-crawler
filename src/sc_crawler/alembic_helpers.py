"""Helpers functions for the Alembic database migrations."""

from os.path import dirname, join
from typing import List, Optional

from alembic import command
from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy.engine import Connection

pkg_folder = dirname(__file__)


def alembic_cfg(
    connection, scd: Optional[bool] = None, force_logging: bool = True
) -> Config:
    """Loads the Alembic config and sets some dynamic attributes."""
    alembic_cfg = Config(join(pkg_folder, "alembic.ini"))
    alembic_cfg.attributes["force_logging"] = force_logging
    if scd is not None:
        alembic_cfg.attributes["scd"] = scd
    alembic_cfg.attributes["connection"] = connection
    alembic_cfg.set_main_option("script_location", join(pkg_folder, "alembic"))
    return alembic_cfg


def get_revision(
    connection: Connection, version_table: str = "zzz_alembic_version"
) -> str:
    """Get current revision of alembic in a database connection.

    Args:
        connection: SQLAlchemy connection to look up revision in `version_table`
        version_table: name of the table storing revision"""
    return MigrationContext.configure(
        connection, opts={"version_table": version_table}
    ).get_current_revision()


def schema_heads() -> List[str]:
    """The latest schema revisions of the running sc-crawler."""
    return ScriptDirectory(join(pkg_folder, "alembic")).get_heads()


def upgrade_schema(
    connection: Connection,
    revision: str = "heads",
    scd: Optional[bool] = None,
    sql: bool = False,
    force_logging: bool = True,
) -> None:
    """Upgrade the database schema with Alembic.

    When the upgrade creates the tables (the database had no schema revision)
    up to the latest revision, also records the current table versions, as the
    new tables have no rows to rehash.
    """
    from .content_hash import current_table_versions, write_table_versions

    created = not sql and get_revision(connection) is None
    command.upgrade(alembic_cfg(connection, scd, force_logging), revision, sql)
    if created and get_revision(connection) in schema_heads():
        write_table_versions(connection, current_table_versions())
