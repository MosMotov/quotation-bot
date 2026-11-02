from datetime import timedelta
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from app.clock import FixedTrialClock
from app.config import Settings
from app.main import create_app
from app.persistence.models import (
    Approval, AuditEvent, CatalogueProduct, ComparisonCandidate, Enquiry, ExternalAttempt,
    ExternalDocument, Job, QuotationLine, QuotationVersion, SupplierObservation,
)
from app.services.external_quotations import ExternalQuotationService
from app.services.peak_payload import PeakPayloadBuilder
from app.services.quotations import QuotationService
from tests.integration.test_quotations import _selected_comparison


def config(monkeypatch, *, provider="PEAK_MOCK", environment="PRODUCTION", markup="10"):
    settings = Settings(_env_file=None, database_url="postgresql://unused", quotation_provider=provider,
        peak_environment=environment, peak_account_key="guard-test", quotation_markup_percent=markup)
    monkeypatch.setattr("app.config.get_settings", lambda: settings)
    monkeypatch.setattr("app.services.quotations.get_settings", lambda: settings)
    monkeypatch.setattr("app.services.enquiry_report.get_settings", lambda: settings)
    monkeypatch.setattr("app.web.get_settings", lambda: settings)
    monkeypatch.setattr("app.main.get_settings", lambda: settings)
    return settings


def mark_selected_mock(factory, comparison_id):
    with factory.begin() as session:
        candidates = session.scalars(select(ComparisonCandidate).where(
            ComparisonCandidate.comparison_id == comparison_id, ComparisonCandidate.is_selected.is_(True))).all()
        # Mark the last allocation, so mixed supplier costs cannot hide a mock source.
        observation = session.get(SupplierObservation, candidates[-1].supplier_observation_id)
        observation.raw_values_json = {**observation.raw_values_json, "pricing_source": "MOCK"}


class NoNetworkProvider:
    name = "PEAK:guard-test"

    def find_by_key(self, key):
        raise AssertionError("Blocked quotation must not contact PEAK")

    def create(self, payload):
        raise AssertionError("Blocked quotation must not contact PEAK")


@pytest.mark.parametrize("boundary", ["draft", "approval", "send", "frozen_send"])
def test_production_blocks_mock_at_each_boundary(postgres_session_factory, monkeypatch, boundary):
    factory, clock = postgres_session_factory, FixedTrialClock()
    config(monkeypatch)
    comparison_id = _selected_comparison(factory)
    service = QuotationService(factory, clock)
    quote = service.confirm_offer(comparison_id) if boundary != "draft" else None
    if boundary in {"send", "frozen_send"}:
        service.approve(quote.version_id, quote.content_hash, "old-mock-mode")
    mark_selected_mock(factory, comparison_id)
    settings = config(monkeypatch, provider="PEAK")
    service = QuotationService(factory, clock)
    if boundary == "frozen_send":
        with factory.begin() as session:
            session.add(ExternalAttempt(quotation_version_id=quote.version_id, provider=NoNetworkProvider.name,
                action="CREATE", idempotency_key="old-reference", attempt_no=1,
                request_summary_json={"frozen": True}, result="TIMEOUT", started_at=clock.now()))
    with pytest.raises(ValueError, match="MOCK"):
        if boundary == "draft":
            service.confirm_offer(comparison_id)
        elif boundary == "approval":
            service.approve(quote.version_id, quote.content_hash, "new-production-mode")
        else:
            ExternalQuotationService(factory, clock, NoNetworkProvider(), PeakPayloadBuilder(settings)).create_or_reconcile(quote.version_id)
    with factory() as session:
        assert session.scalar(select(func.count()).select_from(ExternalDocument)) == 0
        if boundary == "draft":
            assert session.scalar(select(func.count()).select_from(QuotationVersion)) == 0
        if boundary == "approval":
            assert session.get(QuotationVersion, quote.version_id).status == "PENDING_APPROVAL"
            assert session.scalar(select(func.count()).select_from(Approval)) == 0


def test_demo_still_accepts_mock_but_switching_mode_cannot_revise_it_into_real_quote(postgres_session_factory, monkeypatch):
    factory, clock = postgres_session_factory, FixedTrialClock()
    config(monkeypatch)
    comparison_id = _selected_comparison(factory)
    mark_selected_mock(factory, comparison_id)
    created = QuotationService(factory, clock).confirm_offer(comparison_id)
    config(monkeypatch, provider="PEAK")
    with pytest.raises(ValueError, match="MOCK"):
        QuotationService(factory, clock).revise(created.version_id, unit_selling_price=Decimal("40000"))
    with factory() as session:
        assert session.scalar(select(func.count()).select_from(QuotationVersion)) == 1


def test_real_supplier_cost_is_allowed_even_when_catalogue_has_demo_display_prices(postgres_session_factory, monkeypatch):
    from app.persistence.models import PeakIdentityMapping

    factory, clock = postgres_session_factory, FixedTrialClock()
    settings = config(monkeypatch, provider="PEAK")
    comparison_id = _selected_comparison(factory)
    with factory.begin() as session:
        for product in session.scalars(select(CatalogueProduct)):
            product.pricing_source = "MOCK"
        for observation in session.scalars(select(SupplierObservation)):
            observation.raw_values_json = {**observation.raw_values_json, "pricing_source": "SUPPLIER_FILE"}
        enquiry = session.scalar(select(Enquiry))
        session.add(PeakIdentityMapping(provider="PEAK", account_key="guard-test", kind="CONTACT",
            internal_key=enquiry.customer_email.strip().casefold(), peak_id="d50bf98b-55e3-4d1e-8cbf-661530811754", created_at=clock.now(), updated_at=clock.now()))
    service = QuotationService(factory, clock)
    quote = service.confirm_offer(comparison_id)
    service.approve(quote.version_id, quote.content_hash, "verified-real-cost")
    with factory.begin() as session:
        version = session.get(QuotationVersion, quote.version_id)
        lines = session.scalars(select(QuotationLine).where(QuotationLine.quotation_version_id == version.id)).all()
        enquiry = session.scalar(select(Enquiry))
        payload = PeakPayloadBuilder(settings).build(session, version, enquiry, lines, "verified-real-cost")
    assert payload["peakQuotations"]["quotations"][0]["products"][0]["price"] == float(lines[0].unit_selling_price)


def test_configured_prices_are_frozen_and_old_versions_do_not_reprice(postgres_session_factory, monkeypatch):
    factory, clock = postgres_session_factory, FixedTrialClock()
    config(monkeypatch, markup="25")
    comparison_id = _selected_comparison(factory)
    first = QuotationService(factory, clock).confirm_offer(comparison_id)
    with factory() as session:
        line = session.scalar(select(QuotationLine).where(QuotationLine.quotation_version_id == first.version_id))
        assert line.unit_selling_price == (line.unit_supplier_cost_internal * Decimal("1.25")).quantize(Decimal("0.01"))
        frozen_price = line.unit_selling_price
        audit = session.scalar(select(AuditEvent).where(AuditEvent.entity_type == "QUOTATION_VERSION",
            AuditEvent.entity_id == first.version_id, AuditEvent.action == "QUOTATION_DRAFT_CREATED"))
        assert audit.metadata_json["configured_markup_percent"] == "25"
    config(monkeypatch, markup="15")
    second = QuotationService(factory, clock).confirm_offer(comparison_id)
    assert second.version_no == first.version_no + 1
    with factory() as session:
        assert session.get(QuotationVersion, first.version_id).unit_selling_price == frozen_price
        line = session.scalar(select(QuotationLine).where(QuotationLine.quotation_version_id == second.version_id))
        assert line.unit_selling_price == (line.unit_supplier_cost_internal * Decimal("1.15")).quantize(Decimal("0.01"))


def test_old_supplier_data_keeps_dates_without_age_warnings_on_web_or_telegram(postgres_session_factory, monkeypatch):
    from app.services.decisions import EnquiryDecisionService
    from app.services.enquiry_report import EnquiryReportService

    factory, clock = postgres_session_factory, FixedTrialClock()
    config(monkeypatch)
    comparison_id = _selected_comparison(factory)
    with factory.begin() as session:
        candidates = session.scalars(select(ComparisonCandidate).where(
            ComparisonCandidate.comparison_id == comparison_id)).all()
        enquiry_id = session.scalar(select(Enquiry.id))
        selected = next(row for row in candidates if row.is_selected)
        supplier_id = selected.supplier_id
        for candidate in candidates:
            candidate.source_timestamp = clock.now() - timedelta(days=30)
        session.get(SupplierObservation, selected.supplier_observation_id).source_timestamp = clock.now() - timedelta(days=30)
    client = TestClient(create_app(factory, clock))
    for path in (f"/comparisons/{comparison_id}", f"/enquiries/{enquiry_id}", f"/suppliers/{supplier_id}"):
        response = client.get(path)
        assert response.status_code == 200
        assert "ข้อมูลราคา/สต็อกเก่า" not in response.text
        assert "ไม่ทราบอายุข้อมูลราคา/สต็อก" not in response.text
        if not path.startswith("/enquiries/"):
            assert (clock.now() - timedelta(days=30)).date().isoformat() in response.text
    with factory() as session:
        enquiry = session.get(Enquiry, enquiry_id)
        request_id = enquiry.request_id
    results = EnquiryDecisionService(factory, clock).process_enquiries({"request_id": request_id})
    messages, _ = EnquiryReportService(factory, clock).build(results)
    report = "\n".join(messages)
    assert "ข้อมูลราคา/สต็อกเก่า" not in report
    assert "ไม่ทราบอายุข้อมูลราคา/สต็อก" not in report
    assert (clock.now() - timedelta(days=30)).date().isoformat() in report


def test_custom_web_markup_matches_telegram_quote_and_peak_payload(postgres_session_factory, monkeypatch, tmp_path):
    from app.telegram.fake import FakeTelegramGateway
    from tests.integration.test_telegram_workflow import _service
    from tests.integration.test_web_quotations import confirmed, mixed

    factory, clock = postgres_session_factory, FixedTrialClock()
    settings = config(monkeypatch, markup="25")
    results = mixed(factory)
    offer = confirmed(factory, results[2].enquiry_item_id)
    gateway = FakeTelegramGateway()
    _service(factory, gateway, tmp_path)._review_web_offer(offer.id)
    review = gateway.messages[-1][1]
    assert "473.75" in review and "947.50" in review and "1,013.83" in review
    quote = QuotationService(factory, clock).confirm_offers([], web_offer_ids=[offer.id])
    with factory.begin() as session:
        version = session.get(QuotationVersion, quote.version_id)
        lines = session.scalars(select(QuotationLine).where(QuotationLine.quotation_version_id == version.id)).all()
        assert lines[0].unit_selling_price == Decimal("473.75")
        assert version.line_total == Decimal("947.50") and version.grand_total == Decimal("1013.83")
        enquiry = session.get(Enquiry, results[2].enquiry_id)
        payload = PeakPayloadBuilder(settings).build(session, version, enquiry, lines, "custom-markup")
    assert payload["peakQuotations"]["quotations"][0]["products"][0]["price"] == 473.75


def test_failed_and_retrying_jobs_remain_visible_and_paginate(postgres_session_factory, monkeypatch):
    factory, clock = postgres_session_factory, FixedTrialClock()
    config(monkeypatch)
    with factory.begin() as session:
        jobs = [Job(job_type="TEST_FAILURE", status="FAILED", payload_json={},
            attempt_count=5, max_attempts=5, available_at=clock.now(), finished_at=clock.now(),
            last_error="<script>network failed</script>", created_at=clock.now()) for _ in range(51)]
        jobs += [Job(job_type="TEST_RETRY", status="PENDING", payload_json={}, attempt_count=1,
            available_at=clock.now()+timedelta(seconds=60), created_at=clock.now()),
            Job(job_type="TEST_NEW", status="PENDING", payload_json={}, attempt_count=0,
            available_at=clock.now(), created_at=clock.now())]
        session.add_all(jobs)
    client = TestClient(create_app(factory, clock))
    dashboard = client.get("/dashboard").text
    assert "ล้มเหลว 51 งาน" in dashboard and "รอลองใหม่อัตโนมัติ 1 งาน" in dashboard
    response = client.get("/jobs")
    assert response.status_code == 200
    assert "รอลองใหม่อัตโนมัติ" in response.text and "หน้าถัดไป" in response.text
    assert "TEST_NEW" not in response.text
    assert "<script>network failed</script>" not in response.text
    assert "&lt;script&gt;network failed&lt;/script&gt;" in response.text
    assert client.get("/jobs?state=FAILED").text.count('id="job-') == 50
    page2 = client.get("/jobs?state=FAILED&page_no=2").text
    assert page2.count('id="job-') == 1 and "หน้าก่อน" in page2
    assert client.get("/jobs?state=retrying").text.count('id="job-') == 1
    assert client.get("/jobs?state=invalid").status_code == 422
