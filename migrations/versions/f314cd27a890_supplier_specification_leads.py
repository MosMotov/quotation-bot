"""Expose supplier leads with explicit matching evidence and outstanding specifications."""
from alembic import op

revision = "f314cd27a890"
down_revision = "e02b7c91a645"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""CREATE INDEX IF NOT EXISTS ix_supplier_product_code_format
        ON supplier_products ((translate(sku_normalized, ' -', ''))) WHERE mapping_status = 'MATCHED'""")
    op.execute("""
        CREATE OR REPLACE VIEW supplier_specification_leads AS
        SELECT c.comparison_id, c.catalogue_product_id, c.sku_normalized AS sku,
               s.code AS supplier, checks.matched, checks.missing
        FROM comparison_candidates c
        JOIN comparisons co ON co.id = c.comparison_id
        JOIN enquiry_items item ON item.id = co.enquiry_item_id
        JOIN supplier_observations obs ON obs.id = c.supplier_observation_id
        JOIN supplier_imports imp ON imp.id = obs.supplier_import_id AND imp.is_current
        JOIN suppliers s ON s.id = c.supplier_id AND s.is_active
        JOIN catalogue_versions v ON v.id = co.catalogue_version_id AND v.is_current
        CROSS JOIN LATERAL (
            SELECT count(*) FILTER (WHERE r->>'status' = 'pass') AS matched,
                   jsonb_agg(r ORDER BY r->>'requirement') FILTER (WHERE r->>'status' = 'unknown') AS missing,
                   bool_or(r->>'status' = 'pass' AND r->>'requirement' <> 'brand' AND
                       (r->>'requirement' <> 'category' OR lower(r->>'requested') NOT IN
                       ('accessory','accessories','unclassified','unknown'))) AS relevant,
                   bool_and(r->>'status' = 'pass' OR (r->>'status' = 'unknown' AND
                       r->>'requirement' NOT IN ('model','brand','product_type'))) AS compatible
            FROM jsonb_array_elements(c.validation_details_json->'requirement_checks') r
        ) checks
        WHERE NOT c.is_eligible AND c.catalogue_product_id IS NOT NULL
          AND c.stock_qty >= item.quantity AND checks.missing IS NOT NULL
          AND c.validation_details_json->>'specification_status' = 'unknown'
          AND checks.compatible AND (checks.relevant OR item.request_type = 'EXACT_SKU')
          AND c.rejection_codes_json <@ '["EXTRA_CONSTRAINT_UNVERIFIED","WARRANTY_UNVERIFIED"]'::jsonb
    """)


def downgrade():
    op.execute("DROP VIEW supplier_specification_leads")
    op.execute("DROP INDEX ix_supplier_product_code_format")
