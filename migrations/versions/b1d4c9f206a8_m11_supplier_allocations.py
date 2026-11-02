"""Persist supplier allocations on comparison and quotation lines.

Revision ID: b1d4c9f206a8
Revises: a12fe9d7c530
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "b1d4c9f206a8"
down_revision: str | Sequence[str] | None = "a12fe9d7c530"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "comparison_candidates", sa.Column("allocated_quantity", sa.Integer())
    )
    op.create_check_constraint(
        "ck_comparison_candidate_allocated_quantity",
        "comparison_candidates",
        "allocated_quantity IS NULL OR allocated_quantity > 0",
    )
    op.execute(
        "UPDATE comparison_candidates AS candidates "
        "SET allocated_quantity = items.quantity "
        "FROM comparisons, enquiry_items AS items "
        "WHERE candidates.comparison_id = comparisons.id "
        "AND comparisons.enquiry_item_id = items.id "
        "AND candidates.is_selected = true"
    )
    op.alter_column(
        "quotation_versions",
        "selected_supplier_id",
        existing_type=sa.BigInteger(),
        nullable=True,
    )
    op.alter_column(
        "quotation_lines",
        "supplier_observation_id",
        existing_type=sa.BigInteger(),
        nullable=True,
    )
    op.create_table(
        "quotation_line_supplier_allocations",
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column("quotation_line_id", sa.BigInteger(), nullable=False),
        sa.Column("supplier_observation_id", sa.BigInteger(), nullable=False),
        sa.Column("quantity", sa.Integer(), nullable=False),
        sa.Column("unit_cost_thb", sa.Numeric(18, 2), nullable=False),
        sa.CheckConstraint("quantity > 0", name="ck_quote_allocation_quantity_positive"),
        sa.ForeignKeyConstraint(["quotation_line_id"], ["quotation_lines.id"]),
        sa.ForeignKeyConstraint(
            ["supplier_observation_id"], ["supplier_observations.id"]
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "quotation_line_id",
            "supplier_observation_id",
            name="uq_quote_line_supplier_observation",
        ),
    )
    op.execute(
        "INSERT INTO quotation_line_supplier_allocations "
        "(quotation_line_id, supplier_observation_id, quantity, unit_cost_thb) "
        "SELECT id, supplier_observation_id, quantity, unit_supplier_cost_internal "
        "FROM quotation_lines WHERE supplier_observation_id IS NOT NULL"
    )


def downgrade() -> None:
    op.drop_table("quotation_line_supplier_allocations")
    op.alter_column(
        "quotation_lines",
        "supplier_observation_id",
        existing_type=sa.BigInteger(),
        nullable=False,
    )
    op.alter_column(
        "quotation_versions",
        "selected_supplier_id",
        existing_type=sa.BigInteger(),
        nullable=False,
    )
    op.drop_constraint(
        "ck_comparison_candidate_allocated_quantity",
        "comparison_candidates",
        type_="check",
    )
    op.drop_column("comparison_candidates", "allocated_quantity")
