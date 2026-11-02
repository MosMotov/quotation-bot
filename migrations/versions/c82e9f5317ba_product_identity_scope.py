"""Persist explicit variant scope independently of catalogue import versions."""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "c82e9f5317ba"
down_revision = "b71d8e4206a9"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("knowledge_products", sa.Column("identity_scope", postgresql.JSONB(),
        nullable=False, server_default=sa.text("'{}'::jsonb")))


def downgrade():
    op.drop_column("knowledge_products", "identity_scope")
