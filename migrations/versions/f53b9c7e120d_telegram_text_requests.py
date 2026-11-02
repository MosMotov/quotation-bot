"""Persist operator text enquiries and explicit clarification references."""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "f53b9c7e120d"
down_revision = "e42a8f6d019c"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table("telegram_text_requests",
        sa.Column("id", sa.BigInteger(), primary_key=True),
        sa.Column("chat_id", sa.BigInteger(), nullable=False),
        sa.Column("user_id", sa.BigInteger(), nullable=False),
        sa.Column("message_id", sa.BigInteger(), nullable=False),
        sa.Column("original_text", sa.Text(), nullable=False), sa.Column("quoted_text", sa.Text()),
        sa.Column("parent_request_id", sa.BigInteger(), sa.ForeignKey("telegram_text_requests.id")),
        sa.Column("reference_enquiry_id", sa.BigInteger(), sa.ForeignKey("enquiries.id")),
        sa.Column("enquiry_id", sa.BigInteger(), sa.ForeignKey("enquiries.id")),
        sa.Column("status", sa.String(), nullable=False),
        sa.Column("plan_json", postgresql.JSONB(), nullable=False, server_default="{}"),
        sa.Column("error_message", sa.Text()),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("chat_id", "message_id", name="uq_telegram_text_message"))


def downgrade():
    op.drop_table("telegram_text_requests")
