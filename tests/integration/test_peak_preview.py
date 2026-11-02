from pathlib import Path

from pypdf import PdfReader
from sqlalchemy import func, select

from app.clock import FixedTrialClock
from app.persistence.models import ExternalAttempt, QuotationVersion
from app.services.documents import QuotationDocumentService
from app.services.quotations import QuotationService
from tests.integration.test_quotations import SAMPLE_ROOT, _selected_comparison


def test_pending_telegram_document_is_peak_a4_portrait_without_api_creation(postgres_session_factory, monkeypatch, tmp_path):
    def unexpected_excel(*args):
        raise AssertionError("Approval preview must use the PEAK renderer")

    monkeypatch.setattr("app.services.documents.export_quotation_pdf_with_excel", unexpected_excel)
    factory = postgres_session_factory
    quote = QuotationService(factory, FixedTrialClock()).confirm_offer(_selected_comparison(factory))
    paths = QuotationDocumentService(factory).generate(
        quote.version_id, SAMPLE_ROOT / "04_Quotation_Template/Draft_Quotation_Template.xlsx", tmp_path)
    document = PdfReader(paths.pdf)
    assert len(document.pages) == 1
    assert float(document.pages[0].mediabox.width) < float(document.pages[0].mediabox.height)
    text = document.pages[0].extract_text()
    with factory() as session:
        version = session.get(QuotationVersion, quote.version_id)
        assert version.status == "PENDING_APPROVAL"
        assert session.scalar(select(func.count()).select_from(ExternalAttempt)) == 0
    for value in ["ใบเสนอราคา", "ร่างก่อนอนุมัติ", quote.quote_number, version.customer_name,
                  f"{version.grand_total:,.2f}", "ผู้ออกเอกสาร"]:
        assert value in text
    assert "supplier cost" not in text.lower()
    assert "margin" not in text.lower()
    assert paths.xlsx.is_file()
    assert paths.preview.read_bytes().startswith(b"\x89PNG\r\n\x1a\n")
