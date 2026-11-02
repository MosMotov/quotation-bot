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
