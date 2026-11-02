"""Harden product catalogue and supplier offer selection support.

Revision ID: d4f8b3c1a902
Revises: c9e4a2d6f801
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "d4f8b3c1a902"
down_revision: str | Sequence[str] | None = "c9e4a2d6f801"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "catalogue_versions",
        sa.Column("published_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "catalogue_versions",
        sa.Column("effective_from", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "catalogue_versions",
        sa.Column("effective_to", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "catalogue_versions",
        sa.Column(
            "is_current", sa.Boolean(), server_default=sa.text("false"), nullable=False
        ),
    )
    op.execute(
        "UPDATE catalogue_versions "
        "SET published_at = created_at, effective_from = created_at"
    )
    op.execute(
        "UPDATE catalogue_versions SET is_current = true "
        "WHERE id = (SELECT id FROM catalogue_versions "
        "WHERE status = 'COMPLETED' ORDER BY id DESC LIMIT 1)"
    )
    op.alter_column("catalogue_versions", "published_at", nullable=False)
    op.alter_column("catalogue_versions", "effective_from", nullable=False)
    op.create_check_constraint(
        "ck_catalogue_version_effective_range",
        "catalogue_versions",
        "effective_to IS NULL OR effective_to >= effective_from",
    )
    op.create_index(
        "uq_catalogue_current",
        "catalogue_versions",
        ["is_current"],
        unique=True,
        postgresql_where=sa.text("is_current"),
    )

    op.add_column(
        "catalogue_products",
        sa.Column("manufacturer_part_number", sa.String(), nullable=True),
    )
    op.add_column(
        "catalogue_products", sa.Column("product_name", sa.String(), nullable=True)
    )
    op.add_column(
        "catalogue_products",
        sa.Column(
            "unit_of_measure",
            sa.String(),
            server_default=sa.text("'unit'"),
            nullable=False,
        ),
    )
    op.add_column(
        "catalogue_products",
        sa.Column(
            "attributes_json",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
    )
    op.add_column(
        "catalogue_products",
        sa.Column(
            "attribute_schema_version",
            sa.Integer(),
            server_default=sa.text("1"),
            nullable=False,
        ),
    )
    op.execute(
        "UPDATE catalogue_products "
        "SET attributes_json = attributes_json || "
        "jsonb_build_object('legacy_screen_size', screen_size) "
        "WHERE NULLIF(btrim(screen_size), '') IS NOT NULL "
        "AND btrim(screen_size) !~ '^[0-9]+([.][0-9]+)?$'"
    )
    op.execute(
        "UPDATE catalogue_products SET screen_size = NULL "
        "WHERE NULLIF(btrim(screen_size), '') IS NOT NULL "
        "AND btrim(screen_size) !~ '^[0-9]+([.][0-9]+)?$'"
    )
    op.alter_column(
        "catalogue_products",
        "screen_size",
        new_column_name="screen_size_inches",
        existing_type=sa.String(),
        existing_nullable=True,
    )
    op.alter_column(
        "catalogue_products",
        "screen_size_inches",
        type_=sa.Numeric(precision=4, scale=1),
        existing_type=sa.String(),
        existing_nullable=True,
        postgresql_using="NULLIF(btrim(screen_size_inches), '')::numeric(4,1)",
    )
    op.create_check_constraint(
        "ck_catalogue_product_installed_ram_nonnegative",
        "catalogue_products",
        "installed_ram_gb IS NULL OR installed_ram_gb >= 0",
    )
    op.create_check_constraint(
        "ck_catalogue_product_max_ram_nonnegative",
        "catalogue_products",
        "max_ram_gb IS NULL OR max_ram_gb >= 0",
    )
    op.create_check_constraint(
        "ck_catalogue_product_ram_capacity",
        "catalogue_products",
        "max_ram_gb IS NULL OR installed_ram_gb IS NULL "
        "OR max_ram_gb >= installed_ram_gb",
    )
    op.create_check_constraint(
        "ck_catalogue_product_ssd_positive",
        "catalogue_products",
        "ssd_gb IS NULL OR ssd_gb > 0",
    )
    op.create_check_constraint(
        "ck_catalogue_product_warranty_nonnegative",
        "catalogue_products",
        "included_warranty_years IS NULL OR included_warranty_years >= 0",
    )
    op.create_check_constraint(
        "ck_catalogue_product_screen_positive",
        "catalogue_products",
        "screen_size_inches IS NULL OR screen_size_inches > 0",
    )
    op.create_check_constraint(
        "ck_catalogue_product_lifecycle",
        "catalogue_products",
        "lifecycle IN ('Active', 'End of sale', 'Discontinued')",
    )
    op.create_check_constraint(
        "ck_catalogue_product_unit_nonblank",
        "catalogue_products",
        "btrim(unit_of_measure) <> ''",
    )
    op.create_check_constraint(
        "ck_catalogue_product_attribute_schema_positive",
        "catalogue_products",
        "attribute_schema_version > 0",
    )
    op.create_check_constraint(
        "ck_catalogue_product_sku_nonblank",
        "catalogue_products",
        "btrim(sku_normalized) <> ''",
    )
    op.create_check_constraint(
        "ck_catalogue_product_category_nonblank",
        "catalogue_products",
        "btrim(category) <> ''",
    )
    op.create_check_constraint(
        "ck_catalogue_product_attributes_object",
        "catalogue_products",
        "jsonb_typeof(attributes_json) = 'object'",
    )

    op.execute(
        "UPDATE enquiry_requirements "
        "SET extra_constraints_json = extra_constraints_json || "
        "jsonb_build_object('legacy_screen_size', screen_size) "
        "WHERE NULLIF(btrim(screen_size), '') IS NOT NULL "
        "AND btrim(screen_size) !~ '^[0-9]+([.][0-9]+)?$'"
    )
    op.execute(
        "UPDATE enquiry_requirements SET screen_size = NULL "
        "WHERE NULLIF(btrim(screen_size), '') IS NOT NULL "
        "AND btrim(screen_size) !~ '^[0-9]+([.][0-9]+)?$'"
    )
    op.alter_column(
        "enquiry_requirements",
        "screen_size",
        new_column_name="screen_size_inches",
        existing_type=sa.String(),
        existing_nullable=True,
    )
    op.alter_column(
        "enquiry_requirements",
        "screen_size_inches",
        type_=sa.Numeric(precision=4, scale=1),
        existing_type=sa.String(),
        existing_nullable=True,
        postgresql_using="NULLIF(btrim(screen_size_inches), '')::numeric(4,1)",
    )
    op.create_check_constraint(
        "ck_enquiry_requirement_ram_nonnegative",
        "enquiry_requirements",
        "installed_ram_gb_min IS NULL OR installed_ram_gb_min >= 0",
    )
    op.create_check_constraint(
        "ck_enquiry_requirement_ssd_nonnegative",
        "enquiry_requirements",
        "ssd_gb_min IS NULL OR ssd_gb_min >= 0",
    )
    op.create_check_constraint(
        "ck_enquiry_requirement_warranty_nonnegative",
        "enquiry_requirements",
        "included_warranty_years_min IS NULL "
        "OR included_warranty_years_min >= 0",
    )
    op.create_check_constraint(
        "ck_enquiry_requirement_screen_positive",
        "enquiry_requirements",
        "screen_size_inches IS NULL OR screen_size_inches > 0",
    )
    op.create_check_constraint(
        "ck_enquiry_requirement_budget_positive",
        "enquiry_requirements",
        "budget IS NULL OR budget > 0",
    )

    op.create_index(
        "ix_supplier_observations_sku",
        "supplier_observations",
        ["sku_normalized"],
    )
    op.create_index(
        "ix_supplier_observations_latest",
        "supplier_observations",
        [
            "supplier_id",
            "sku_normalized",
            sa.text("source_timestamp DESC NULLS LAST"),
        ],
    )


def downgrade() -> None:
    op.drop_index("ix_supplier_observations_latest", table_name="supplier_observations")
    op.drop_index("ix_supplier_observations_sku", table_name="supplier_observations")

    for constraint in (
        "ck_enquiry_requirement_budget_positive",
        "ck_enquiry_requirement_screen_positive",
        "ck_enquiry_requirement_warranty_nonnegative",
        "ck_enquiry_requirement_ssd_nonnegative",
        "ck_enquiry_requirement_ram_nonnegative",
    ):
        op.drop_constraint(constraint, "enquiry_requirements", type_="check")

    op.alter_column(
        "enquiry_requirements",
        "screen_size_inches",
        type_=sa.String(),
        existing_type=sa.Numeric(precision=4, scale=1),
        existing_nullable=True,
        postgresql_using="screen_size_inches::text",
    )
    op.execute(
        "UPDATE enquiry_requirements "
        "SET screen_size_inches = COALESCE("
        "extra_constraints_json ->> 'legacy_screen_size', screen_size_inches), "
        "extra_constraints_json = extra_constraints_json - 'legacy_screen_size'"
    )
    op.alter_column(
        "enquiry_requirements",
        "screen_size_inches",
        new_column_name="screen_size",
        existing_type=sa.String(),
        existing_nullable=True,
    )

    for constraint in (
        "ck_catalogue_product_attributes_object",
        "ck_catalogue_product_category_nonblank",
        "ck_catalogue_product_sku_nonblank",
        "ck_catalogue_product_attribute_schema_positive",
        "ck_catalogue_product_unit_nonblank",
        "ck_catalogue_product_lifecycle",
        "ck_catalogue_product_screen_positive",
        "ck_catalogue_product_warranty_nonnegative",
        "ck_catalogue_product_ssd_positive",
        "ck_catalogue_product_ram_capacity",
        "ck_catalogue_product_max_ram_nonnegative",
        "ck_catalogue_product_installed_ram_nonnegative",
    ):
        op.drop_constraint(constraint, "catalogue_products", type_="check")
    op.alter_column(
        "catalogue_products",
        "screen_size_inches",
        type_=sa.String(),
        existing_type=sa.Numeric(precision=4, scale=1),
        existing_nullable=True,
        postgresql_using="screen_size_inches::text",
    )
    op.execute(
        "UPDATE catalogue_products "
        "SET screen_size_inches = COALESCE("
        "attributes_json ->> 'legacy_screen_size', screen_size_inches)"
    )
    op.alter_column(
        "catalogue_products",
        "screen_size_inches",
        new_column_name="screen_size",
        existing_type=sa.String(),
        existing_nullable=True,
    )
    op.drop_column("catalogue_products", "attribute_schema_version")
    op.drop_column("catalogue_products", "attributes_json")
    op.drop_column("catalogue_products", "unit_of_measure")
    op.drop_column("catalogue_products", "product_name")
    op.drop_column("catalogue_products", "manufacturer_part_number")

    op.drop_index("uq_catalogue_current", table_name="catalogue_versions")
    op.drop_constraint(
        "ck_catalogue_version_effective_range",
        "catalogue_versions",
        type_="check",
    )
    op.drop_column("catalogue_versions", "is_current")
    op.drop_column("catalogue_versions", "effective_to")
    op.drop_column("catalogue_versions", "effective_from")
    op.drop_column("catalogue_versions", "published_at")
