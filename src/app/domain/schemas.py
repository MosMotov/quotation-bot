from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field, field_validator

from app.domain.enums import (
    EmailClassification,
    EnquiryStatus,
    ImportStatus,
    RejectionCode,
    RequestType,
)


class RawSupplierRow(BaseModel):
    values: dict[str, Any]
    raw_values: dict[str, Any]
    source_sheet: str
    source_row: int = Field(ge=7)


class SupplierObservationInput(BaseModel):
    sku_raw: str
    sku_normalized: str
    description_raw: str | None
    unit_cost_raw: str | None
    unit_cost_thb: Decimal | None
    stock_raw: str | None
    stock_qty: int | None
    currency_raw: str | None
    currency_normalized: str | None
    source_timestamp_raw: str | None
    source_timestamp: datetime | None
    location_raw: str | None
    source_sheet: str
    source_row: int
    raw_values: dict[str, Any]
    is_valid: bool
    validation_codes: list[str]
    observation_hash: str

    @field_validator("source_timestamp")
    @classmethod
    def timestamp_must_be_aware(cls, value: datetime | None) -> datetime | None:
        if value is not None and (value.tzinfo is None or value.utcoffset() is None):
            raise ValueError("source timestamp must be timezone-aware")
        return value


class RawCatalogueRow(BaseModel):
    values: dict[str, Any]
    raw_values: dict[str, Any]
    source_sheet: str
    source_row: int = Field(ge=7)


class CatalogueProductInput(BaseModel):
    sku_raw: str
    sku_normalized: str
    manufacturer_part_number: str | None = None
    product_name: str | None = None
    unit_of_measure: str = Field(default="unit", min_length=1)
    brand: str | None
    model: str | None
    category: str
    cpu_family: str | None
    installed_ram_gb: int | None = Field(ge=0)
    max_ram_gb: int | None = Field(ge=0)
    ssd_gb: int | None = Field(gt=0)
    os_edition: str | None
    included_warranty_years: int | None = Field(ge=0)
    screen_size_inches: Decimal | None = Field(default=None, gt=0)
    lifecycle: str
    notes: str | None
    attributes: dict[str, Any] = Field(default_factory=dict)
    attribute_schema_version: int = Field(default=1, ge=1)
    source_sheet: str
    source_row: int
    raw_values: dict[str, Any]


class ImportRowError(BaseModel):
    source_sheet: str
    source_row: int
    codes: list[str]


class ImportResult(BaseModel):
    status: ImportStatus
    import_id: int
    duplicate_of_import_id: int | None = None
    rows_seen: int = Field(default=0, ge=0)
    rows_valid: int = Field(default=0, ge=0)
    rows_invalid: int = Field(default=0, ge=0)
    rows_inserted: int = Field(default=0, ge=0)
    rows_duplicate: int = Field(default=0, ge=0)
    rows_conflict: int = Field(default=0, ge=0)
    errors: list[ImportRowError] = Field(default_factory=list)


class RequirementSet(BaseModel):
    request_type: RequestType
    quantity: int | None = None
    exact_sku: str | None = None
    category: str | None = None
    installed_ram_gb_min: int | None = Field(default=None, ge=0)
    ssd_gb_min: int | None = Field(default=None, ge=0)
    os_edition: str | None = None
    included_warranty_years_min: int | None = Field(default=None, ge=0)
    cpu_family: str | None = None
    brand: str | None = None
    screen_size_inches: Decimal | None = Field(default=None, gt=0)
    budget: Decimal | None = Field(default=None, gt=0)
    extra_constraints: dict[str, Any] = Field(default_factory=dict)
    preferences: dict[str, Any] = Field(default_factory=dict)
    raw_extraction: dict[str, Any] = Field(default_factory=dict)


class EmailClassificationResult(BaseModel):
    model_config = {"extra": "forbid", "str_strip_whitespace": True}

    verdict: EmailClassification
    reason: str = Field(min_length=1, max_length=500)


class CatalogueOffer(BaseModel):
    knowledge_evidence: dict[str, Any] = Field(default_factory=dict)
    extraction_status: str = 'LEGACY'
    attributes: dict[str, Any] = Field(default_factory=dict)
    attribute_units: dict[str, str | None] = Field(default_factory=dict)
    identifier_aliases: list[str] = Field(default_factory=list)
    id: int
    sku_normalized: str
    product_name: str | None = None
    manufacturer_part_number: str | None = None
    brand: str | None
    category: str
    cpu_family: str | None
    installed_ram_gb: Decimal | None = Field(ge=0)
    max_ram_gb: Decimal | None = Field(ge=0)
    ssd_gb: Decimal | None = Field(gt=0)
    os_edition: str | None
    included_warranty_years: int | None = Field(ge=0)
    screen_size_inches: Decimal | None = Field(gt=0)
    lifecycle: str


class SupplierOffer(BaseModel):
    catalogue_product_id: int | None = None
    identity_status: str = "legacy"
    supplier_product_id: int | None = None
    source_description: str | None = None
    id: int
    supplier_id: int
    sku_normalized: str
    unit_cost_thb: Decimal | None
    stock_qty: int | None
    currency_normalized: str | None
    source_timestamp: datetime | None
    is_valid: bool
    validation_codes: list[str] = Field(default_factory=list)
    has_open_conflict: bool = False


class CandidateEvaluation(BaseModel):
    catalogue_product_id: int | None
    supplier_observation_id: int
    sku_normalized: str
    supplier_id: int
    unit_cost_thb: Decimal | None
    stock_qty: int | None
    source_timestamp: datetime | None
    age_seconds: int | None
    is_eligible: bool
    is_selected: bool = False
    allocated_quantity: int | None = Field(default=None, gt=0)
    rejection_codes: list[RejectionCode] = Field(default_factory=list)
    validation_details: dict[str, Any] = Field(default_factory=dict)
    rank_order: int | None = None


class PriceCalculation(BaseModel):
    unit_selling_price: Decimal
    line_total: Decimal


class SelectionResult(BaseModel):
    status: EnquiryStatus
    catalogue_only_sku: str | None = None
    candidates: list[CandidateEvaluation] = Field(default_factory=list)
    selected: CandidateEvaluation | None = None
    allocations: list[CandidateEvaluation] = Field(default_factory=list)
    missing_fields: list[str] = Field(default_factory=list)
    explanation: str


class SupplierAllocation(BaseModel):
    supplier_observation_id: int
    supplier_id: int
    supplier_code: str
    sku_normalized: str
    quantity: int = Field(gt=0)
    unit_cost_thb: Decimal = Field(gt=0)


class DecisionResult(BaseModel):
    enquiry_id: int
    enquiry_item_id: int
    comparison_id: int | None = None
    status: EnquiryStatus
    sku_normalized: str | None = None
    supplier_code: str | None = None
    supplier_cost: Decimal | None = None
    unit_selling_price: Decimal | None = None
    line_total: Decimal | None = None
    allocations: list[SupplierAllocation] = Field(default_factory=list)
    explanation: str


class QuoteVersionResult(BaseModel):
    quotation_id: int
    version_id: int
    quote_number: str
    version_no: int
    status: EnquiryStatus
    content_hash: str


class DocumentPaths(BaseModel):
    xlsx: Path
    pdf: Path
    preview: Path
