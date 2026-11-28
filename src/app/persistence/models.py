from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Computed,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, TSVECTOR
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

MONEY = Numeric(18, 2)
TZDATETIME = DateTime(timezone=True)


class Base(DeclarativeBase):
    pass


class KnowledgeProduct(Base):
    __tablename__ = "knowledge_products"
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    identity_key: Mapped[str] = mapped_column(String(64), unique=True)
    identity_basis: Mapped[str] = mapped_column(String)
    identity_scope: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, server_default=text("'{}'::jsonb"))
    brand: Mapped[str | None] = mapped_column(String)
    manufacturer_part_number: Mapped[str | None] = mapped_column(String)
    model: Mapped[str | None] = mapped_column(String)
    name: Mapped[str | None] = mapped_column(Text)
    category: Mapped[str] = mapped_column(String)
    created_at: Mapped[datetime] = mapped_column(TZDATETIME)


class CatalogueKnowledgeLink(Base):
    __tablename__ = "catalogue_knowledge_links"
    catalogue_product_id: Mapped[int] = mapped_column(ForeignKey("catalogue_products.id"), primary_key=True)
    product_id: Mapped[int] = mapped_column(ForeignKey("knowledge_products.id"), index=True)


class SupplierProduct(Base):
    __tablename__ = "supplier_products"
    __table_args__ = (
        UniqueConstraint("supplier_id", "sku_normalized", name="uq_supplier_product_sku"),
        CheckConstraint("mapping_status IN ('PENDING', 'MATCHED', 'CONFLICT')", name="ck_supplier_product_mapping"),
        CheckConstraint("(mapping_status = 'MATCHED') = (product_id IS NOT NULL)", name="ck_supplier_product_identity"),
    )
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    supplier_id: Mapped[int] = mapped_column(ForeignKey("suppliers.id"))
    sku_normalized: Mapped[str] = mapped_column(String)
    description: Mapped[str | None] = mapped_column(Text)
    product_id: Mapped[int | None] = mapped_column(ForeignKey("knowledge_products.id"), index=True)
    mapping_status: Mapped[str] = mapped_column(String)
    mapping_basis: Mapped[str] = mapped_column(String)
    mapping_evidence: Mapped[dict[str, Any]] = mapped_column(JSONB)
    latest_observation_id: Mapped[int] = mapped_column(ForeignKey("supplier_observations.id"))
    updated_at: Mapped[datetime] = mapped_column(TZDATETIME)


class ProductDocument(Base):
    __tablename__ = "product_documents"
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    source_url: Mapped[str] = mapped_column(Text, unique=True)
    source_kind: Mapped[str] = mapped_column(String)
    created_at: Mapped[datetime] = mapped_column(TZDATETIME)


class ProductDocumentVersion(Base):
    __tablename__ = "product_document_versions"
    __table_args__ = (
        UniqueConstraint("document_id", "sha256", name="uq_product_document_content"),
        Index("uq_current_product_document", "document_id", unique=True, postgresql_where=text("is_current")),
    )
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    document_id: Mapped[int] = mapped_column(ForeignKey("product_documents.id"))
    sha256: Mapped[str] = mapped_column(String(64))
    stored_path: Mapped[str] = mapped_column(Text)
    media_type: Mapped[str] = mapped_column(String)
    fetched_at: Mapped[datetime] = mapped_column(TZDATETIME)
    extraction_status: Mapped[str] = mapped_column(String)
    is_current: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))


class ProductDocumentSection(Base):
    __tablename__ = "product_document_sections"
    __table_args__ = (UniqueConstraint("document_version_id", "position", name="uq_document_section_position"),)
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    document_version_id: Mapped[int] = mapped_column(ForeignKey("product_document_versions.id"))
    position: Mapped[int] = mapped_column(Integer)
    page_number: Mapped[int | None] = mapped_column(Integer)
    heading: Mapped[str | None] = mapped_column(Text)
    content: Mapped[str] = mapped_column(Text)


class ProductDocumentSearchChunk(Base):
    __tablename__ = "product_document_search_chunks"
    __table_args__ = (
        Index("ix_document_search_vector", "search_vector", postgresql_using="gin"),
        Index("ix_document_search_literal", "content", postgresql_using="gin",
              postgresql_ops={"content": "gin_trgm_ops"}),
    )
    section_id: Mapped[int] = mapped_column(ForeignKey("product_document_sections.id", ondelete="CASCADE"), primary_key=True)
    position: Mapped[int] = mapped_column(Integer, primary_key=True)
    content: Mapped[str] = mapped_column(Text)
    search_vector: Mapped[Any] = mapped_column(TSVECTOR, Computed("to_tsvector('simple', content)", persisted=True), nullable=True)


class ProductAttributeAssertion(Base):
    __tablename__ = "product_attribute_assertions"
    __table_args__ = (
        CheckConstraint("status IN ('PROPOSED', 'VERIFIED', 'REJECTED', 'CONFLICT')", name="ck_attribute_assertion_status"),
        Index("ix_assertion_product_attribute", "product_id", "attribute_key", "status"),
        UniqueConstraint("product_id", "section_id", "attribute_key", "evidence_hash", name="uq_attribute_assertion_evidence"),
    )
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    product_id: Mapped[int] = mapped_column(ForeignKey("knowledge_products.id"))
    section_id: Mapped[int] = mapped_column(ForeignKey("product_document_sections.id"))
    attribute_key: Mapped[str] = mapped_column(String)
    value_json: Mapped[Any] = mapped_column(JSONB)
    unit: Mapped[str | None] = mapped_column(String)
    evidence_quote: Mapped[str] = mapped_column(Text)
    identity_quote: Mapped[str] = mapped_column(Text)
    applicability: Mapped[dict[str, Any]] = mapped_column(JSONB)
    evidence_hash: Mapped[str] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String)
    extractor: Mapped[str] = mapped_column(String)
    created_at: Mapped[datetime] = mapped_column(TZDATETIME)


class Supplier(Base):
    __tablename__ = "suppliers"
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    code: Mapped[str] = mapped_column(String, unique=True)
    name: Mapped[str] = mapped_column(String)
    is_active: Mapped[bool] = mapped_column(Boolean, server_default=text("true"))
    importer_key: Mapped[str] = mapped_column(String)
    created_at: Mapped[datetime] = mapped_column(TZDATETIME)
    updated_at: Mapped[datetime] = mapped_column(TZDATETIME)


class SupplierImport(Base):
    __tablename__ = "supplier_imports"
    __table_args__ = (
        CheckConstraint(
            "NOT is_current OR status = 'COMPLETED'",
            name="ck_supplier_import_current_completed",
        ),
        Index(
            "uq_supplier_import_current",
            "supplier_id",
            unique=True,
            postgresql_where=text("is_current"),
        ),
    )
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    supplier_id: Mapped[int] = mapped_column(ForeignKey("suppliers.id"))
    original_filename: Mapped[str] = mapped_column(String)
    stored_path: Mapped[str] = mapped_column(String)
    file_sha256: Mapped[str] = mapped_column(String(64), index=True)
    mapping_sha256: Mapped[str | None] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String)
    is_current: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("false")
    )
    duplicate_of_import_id: Mapped[int | None] = mapped_column(
        ForeignKey("supplier_imports.id")
    )
    started_at: Mapped[datetime | None] = mapped_column(TZDATETIME)
    finished_at: Mapped[datetime | None] = mapped_column(TZDATETIME)
    rows_seen: Mapped[int] = mapped_column(Integer, server_default="0")
    rows_valid: Mapped[int] = mapped_column(Integer, server_default="0")
    rows_invalid: Mapped[int] = mapped_column(Integer, server_default="0")
    rows_inserted: Mapped[int] = mapped_column(Integer, server_default="0")
    rows_duplicate: Mapped[int] = mapped_column(Integer, server_default="0")
    rows_conflict: Mapped[int] = mapped_column(Integer, server_default="0")
    error_message: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(TZDATETIME)


class SupplierObservation(Base):
    __tablename__ = "supplier_observations"
    __table_args__ = (
        UniqueConstraint(
            "supplier_import_id",
            "sku_normalized",
            "source_timestamp",
            name="uq_observation_identity",
        ),
        Index("ix_supplier_observations_sku", "sku_normalized"),
        Index(
            "ix_supplier_observations_latest",
            "supplier_id",
            "sku_normalized",
            text("source_timestamp DESC NULLS LAST"),
        ),
    )
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    supplier_id: Mapped[int] = mapped_column(ForeignKey("suppliers.id"))
    supplier_import_id: Mapped[int] = mapped_column(ForeignKey("supplier_imports.id"))
    sku_raw: Mapped[str] = mapped_column(Text)
    sku_normalized: Mapped[str] = mapped_column(String)
    description_raw: Mapped[str | None] = mapped_column(Text)
    unit_cost_raw: Mapped[str | None] = mapped_column(Text)
    unit_cost_thb: Mapped[Decimal | None] = mapped_column(MONEY)
    stock_raw: Mapped[str | None] = mapped_column(Text)
    stock_qty: Mapped[int | None] = mapped_column(Integer)
    currency_raw: Mapped[str | None] = mapped_column(Text)
    currency_normalized: Mapped[str | None] = mapped_column(String)
    source_timestamp_raw: Mapped[str | None] = mapped_column(Text)
    source_timestamp: Mapped[datetime | None] = mapped_column(TZDATETIME)
    location_raw: Mapped[str | None] = mapped_column(Text)
    source_sheet: Mapped[str] = mapped_column(String)
    source_row: Mapped[int] = mapped_column(Integer)
    raw_values_json: Mapped[dict[str, Any]] = mapped_column(JSONB)
    is_valid: Mapped[bool] = mapped_column(Boolean)
    validation_codes_json: Mapped[list[str]] = mapped_column(JSONB)
    observation_hash: Mapped[str] = mapped_column(String(64))
    imported_at: Mapped[datetime] = mapped_column(TZDATETIME)


class SupplierObservationConflict(Base):
    __tablename__ = "supplier_observation_conflicts"
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    supplier_id: Mapped[int] = mapped_column(ForeignKey("suppliers.id"))
    sku_normalized: Mapped[str] = mapped_column(String)
    source_timestamp: Mapped[datetime | None] = mapped_column(TZDATETIME)
    existing_observation_id: Mapped[int] = mapped_column(
        ForeignKey("supplier_observations.id")
    )
    incoming_import_id: Mapped[int] = mapped_column(ForeignKey("supplier_imports.id"))
    incoming_values_json: Mapped[dict[str, Any]] = mapped_column(JSONB)
    detected_at: Mapped[datetime] = mapped_column(TZDATETIME)
    status: Mapped[str] = mapped_column(String)
    resolution_note: Mapped[str | None] = mapped_column(Text)


class CatalogueVersion(Base):
    __tablename__ = "catalogue_versions"
    __table_args__ = (
        CheckConstraint(
            "effective_to IS NULL OR effective_to >= effective_from",
            name="ck_catalogue_version_effective_range",
        ),
        Index(
            "uq_catalogue_current",
            "is_current",
            unique=True,
            postgresql_where=text("is_current"),
        ),
    )
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    original_filename: Mapped[str] = mapped_column(String)
    file_sha256: Mapped[str] = mapped_column(String(64), index=True)
    stored_path: Mapped[str] = mapped_column(String)
    status: Mapped[str] = mapped_column(String)
    published_at: Mapped[datetime] = mapped_column(TZDATETIME)
    effective_from: Mapped[datetime] = mapped_column(TZDATETIME)
    effective_to: Mapped[datetime | None] = mapped_column(TZDATETIME)
    is_current: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    created_at: Mapped[datetime] = mapped_column(TZDATETIME)


class CatalogueProduct(Base):
    __tablename__ = "catalogue_products"
    __table_args__ = (
        UniqueConstraint(
            "catalogue_version_id", "sku_normalized", name="uq_catalogue_version_sku"
        ),
        Index('ix_catalogue_attributes_gin', 'attributes_json', postgresql_using='gin'),
        Index('ix_catalogue_spec_core', 'catalogue_version_id', 'category', 'brand', 'cpu_family'),
        CheckConstraint('purchase_price IS NULL OR purchase_price > 0', name='ck_catalogue_purchase_price_positive'),
        CheckConstraint('selling_price IS NULL OR selling_price >= 0', name='ck_catalogue_selling_price_nonnegative'),
        CheckConstraint(
            "installed_ram_gb IS NULL OR installed_ram_gb >= 0",
            name="ck_catalogue_product_installed_ram_nonnegative",
        ),
        CheckConstraint(
            "max_ram_gb IS NULL OR max_ram_gb >= 0",
            name="ck_catalogue_product_max_ram_nonnegative",
        ),
        CheckConstraint(
            "max_ram_gb IS NULL OR installed_ram_gb IS NULL "
            "OR max_ram_gb >= installed_ram_gb",
            name="ck_catalogue_product_ram_capacity",
        ),
        CheckConstraint(
            "ssd_gb IS NULL OR ssd_gb > 0",
            name="ck_catalogue_product_ssd_positive",
        ),
        CheckConstraint(
            "included_warranty_years IS NULL OR included_warranty_years >= 0",
            name="ck_catalogue_product_warranty_nonnegative",
        ),
        CheckConstraint(
            "screen_size_inches IS NULL OR screen_size_inches > 0",
            name="ck_catalogue_product_screen_positive",
        ),
        CheckConstraint(
            "lifecycle IN ('Active', 'End of sale', 'Discontinued')",
            name="ck_catalogue_product_lifecycle",
        ),
        CheckConstraint(
            "btrim(unit_of_measure) <> ''",
            name="ck_catalogue_product_unit_nonblank",
        ),
        CheckConstraint(
            "attribute_schema_version > 0",
            name="ck_catalogue_product_attribute_schema_positive",
        ),
        CheckConstraint(
            "btrim(sku_normalized) <> ''",
            name="ck_catalogue_product_sku_nonblank",
        ),
        CheckConstraint(
            "btrim(category) <> ''",
            name="ck_catalogue_product_category_nonblank",
        ),
        CheckConstraint(
            "jsonb_typeof(attributes_json) = 'object'",
            name="ck_catalogue_product_attributes_object",
        ),
    )
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    identifiers: Mapped[list['ProductIdentifier']] = relationship(lazy='selectin')
    catalogue_version_id: Mapped[int] = mapped_column(
        ForeignKey("catalogue_versions.id")
    )
    sku_raw: Mapped[str] = mapped_column(Text)
    sku_normalized: Mapped[str] = mapped_column(String)
    manufacturer_part_number: Mapped[str | None] = mapped_column(String)
    product_name: Mapped[str | None] = mapped_column(String)
    unit_of_measure: Mapped[str] = mapped_column(String, server_default="unit")
    brand: Mapped[str | None] = mapped_column(String)
    model: Mapped[str | None] = mapped_column(String)
    category: Mapped[str] = mapped_column(String)
    cpu_family: Mapped[str | None] = mapped_column(String)
    installed_ram_gb: Mapped[Decimal | None] = mapped_column(Numeric(24, 12))
    max_ram_gb: Mapped[Decimal | None] = mapped_column(Numeric(24, 12))
    ssd_gb: Mapped[Decimal | None] = mapped_column(Numeric(24, 12))
    os_edition: Mapped[str | None] = mapped_column(String)
    included_warranty_years: Mapped[int | None] = mapped_column(Integer)
    screen_size_inches: Mapped[Decimal | None] = mapped_column(Numeric(4, 1))
    lifecycle: Mapped[str] = mapped_column(String)
    notes: Mapped[str | None] = mapped_column(Text)
    attributes_json: Mapped[dict[str, Any]] = mapped_column(
        JSONB, server_default=text("'{}'::jsonb")
    )
    attribute_units_json: Mapped[dict[str, Any]] = mapped_column(JSONB, server_default=text("'{}'::jsonb"))
    attribute_evidence_json: Mapped[dict[str, Any]] = mapped_column(JSONB, server_default=text("'{}'::jsonb"))
    extraction_status: Mapped[str] = mapped_column(String, server_default="LEGACY")
    extraction_version: Mapped[str | None] = mapped_column(String)
    purchase_price: Mapped[Decimal | None] = mapped_column(MONEY)
    selling_price: Mapped[Decimal | None] = mapped_column(MONEY)
    profit_amount: Mapped[Decimal | None] = mapped_column(MONEY, Computed("selling_price - purchase_price", persisted=True))
    profit_percent: Mapped[Decimal | None] = mapped_column(Numeric(12, 4), Computed("(selling_price - purchase_price) / NULLIF(purchase_price, 0) * 100", persisted=True))
    pricing_source: Mapped[str] = mapped_column(String, server_default="UNKNOWN")
    pricing_policy_json: Mapped[dict[str, Any]] = mapped_column(JSONB, server_default=text("'{}'::jsonb"))
    attribute_schema_version: Mapped[int] = mapped_column(Integer, server_default="1")
    source_sheet: Mapped[str] = mapped_column(String)
    source_row: Mapped[int] = mapped_column(Integer)
    raw_values_json: Mapped[dict[str, Any]] = mapped_column(JSONB)
    created_at: Mapped[datetime] = mapped_column(TZDATETIME)


class ProductAttributeDefinition(Base):
    __tablename__ = 'product_attribute_definitions'
    __table_args__ = (CheckConstraint("key ~ '^[a-z][a-z0-9_]*$'", name='ck_attribute_key_english'),)
    key: Mapped[str] = mapped_column(String, primary_key=True)
    value_type: Mapped[str] = mapped_column(String)
    canonical_unit: Mapped[str | None] = mapped_column(String)
    label_en: Mapped[str] = mapped_column(String)
    label_th: Mapped[str | None] = mapped_column(String)


class ProductAttributeValue(Base):
    __tablename__ = 'product_attribute_values'
    __table_args__ = (
        UniqueConstraint('catalogue_product_id', 'attribute_key', name='uq_product_attribute'),
        Index('ix_product_attribute_number', 'attribute_key', 'value_number'),
        Index('ix_product_attribute_text', 'attribute_key', 'value_text'),
    )
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    catalogue_product_id: Mapped[int] = mapped_column(ForeignKey('catalogue_products.id'))
    attribute_key: Mapped[str] = mapped_column(ForeignKey('product_attribute_definitions.key'))
    value_number: Mapped[Decimal | None] = mapped_column(Numeric(30, 12))
    value_text: Mapped[str | None] = mapped_column(Text)
    value_boolean: Mapped[bool | None] = mapped_column(Boolean)
    value_json: Mapped[Any | None] = mapped_column(JSONB)
    unit: Mapped[str | None] = mapped_column(String)
    evidence_quote: Mapped[str] = mapped_column(Text)


class ProductIdentifier(Base):
    __tablename__ = 'product_identifiers'
    __table_args__ = (
        UniqueConstraint('catalogue_product_id', 'identifier_normalized', name='uq_product_identifier'),
        Index('ix_product_identifier_lookup', 'identifier_normalized'),
    )
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    catalogue_product_id: Mapped[int] = mapped_column(ForeignKey('catalogue_products.id'))
    identifier_raw: Mapped[str] = mapped_column(Text)
    identifier_normalized: Mapped[str] = mapped_column(String)
    identifier_type: Mapped[str] = mapped_column(String)


class WorkbookSourceImport(Base):
    __tablename__ = 'workbook_source_imports'
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    supplier_code: Mapped[str] = mapped_column(String)
    file_sha256: Mapped[str] = mapped_column(String(64), unique=True)
    filename: Mapped[str] = mapped_column(Text)
    manifest_hash: Mapped[str] = mapped_column(String(64))
    manifest_json: Mapped[dict[str, Any]] = mapped_column(JSONB)
    expected_row_count: Mapped[int] = mapped_column(Integer)
    source_date: Mapped[datetime | None] = mapped_column(TZDATETIME)
    source_date_origin: Mapped[str] = mapped_column(String)
    status: Mapped[str] = mapped_column(String)
    catalogue_version_id: Mapped[int | None] = mapped_column(ForeignKey('catalogue_versions.id'))
    supplier_import_id: Mapped[int | None] = mapped_column(ForeignKey('supplier_imports.id'))
    created_at: Mapped[datetime] = mapped_column(TZDATETIME)


class WorkbookSourceRow(Base):
    __tablename__ = 'workbook_source_rows'
    __table_args__ = (UniqueConstraint('source_import_id', 'source_sheet', 'source_row', name='uq_workbook_source_row'),)
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    source_import_id: Mapped[int] = mapped_column(ForeignKey('workbook_source_imports.id'))
    source_sheet: Mapped[str] = mapped_column(String)
    source_row: Mapped[int] = mapped_column(Integer)
    row_hash: Mapped[str] = mapped_column(String(64))
    raw_values_json: Mapped[dict[str, Any]] = mapped_column(JSONB)
    catalogue_product_id: Mapped[int | None] = mapped_column(ForeignKey('catalogue_products.id'))


class Email(Base):
    __tablename__ = "emails"
    __table_args__ = (
        UniqueConstraint(
            "provider", "provider_message_id", name="uq_email_provider_message"
        ),
    )
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    provider: Mapped[str] = mapped_column(String)
    provider_message_id: Mapped[str] = mapped_column(String)
    provider_thread_id: Mapped[str | None] = mapped_column(String)
    from_address: Mapped[str | None] = mapped_column(String)
    to_addresses_json: Mapped[list[str]] = mapped_column(JSONB)
    subject: Mapped[str | None] = mapped_column(Text)
    body_text: Mapped[str | None] = mapped_column(Text)
    body_html: Mapped[str | None] = mapped_column(Text)
    received_at: Mapped[datetime | None] = mapped_column(TZDATETIME)
    ingested_at: Mapped[datetime] = mapped_column(TZDATETIME)
    status: Mapped[str] = mapped_column(String)
    enquiry_classification: Mapped[str | None] = mapped_column(String(32))
    classification_reason: Mapped[str | None] = mapped_column(Text)
    classification_model: Mapped[str | None] = mapped_column(String(100))
    classified_at: Mapped[datetime | None] = mapped_column(TZDATETIME)
    telegram_message_id: Mapped[str | None] = mapped_column(String)
    raw_metadata_json: Mapped[dict[str, Any]] = mapped_column(JSONB)


class EmailAttachment(Base):
    __tablename__ = "email_attachments"
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    email_id: Mapped[int] = mapped_column(ForeignKey("emails.id"))
    filename: Mapped[str] = mapped_column(String)
    mime_type: Mapped[str | None] = mapped_column(String)
    stored_path: Mapped[str] = mapped_column(String)
    sha256: Mapped[str] = mapped_column(String(64))
    size_bytes: Mapped[int] = mapped_column(BigInteger)
    created_at: Mapped[datetime] = mapped_column(TZDATETIME)


class Enquiry(Base):
    __tablename__ = "enquiries"
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    request_id: Mapped[str] = mapped_column(String, unique=True)
    email_id: Mapped[int | None] = mapped_column(ForeignKey("emails.id"))
    customer_name: Mapped[str | None] = mapped_column(String)
    customer_email: Mapped[str | None] = mapped_column(String)
    subject: Mapped[str | None] = mapped_column(Text)
    original_text: Mapped[str] = mapped_column(Text)
    language: Mapped[str | None] = mapped_column(String)
    status: Mapped[str] = mapped_column(String)
    parser_type: Mapped[str | None] = mapped_column(String)
    parser_version: Mapped[str | None] = mapped_column(String)
    created_at: Mapped[datetime] = mapped_column(TZDATETIME)
    updated_at: Mapped[datetime] = mapped_column(TZDATETIME)

    @property
    def history_id(self):
        from app.clock import BANGKOK
        return f"ENQ-{self.created_at.astimezone(BANGKOK).year}-{self.id:06d}"


class EnquiryItem(Base):
    __tablename__ = "enquiry_items"
    __table_args__ = (
        UniqueConstraint("enquiry_id", "line_no", name="uq_enquiry_line"),
    )
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    enquiry_id: Mapped[int] = mapped_column(ForeignKey("enquiries.id"))
    line_no: Mapped[int] = mapped_column(Integer)
    request_type: Mapped[str] = mapped_column(String)
    quantity: Mapped[int | None] = mapped_column(Integer)
    exact_sku: Mapped[str | None] = mapped_column(String)
    status: Mapped[str] = mapped_column(String)
    created_at: Mapped[datetime] = mapped_column(TZDATETIME)


class EnquiryRequirement(Base):
    __tablename__ = "enquiry_requirements"
    __table_args__ = (
        CheckConstraint(
            "installed_ram_gb_min IS NULL OR installed_ram_gb_min >= 0",
            name="ck_enquiry_requirement_ram_nonnegative",
        ),
        CheckConstraint(
            "ssd_gb_min IS NULL OR ssd_gb_min >= 0",
            name="ck_enquiry_requirement_ssd_nonnegative",
        ),
        CheckConstraint(
            "included_warranty_years_min IS NULL "
            "OR included_warranty_years_min >= 0",
            name="ck_enquiry_requirement_warranty_nonnegative",
        ),
        CheckConstraint(
            "screen_size_inches IS NULL OR screen_size_inches > 0",
            name="ck_enquiry_requirement_screen_positive",
        ),
        CheckConstraint(
            "budget IS NULL OR budget > 0",
            name="ck_enquiry_requirement_budget_positive",
        ),
    )
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    enquiry_item_id: Mapped[int] = mapped_column(
        ForeignKey("enquiry_items.id"), unique=True
    )
    category: Mapped[str | None] = mapped_column(String)
    installed_ram_gb_min: Mapped[int | None] = mapped_column(Integer)
    ssd_gb_min: Mapped[int | None] = mapped_column(Integer)
    os_edition: Mapped[str | None] = mapped_column(String)
    included_warranty_years_min: Mapped[int | None] = mapped_column(Integer)
    cpu_family: Mapped[str | None] = mapped_column(String)
    brand: Mapped[str | None] = mapped_column(String)
    screen_size_inches: Mapped[Decimal | None] = mapped_column(Numeric(4, 1))
    budget: Mapped[Decimal | None] = mapped_column(MONEY)
    extra_constraints_json: Mapped[dict[str, Any]] = mapped_column(JSONB)
    missing_fields_json: Mapped[list[str]] = mapped_column(JSONB)
    raw_extraction_json: Mapped[dict[str, Any]] = mapped_column(JSONB)


class Comparison(Base):
    __tablename__ = "comparisons"
    __table_args__ = (
        ForeignKeyConstraint(
            ["selected_candidate_id"],
            ["comparison_candidates.id"],
            name="fk_comparison_selected",
            use_alter=True,
        ),
    )
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    enquiry_item_id: Mapped[int] = mapped_column(ForeignKey("enquiry_items.id"))
    catalogue_version_id: Mapped[int] = mapped_column(
        ForeignKey("catalogue_versions.id")
    )
    evaluation_time: Mapped[datetime] = mapped_column(TZDATETIME)
    status: Mapped[str] = mapped_column(String)
    selected_candidate_id: Mapped[int | None] = mapped_column(BigInteger)
    started_at: Mapped[datetime] = mapped_column(TZDATETIME)
    completed_at: Mapped[datetime | None] = mapped_column(TZDATETIME)
    created_at: Mapped[datetime] = mapped_column(TZDATETIME)


class ComparisonCandidate(Base):
    __tablename__ = "comparison_candidates"
    __table_args__ = (
        Index("ix_comparison_candidate_comparison_product", "comparison_id", "catalogue_product_id"),
        CheckConstraint(
            "allocated_quantity IS NULL OR allocated_quantity > 0",
            name="ck_comparison_candidate_allocated_quantity",
        ),
    )
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    comparison_id: Mapped[int] = mapped_column(ForeignKey("comparisons.id"))
    catalogue_product_id: Mapped[int | None] = mapped_column(
        ForeignKey("catalogue_products.id")
    )
    supplier_observation_id: Mapped[int | None] = mapped_column(
        ForeignKey("supplier_observations.id")
    )
    sku_normalized: Mapped[str | None] = mapped_column(String)
    supplier_id: Mapped[int | None] = mapped_column(ForeignKey("suppliers.id"))
    unit_cost_thb: Mapped[Decimal | None] = mapped_column(MONEY)
    stock_qty: Mapped[int | None] = mapped_column(Integer)
    source_timestamp: Mapped[datetime | None] = mapped_column(TZDATETIME)
    age_seconds: Mapped[int | None] = mapped_column(BigInteger)
    is_eligible: Mapped[bool] = mapped_column(Boolean)
    is_selected: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    allocated_quantity: Mapped[int | None] = mapped_column(Integer)
    rejection_codes_json: Mapped[list[str]] = mapped_column(JSONB)
    validation_details_json: Mapped[dict[str, Any]] = mapped_column(JSONB)
    rank_order: Mapped[int | None] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(TZDATETIME)


class WebSupplierOffer(Base):
    __tablename__ = "web_supplier_offers"
    __table_args__ = (
        UniqueConstraint("enquiry_item_id", "evidence_hash", name="uq_web_offer_snapshot"),
        CheckConstraint("unit_cost_thb IS NULL OR unit_cost_thb > 0", name="ck_web_offer_cost"),
        Index("ix_web_offer_item", "enquiry_item_id"),
    )
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    enquiry_item_id: Mapped[int] = mapped_column(ForeignKey("enquiry_items.id"))
    supplier: Mapped[str] = mapped_column(String)
    product: Mapped[str] = mapped_column(Text)
    url: Mapped[str] = mapped_column(Text)
    unit_cost_thb: Mapped[Decimal | None] = mapped_column(MONEY)
    checked_at: Mapped[datetime | None] = mapped_column(TZDATETIME)
    evidence_json: Mapped[dict[str, Any]] = mapped_column(JSONB)
    evidence_hash: Mapped[str] = mapped_column(String(64))
    requirements_hash: Mapped[str] = mapped_column(String(64))
    is_current: Mapped[bool] = mapped_column(Boolean, default=True)
    is_selected: Mapped[bool] = mapped_column(Boolean, default=False)
    confirmed_at: Mapped[datetime | None] = mapped_column(TZDATETIME)
    confirmed_quantity: Mapped[int | None] = mapped_column(Integer)
    confirmed_by: Mapped[str | None] = mapped_column(String)
    confirmation_note: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(TZDATETIME)


class Quotation(Base):
    __tablename__ = "quotations"
    __table_args__ = (
        ForeignKeyConstraint(
            ["current_version_id"],
            ["quotation_versions.id"],
            name="fk_quotation_current",
            use_alter=True,
        ),
    )
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    quote_number: Mapped[str] = mapped_column(String, unique=True)
    enquiry_id: Mapped[int] = mapped_column(ForeignKey("enquiries.id"))
    current_version_id: Mapped[int | None] = mapped_column(BigInteger)
    created_at: Mapped[datetime] = mapped_column(TZDATETIME)


class QuotationVersion(Base):
    __tablename__ = "quotation_versions"
    __table_args__ = (
        UniqueConstraint("quotation_id", "version_no", name="uq_quotation_version"),
    )
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    quotation_id: Mapped[int] = mapped_column(ForeignKey("quotations.id"))
    version_no: Mapped[int] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String)
    source_comparison_id: Mapped[int | None] = mapped_column(ForeignKey("comparisons.id"))
    customer_name: Mapped[str | None] = mapped_column(String)
    currency: Mapped[str] = mapped_column(String)
    selected_supplier_id: Mapped[int | None] = mapped_column(ForeignKey("suppliers.id"))
    selected_sku: Mapped[str] = mapped_column(String)
    quantity: Mapped[int] = mapped_column(Integer)
    unit_supplier_cost_internal: Mapped[Decimal] = mapped_column(MONEY)
    unit_selling_price: Mapped[Decimal] = mapped_column(MONEY)
    line_total: Mapped[Decimal] = mapped_column(MONEY)
    tax_status: Mapped[int] = mapped_column(Integer, server_default="2")
    vat_type: Mapped[int] = mapped_column(Integer, server_default="1")
    vat_amount: Mapped[Decimal] = mapped_column(MONEY, server_default="0")
    grand_total: Mapped[Decimal | None] = mapped_column(MONEY)
    content_hash: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(TZDATETIME)
    superseded_at: Mapped[datetime | None] = mapped_column(TZDATETIME)


class ManualQuotationItem(Base):
    __tablename__ = "manual_quotation_items"
    __table_args__ = (
        CheckConstraint("quantity > 0 AND unit_selling_price > 0", name="ck_manual_quote_item_amounts"),
        UniqueConstraint("enquiry_id", "submission_key", name="uq_manual_quote_item_submission"),
    )
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    enquiry_id: Mapped[int] = mapped_column(ForeignKey("enquiries.id"), index=True)
    enquiry_item_id: Mapped[int | None] = mapped_column(ForeignKey("enquiry_items.id"))
    description: Mapped[str] = mapped_column(String(256))
    sku: Mapped[str | None] = mapped_column(String(100))
    note: Mapped[str | None] = mapped_column(String(500))
    quantity: Mapped[int] = mapped_column(Integer)
    unit_selling_price: Mapped[Decimal] = mapped_column(MONEY)
    is_current: Mapped[bool] = mapped_column(Boolean, server_default=text("true"))
    actor: Mapped[str] = mapped_column(String)
    submission_key: Mapped[str | None] = mapped_column(String(32))
    updated_at: Mapped[datetime] = mapped_column(TZDATETIME)


class QuotationLine(Base):
    __tablename__ = "quotation_lines"
    __table_args__ = (
        UniqueConstraint("quotation_version_id", "line_no", name="uq_quote_line"),
        CheckConstraint("num_nonnulls(catalogue_product_id, web_offer_id, manual_item_id) = 1"
                        " AND (enquiry_item_id IS NOT NULL OR manual_item_id IS NOT NULL)", name="ck_quote_line_one_source"),
    )
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    quotation_version_id: Mapped[int] = mapped_column(
        ForeignKey("quotation_versions.id")
    )
    line_no: Mapped[int] = mapped_column(Integer)
    enquiry_item_id: Mapped[int | None] = mapped_column(ForeignKey("enquiry_items.id"))
    manual_item_id: Mapped[int | None] = mapped_column(ForeignKey("manual_quotation_items.id"))
    catalogue_product_id: Mapped[int | None] = mapped_column(
        ForeignKey("catalogue_products.id")
    )
    web_offer_id: Mapped[int | None] = mapped_column(ForeignKey("web_supplier_offers.id"))
    supplier_observation_id: Mapped[int | None] = mapped_column(
        ForeignKey("supplier_observations.id")
    )
    sku: Mapped[str] = mapped_column(String)
    description: Mapped[str] = mapped_column(Text)
    quantity: Mapped[int] = mapped_column(Integer)
    unit_supplier_cost_internal: Mapped[Decimal] = mapped_column(MONEY)
    unit_selling_price: Mapped[Decimal] = mapped_column(MONEY)
    line_total: Mapped[Decimal] = mapped_column(MONEY)


class QuotationLineSupplierAllocation(Base):
    __tablename__ = "quotation_line_supplier_allocations"
    __table_args__ = (
        CheckConstraint("quantity > 0", name="ck_quote_allocation_quantity_positive"),
        UniqueConstraint(
            "quotation_line_id",
            "supplier_observation_id",
            name="uq_quote_line_supplier_observation",
        ),
    )
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    quotation_line_id: Mapped[int] = mapped_column(ForeignKey("quotation_lines.id"))
    supplier_observation_id: Mapped[int] = mapped_column(
        ForeignKey("supplier_observations.id")
    )
    quantity: Mapped[int] = mapped_column(Integer)
    unit_cost_thb: Mapped[Decimal] = mapped_column(MONEY)


class Approval(Base):
    __tablename__ = "approvals"
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    quotation_version_id: Mapped[int] = mapped_column(
        ForeignKey("quotation_versions.id")
    )
    content_hash: Mapped[str] = mapped_column(String(64))
    actor_type: Mapped[str] = mapped_column(String)
    actor_identifier: Mapped[str] = mapped_column(String)
    decision: Mapped[str] = mapped_column(String)
    comment: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(TZDATETIME)


class ExternalDocument(Base):
    __tablename__ = "external_documents"
    __table_args__ = (
        UniqueConstraint(
            "provider", "idempotency_key", name="uq_external_document_key"
        ),
    )
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    quotation_version_id: Mapped[int] = mapped_column(
        ForeignKey("quotation_versions.id")
    )
    provider: Mapped[str] = mapped_column(String)
    idempotency_key: Mapped[str] = mapped_column(String)
    external_id: Mapped[str | None] = mapped_column(String)
    external_status: Mapped[str | None] = mapped_column(String)
    external_code: Mapped[str | None] = mapped_column(String)
    document_link: Mapped[str | None] = mapped_column(Text)
    provider_response_json: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    document_pdf_path: Mapped[str | None] = mapped_column(String)
    document_xlsx_path: Mapped[str | None] = mapped_column(String)
    created_at: Mapped[datetime] = mapped_column(TZDATETIME)
    last_reconciled_at: Mapped[datetime | None] = mapped_column(TZDATETIME)


class PeakIdentityMapping(Base):
    __tablename__ = "peak_identity_mappings"
    __table_args__ = (
        UniqueConstraint("provider", "account_key", "kind", "internal_key", name="uq_peak_identity"),
        CheckConstraint("kind IN ('CONTACT', 'PRODUCT')", name="ck_peak_identity_kind"),
    )
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    provider: Mapped[str] = mapped_column(String)
    account_key: Mapped[str] = mapped_column(String)
    kind: Mapped[str] = mapped_column(String)
    internal_key: Mapped[str] = mapped_column(String)
    peak_id: Mapped[str] = mapped_column(String)
    peak_code: Mapped[str | None] = mapped_column(String)
    created_at: Mapped[datetime] = mapped_column(TZDATETIME)
    updated_at: Mapped[datetime] = mapped_column(TZDATETIME)


class ExternalAttempt(Base):
    __tablename__ = "external_attempts"
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    quotation_version_id: Mapped[int] = mapped_column(
        ForeignKey("quotation_versions.id")
    )
    provider: Mapped[str] = mapped_column(String)
    action: Mapped[str] = mapped_column(String)
    idempotency_key: Mapped[str] = mapped_column(String)
    attempt_no: Mapped[int] = mapped_column(Integer)
    request_summary_json: Mapped[dict[str, Any]] = mapped_column(JSONB)
    response_summary_json: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    result: Mapped[str] = mapped_column(String)
    error_type: Mapped[str | None] = mapped_column(String)
    error_message: Mapped[str | None] = mapped_column(Text)
    started_at: Mapped[datetime] = mapped_column(TZDATETIME)
    finished_at: Mapped[datetime | None] = mapped_column(TZDATETIME)


class Job(Base):
    __tablename__ = "jobs"
    __table_args__ = (
        Index("ix_jobs_entity_status", "job_type", "entity_type", "entity_id", "status"),
        Index("ix_jobs_status_locked_at", "status", "locked_at"),
        Index(
            "uq_jobs_dedupe_key",
            "dedupe_key",
            unique=True,
            postgresql_where=text("dedupe_key IS NOT NULL"),
        ),
    )
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    job_type: Mapped[str] = mapped_column(String)
    entity_type: Mapped[str | None] = mapped_column(String)
    entity_id: Mapped[int | None] = mapped_column(BigInteger)
    payload_json: Mapped[dict[str, Any]] = mapped_column(JSONB)
    status: Mapped[str] = mapped_column(String)
    attempt_count: Mapped[int] = mapped_column(Integer, server_default="0")
    max_attempts: Mapped[int] = mapped_column(Integer, server_default="5")
    available_at: Mapped[datetime] = mapped_column(TZDATETIME)
    started_at: Mapped[datetime | None] = mapped_column(TZDATETIME)
    finished_at: Mapped[datetime | None] = mapped_column(TZDATETIME)
    locked_by: Mapped[str | None] = mapped_column(String)
    locked_at: Mapped[datetime | None] = mapped_column(TZDATETIME)
    last_error: Mapped[str | None] = mapped_column(Text)
    dedupe_key: Mapped[str | None] = mapped_column(String, index=True)
    created_at: Mapped[datetime] = mapped_column(TZDATETIME)


class WorkerHeartbeat(Base):
    __tablename__ = "worker_heartbeats"
    instance_id: Mapped[str] = mapped_column(String, primary_key=True)
    service: Mapped[str] = mapped_column(String, index=True)
    pid: Mapped[int] = mapped_column(Integer)
    started_at: Mapped[datetime] = mapped_column(TZDATETIME)
    last_seen_at: Mapped[datetime] = mapped_column(TZDATETIME, index=True)
    last_progress_at: Mapped[datetime] = mapped_column(TZDATETIME)
    details: Mapped[dict[str, Any]] = mapped_column(JSONB)


class WorkflowEvent(Base):
    __tablename__ = "workflow_events"
    __table_args__ = (Index("ix_workflow_events_entity_event", "entity_type", "entity_id", "event_type", "id"),)
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    entity_type: Mapped[str] = mapped_column(String)
    entity_id: Mapped[int] = mapped_column(BigInteger)
    event_type: Mapped[str] = mapped_column(String)
    from_state: Mapped[str | None] = mapped_column(String)
    to_state: Mapped[str | None] = mapped_column(String)
    payload_json: Mapped[dict[str, Any]] = mapped_column(JSONB)
    actor_type: Mapped[str | None] = mapped_column(String)
    actor_id: Mapped[str | None] = mapped_column(String)
    created_at: Mapped[datetime] = mapped_column(TZDATETIME)


class TelegramTextRequest(Base):
    __tablename__ = "telegram_text_requests"
    __table_args__ = (UniqueConstraint("chat_id", "message_id", name="uq_telegram_text_message"),)
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    chat_id: Mapped[int] = mapped_column(BigInteger)
    user_id: Mapped[int] = mapped_column(BigInteger)
    message_id: Mapped[int] = mapped_column(BigInteger)
    original_text: Mapped[str] = mapped_column(Text)
    quoted_text: Mapped[str | None] = mapped_column(Text)
    parent_request_id: Mapped[int | None] = mapped_column(ForeignKey("telegram_text_requests.id"))
    reference_enquiry_id: Mapped[int | None] = mapped_column(ForeignKey("enquiries.id"))
    enquiry_id: Mapped[int | None] = mapped_column(ForeignKey("enquiries.id"))
    status: Mapped[str] = mapped_column(String)
    plan_json: Mapped[dict] = mapped_column(JSONB, server_default=text("'{}'::jsonb"))
    attachments_json: Mapped[list] = mapped_column(JSONB, server_default=text("'[]'::jsonb"))
    error_message: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(TZDATETIME)
    updated_at: Mapped[datetime] = mapped_column(TZDATETIME)


class TelegramSupplierUpload(Base):
    __tablename__ = "telegram_supplier_uploads"
    __table_args__ = (UniqueConstraint("chat_id", "message_id", name="uq_telegram_supplier_message"),)
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    chat_id: Mapped[int] = mapped_column(BigInteger)
    user_id: Mapped[int] = mapped_column(BigInteger)
    reviewed_by_user_id: Mapped[int | None] = mapped_column(BigInteger)
    confirmed_by_user_id: Mapped[int | None] = mapped_column(BigInteger)
    message_id: Mapped[int] = mapped_column(BigInteger)
    file_id: Mapped[str] = mapped_column(Text)
    filename: Mapped[str] = mapped_column(String)
    stored_path: Mapped[str | None] = mapped_column(Text)
    file_sha256: Mapped[str | None] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String)
    supplier_id: Mapped[int | None] = mapped_column(ForeignKey("suppliers.id"))
    table_index: Mapped[int] = mapped_column(Integer, server_default="0")
    revision: Mapped[int] = mapped_column(Integer, server_default="0")
    tables_json: Mapped[list] = mapped_column(JSONB, server_default=text("'[]'::jsonb"))
    mapping_json: Mapped[dict] = mapped_column(JSONB, server_default=text("'{}'::jsonb"))
    preview_json: Mapped[dict] = mapped_column(JSONB, server_default=text("'{}'::jsonb"))
    supplier_import_id: Mapped[int | None] = mapped_column(ForeignKey("supplier_imports.id"))
    reply_message_id: Mapped[int | None] = mapped_column(BigInteger)
    error_message: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(TZDATETIME)
    updated_at: Mapped[datetime] = mapped_column(TZDATETIME)


class TelegramUpdateReceipt(Base):
    __tablename__ = "telegram_update_receipts"
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    update_id: Mapped[int] = mapped_column(BigInteger, unique=True)
    callback_query_id: Mapped[str | None] = mapped_column(String, unique=True)
    user_id: Mapped[int | None] = mapped_column(BigInteger)
    chat_id: Mapped[int | None] = mapped_column(BigInteger)
    callback_data: Mapped[str | None] = mapped_column(String)
    status: Mapped[str] = mapped_column(String)
    error_message: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(TZDATETIME)
    completed_at: Mapped[datetime | None] = mapped_column(TZDATETIME)


class TelegramNotification(Base):
    __tablename__ = "telegram_notifications"
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    dedupe_key: Mapped[str] = mapped_column(String, unique=True)
    chat_id: Mapped[int] = mapped_column(BigInteger)
    message_kind: Mapped[str] = mapped_column(String)
    entity_type: Mapped[str] = mapped_column(String)
    entity_id: Mapped[int] = mapped_column(BigInteger)
    telegram_message_id: Mapped[str | None] = mapped_column(String)
    status: Mapped[str] = mapped_column(String)
    error_message: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(TZDATETIME)
    sent_at: Mapped[datetime | None] = mapped_column(TZDATETIME)


class AuditEvent(Base):
    __tablename__ = "audit_events"
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    entity_type: Mapped[str] = mapped_column(String)
    entity_id: Mapped[int] = mapped_column(BigInteger)
    entity_version: Mapped[str | None] = mapped_column(String)
    action: Mapped[str] = mapped_column(String)
    actor_type: Mapped[str | None] = mapped_column(String)
    actor_identifier: Mapped[str | None] = mapped_column(String)
    before_json: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    after_json: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    reason_code: Mapped[str | None] = mapped_column(String)
    metadata_json: Mapped[dict[str, Any]] = mapped_column(JSONB)
    created_at: Mapped[datetime] = mapped_column(TZDATETIME)


class TelegramTeamGroup(Base):
    __tablename__ = "telegram_team_groups"
    owner_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    chat_id: Mapped[int] = mapped_column(BigInteger)
    updated_at: Mapped[datetime] = mapped_column(TZDATETIME)


class TelegramTeamMember(Base):
    __tablename__ = "telegram_team_members"
    owner_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    user_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    is_active: Mapped[bool] = mapped_column(Boolean)
    updated_at: Mapped[datetime] = mapped_column(TZDATETIME)
