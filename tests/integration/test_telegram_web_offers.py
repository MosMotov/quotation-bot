from datetime import timedelta
from types import SimpleNamespace

from sqlalchemy import func, select

from app.clock import FixedTrialClock
from app.domain.schemas import RequirementSet
from app.persistence.models import Comparison, EnquiryItem, Quotation, QuotationLine, WebSupplierOffer
from app.services.web_offers import WebOfferService, selected_web_ids
from app.telegram.fake import FakeTelegramGateway
from tests.integration.test_enquiry_batch import BatchParser
from tests.integration.test_quotations import _selected_comparison
from tests.integration.test_telegram_workflow import _callback, _email, _service
from tests.integration.test_web_quotations import mixed, offer


def test_google_results_can_be_selected_with_database_items_and_quoted_in_telegram(postgres_session_factory, tmp_path):
    factory = postgres_session_factory
    comparison_id = _selected_comparison(factory)
    from app.persistence.models import ComparisonCandidate
    with factory() as session:
        sku = session.get(ComparisonCandidate, session.get(Comparison, comparison_id).selected_candidate_id).sku_normalized
    gateway = FakeTelegramGateway()
    workflow = _service(factory, gateway, tmp_path)
    workflow.enquiry_parser = BatchParser([
        RequirementSet(request_type="EXACT_SKU", exact_sku=sku, quantity=1),
        RequirementSet(request_type="EXACT_SKU", exact_sku="M185", quantity=2),
    ])
    data = {**offer(), "supplier": "Google seller", "url": "https://shopee.co.th/m185-i.123.456",
            "discovery_source": "google"}
    workflow.supplier_search = SimpleNamespace(search=lambda req: {
        "status": "FOUND", "discovery_source": "google", "offers": [data]})
    email_id = _email(factory, {"request_id": "GOOGLE-TELEGRAM", "body": "Notebook and mouse"})
    workflow.process_enquiry_email(email_id)
    with factory() as session:
        row = session.scalar(select(WebSupplierOffer))
        item = session.get(EnquiryItem, row.enquiry_item_id)
        enquiry_id = item.enquiry_id
        db_comparison = session.scalar(select(Comparison).join(EnquiryItem,
            EnquiryItem.id == Comparison.enquiry_item_id).where(EnquiryItem.enquiry_id == enquiry_id,
                                                             EnquiryItem.line_no == 1))
    choices = [m for m in gateway.messages if m[2] and m[2][0][0][1] == f"w:{row.id}:r"]
    assert len(choices) == 1 and "379.00 THB" in choices[0][1]
    summaries = [m for m in gateway.messages if "พบแหล่งสินค้าจากเว็บ" in m[1]]
    assert gateway.messages.index(choices[0]) > gateway.messages.index(summaries[-1])
    count = len(gateway.messages)
    workflow.process_enquiry_email(email_id)
    assert len(gateway.messages) == count
    workflow.handle_update(_callback(1, f"w:{row.id}:u"))
    assert "Review" in gateway.answers[-1][1]
    workflow.handle_update(_callback(2, f"w:{row.id}:r"))
    assert "ราคาขายต่อหน่วย" in gateway.messages[-1][1]
    assert "จำนวน" in gateway.messages[-1][1]
    workflow.handle_update(_callback(3, f"w:{row.id}:u"))
    workflow.handle_update(_callback(3, f"w:{row.id}:u"))
    with factory() as session:
        stored = session.get(WebSupplierOffer, row.id)
        assert stored.is_selected and stored.confirmed_by == "telegram:101"
        assert session.scalar(select(func.count()).select_from(Quotation)) == 0
    workflow.handle_update(_callback(4, f"c:{db_comparison.id}:u"))
    workflow.handle_update(_callback(5, f"n:{enquiry_id}:u"))
    workflow.handle_update(_callback(5, f"n:{enquiry_id}:u"))
    assert len(gateway.photos) == len(gateway.documents) == 1
    with factory() as session:
        lines = session.scalars(select(QuotationLine).order_by(QuotationLine.line_no)).all()
        assert len(lines) == 2 and lines[1].web_offer_id == row.id
        assert lines[1].quantity == 2


def test_selecting_another_seller_and_unselecting_keeps_one_offer_per_item(postgres_session_factory, tmp_path):
    factory = postgres_session_factory
    result = mixed(factory)[2]
    service = WebOfferService(factory, FixedTrialClock())
    first = service.record(result.enquiry_item_id, offer())
    second = service.record(result.enquiry_item_id, {**offer(), "url": "https://another-shop.example/m185"})
    gateway = FakeTelegramGateway()
    workflow = _service(factory, gateway, tmp_path)
    for index, row in enumerate((first, second)):
        workflow.handle_update(_callback(index * 2 + 1, f"w:{row.id}:r"))
        workflow.handle_update(_callback(index * 2 + 2, f"w:{row.id}:u"))
    with factory() as session:
        assert selected_web_ids(session, result.enquiry_id) == [second.id]
    workflow.handle_update(_callback(5, f"w:{second.id}:x"))
    with factory() as session:
        assert not selected_web_ids(session, result.enquiry_id)
    before = len(gateway.messages)
    workflow.handle_update(_callback(6, f"w:{first.id}:r"))
    assert len(gateway.messages) > before
    assert gateway.messages[-1][2][0][0][1] == f"w:{first.id}:u"
    workflow.handle_update(_callback(7, f"w:{first.id}:u"))
    with factory() as session:
        assert selected_web_ids(session, result.enquiry_id) == [first.id]


def test_invalid_or_expired_google_sources_have_no_select_button(postgres_session_factory, tmp_path):
    factory = postgres_session_factory
    result = mixed(factory)[2]
    service = WebOfferService(factory, FixedTrialClock())
    cases = [
        {"stock_status": "unknown", "stock_text": "No stock evidence"},
        {"stock_status": "out_of_stock", "stock_text": "Out of stock"},
        {"mismatched": ["exact_sku"]},
        {"unit_cost_thb": None},
        {"checked_at": (FixedTrialClock().now() - timedelta(hours=1)).isoformat()},
    ]
    rows = [service.record(result.enquiry_item_id, {**offer(), **case}) for case in cases]
    gateway = FakeTelegramGateway()
    workflow = _service(factory, gateway, tmp_path)
    workflow.send_web_offer_choices(result.enquiry_id)
    choices = [m for m in gateway.messages if m[2] and m[2][0][0][1].startswith("https://")]
    assert len(choices) == len(cases)
    assert all("ยังเลือกเข้ารวมไม่ได้" in m[1] for m in choices)
    for index, row in enumerate(rows):
        workflow.handle_update(_callback(index + 1, f"w:{row.id}:r"))
    with factory() as session:
        assert not selected_web_ids(session, result.enquiry_id)


def test_offer_refresh_after_review_and_unauthorized_selection_are_rejected(postgres_session_factory, tmp_path):
    factory = postgres_session_factory
    result = mixed(factory)[2]
    service = WebOfferService(factory, FixedTrialClock())
    row = service.record(result.enquiry_item_id, offer())
    gateway = FakeTelegramGateway()
    workflow = _service(factory, gateway, tmp_path)
    workflow.handle_update(_callback(1, f"w:{row.id}:r"))
    service.replace(result.enquiry_item_id, [{**offer(), "unit_cost_thb": "380"}])
    workflow.handle_update(_callback(2, f"w:{row.id}:u"))
    assert "changed" in gateway.answers[-1][1]
    workflow.handle_update(_callback(3, f"w:{row.id}:u", user=999))
    assert gateway.answers[-1][1] == "Not authorized"
    with factory() as session:
        assert not selected_web_ids(session, result.enquiry_id)


def test_web_and_database_selections_for_same_item_replace_each_other(postgres_session_factory, tmp_path):
    factory = postgres_session_factory
    result = mixed(factory)[0]
    service = WebOfferService(factory, FixedTrialClock())
    row = service.record(result.enquiry_item_id, offer())
    gateway = FakeTelegramGateway()
    workflow = _service(factory, gateway, tmp_path)
    workflow._select_for_combined_quote(result.comparison_id)
    workflow.handle_update(_callback(1, f"w:{row.id}:r"))
    workflow.handle_update(_callback(2, f"w:{row.id}:u"))
    with factory() as session:
        assert workflow._selected_comparisons(session, result.enquiry_id) == []
        assert selected_web_ids(session, result.enquiry_id) == [row.id]
    workflow._select_for_combined_quote(result.comparison_id)
    with factory() as session:
        assert workflow._selected_comparisons(session, result.enquiry_id) == [result.comparison_id]
        assert selected_web_ids(session, result.enquiry_id) == []


def test_telegram_can_reselect_website_confirmed_offer_without_changing_confirmation(postgres_session_factory, tmp_path):
    factory = postgres_session_factory
    result = mixed(factory)[2]
    service = WebOfferService(factory, FixedTrialClock())
    row = service.record(result.enquiry_item_id, offer())
    service.confirm(row.id, row.evidence_hash, 2, acknowledged=True, note="Supplier confirmed", actor="website")
    service.unselect(row.id)
    workflow = _service(factory, FakeTelegramGateway(), tmp_path)
    workflow.handle_update(_callback(1, f"w:{row.id}:r"))
    workflow.handle_update(_callback(2, f"w:{row.id}:u"))
    with factory() as session:
        stored = session.get(WebSupplierOffer, row.id)
        assert stored.is_selected and stored.confirmed_by == "website"
        assert stored.confirmation_note == "Supplier confirmed"
