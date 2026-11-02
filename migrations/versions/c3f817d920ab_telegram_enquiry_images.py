"""Persist validated image manifests for Telegram enquiries."""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "c3f817d920ab"
down_revision = "a07d4e32c861"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("telegram_text_requests", sa.Column("attachments_json", postgresql.JSONB(),
                                                    nullable=False, server_default="[]"))


def downgrade():
    op.drop_column("telegram_text_requests", "attachments_json")
