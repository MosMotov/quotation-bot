"""Publish one active inventory snapshot per supplier.

Revision ID: a12fe9d7c530
Revises: f08e2b6c941d
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "a12fe9d7c530"
down_revision: str | Sequence[str] | None = "f08e2b6c941d"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "supplier_imports",
        sa.Column("is_current", sa.Boolean(), server_default=sa.text("false"), nullable=False),
    )
    op.execute(
        "WITH ranked AS ("
        "SELECT id, row_number() OVER (PARTITION BY supplier_id "
        "ORDER BY finished_at DESC NULLS LAST, id DESC) AS position "
        "FROM supplier_imports WHERE status = 'COMPLETED') "
        "UPDATE supplier_imports AS imports SET is_current = true "
        "FROM ranked WHERE imports.id = ranked.id AND ranked.position = 1"
    )
    op.create_check_constraint(
        "ck_supplier_import_current_completed",
        "supplier_imports",
        "NOT is_current OR status = 'COMPLETED'",
    )
    op.create_index(
        "uq_supplier_import_current",
        "supplier_imports",
        ["supplier_id"],
        unique=True,
        postgresql_where=sa.text("is_current"),
    )
    op.alter_column(
        "supplier_observation_conflicts",
        "source_timestamp",
        existing_type=sa.DateTime(timezone=True),
        nullable=True,
    )
    op.drop_constraint(
        "uq_observation_identity", "supplier_observations", type_="unique"
    )
    op.create_unique_constraint(
        "uq_observation_identity",
        "supplier_observations",
        ["supplier_import_id", "sku_normalized", "source_timestamp"],
    )


def downgrade() -> None:
    op.alter_column(
        "supplier_observation_conflicts",
        "source_timestamp",
        existing_type=sa.DateTime(timezone=True),
        nullable=False,
    )
    op.drop_constraint(
        "uq_observation_identity", "supplier_observations", type_="unique"
    )
    op.create_unique_constraint(
        "uq_observation_identity",
        "supplier_observations",
        ["supplier_id", "sku_normalized", "source_timestamp"],
    )
    op.drop_index("uq_supplier_import_current", table_name="supplier_imports")
    op.drop_constraint(
        "ck_supplier_import_current_completed", "supplier_imports", type_="check"
    )
    op.drop_column("supplier_imports", "is_current")
