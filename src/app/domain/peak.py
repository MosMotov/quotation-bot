from datetime import datetime
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class PeakProduct(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    productId: UUID | None = None
    description: str
    quantity: Decimal = Field(gt=0)
    price: Decimal = Field(gt=0)
    discount: str = "0"
    vatType: int = Field(ge=1, le=3)

    @field_validator("description")
    @classmethod
    def validate_description(cls, value):
        if not value.strip():
            raise ValueError("A quotation line requires a description")
        return value

    @field_validator("discount")
    @classmethod
    def validate_discount(cls, value):
        percent = value.endswith("%")
        try:
            amount = Decimal(value[:-1] if percent else value)
        except InvalidOperation:
            raise ValueError("Invalid discount") from None
        if not amount.is_finite() or amount < 0 or (percent and amount > 100):
            raise ValueError("Invalid discount")
        return value


class PeakQuotation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    issuedDate: str = Field(pattern=r"^\d{8}$")
    dueDate: str = Field(pattern=r"^\d{8}$")
    contactId: UUID
    reference: str = Field(min_length=1)
    remark: str = ""
    taxStatus: int = Field(ge=0, le=2)
    discountTotal: str = "0"
    tags: list[str] = Field(default_factory=list)
    status: str = Field(pattern=r"^(Draft|Approve)$", default="Draft")
    products: list[PeakProduct] = Field(min_length=1)

    @field_validator("discountTotal")
    @classmethod
    def validate_discount(cls, value):
        return PeakProduct.validate_discount(value)

    @model_validator(mode="after")
    def validate_dates_and_tax(self):
        issued = datetime.strptime(self.issuedDate, "%Y%m%d")
        due = datetime.strptime(self.dueDate, "%Y%m%d")
        if due <= issued:
            raise ValueError("Due date must be after issued date")
        if self.taxStatus == 2 and any(row.vatType != 1 for row in self.products):
            raise ValueError("No-VAT documents require exempt items")
        if self.discountTotal != "0" and len({row.vatType for row in self.products}) != 1:
            raise ValueError("Document discount requires the same VAT type on all items")
        return self


class PeakQuotations(BaseModel):
    model_config = ConfigDict(extra="forbid")
    quotations: list[PeakQuotation] = Field(min_length=1, max_length=1)


class PeakQuotationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    peakQuotations: PeakQuotations

    def wire_payload(self):
        payload = self.model_dump(mode="json", exclude_none=True)
        for quotation in payload["peakQuotations"]["quotations"]:
            for product in quotation["products"]:
                for field in ("quantity", "price"):
                    value = float(product[field])
                    if Decimal(str(value)) != Decimal(product[field]):
                        raise ValueError(f"PEAK {field} cannot be serialized without losing precision")
                    product[field] = value
        return payload


def tax_totals(amount, tax_status, vat_type):
    amount = Decimal(amount)
    vat = Decimal("0")
    if vat_type == 3 and tax_status != 2:
        vat = amount * Decimal("0.07") if tax_status == 0 else amount - amount / Decimal("1.07")
    vat = vat.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    return vat, amount + vat if tax_status == 0 else amount
