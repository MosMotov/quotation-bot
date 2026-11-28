import pytest
import json

from app.services.enquiry_report import message_parts
from app.services.enquiry_report import requirement_description
from app.domain.schemas import RequirementSet


def test_long_unicode_messages_preserve_every_character_within_telegram_limit():
    lines = [f"{i}. " + "สินค้า😀" * 250 for i in range(20)]
    parts = message_parts(lines)
    assert len(parts) > 1
    assert all(len(part.encode("utf-16-le")) // 2 <= 3500 for part in parts)
    assert "\n".join(parts) == "\n".join(lines)


def test_oversized_single_item_is_not_lost():
    line = "😀" * 4000
    parts = message_parts([line])
    assert "".join(parts) == line
    assert all(len(part.encode("utf-16-le")) // 2 <= 3500 for part in parts)


def test_large_unicode_query_json_chunks_reassemble_without_data_loss():
    payload = {"requirements": [{"description": "ค้นหา " + "😀" * 2200}]}
    serialized = json.dumps(payload, ensure_ascii=False, indent=2)

    parts = message_parts([serialized])

    assert len(parts) > 1
    assert "".join(parts) == serialized
    assert all(len(part.encode("utf-16-le")) // 2 <= 3500 for part in parts)
    assert json.loads("".join(parts)) == payload


def test_readable_specs_include_constraints_without_database_field_names():
    requirements = RequirementSet(request_type="SPECIFICATION", quantity=20,
        category="Business notebook", installed_ram_gb_min=32, ssd_gb_min=512,
        included_warranty_years_min=3, os_edition="Windows 11 Pro")
    text = requirement_description(requirements)
    assert "โน้ตบุ๊กธุรกิจ" in text
    assert "RAM ≥ 32 GB" in text and "SSD ≥ 512 GB" in text
    assert "ประกัน ≥ 3 ปี" in text and "Windows 11 Pro" in text
    assert "_min" not in text and "=" not in text



def test_customer_image_specs_are_readable_without_guessing_storage_type():
    from app.services.enquiry_report import product_title, requirement_lines
    requirements = RequirementSet(request_type="SPECIFICATION", quantity=1, brand="Dell",
        category="Notebook", cpu_family="Intel Core Ultra 7", installed_ram_gb_min=32,
        screen_size_inches=16, extra_constraints={"model": "Pro Max 16 MC16250",
        "model_year": "2025", "storage_capacity_gb": "1024 GB", "keyboard_layout": "US QWERTY",
        "color": "Black", "gpu_model": "NVIDIA RTX PRO 1000 Blackwell", "regional_variant": "Thailand"})
    assert product_title(requirements) == "Dell Pro Max 16 MC16250"
    text = "\n".join(requirement_lines(requirements))
    for expected in ["CPU: Intel Core Ultra 7", "32 GB", "16 นิ้ว", "ปีรุ่น: 2025",
                     "ความจุ: 1024 GB", "คีย์บอร์ด: US QWERTY", "สี: Black", "RTX PRO 1000", "ตลาด: Thailand"]:
        assert expected in text
    assert "SSD" not in text and "storage_capacity_gb" not in text


@pytest.mark.parametrize("tax_status,vat_type,label,vat,total", [
    (0, 3, "EX VAT", "8,735.37", "133,526.35"),
    (1, 3, "INC VAT", "8,735.37", "133,526.35"),
    (2, 1, "ไม่มี VAT", "0.00", "124,790.98"),
])
def test_report_prices_preserve_configured_tax_basis(tax_status, vat_type, label, vat, total):
    from types import SimpleNamespace
    from decimal import Decimal
    from app.services.enquiry_report import price_lines
    amount = Decimal("133526.35" if tax_status == 1 else "124790.98")
    text = "\n".join(price_lines(SimpleNamespace(line_total=amount, unit_selling_price=amount),
        SimpleNamespace(peak_tax_status=tax_status, peak_vat_type=vat_type)))
    assert label in text and f"- VAT: ฿{vat}" in text and f"- ยอดรวม: ฿{total}" in text


def test_provisional_offer_exposes_keyboard_evidence_and_uncertainty():
    from app.services.enquiry_report import offer_certainty, offer_evidence_lines
    offer = {"unverified": ["extra_constraints.keyboard_layout", "quantity"],
             "checks": [{"requirement": "extra_constraints.keyboard_layout", "status": "unverified",
                         "evidence": "Listing only specifies Thai keyboard; US QWERTY is unconfirmed."}]}
    text = offer_certainty(offer) + "\n" + "\n".join(offer_evidence_lines(offer))
    assert "ยังยืนยันไม่ได้" in text and "ต้องตรวจ คีย์บอร์ด" in text
    assert "Thai keyboard" in text and "US QWERTY is unconfirmed" in text


def report_fixture(monkeypatch, requirements, result, search=None, candidates=()):
    from types import SimpleNamespace
    from unittest.mock import MagicMock
    from app.clock import FixedTrialClock
    from app.persistence.models import CatalogueProduct, EnquiryItem
    from app.services.enquiry_report import EnquiryReportService
    item = SimpleNamespace(id=1, enquiry_id=25, line_no=1, quantity=requirements.quantity)
    record = SimpleNamespace(id=2, raw_extraction_json={"requirements": requirements.model_dump(mode="json"),
                                                      "supplier_search": search} if search else {
                                                      "requirements": requirements.model_dump(mode="json")})
    session = MagicMock()
    session.__enter__.return_value = session
    session.get.side_effect = lambda model, key: item if model is EnquiryItem else (
        SimpleNamespace(product_name="Dell Pro Max 16 MC16250", brand="Dell", model="MC16250")
        if model is CatalogueProduct else record)
    session.scalar.return_value = record
    session.scalars.return_value.all.return_value = list(candidates)
    factory = MagicMock(return_value=session)
    monkeypatch.setattr("app.services.enquiry_report.get_settings", lambda: SimpleNamespace(
        peak_tax_status=0, peak_vat_type=3, app_base_url="http://localhost:8000"))
    return EnquiryReportService(factory, FixedTrialClock()).build([result]), factory


def test_selected_report_separates_snapshot_dates_price_tax_and_confirmation(monkeypatch):
    from datetime import datetime, timezone
    from types import SimpleNamespace
    from app.domain.schemas import DecisionResult, SupplierAllocation
    requirements = RequirementSet(request_type="EXACT_SKU", exact_sku="SNSMC1625008", quantity=1)
    result = DecisionResult(enquiry_id=25, enquiry_item_id=1, comparison_id=3,
        status="OFFER_SELECTED", sku_normalized="SNSMC1625008", supplier_code="Synnex",
        unit_selling_price="124790.98", line_total="124790.98", explanation="Selected",
        allocations=[SupplierAllocation(supplier_observation_id=1, supplier_id=1,
            supplier_code="Synnex", sku_normalized="SNSMC1625008", quantity=1, unit_cost_thb="100000")])
    candidate = SimpleNamespace(catalogue_product_id=1, supplier_id=1, stock_qty=61,
        unit_cost_thb="100000", source_timestamp=datetime(2026, 9, 21, tzinfo=timezone.utc))
    (messages, controls), _ = report_fixture(monkeypatch, requirements, result, candidates=[candidate])
    text = "\n".join(messages)
    assert "1. Dell Pro Max 16 MC16250 ×1" in text
    assert "฿124,790.98 EX VAT" in text and "VAT: ฿8,735.37" in text and "ยอดรวม: ฿133,526.35" in text
    assert "Synnex: สต็อก snapshot 61 หน่วย; วันที่ 2026-09-21" in text
    assert "ต้องยืนยันสต็อกปัจจุบัน" in text and controls == [(1, 3)]


def test_provisional_report_keeps_source_price_verbatim_and_has_no_quote_control(monkeypatch):
    from app.domain.schemas import DecisionResult
    requirements = RequirementSet(request_type="SPECIFICATION", quantity=6, category="Notebook",
        brand="Dell", extra_constraints={"model": "Pro Max 16 MC16250", "keyboard_layout": "US QWERTY"})
    result = DecisionResult(enquiry_id=25, enquiry_item_id=1, status="NO_VALID_OFFER", explanation="No match")
    search = {"status": "FOUND", "searched_at": "2026-10-13T10:00:00+07:00", "offers": [{
        "supplier": "Example source", "product": "SNSMC1625008", "price_text": "124,790.98 THB EX VAT",
        "checked_at": "2026-10-13T09:59:00+07:00",
        "stock_status": "in_stock", "stock_text": "In stock, count unconfirmed", "stock_count": None,
        "url": "https://supplier.example/item", "unverified": ["extra_constraints.keyboard_layout", "quantity"],
        "checks": [{"requirement": "extra_constraints.keyboard_layout", "status": "unverified",
                    "evidence": "US QWERTY is unconfirmed"}]}]}
    (messages, controls), factory = report_fixture(monkeypatch, requirements, result, search=search)
    text = "\n".join(messages)
    assert "ราคาตามหน้าเว็บ: 124,790.98 THB EX VAT" in text
    assert "สต็อกตามหน้าเว็บ: In stock, count unconfirmed" in text
    assert "ร้านแจ้งว่ามีสินค้า โทรยืนยันว่าครบ 6 ชิ้น" in text
    assert "ยังยืนยันไม่ได้: คีย์บอร์ด, จำนวน" in text and "US QWERTY is unconfirmed" in text
    assert "2026-10-13T09:59:00+07:00" in text and "https://supplier.example/item" in text
    assert "2026-10-13T10:00:00+07:00" not in text
    assert not controls and "ยอดรวม:" not in text
    factory.begin.assert_not_called()
