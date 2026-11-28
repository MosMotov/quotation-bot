"""Editable operator-entered quotation items and immutable quote lines."""
from alembic import op
import sqlalchemy as sa

revision = "b83d9e2f701c"
down_revision = "f314cd27a890"


def upgrade():
    op.create_table("manual_quotation_items",
        sa.Column("id", sa.BigInteger(), primary_key=True),
        sa.Column("enquiry_id", sa.BigInteger(), sa.ForeignKey("enquiries.id"), nullable=False),
        sa.Column("enquiry_item_id", sa.BigInteger(), sa.ForeignKey("enquiry_items.id")),
        sa.Column("description", sa.String(256), nullable=False),
        sa.Column("sku", sa.String(100)),
        sa.Column("note", sa.String(500)),
        sa.Column("quantity", sa.Integer(), nullable=False),
        sa.Column("unit_selling_price", sa.Numeric(18, 2), nullable=False),
        sa.Column("is_current", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("actor", sa.String(), nullable=False),
        sa.Column("submission_key", sa.String(32)),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("quantity > 0 AND unit_selling_price > 0", name="ck_manual_quote_item_amounts"),
        sa.UniqueConstraint("enquiry_id", "submission_key", name="uq_manual_quote_item_submission"))
    op.create_index("ix_manual_quotation_items_enquiry_id", "manual_quotation_items", ["enquiry_id"])
    op.add_column("quotation_lines", sa.Column("manual_item_id", sa.BigInteger()))
    op.create_foreign_key("fk_quotation_line_manual_item", "quotation_lines", "manual_quotation_items", ["manual_item_id"], ["id"])
    op.alter_column("quotation_lines", "enquiry_item_id", nullable=True)
    op.drop_constraint("ck_quote_line_one_source", "quotation_lines", type_="check")
    op.create_check_constraint("ck_quote_line_one_source", "quotation_lines",
        "num_nonnulls(catalogue_product_id, web_offer_id, manual_item_id) = 1"
        " AND (enquiry_item_id IS NOT NULL OR manual_item_id IS NOT NULL)")


def downgrade():
    if op.get_bind().execute(sa.text("select 1 from quotation_lines where manual_item_id is not null limit 1")).first():
        raise RuntimeError("Cannot downgrade with manual quotation history")
    op.drop_constraint("ck_quote_line_one_source", "quotation_lines", type_="check")
    op.create_check_constraint("ck_quote_line_one_source", "quotation_lines",
        "(catalogue_product_id IS NOT NULL) <> (web_offer_id IS NOT NULL)")
    op.alter_column("quotation_lines", "enquiry_item_id", nullable=False)
    op.drop_constraint("fk_quotation_line_manual_item", "quotation_lines", type_="foreignkey")
    op.drop_column("quotation_lines", "manual_item_id")
    op.drop_table("manual_quotation_items")
