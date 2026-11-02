"""Persist Codex email classifications.

Revision ID: f08e2b6c941d
Revises: d4f8b3c1a902
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "f08e2b6c941d"
down_revision: str | Sequence[str] | None = "d4f8b3c1a902"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("emails", sa.Column("enquiry_classification", sa.String(32)))
    op.add_column("emails", sa.Column("classification_reason", sa.Text()))
    op.add_column("emails", sa.Column("classification_model", sa.String(100)))
    op.add_column(
        "emails", sa.Column("classified_at", sa.DateTime(timezone=True))
    )


def downgrade() -> None:
    op.drop_column("emails", "classified_at")
    op.drop_column("emails", "classification_model")
    op.drop_column("emails", "classification_reason")
    op.drop_column("emails", "enquiry_classification")
