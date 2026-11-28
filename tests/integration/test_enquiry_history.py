from datetime import timedelta

from fastapi.testclient import TestClient
from sqlalchemy import func, select

from app.clock import BANGKOK, FixedTrialClock
from app.main import create_app
from app.persistence.models import Enquiry, ExternalDocument, Quotation, QuotationVersion, WorkflowEvent
from app.services.quotations import QuotationService
from tests.integration.test_quotations import _selected_comparison


def test_history_distinguishes_web_results_from_supplier_no_offer(postgres_session_factory):
    from app.persistence.models import EnquiryRequirement
    from tests.integration.test_web_quotations import mixed, offer
    factory = postgres_session_factory
    result = mixed(factory)[2]
    with factory.begin() as session:
        row = session.scalar(select(EnquiryRequirement).where(EnquiryRequirement.enquiry_item_id == result.enquiry_item_id))
        row.raw_extraction_json = {**row.raw_extraction_json, 'supplier_search': {'status': 'FOUND', 'offers': [offer()]}}
        enquiry = session.get(Enquiry, result.enquiry_id)
        enquiry.status = 'NO_VALID_OFFER'
        public_id = enquiry.history_id
    client = TestClient(create_app(factory, FixedTrialClock()))
    assert 'พบแหล่งสินค้าจากเว็บ 1 รายการ' in client.get('/history').text
    assert 'ยังไม่มีข้อเสนอ supplier ที่ผ่าน' in client.get('/history').text
    assert 'พบแหล่งสินค้าจากเว็บ 1 รายการ' in client.get('/history/'+public_id).text
    with factory() as session:
        assert session.get(Enquiry, result.enquiry_id).status == 'NO_VALID_OFFER'


def prepare(factory):
    service = QuotationService(factory, FixedTrialClock())
    first = service.confirm_offer(_selected_comparison(factory))
    second = service.revise(first.version_id, quantity=21)
    with factory.begin() as session:
        quote = session.get(Quotation, first.quotation_id)
        enquiry = session.get(Enquiry, quote.enquiry_id)
        enquiry.customer_name = "History customer"
        enquiry.subject = "<script>alert('history')</script>"
        session.add(ExternalDocument(
            quotation_version_id=first.version_id, provider="PEAK:business-a",
            idempotency_key="history:first", external_id="peak-first", external_code="QT-PEAK-HISTORY",
            external_status="Draft", document_link="https://doc.peakaccount.com/example",
            created_at=FixedTrialClock().now(),
        ))
        return enquiry.id, first, second


def test_history_keeps_enquiry_and_all_quote_versions_linked(postgres_session_factory):
    factory = postgres_session_factory
    enquiry_id, first, second = prepare(factory)
    client = TestClient(create_app(factory, FixedTrialClock()))
    response = client.get("/history")
    assert response.status_code == 200
    public_id = f"ENQ-2026-{enquiry_id:06d}"
    assert f'/history/{public_id}' in response.text
    assert "History customer" in response.text
    assert "<script>alert('history')</script>" not in response.text
    with factory() as session:
        counts_before = (session.scalar(select(func.count()).select_from(Enquiry)),
                         session.scalar(select(func.count()).select_from(QuotationVersion)))
    detail = client.get(f"/history/{public_id}")
    assert detail.status_code == 200
    assert "QT-PEAK-HISTORY" in detail.text
    for version in [first, second]:
        assert f"{version.quote_number}:V{version.version_no}" in detail.text
        assert f'/quotation-versions/{version.version_id}/document/pdf' in detail.text
    assert 'href="https://doc.peakaccount.com/example"' in detail.text
    assert f'/quotations/{first.quotation_id}' in detail.text
    with factory() as session:
        assert counts_before == (session.scalar(select(func.count()).select_from(Enquiry)),
                                 session.scalar(select(func.count()).select_from(QuotationVersion)))
    assert public_id in TestClient(create_app(factory, FixedTrialClock())).get("/history").text
    assert f'/history/{public_id}' in client.get(f"/enquiries/{enquiry_id}").text
    assert f'/history/{public_id}' in client.get(f"/quotations/{first.quotation_id}").text


def test_history_search_finds_enquiry_by_local_and_peak_document_ids(postgres_session_factory):
    enquiry_id, first, _ = prepare(postgres_session_factory)
    client = TestClient(create_app(postgres_session_factory, FixedTrialClock()))
    public_id = f"ENQ-2026-{enquiry_id:06d}"
    for query in [public_id, first.quote_number, f"{first.quote_number}:V1", "QT-PEAK-HISTORY", "History customer"]:
        response = client.get("/history", params={"q": query})
        assert response.status_code == 200
        assert f'/history/{public_id}' in response.text
    assert f'/history/{public_id}' not in client.get("/history", params={"q": "%"}).text
    assert f'/history/{public_id}' not in client.get("/history", params={"status": "CANCELLED"}).text
    assert client.get("/history/ENQ-2025-000001").status_code == 404
    assert client.get("/history/not-an-id").status_code == 404
    assert client.get("/history", params={"page": 0}).status_code == 422


def test_history_paginates_and_includes_enquiries_without_quotes(postgres_session_factory):
    now = FixedTrialClock().now()
    with postgres_session_factory.begin() as session:
        for number in range(26):
            session.add(Enquiry(request_id=f"HISTORY-{number}", customer_name=f"Customer {number}",
                original_text="Request", status="NO_VALID_OFFER", created_at=now + timedelta(seconds=number),
                updated_at=now))
    client = TestClient(create_app(postgres_session_factory, FixedTrialClock()))
    first = client.get("/history")
    second = client.get("/history", params={"page": 2})
    assert first.status_code == second.status_code == 200
    assert "HISTORY-25" in first.text and "HISTORY-0" not in first.text
    assert "HISTORY-0" in second.text and "HISTORY-25" not in second.text
    assert "No quotations yet" in first.text


def test_enquiry_history_id_is_stable_unique_and_uses_bangkok_year():
    from datetime import datetime, timezone
    enquiry = Enquiry(id=123, created_at=datetime(2025, 12, 31, 18, tzinfo=timezone.utc))
    other = Enquiry(id=124, created_at=enquiry.created_at)
    assert enquiry.history_id == "ENQ-2026-000123"
    assert enquiry.history_id != other.history_id
    assert enquiry.history_id == Enquiry(id=123, created_at=enquiry.created_at.astimezone(BANGKOK)).history_id


def test_history_keeps_other_enquiry_events_and_unsafe_links_out(postgres_session_factory):
    factory = postgres_session_factory
    enquiry_id, _, _ = prepare(factory)
    with factory.begin() as session:
        other = Enquiry(request_id="UNRELATED", original_text="Unrelated request", status="NEW",
                        created_at=FixedTrialClock().now(), updated_at=FixedTrialClock().now())
        session.add(other)
        session.flush()
        for identity, name in [(enquiry_id, "THIS_ENQUIRY_EVENT"), (other.id, "UNRELATED_EVENT")]:
            session.add(WorkflowEvent(entity_type="ENQUIRY", entity_id=identity, event_type=name,
                                      payload_json={}, created_at=FixedTrialClock().now()))
        document = session.scalar(select(ExternalDocument))
        document.document_link = "javascript:alert('unsafe')"
    html = TestClient(create_app(factory, FixedTrialClock())).get(f"/history/ENQ-2026-{enquiry_id:06d}").text
    assert "THIS_ENQUIRY_EVENT" in html
    assert "UNRELATED_EVENT" not in html
    assert 'href="javascript:' not in html


def test_history_includes_confirmation_of_archived_web_offer(postgres_session_factory):
    from app.persistence.models import EnquiryItem, WebSupplierOffer

    factory = postgres_session_factory
    enquiry_id, _, _ = prepare(factory)
    with factory.begin() as session:
        item = session.scalar(select(EnquiryItem).where(EnquiryItem.enquiry_id == enquiry_id))
        offer = WebSupplierOffer(enquiry_item_id=item.id, supplier="Web demo", product="Archived product",
            url="https://example.com/item", evidence_json={}, evidence_hash="a" * 64,
            requirements_hash="b" * 64, is_current=False, created_at=FixedTrialClock().now())
        session.add(offer)
        session.flush()
        session.add(WorkflowEvent(entity_type="WEB_OFFER", entity_id=offer.id,
            event_type="WEB_OFFER_CONFIRMED", payload_json={}, created_at=FixedTrialClock().now()))
    html = TestClient(create_app(factory, FixedTrialClock())).get(f"/history/ENQ-2026-{enquiry_id:06d}").text
    assert "WEB_OFFER_CONFIRMED" in html
