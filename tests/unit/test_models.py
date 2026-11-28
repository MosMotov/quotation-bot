from sqlalchemy import DateTime, Numeric

from app.persistence.models import Base

EXPECTED_TABLES = {
    "knowledge_products",
    "catalogue_knowledge_links",
    "supplier_products",
    "product_documents",
    "product_document_versions",
    "product_document_sections",
    "product_document_search_chunks",
    "product_attribute_assertions",
    "telegram_team_groups",
    "telegram_team_members",
    "telegram_text_requests",
    "telegram_supplier_uploads",
    "suppliers",
    "supplier_imports",
    "supplier_observations",
    "supplier_observation_conflicts",
    "catalogue_versions",
    "catalogue_products",
    "emails",
    "email_attachments",
    "enquiries",
    "enquiry_items",
    "enquiry_requirements",
    "comparisons",
    "comparison_candidates",
    "web_supplier_offers",
    "product_attribute_definitions",
    "product_attribute_values",
    "product_identifiers",
    "workbook_source_imports",
    "workbook_source_rows",
    "quotations",
    "quotation_versions",
    "quotation_lines",
    "manual_quotation_items",
    "quotation_line_supplier_allocations",
    "approvals",
    "external_documents",
    "external_attempts",
    "peak_identity_mappings",
    "jobs",
    "worker_heartbeats",
    "workflow_events",
    "audit_events",
    "telegram_update_receipts",
    "telegram_notifications",
}


def test_all_required_tables_are_declared() -> None:
    assert set(Base.metadata.tables) == EXPECTED_TABLES


def test_all_money_columns_use_numeric_18_2() -> None:
    money_columns = [
        (table.name, column)
        for table in Base.metadata.tables.values()
        for column in table.columns
        if column.name
        in {
            "unit_cost_thb",
            "budget",
            "unit_supplier_cost_internal",
            "unit_selling_price",
            "line_total",
        }
    ]
    assert money_columns
    for table_name, column in money_columns:
        assert isinstance(column.type, Numeric), f"{table_name}.{column.name}"
        assert (column.type.precision, column.type.scale) == (18, 2)


def test_all_datetime_columns_are_timezone_aware() -> None:
    datetime_columns = [
        (table.name, column)
        for table in Base.metadata.tables.values()
        for column in table.columns
        if isinstance(column.type, DateTime)
    ]
    assert datetime_columns
    assert all(column.type.timezone for _, column in datetime_columns)
