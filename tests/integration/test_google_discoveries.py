import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.clock import FixedTrialClock
from app.main import create_app
from app.persistence.models import EnquiryRequirement, WebSupplierOffer
from app.services.google_supplier_search import build_offer
from app.services.quotations import QuotationService
from app.services.web_offers import WebOfferService
from tests.integration.test_web_quotations import mixed
from tests.unit.test_google_supplier_search import analysis, captured_page, requirements


def test_refresh_stores_arbitrary_google_store_and_renders_uncertainty(postgres_session_factory, monkeypatch):
    factory = postgres_session_factory
    result = mixed(factory)[2]
    page = captured_page(checked_at=FixedTrialClock().now().isoformat())
    offer = build_offer(page, page, analysis(stock_status="unknown", stock_count=None, stock_evidence=""), requirements())
    search = {"status": "FOUND", "discovery_source": "google", "offers": [offer],
              "search_results": [page], "query": "M185", "warnings": []}
    monkeypatch.setattr("app.services.google_supplier_search.GoogleSupplierSearch.search", lambda self, req, **kw: search)
    client = TestClient(create_app(factory, FixedTrialClock()))
    response = client.post(f"/enquiry-items/{result.enquiry_item_id}/refresh-web")
    assert response.status_code == 200
    assert "shopee.co.th" in response.text and "Wireless mouse" in response.text
    assert "ผลค้นหา Google" in response.text and "ยังยืนยันสต็อก" in response.text
    with factory() as session:
        row = session.scalar(select(WebSupplierOffer).where(WebSupplierOffer.enquiry_item_id == result.enquiry_item_id))
        assert row.url.startswith("https://shopee.co.th/")
        record = session.scalar(select(EnquiryRequirement).where(EnquiryRequirement.enquiry_item_id == result.enquiry_item_id))
        assert record.raw_extraction_json["supplier_search"]["search_results"][0]["id"] == "1"
    with pytest.raises(ValueError, match="not available"):
        WebOfferService(factory, FixedTrialClock()).confirm(row.id, row.evidence_hash, 2,
            acknowledged=True, note="Review", actor="test")


def test_confirmed_google_store_can_be_selected_in_quotation(postgres_session_factory):
    factory = postgres_session_factory
    result = mixed(factory)[2]
    page = captured_page(checked_at=FixedTrialClock().now().isoformat())
    offer = build_offer(page, page, analysis(), requirements())
    service = WebOfferService(factory, FixedTrialClock())
    row = service.record(result.enquiry_item_id, offer)
    service.confirm(row.id, row.evidence_hash, 2, acknowledged=True, note="Reviewed current page", actor="test")
    quote = QuotationService(factory, FixedTrialClock()).confirm_offers([], web_offer_ids=[row.id])
    assert quote.version_id > 0


def test_google_captcha_is_saved_and_shown_in_review_page(postgres_session_factory, monkeypatch):
    factory = postgres_session_factory
    result = mixed(factory)[2]
    monkeypatch.setattr("app.services.google_supplier_search.GoogleSupplierSearch.search", lambda self, req, **kw: {
        "status": "FAILED", "offers": [], "discovery_source": "google", "error": "Google requires CAPTCHA"})
    response = TestClient(create_app(factory, FixedTrialClock())).post(
        f"/enquiry-items/{result.enquiry_item_id}/refresh-web")
    assert response.status_code == 200 and "Google requires CAPTCHA" in response.text


def test_telegram_report_omits_unverified_google_links(postgres_session_factory):
    from types import SimpleNamespace
    from app.services.enquiry_report import EnquiryReportService
    factory = postgres_session_factory
    result = mixed(factory)[2]
    page = captured_page(checked_at=FixedTrialClock().now().isoformat())
    offer = build_offer(page, page, analysis(), requirements())
    search = {"status": "FOUND", "discovery_source": "google", "offers": [offer],
        "search_results": [page, {"title": "Another result", "url": "https://another-shop.example/m185"}]}
    messages, controls = EnquiryReportService(factory, FixedTrialClock(),
        SimpleNamespace(search=lambda req: search)).build([result])
    text = "\n".join(messages)
    assert "shopee.co.th" in text and "https://another-shop.example/m185" not in text
    assert not controls
    with factory() as session:
        assert session.scalar(select(WebSupplierOffer).where(
            WebSupplierOffer.enquiry_item_id == result.enquiry_item_id)).url == page["url"]


def test_real_search_route_reports_missing_serper_key_without_google_navigation(postgres_session_factory, monkeypatch):
    from app.services.retailer_browser import ReusableBrowserRunner
    factory = postgres_session_factory
    result = mixed(factory)[2]
    monkeypatch.setattr("app.services.serper_search.SerperSearch._key", lambda self: None)
    def forbidden(*args, **kwargs):
        pytest.fail("Missing Serper credentials must not fall back to Google browser navigation")
    monkeypatch.setattr(ReusableBrowserRunner, "run", forbidden)
    response = TestClient(create_app(factory, FixedTrialClock())).post(
        f"/enquiry-items/{result.enquiry_item_id}/refresh-web")
    assert response.status_code == 200 and "SERPER_API_KEY" in response.text
    assert "CAPTCHA" not in response.text
    with factory() as session:
        record = session.scalar(select(EnquiryRequirement).where(
            EnquiryRequirement.enquiry_item_id == result.enquiry_item_id))
        search = record.raw_extraction_json["supplier_search"]
        assert search["status"] == "FAILED" and search["error_code"] == "SERPER_NOT_CONFIGURED"
        assert search["search_provider"] == "serper"
