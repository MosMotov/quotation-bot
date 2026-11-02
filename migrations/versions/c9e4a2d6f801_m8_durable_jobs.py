"""M8 durable job dedupe constraint.

Revision ID: c9e4a2d6f801
Revises: b7d1f8c3e2a1
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "c9e4a2d6f801"
down_revision: str | Sequence[str] | None = "b7d1f8c3e2a1"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.drop_index("ix_jobs_dedupe_key", table_name="jobs")
    op.create_index(
        "uq_jobs_dedupe_key",
        "jobs",
        ["dedupe_key"],
        unique=True,
        postgresql_where=sa.text("dedupe_key IS NOT NULL"),
    )


def downgrade() -> None:
    op.drop_index("uq_jobs_dedupe_key", table_name="jobs")
    op.create_index("ix_jobs_dedupe_key", "jobs", ["dedupe_key"], unique=False)
