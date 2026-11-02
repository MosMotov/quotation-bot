"""Persist PEAK identity mappings and quotation response metadata."""
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql
from alembic import op

revision = "e3a74d219b60"
down_revision = "b1d4c9f206a8"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("quotation_versions", sa.Column("tax_status", sa.Integer(), nullable=False, server_default="2"))
    op.add_column("quotation_versions", sa.Column("vat_type", sa.Integer(), nullable=False, server_default="1"))
    op.add_column("quotation_versions", sa.Column("vat_amount", sa.Numeric(18, 2), nullable=False, server_default="0"))
    op.add_column("quotation_versions", sa.Column("grand_total", sa.Numeric(18, 2)))
    op.execute("UPDATE quotation_versions SET grand_total = line_total")
    op.create_table("peak_identity_mappings",
        sa.Column("id", sa.BigInteger(), primary_key=True),
        sa.Column("provider", sa.String(), nullable=False),
        sa.Column("account_key", sa.String(), nullable=False),
        sa.Column("kind", sa.String(), nullable=False),
        sa.Column("internal_key", sa.String(), nullable=False),
        sa.Column("peak_id", sa.String(), nullable=False),
        sa.Column("peak_code", sa.String()),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("provider", "account_key", "kind", "internal_key", name="uq_peak_identity"),
        sa.CheckConstraint("kind IN ('CONTACT', 'PRODUCT')", name="ck_peak_identity_kind"))
    op.add_column("external_documents", sa.Column("external_code", sa.String()))
    op.add_column("external_documents", sa.Column("document_link", sa.Text()))
    op.add_column("external_documents", sa.Column("provider_response_json", postgresql.JSONB()))


def downgrade():
    for column in ("grand_total", "vat_amount", "vat_type", "tax_status"):
        op.drop_column("quotation_versions", column)
    for column in ("provider_response_json", "document_link", "external_code"):
        op.drop_column("external_documents", column)
    op.drop_table("peak_identity_mappings")
