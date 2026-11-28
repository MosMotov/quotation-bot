from datetime import timedelta
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from app.clock import FixedTrialClock
from app.main import create_app
from app.persistence.models import Enquiry, EnquiryItem, QuotationLine, WebSupplierOffer, WorkflowEvent
from app.services.quotations import QuotationService
from app.services.web_offers import WebOfferService, selected_web_ids
from tests.integration.test_web_quotations import mixed, offer


def review_values(row):
    return {"evidence_hash": row.evidence_hash, "quantity": 2, "unit_cost_thb": "400.00",
            "available_quantity": 3, "actor": "operator", "note": "เว็บเคยหมดสินค้า ผู้ขายยืนยันราคาและพร้อมส่ง 3 ตัวแล้ว",
            "acknowledged": "true", "specifications_confirmed": "true"}


def test_missing_price_and_expired_stock_can_be_reviewed_then_quoted_atomically(postgres_session_factory):
    factory, clock = postgres_session_factory, FixedTrialClock()
    result = mixed(factory)[2]
    data = offer()
    data.update(unit_cost_thb=None, stock_status="unknown", stock_text="Stock unknown",
        checked_at=(clock.now() - timedelta(days=1)).isoformat())
    source = WebOfferService(factory, clock).record(result.enquiry_item_id, data)
    client = TestClient(create_app(factory, clock))
    listing = client.get(f"/enquiries/{result.enquiry_id}")
    assert f'/web-offers/{source.id}/add' in listing.text
    form = client.get(f"/web-offers/{source.id}/review")
    assert form.status_code == 200 and 'name="unit_cost_thb"' in form.text
    assert 'name="available_quantity"' not in form.text and 'name="note"' not in form.text
    values = review_values(source)
    for _ in range(2):
        response = client.post(f"/web-offers/{source.id}/review", data=values, follow_redirects=False)
        assert response.status_code == 303
        assert response.headers["location"] == f"/enquiries/{result.enquiry_id}#combined-quote"
    with factory() as session:
        assert session.scalar(select(func.count()).select_from(WebSupplierOffer)) == 2
        reviewed = session.scalar(select(WebSupplierOffer).where(WebSupplierOffer.is_selected.is_(True)))
        original = session.get(WebSupplierOffer, source.id)
        assert original.evidence_json == data and original.unit_cost_thb is None and not original.is_current
        assert reviewed.unit_cost_thb == Decimal("400.00")
        assert reviewed.confirmed_quantity == 2 and reviewed.confirmed_by == "operator"
        assert reviewed.evidence_json["operator_review"]["source_offer_id"] == source.id
        assert reviewed.evidence_json["stock_count"] == 3
        assert selected_web_ids(session, result.enquiry_id) == [reviewed.id]
        assert session.scalar(select(func.count()).select_from(WorkflowEvent).where(
            WorkflowEvent.event_type == "WEB_OFFER_CONFIRMED")) == 1
    quote = QuotationService(factory, clock).confirm_offers([], web_offer_ids=[reviewed.id], enquiry_id=result.enquiry_id)
    with factory() as session:
        line = session.scalar(select(QuotationLine).where(QuotationLine.quotation_version_id == quote.version_id))
        assert line.web_offer_id == reviewed.id and line.quantity == 2
        assert line.unit_supplier_cost_internal == Decimal("400.00")


@pytest.mark.parametrize("case", ["wrong_hash", "insufficient", "unacknowledged", "wrong_spec", "hard_mismatch", "closed"])
def test_review_rejects_invalid_input_without_replacing_source(postgres_session_factory, case):
    factory, clock = postgres_session_factory, FixedTrialClock()
    result = mixed(factory)[2]
    data = offer()
    if case == "hard_mismatch":
        data["mismatched"] = ["exact_sku"]
    source = WebOfferService(factory, clock).record(result.enquiry_item_id, data)
    values = review_values(source)
    if case == "wrong_hash": values["evidence_hash"] = "wrong"
    if case == "insufficient": values["available_quantity"] = 1
    if case == "unacknowledged": values["acknowledged"] = "false"
    if case == "wrong_spec": values["specifications_confirmed"] = "false"
    if case == "closed":
        with factory.begin() as session:
            session.get(Enquiry, result.enquiry_id).status = "CANCELLED"
    client = TestClient(create_app(factory, clock))
    response = client.post(f"/web-offers/{source.id}/review", data=values)
    assert response.status_code == 409 and 'role="alert"' in response.text
    with factory() as session:
        assert session.scalar(select(func.count()).select_from(WebSupplierOffer)) == 1
        row = session.get(WebSupplierOffer, source.id)
        assert row.is_current and row.confirmed_at is None


def test_manual_review_button_is_available_in_telegram_for_blocked_sources(postgres_session_factory, tmp_path):
    from app.telegram.fake import FakeTelegramGateway
    from tests.integration.test_telegram_workflow import _service
    factory = postgres_session_factory
    result = mixed(factory)[2]
    data = offer()
    data.update(unit_cost_thb=None, stock_status="unknown")
    row = WebOfferService(factory, FixedTrialClock()).record(result.enquiry_item_id, data)
    gateway = FakeTelegramGateway()
    _service(factory, gateway, tmp_path).send_web_offer_choices(result.enquiry_id)
    buttons = [button for message in gateway.messages for group in (message[2] or []) for button in group]
    assert ("เพิ่มเข้าใบเสนอราคา", f"w:{row.id}:a") in buttons
    assert not any(value == f"w:{row.id}:u" for _, value in buttons)


def test_phone_confirmation_from_telegram_can_select_and_create_quote(postgres_session_factory, tmp_path):
    from app.telegram.fake import FakeTelegramGateway
    from tests.integration.test_telegram_workflow import _service, _callback
    factory, clock = postgres_session_factory, FixedTrialClock()
    result = mixed(factory)[2]
    data = {**offer(), 'unit_cost_thb': None, 'stock_status': 'out_of_stock', 'stock_text': 'Out of stock',
        'unverified': ['quantity'], 'mismatched': ['stock_status']}
    source = WebOfferService(factory, clock).record(result.enquiry_item_id, data)
    gateway = FakeTelegramGateway()
    workflow = _service(factory, gateway, tmp_path)
    workflow.send_web_offer_choices(result.enquiry_id)
    choice = next(message for message in gateway.messages if message[2] and
        message[2][0][0][1] == f'w:{source.id}:a')
    assert 'คำขอ #' in choice[1] and 'กดเพิ่มเมื่อคุณยืนยันข้อมูลแล้ว' in choice[1]
    workflow.handle_update(_callback(801, f'w:{source.id}:r'))
    assert gateway.messages[-1][2][0][0][1] == f'w:{source.id}:a'
    assert not any(value == f'w:{source.id}:u' for message in gateway.messages
        for group in (message[2] or []) for _, value in group)
    values = review_values(source)
    values['note'] = 'โทรคุยกับคุณสมชาย ยืนยันรุ่นตามคำขอ ราคา 400 บาท มีพร้อมขาย 3 ชิ้น'
    client = TestClient(create_app(factory, clock))
    response = client.post(f'/web-offers/{source.id}/review', data=values, follow_redirects=False)
    assert response.status_code == 303
    workflow.handle_update(_callback(802, f'n:{result.enquiry_id}:u'))
    assert len(gateway.documents) == 1
    with factory() as session:
        reviewed = session.scalar(select(WebSupplierOffer).where(WebSupplierOffer.is_selected.is_(True)))
        line = session.scalar(select(QuotationLine).where(QuotationLine.web_offer_id == reviewed.id))
        assert line.quantity == 2 and reviewed.confirmation_note == values['note']
        assert session.get(WebSupplierOffer, source.id).evidence_json == data
