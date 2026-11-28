"""Operator-entered items belong to a draft, with optional enquiry-line coverage."""
from datetime import timedelta
from decimal import Decimal
from hashlib import sha256
import hmac
import re
from urllib.parse import urlencode

from sqlalchemy import select
from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.persistence.models import Enquiry, EnquiryItem, ManualQuotationItem, Quotation, QuotationLine, QuotationVersion


class ManualItemInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, allow_inf_nan=False)
    description: str = Field(min_length=1, max_length=256)
    sku: str | None = Field(default=None, max_length=100)
    note: str | None = Field(default=None, max_length=500)
    quantity: int = Field(gt=0, le=1_000_000)
    unit_selling_price: Decimal = Field(gt=0, max_digits=18, decimal_places=2)
    enquiry_item_id: int | None = Field(default=None, gt=0)

    @field_validator("description", "sku", "note")
    @classmethod
    def text_is_printable(cls, value):
        if value and re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", value):
            raise ValueError("ข้อมูลมีอักขระที่ใช้ในใบเสนอราคาไม่ได้")
        return value


def active_manual_items(session, enquiry_id):
    return session.scalars(select(ManualQuotationItem).where(
        ManualQuotationItem.enquiry_id == enquiry_id, ManualQuotationItem.is_current.is_(True))
        .order_by(ManualQuotationItem.id)).all()


def manual_sku(row):
    return row.sku or f"MANUAL-{row.id}"


def draft_readiness(session, enquiry_id, version_id):
    lines = session.scalars(select(QuotationLine).where(QuotationLine.quotation_version_id == version_id)).all()
    original = session.execute(select(EnquiryItem.id, EnquiryItem.line_no)
        .where(EnquiryItem.enquiry_id == enquiry_id).order_by(EnquiryItem.line_no)).all()
    covered = {line.enquiry_item_id for line in lines}
    frozen = {line.manual_item_id: (line.enquiry_item_id, line.sku, line.description, line.quantity, line.unit_selling_price)
              for line in lines if line.manual_item_id is not None}
    manual = {row.id: (row.enquiry_item_id, manual_sku(row), row.description, row.quantity, row.unit_selling_price)
              for row in active_manual_items(session, enquiry_id)}
    return {"missing": [line_no for item_id, line_no in original if item_id not in covered],
            "original_count": len(original), "extra_count": sum(line.enquiry_item_id is None for line in lines),
            "manual_changed": manual != frozen}


def change_manual_item(factory, clock, enquiry_id, actor, values=None, *, item_id=None, submission_key=None):
    with factory.begin() as session:
        enquiry = session.get(Enquiry, enquiry_id, with_for_update=True)
        if enquiry is None or enquiry.status in {"APPROVED", "REJECTED", "CANCELLED"}:
            raise ValueError("คำขอนี้ปิดแล้ว")
        decided = session.scalar(select(QuotationVersion.id).join(Quotation, Quotation.current_version_id == QuotationVersion.id)
            .where(Quotation.enquiry_id == enquiry_id, QuotationVersion.status != "PENDING_APPROVAL").limit(1))
        if decided:
            raise ValueError("ใบเสนอราคานี้ตัดสินแล้ว กรุณาใช้ขั้นตอนแก้ไขเอกสาร")
        if item_id is None and submission_key and session.scalar(select(ManualQuotationItem.id).where(
                ManualQuotationItem.enquiry_id == enquiry_id, ManualQuotationItem.submission_key == submission_key)):
            return
        row = session.get(ManualQuotationItem, item_id) if item_id else None
        if item_id and (row is None or not row.is_current or row.enquiry_id != enquiry_id):
            raise ValueError("ไม่พบรายการที่เพิ่มเอง")
        if values is None:
            if row is None:
                raise ValueError("ไม่พบรายการที่เพิ่มเอง")
            row.is_current = False
        else:
            if values.enquiry_item_id:
                source = session.get(EnquiryItem, values.enquiry_item_id)
                if source is None or source.enquiry_id != enquiry_id or source.quantity != values.quantity:
                    raise ValueError("ระบุจำนวนให้ตรงกับรายการในคำขอเดิม")
                if any(other.enquiry_item_id == source.id and (row is None or other.id != row.id)
                       for other in active_manual_items(session, enquiry_id)):
                    raise ValueError("รายการในคำขอนี้มีรายการที่เพิ่มเองแล้ว")
            if values.unit_selling_price * values.quantity >= Decimal("10000000000000000"):
                raise ValueError("ยอดรวมรายการสูงเกินขนาดที่ระบบรองรับ")
            if row is None:
                row = ManualQuotationItem(enquiry_id=enquiry_id, is_current=True, submission_key=submission_key)
                session.add(row)
            for key, value in values.model_dump().items():
                setattr(row, key, value)
        row.actor, row.updated_at = actor, clock.now()


def manual_form_signature(settings, enquiry_id, user_id, expires):
    if not settings.telegram_bot_token:
        raise ValueError("ยังไม่ได้ตั้งค่า Telegram")
    message = f"manual-quotation:{enquiry_id}:{user_id}:{expires}".encode()
    return hmac.new(settings.telegram_bot_token.encode(), message, sha256).hexdigest()


def manual_form_url(settings, base_url, enquiry_id, user_id, now):
    expires = int((now + timedelta(minutes=30)).timestamp())
    qs = urlencode({"user_id": user_id, "expires": expires,
                    "signature": manual_form_signature(settings, enquiry_id, user_id, expires)})
    return base_url.rstrip("/") + f"/enquiries/{enquiry_id}/manual-items?{qs}"


def verify_manual_form(settings, enquiry_id, user_id, expires, signature, now):
    if user_id <= 0 or expires < int(now.timestamp()) or not signature.isascii() or not hmac.compare_digest(
            manual_form_signature(settings, enquiry_id, user_id, expires), signature):
        raise ValueError("ลิงก์หมดอายุ กรุณาเปิดฟอร์มใหม่จาก Telegram")
