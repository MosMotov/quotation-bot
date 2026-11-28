from decimal import Decimal

import pytest
from openpyxl import load_workbook
from sqlalchemy import func, select, update

from app.clock import FixedTrialClock
from app.config import Settings
from app.domain.peak import tax_totals
from app.domain.schemas import RequirementSet
from app.persistence.models import Comparison, ComparisonCandidate, Enquiry, Quotation, QuotationLine, QuotationVersion, SupplierObservation
from app.services.decisions import EnquiryDecisionService
from app.services.peak_payload import PeakPayloadBuilder
from app.services.quotations import QuotationService
from app.telegram.fake import FakeTelegramGateway
from tests.integration.test_enquiry_batch import BatchParser
from tests.integration.test_quotations import _selected_comparison
from tests.integration.test_telegram_workflow import _service


def batch(factory, quantities=(1, 2), request_id="COMBINED", *, reset=True):
    comparison_id = _selected_comparison(factory) if reset else None
    with factory() as session:
        comparison = session.get(Comparison, comparison_id) if comparison_id else session.scalar(select(Comparison))
        sku = session.get(ComparisonCandidate, comparison.selected_candidate_id).sku_normalized
    parser = BatchParser([RequirementSet(request_type="EXACT_SKU", exact_sku=sku, quantity=q) for q in quantities])
    return EnquiryDecisionService(factory, FixedTrialClock(), parser=parser).process_enquiries({"request_id": request_id})


def test_combined_quote_is_atomic_idempotent_and_peak_has_all_lines(postgres_session_factory):
    factory = postgres_session_factory
    results = batch(factory)
    ids = [result.comparison_id for result in results]
    service = QuotationService(factory, FixedTrialClock())
    quote = service.confirm_offers(ids)
    assert service.confirm_offers(list(reversed(ids))).version_id == quote.version_id
    with factory.begin() as session:
        version = session.get(QuotationVersion, quote.version_id)
        lines = session.scalars(select(QuotationLine).where(QuotationLine.quotation_version_id == version.id).order_by(QuotationLine.line_no)).all()
        assert [line.quantity for line in lines] == [1, 2]
        assert version.line_total == sum(line.line_total for line in lines)
        assert (version.vat_amount, version.grand_total) == tax_totals(version.line_total, version.tax_status, version.vat_type)
        assert session.scalar(select(func.count()).select_from(Quotation).where(Quotation.enquiry_id == results[0].enquiry_id)) == 1
        payload = PeakPayloadBuilder(Settings(_env_file=None)).build(session, version, session.get(Enquiry, results[0].enquiry_id), lines, "combined-test")
        assert len(payload["peakQuotations"]["quotations"][0]["products"]) == 2
    service.approve(quote.version_id, quote.content_hash, "test")
    with pytest.raises(ValueError, match="already been decided"):
        service.confirm_offers(ids[:1])
    with pytest.raises(ValueError, match="single-item revision"):
        service.revise(quote.version_id, quantity=10)


def test_combined_stock_is_checked_across_repeated_sku(postgres_session_factory):
    factory = postgres_session_factory
    initial = batch(factory)
    with factory.begin() as session:
        candidate = session.get(ComparisonCandidate, session.get(Comparison, initial[0].comparison_id).selected_candidate_id)
        session.execute(update(SupplierObservation).where(SupplierObservation.sku_normalized == candidate.sku_normalized).values(stock_qty=1))
    results = batch(factory, quantities=(2, 2), request_id="TOO-MANY", reset=False)
    with pytest.raises(ValueError, match="Combined quantity exceeds"):
        QuotationService(factory, FixedTrialClock()).confirm_offers([row.comparison_id for row in results])
    with factory() as session:
        assert session.scalar(select(func.count()).select_from(Quotation)) == 0


def test_combined_quote_rejects_items_from_different_emails(postgres_session_factory):
    factory = postgres_session_factory
    first = batch(factory)
    second = batch(factory, request_id="OTHER-EMAIL", reset=False)
    with pytest.raises(ValueError, match="same enquiry"):
        QuotationService(factory, FixedTrialClock()).confirm_offers([first[0].comparison_id, second[0].comparison_id])


def test_telegram_selects_items_before_one_combined_preview(postgres_session_factory, tmp_path):
    factory = postgres_session_factory
    results = batch(factory)
    gateway = FakeTelegramGateway()
    workflow = _service(factory, gateway, tmp_path)
    workflow._use_offer(results[0].comparison_id)
    with factory() as session:
        assert session.scalar(select(func.count()).select_from(Quotation)) == 0
    workflow._use_offer(results[1].comparison_id)
    workflow._select_for_combined_quote(results[1].comparison_id, selected=False)
    assert any(data == f"c:{results[1].comparison_id}:u" for row in gateway.messages[-1][2] for _, data in row)
    with factory() as session:
        assert workflow._selected_comparisons(session, results[0].enquiry_id) == [results[0].comparison_id]
    workflow._use_offer(results[1].comparison_id)
    workflow._use_combined_offer(results[0].comparison_id)
    workflow._use_combined_offer(results[0].comparison_id)
    with factory() as session:
        assert session.scalar(select(func.count()).select_from(Quotation)) == 1
        assert session.scalar(select(func.count()).select_from(QuotationLine)) == 2
    workbook = load_workbook(next(tmp_path.glob("*.xlsx")), data_only=False)
    assert workbook["Draft Quote"]["D13"].value == 1
    assert workbook["Draft Quote"]["D14"].value == 2
    assert len(gateway.photos) == 1
    assert len(gateway.documents) == 1
    from fastapi.testclient import TestClient
    from app.main import create_app
    with factory() as session:
        quote_id = session.scalar(select(Quotation.id))
    page = TestClient(create_app(factory, FixedTrialClock())).get(f"/quotations/{quote_id}")
    assert page.status_code == 200
    assert "Description" in page.text
    assert "Unit price (THB)" in page.text


def test_combined_document_can_include_more_than_five_lines(postgres_session_factory, tmp_path):
    factory = postgres_session_factory
    results = batch(factory, quantities=(1,) * 6)
    gateway = FakeTelegramGateway()
    workflow = _service(factory, gateway, tmp_path)
    quote = QuotationService(factory, FixedTrialClock()).confirm_offers([row.comparison_id for row in results])
    workflow._send_quote(quote)
    sheet = load_workbook(next(tmp_path.glob("*.xlsx")), data_only=False)["Draft Quote"]
    assert [sheet.cell(row, 4).value for row in range(13, 19)] == [1] * 6
    assert sheet["A20"].value == "ITEM TOTAL (THB)"
    assert sheet["A23"].value == "GRAND TOTAL (THB)"
    assert sheet["A18"].value == 6


def test_telegram_manual_form_completes_and_expands_one_quotation(postgres_session_factory, tmp_path, monkeypatch):
    from urllib.parse import parse_qs, urlsplit
    from fastapi.testclient import TestClient
    from app.config import get_settings
    from app.main import create_app
    from app.persistence.models import Job
    from app.services.jobs import DurableJobQueue
    from app.services.manual_quotation import active_manual_items
    from app.telegram.callbacks import parse_callback

    factory, clock = postgres_session_factory, FixedTrialClock()
    results = batch(factory)
    enquiry_id = results[0].enquiry_id
    settings = get_settings().model_copy(update={"telegram_bot_token": "fake-manual-form-test"})
    monkeypatch.setattr("app.config.get_settings", lambda: settings)
    monkeypatch.setattr("app.web.get_settings", lambda: settings)
    gateway = FakeTelegramGateway()
    workflow = _service(factory, gateway, tmp_path)
    workflow._select_for_combined_quote(results[0].comparison_id)
    service = QuotationService(factory, clock, job_queue=DurableJobQueue(factory, clock))
    original = service.confirm_offers([results[0].comparison_id])
    workflow._send_quote(original)
    assert "1/2" in gateway.photos[-1][2]
    assert all(not data.startswith("q:") for row in gateway.photos[-1][3] for _, data in row)
    with pytest.raises(ValueError, match="ยังขาดรายการ"):
        service.approve(original.version_id, original.content_hash, "operator")

    token = workflow._actor.set(1)
    try:
        workflow._dispatch(parse_callback(f"n:{enquiry_id}:m"))
    finally:
        workflow._actor.reset(token)
    url = urlsplit(gateway.messages[-1][2][0][0][1])
    client = TestClient(create_app(factory, clock))
    form_path = url.path + "?" + url.query
    assert client.get(form_path).status_code == 200
    auth = {key:values[0] for key,values in parse_qs(url.query).items()}
    assert client.post(url.path, data={**auth, "signature": "bad"}).status_code == 403
    form = {**auth, "description": "ค่าติดตั้ง", "quantity": "1", "unit_selling_price": "400.50",
        "enquiry_item_id": "", "submission_key": "a" * 32}
    for _ in range(2):
        assert client.post(url.path, data=form, follow_redirects=False).status_code == 303
    with factory() as session:
        extra, = active_manual_items(session, enquiry_id)
        assert extra.enquiry_item_id is None and extra.description == "ค่าติดตั้ง"
    missing = {**form, "description": "สินค้าบรรทัดสอง", "quantity": "2", "unit_selling_price": "123.45",
        "enquiry_item_id": results[1].enquiry_item_id, "submission_key": "b" * 32}
    assert client.post(url.path, data=missing, follow_redirects=False).status_code == 303

    workflow._use_enquiry_quote(enquiry_id)
    with factory() as session:
        quote = session.get(Quotation, original.quotation_id)
        version = session.get(QuotationVersion, quote.current_version_id)
        assert version.version_no == 2
        assert session.scalar(select(func.count()).select_from(Job).where(Job.job_type == "CALL_QUOTE_PROVIDER")) == 0
    assert "2/2" in gateway.photos[-1][2] and "เพิ่มนอกคำขอ 1" in gateway.photos[-1][2]
    assert client.post(url.path, data={**form, "item_id": extra.id, "unit_selling_price": "500"}, follow_redirects=False).status_code == 303
    with pytest.raises(ValueError, match="Preview ใหม่"):
        service.approve(version.id, version.content_hash, "operator")

    completed = service.confirm_offers([results[0].comparison_id], enquiry_id=enquiry_id)
    assert completed.quotation_id == original.quotation_id and completed.version_no == 3
    service.approve(completed.version_id, completed.content_hash, "operator")
    service.approve(completed.version_id, completed.content_hash, "operator")
    with factory.begin() as session:
        jobs = session.scalars(select(Job).where(Job.job_type == "CALL_QUOTE_PROVIDER")).all()
        assert len(jobs) == 1 and jobs[0].entity_id == completed.version_id
        version = session.get(QuotationVersion, completed.version_id)
        lines = session.scalars(select(QuotationLine).where(QuotationLine.quotation_version_id == version.id)
            .order_by(QuotationLine.line_no)).all()
        assert [line.quantity for line in lines] == [1, 2, 1]
        assert [line.unit_selling_price for line in lines[1:]] == [Decimal("123.45"), Decimal("500")]
        payload = PeakPayloadBuilder(Settings(_env_file=None)).build(
            session, version, session.get(Enquiry, enquiry_id), lines, "manual-test")
        products = payload["peakQuotations"]["quotations"][0]["products"]
        assert len(products) == 3 and products[-1]["description"] == "ค่าติดตั้ง" and "productId" not in products[-1]
    assert client.post(url.path, data=form, follow_redirects=False).status_code == 409


def test_manual_item_can_be_added_in_telegram_without_a_web_link(postgres_session_factory, tmp_path):
    from app.services.manual_quotation import active_manual_items

    factory = postgres_session_factory
    original, = batch(factory, quantities=(1,))
    gateway = FakeTelegramGateway()
    workflow = _service(factory, gateway, tmp_path)
    message = {"message_id": 12, "from": {"id": workflow.allowed_user_id}, "chat": {"id": workflow.allowed_chat_id},
               "text": f"/manual {original.enquiry_id}\nกระเป๋าโน้ตบุ๊ก\n2\n350.00"}
    workflow.handle_update({"update_id": 22, "message": message})
    workflow.handle_update({"update_id": 22, "message": message})
    with factory() as session:
        row, = active_manual_items(session, original.enquiry_id)
        assert row.enquiry_item_id is None and row.quantity == 2 and row.unit_selling_price == Decimal("350")
    workflow._use_enquiry_quote(original.enquiry_id)
    assert "1/1" in gateway.photos[-1][2]
    assert "เพิ่มนอกคำขอ 1" in gateway.photos[-1][2]
