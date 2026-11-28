import json
from decimal import Decimal
from hashlib import sha256

from pydantic import BaseModel, Field


class QuoteSupplierAllocation(BaseModel):
    supplier_observation_id: int
    supplier_id: int
    quantity: int
    unit_cost_thb: Decimal


class QuoteLineContent(BaseModel):
    sku: str
    supplier_id: int | None
    quantity: int
    unit_selling_price: Decimal
    allocations: list[QuoteSupplierAllocation] = Field(default_factory=list)
    web_evidence_hash: str | None = None
    manual_content_hash: str | None = None


class QuoteContent(BaseModel):
    lines: list[QuoteLineContent]
    tax_status: int = 2
    vat_type: int = 1


def content_hash(content: QuoteContent) -> str:
    values = content.model_dump(mode="json")
    for line in values["lines"]:
        if line["web_evidence_hash"] is None:
            line.pop("web_evidence_hash")
        if line["manual_content_hash"] is None:
            line.pop("manual_content_hash")
    # Preserve approval hashes created before tax settings were introduced.
    if content.tax_status == 2 and content.vat_type == 1:
        values.pop("tax_status")
        values.pop("vat_type")
    canonical = json.dumps(
        values, sort_keys=True, separators=(",", ":")
    )
    return sha256(canonical.encode("utf-8")).hexdigest()
