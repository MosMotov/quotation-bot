"""Durable Telegram supplier uploads and mapping-aware import deduplication."""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "e42a8f6d019c"
down_revision = "d92b14a7e603"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("supplier_imports", sa.Column("mapping_sha256", sa.String(64)))
    op.create_table("telegram_supplier_uploads",
        sa.Column("id", sa.BigInteger(), primary_key=True),
        sa.Column("chat_id", sa.BigInteger(), nullable=False),
        sa.Column("user_id", sa.BigInteger(), nullable=False),
        sa.Column("message_id", sa.BigInteger(), nullable=False),
        sa.Column("file_id", sa.Text(), nullable=False),
        sa.Column("filename", sa.String(), nullable=False),
        sa.Column("stored_path", sa.Text()), sa.Column("file_sha256", sa.String(64)),
        sa.Column("status", sa.String(), nullable=False),
        sa.Column("supplier_id", sa.BigInteger(), sa.ForeignKey("suppliers.id")),
        sa.Column("table_index", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("revision", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("tables_json", postgresql.JSONB(), nullable=False, server_default="[]"),
        sa.Column("mapping_json", postgresql.JSONB(), nullable=False, server_default="{}"),
        sa.Column("preview_json", postgresql.JSONB(), nullable=False, server_default="{}"),
        sa.Column("supplier_import_id", sa.BigInteger(), sa.ForeignKey("supplier_imports.id")),
        sa.Column("reply_message_id", sa.BigInteger()), sa.Column("error_message", sa.Text()),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("chat_id", "message_id", name="uq_telegram_supplier_message"))


def downgrade():
    op.drop_table("telegram_supplier_uploads")
    op.drop_column("supplier_imports", "mapping_sha256")
