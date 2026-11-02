from datetime import timedelta
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.clock import FixedTrialClock
from app.domain.schemas import RequirementSet
from app.main import create_app
from app.persistence.models import Comparison, ComparisonCandidate, Enquiry, QuotationLine, QuotationVersion
from app.services.decisions import EnquiryDecisionService
from app.services.quotations import QuotationService
from tests.integration.test_enquiry_batch import BatchParser
from tests.integration.test_quotations import _selected_comparison


def mixed(factory):
    cid = _selected_comparison(factory)
    with factory() as session:
        sku = session.get(ComparisonCandidate, session.get(Comparison, cid).selected_candidate_id).sku_normalized
    return EnquiryDecisionService(factory, FixedTrialClock(), parser=BatchParser([
        RequirementSet(request_type="EXACT_SKU", exact_sku=sku, quantity=1),
        RequirementSet(request_type="EXACT_SKU", exact_sku=sku, quantity=2),
        RequirementSet(request_type="SPECIFICATION", category="Mouse", quantity=2),
    ])).process_enquiries({"request_id": "MIXED-WEB"})


def offer(**changes):
    return dict(supplier="BaNANA", product="Logitech M185", url="https://www.bnn.in.th/th/p/m185_123",
        unit_cost_thb="379", price_text="379 THB", stock_status="in_stock", stock_count=None,
        stock_text="In stock; quantity not displayed", checked_at=FixedTrialClock().now().isoformat(),
        unverified=["quantity"], mismatched=[], checks=[], source_excerpt="Wireless mouse 1000 DPI", **changes)


def confirmed(factory, item_id, data=None):
    from app.services.web_offers import WebOfferService
    service = WebOfferService(factory, FixedTrialClock())
    row = service.record(item_id, data or offer())
    service.confirm(row.id, row.evidence_hash, 2, acknowledged=True, note="Supplier confirmed two units", actor="demo")
    return row


def test_mixed_quote_has_three_lines_and_peak_payload(postgres_session_factory):
    from app.config import Settings
    from app.services.peak_payload import PeakPayloadBuilder
    factory = postgres_session_factory
    results = mixed(factory)
    web = confirmed(factory, results[2].enquiry_item_id)
    service = QuotationService(factory, FixedTrialClock())
    ids = [r.comparison_id for r in results[:2]]
    quote = service.confirm_offers(ids, web_offer_ids=[web.id])
    assert service.confirm_offers(ids[::-1], web_offer_ids=[web.id]).version_id == quote.version_id
    with factory.begin() as session:
        version = session.get(QuotationVersion, quote.version_id)
        lines = session.scalars(select(QuotationLine).where(QuotationLine.quotation_version_id == version.id).order_by(QuotationLine.line_no)).all()
        assert len(lines) == 3
        assert lines[2].web_offer_id == web.id and lines[2].catalogue_product_id is None
        assert lines[2].unit_supplier_cost_internal == Decimal("379")
        assert lines[2].quantity == 2
        payload = PeakPayloadBuilder(Settings(_env_file=None)).build(session, version, session.get(Enquiry, results[0].enquiry_id), lines, "mixed")
        assert len(payload["peakQuotations"]["quotations"][0]["products"]) == 3


@pytest.mark.parametrize("case", ["stale", "mismatch", "unconfirmed", "wrong_quantity", "hash"])
def test_web_confirmation_rejects_unsafe_evidence(postgres_session_factory, case):
    from app.services.web_offers import WebOfferService
    factory = postgres_session_factory
    results = mixed(factory)
    data = offer()
    if case == "stale":
        data["checked_at"] = (FixedTrialClock().now() - timedelta(hours=1)).isoformat()
    if case == "mismatch":
        data["mismatched"] = ["dpi"]
    service = WebOfferService(factory, FixedTrialClock())
    row = service.record(results[2].enquiry_item_id, data)
    with pytest.raises(ValueError):
        service.confirm(row.id, "wrong" if case == "hash" else row.evidence_hash,
            1 if case == "wrong_quantity" else 2,
            acknowledged=case != "unconfirmed", note="Supplier confirmed", actor="demo")


def test_review_page_and_combined_form(postgres_session_factory):
    factory = postgres_session_factory
    results = mixed(factory)
    web = confirmed(factory, results[2].enquiry_item_id)
    client = TestClient(create_app(factory, FixedTrialClock()))
    html = client.get(f"/enquiries/{results[0].enquiry_id}")
    assert html.status_code == 200 and "Logitech M185" in html.text
    assert "Wireless mouse 1000 DPI" in html.text
    response = client.post(f"/enquiries/{results[0].enquiry_id}/quotation", data={
        "comparison_ids": [str(r.comparison_id) for r in results[:2]], "web_offer_ids": [str(web.id)]})
    assert response.status_code == 200 and "Logitech M185" in response.text


def test_web_only_quote_and_selection_is_shared_with_telegram(postgres_session_factory, tmp_path):
    from app.services.web_offers import selected_web_ids
    from app.telegram.fake import FakeTelegramGateway
    from tests.integration.test_telegram_workflow import _service
    factory = postgres_session_factory
    results = mixed(factory)
    first = confirmed(factory, results[2].enquiry_item_id)
    other_data = offer()
    other_data.update(product="Alternative mouse", url="https://www.bnn.in.th/th/p/other_124")
    second = confirmed(factory, results[2].enquiry_item_id, other_data)
    service = QuotationService(factory, FixedTrialClock())
    quote = service.confirm_offers([], web_offer_ids=[first.id])
    with factory() as session:
        assert selected_web_ids(session, results[0].enquiry_id) == [first.id]
        assert session.get(QuotationVersion, quote.version_id).source_comparison_id is None
    gateway = FakeTelegramGateway()
    workflow = _service(factory, gateway, tmp_path)
    workflow._use_enquiry_quote(results[0].enquiry_id)
    assert len(gateway.photos) == 1 and len(gateway.documents) == 1
    with factory() as session:
        assert session.get(QuotationVersion, quote.version_id).version_no == 1


def test_refresh_of_identical_evidence_preserves_selection(postgres_session_factory):
    from app.services.web_offers import WebOfferService, selected_web_ids
    factory = postgres_session_factory
    results = mixed(factory)
    row = confirmed(factory, results[2].enquiry_item_id)
    service = WebOfferService(factory, FixedTrialClock())
    assert service.replace(results[2].enquiry_item_id, [offer()])[0].id == row.id
    with factory() as session:
        assert selected_web_ids(session, results[0].enquiry_id) == [row.id]
    changed = offer()
    changed['unit_cost_thb'] = '399'
    replacement = service.replace(results[2].enquiry_item_id, [changed])[0]
    with factory() as session:
        assert selected_web_ids(session, results[0].enquiry_id) == []
        assert session.get(type(row), row.id).is_current is False
    with pytest.raises(ValueError, match="Confirm"):
        QuotationService(factory, FixedTrialClock()).confirm_offers([], web_offer_ids=[replacement.id])


def test_confirmation_proof_cannot_be_rewritten(postgres_session_factory):
    from app.services.web_offers import WebOfferService
    from app.persistence.models import WebSupplierOffer
    factory = postgres_session_factory
    results = mixed(factory)
    row = confirmed(factory, results[2].enquiry_item_id)
    service = WebOfferService(factory, FixedTrialClock())
    assert service.confirm(row.id, row.evidence_hash, 2, acknowledged=True,
        note="Supplier confirmed two units", actor="demo") == results[0].enquiry_id
    with pytest.raises(ValueError, match="immutable"):
        service.confirm(row.id, row.evidence_hash, 2, acknowledged=True, note="Changed proof", actor="different")
    with factory() as session:
        saved = session.get(WebSupplierOffer, row.id)
        assert saved.confirmed_by == "demo" and saved.confirmation_note == "Supplier confirmed two units"


def test_two_identical_web_items_have_distinct_quote_versions(postgres_session_factory):
    from app.persistence.models import EnquiryItem, EnquiryRequirement
    factory = postgres_session_factory
    results = mixed(factory)
    first = confirmed(factory, results[2].enquiry_item_id)
    with factory.begin() as session:
        item = session.get(EnquiryItem, results[2].enquiry_item_id)
        other = EnquiryItem(enquiry_id=item.enquiry_id, line_no=4, request_type=item.request_type,
            quantity=2, status=item.status, created_at=FixedTrialClock().now())
        session.add(other)
        session.flush()
        record = session.scalar(select(EnquiryRequirement).where(EnquiryRequirement.enquiry_item_id == item.id))
        values = {column.name: getattr(record, column.name) for column in record.__table__.columns
                  if column.name not in {'id', 'enquiry_item_id'}}
        session.add(EnquiryRequirement(enquiry_item_id=other.id, **values))
        other_id = other.id
    second = confirmed(factory, other_id)
    service = QuotationService(factory, FixedTrialClock())
    before = service.confirm_offers([], web_offer_ids=[first.id])
    after = service.confirm_offers([], web_offer_ids=[second.id])
    assert after.version_id != before.version_id
    with factory() as session:
        line = session.scalar(select(QuotationLine).where(QuotationLine.quotation_version_id == after.version_id))
        assert line.enquiry_item_id == other_id


def test_web_quote_rejects_unconfirmed_duplicate_source_and_wrong_enquiry(postgres_session_factory):
    factory = postgres_session_factory
    results = mixed(factory)
    row = confirmed(factory, results[2].enquiry_item_id)
    with pytest.raises(ValueError, match="this enquiry"):
        QuotationService(factory, FixedTrialClock()).confirm_offers([], web_offer_ids=[row.id], enquiry_id=99999)
    from app.services.web_offers import WebOfferService
    same_item_db = results[0].enquiry_item_id
    evidence = offer()
    evidence['stock_count'] = 10
    web = WebOfferService(factory, FixedTrialClock()).record(same_item_db, evidence)
    with pytest.raises(ValueError, match="one offer"):
        QuotationService(factory, FixedTrialClock()).confirm_offers([results[0].comparison_id], web_offer_ids=[web.id])
