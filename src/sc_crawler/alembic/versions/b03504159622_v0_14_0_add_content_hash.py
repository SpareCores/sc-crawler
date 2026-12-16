"""v0.14.0 add content_hash to every table and the zzz_table_versions table

Revision ID: b03504159622
Revises: 009420e30e28
Create Date: 2026-12-16 12:00:00.000000

The new column is the last one of each table, so it is added without
recreating the tables. Its values are not filled here: run
`sc-crawler rehash` after the upgrade. On PostgreSQL SCD databases, the
views over the SCD tables are recreated by hand to include the new column.

"""

from typing import Sequence, Union

import sqlalchemy as sa
import sqlmodel
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "b03504159622"
down_revision: Union[str, None] = "009420e30e28"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_TABLES = (
    "country",
    "compliance_framework",
    "vendor",
    "vendor_compliance_link",
    "region",
    "zone",
    "storage",
    "server",
    "server_price",
    "server_description",
    "storage_price",
    "database",
    "database_price",
    "database_storage",
    "database_storage_price",
    "traffic_price",
    "ipv4_price",
    "benchmark",
    "benchmark_score",
    "archive_rule",
)

_COMMENT = (
    "Hash of the row's content (all columns except the primary key, "
    "status and observed_at), as 16 hex characters of SHA-1, used to "
    "detect changes. Not unique: rows with the same content can have "
    "the same hash."
)


def is_scd_migration() -> bool:
    return bool(op.get_context().config.attributes.get("scd"))


def scdize_suffix(table_name: str) -> str:
    if is_scd_migration():
        return table_name + "_scd"
    return table_name


def upgrade() -> None:
    for table_name in _TABLES:
        op.add_column(
            scdize_suffix(table_name),
            sa.Column(
                "content_hash",
                sqlmodel.sql.sqltypes.AutoString(),
                nullable=True,
                comment=_COMMENT,
            ),
        )
    op.create_table(
        "zzz_table_versions",
        sa.Column("name", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("value", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.PrimaryKeyConstraint("name", name=op.f("pk_zzz_table_versions")),
    )


def downgrade() -> None:
    op.drop_table("zzz_table_versions")
    for table_name in _TABLES:
        with op.batch_alter_table(scdize_suffix(table_name), schema=None) as batch_op:
            batch_op.drop_column("content_hash")
