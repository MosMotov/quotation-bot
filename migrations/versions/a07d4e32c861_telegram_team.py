"""Persist owner-bound Telegram teams and true supplier review actors."""
from alembic import op
import sqlalchemy as sa

revision = "a07d4e32c861"
down_revision = "f53b9c7e120d"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table("telegram_team_groups",
        sa.Column("owner_id", sa.BigInteger(), primary_key=True, autoincrement=False),
        sa.Column("chat_id", sa.BigInteger(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False))
    op.create_table("telegram_team_members",
        sa.Column("owner_id", sa.BigInteger(), primary_key=True, autoincrement=False),
        sa.Column("user_id", sa.BigInteger(), primary_key=True, autoincrement=False),
        sa.Column("is_active", sa.Boolean(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False))
    op.add_column("telegram_supplier_uploads", sa.Column("reviewed_by_user_id", sa.BigInteger()))
    op.add_column("telegram_supplier_uploads", sa.Column("confirmed_by_user_id", sa.BigInteger()))


def downgrade():
    op.drop_column("telegram_supplier_uploads", "confirmed_by_user_id")
    op.drop_column("telegram_supplier_uploads", "reviewed_by_user_id")
    op.drop_table("telegram_team_members")
    op.drop_table("telegram_team_groups")
