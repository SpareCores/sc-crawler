"""v0.13.2 update server and database family and series column comments

Revision ID: 5b8d2e7f4a91
Revises: 009420e30e28
Create Date: 2026-12-15 12:00:00.000000

"""

from typing import Sequence, Union

import sqlmodel
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "5b8d2e7f4a91"
down_revision: Union[str, None] = "009420e30e28"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def is_scd_migration() -> bool:
    return bool(op.get_context().config.attributes.get("scd"))


def scdize_suffix(table_name: str) -> str:
    if is_scd_migration():
        return table_name + "_scd"
    return table_name


# (table, column, old comment, new comment)
_COMMENTS = (
    (
        "server",
        "family",
        "Broad workload class of the server in the vendor's own naming, e.g. General Purpose, Compute Optimized or Memory Optimized.",
        "Broad workload class of the server as named by the vendor, e.g. General Purpose, Compute Optimized or Memory Optimized. Empty if the vendor does not provide it.",
    ),
    (
        "server",
        "series",
        "Hardware line and generation of the server, e.g. m5 (AWS), n2 (GCP) or b3 (OVH).",
        "Hardware line and generation of the server as named by the vendor, e.g. m5 (AWS), n2 (GCP) or Ddsv5 (Azure). Empty if the vendor does not define one.",
    ),
    (
        "database",
        "family",
        "Broad workload class of the database in the vendor's own naming, e.g. General Purpose or Memory Optimized.",
        "Broad workload class of the database as named by the vendor, e.g. General Purpose or Memory Optimized. Empty if the vendor does not provide it.",
    ),
    (
        "database",
        "series",
        "Hardware line and generation of the database, matching the series of the server it runs on, where known.",
        "Line of the database as named by the vendor: the series of the server it runs on where known, or e.g. the edition (Alibaba Cloud). Empty if the vendor does not define one.",
    ),
)


def _set_comments(new: bool) -> None:
    # SQLite has no column comments, nothing to update there
    if op.get_context().dialect.name == "sqlite":
        return
    for table, column, old_comment, new_comment in _COMMENTS:
        op.alter_column(
            scdize_suffix(table),
            column,
            existing_type=sqlmodel.sql.sqltypes.AutoString(),
            existing_nullable=True,
            comment=new_comment if new else old_comment,
        )


def upgrade() -> None:
    _set_comments(new=True)


def downgrade() -> None:
    _set_comments(new=False)
