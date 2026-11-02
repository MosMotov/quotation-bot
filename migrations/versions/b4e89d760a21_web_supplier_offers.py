"""Immutable web offer evidence and quotation source references."""
import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "b4e89d760a21"
down_revision = "f6a2b981c430"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table("web_supplier_offers",
        sa.Column("id", sa.BigInteger(), primary_key=True),
        sa.Column("enquiry_item_id", sa.BigInteger(), sa.ForeignKey("enquiry_items.id"), nullable=False),
        sa.Column("supplier", sa.String(), nullable=False),
        sa.Column("product", sa.Text(), nullable=False),
        sa.Column("url", sa.Text(), nullable=False),
        sa.Column("unit_cost_thb", sa.Numeric(18, 2)),
        sa.Column("checked_at", sa.DateTime(timezone=True)),
        sa.Column("evidence_json", JSONB(), nullable=False),
        sa.Column("evidence_hash", sa.String(64), nullable=False),
        sa.Column("requirements_hash", sa.String(64), nullable=False),
        sa.Column("is_current", sa.Boolean(), nullable=False),
        sa.Column("is_selected", sa.Boolean(), nullable=False),
        sa.Column("confirmed_at", sa.DateTime(timezone=True)),
        sa.Column("confirmed_quantity", sa.Integer()),
        sa.Column("confirmed_by", sa.String()),
        sa.Column("confirmation_note", sa.Text()),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("enquiry_item_id", "evidence_hash", name="uq_web_offer_snapshot"),
        sa.CheckConstraint("unit_cost_thb IS NULL OR unit_cost_thb > 0", name="ck_web_offer_cost"))
    op.create_index("ix_web_offer_item", "web_supplier_offers", ["enquiry_item_id"])
    op.alter_column("quotation_versions", "source_comparison_id", nullable=True)
    op.alter_column("quotation_lines", "catalogue_product_id", nullable=True)
    op.add_column("quotation_lines", sa.Column("web_offer_id", sa.BigInteger(), sa.ForeignKey("web_supplier_offers.id")))
    op.create_check_constraint("ck_quote_line_one_source", "quotation_lines",
        "(catalogue_product_id IS NOT NULL) <> (web_offer_id IS NOT NULL)")


def downgrade():
    # Web-only rows cannot be represented by the previous schema.
    connection = op.get_bind()
    if connection.scalar(sa.text("SELECT EXISTS (SELECT 1 FROM quotation_lines WHERE web_offer_id IS NOT NULL)")):
        raise RuntimeError("Remove web quotations before downgrading")
    op.drop_constraint("ck_quote_line_one_source", "quotation_lines", type_="check")
    op.drop_column("quotation_lines", "web_offer_id")
    op.alter_column("quotation_lines", "catalogue_product_id", nullable=False)
    op.alter_column("quotation_versions", "source_comparison_id", nullable=False)
    op.drop_table("web_supplier_offers")
