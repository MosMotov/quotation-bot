import json
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from pathlib import Path
from threading import Barrier

import httpx
import pytest
from openpyxl import load_workbook
from pypdf import PdfReader
from reportlab.lib.pagesizes import A4
from reportlab.pdfgen.canvas import Canvas
from sqlalchemy import func, select

from app.clock import FixedTrialClock
from app.domain.enums import EnquiryStatus
from app.importers.catalogue import CatalogueImporter
from app.importers.registry import default_registry
from app.persistence.models import (
    Approval,
    CatalogueVersion,
    ExternalAttempt,
    ExternalDocument,
    Quotation,
    QuotationVersion,
)
from app.services.decisions import EnquiryDecisionService
from app.services.documents import QuotationDocumentService
from app.services.external_quotations import ExternalQuotationService, ProviderTimeout
from app.services.imports import CatalogueImportService, SupplierImportService
from app.services.quotations import QuotationService

SAMPLE_ROOT = Path(__file__).parents[2] / "docs" / "Sample"


def _selected_comparison(factory) -> int:
    clock = FixedTrialClock()
    inputs = SAMPLE_ROOT / "02_Input_Data"
    CatalogueImportService(factory, clock, CatalogueImporter()).import_file(
        inputs / "Product_Catalogue.xlsx"
    )
    imports = SupplierImportService(factory, clock, default_registry())
    imports.import_file("SUPPLIER_A", inputs / "Supplier_A_Baseline.xlsx")
    imports.import_file("SUPPLIER_B", inputs / "Supplier_B_Baseline.xlsx")
    enquiries = json.loads(
        (SAMPLE_ROOT / "03_Customer_Enquiries" / "Customer_Enquiries.json").read_text(
            "utf-8"
        )
    )
    result = EnquiryDecisionService(factory, clock).process_fixture(enquiries[0])
    assert result.status == EnquiryStatus.OFFER_SELECTED
    return result.comparison_id


def test_decision_uses_explicit_current_catalogue_not_highest_id(
    postgres_session_factory,
) -> None:
    _selected_comparison(postgres_session_factory)
    clock = FixedTrialClock()
    with postgres_session_factory.begin() as session:
        session.add(
            CatalogueVersion(
                original_filename="newer-id-but-not-current.xlsx",
                file_sha256="e" * 64,
                stored_path="/not-current.xlsx",
                status="COMPLETED",
                published_at=clock.now(),
                effective_from=clock.now(),
                is_current=False,
                created_at=clock.now(),
            )
        )
    enquiry = json.loads(
        (SAMPLE_ROOT / "03_Customer_Enquiries/Customer_Enquiries.json").read_text(
            "utf-8"
        )
    )[4]

    result = EnquiryDecisionService(
        postgres_session_factory, clock
    ).process_fixture(enquiry)

    assert result.status == EnquiryStatus.OFFER_SELECTED


def test_quote_requires_confirmation_versions_and_exact_approval(
    postgres_session_factory,
) -> None:
    comparison_id = _selected_comparison(postgres_session_factory)
    service = QuotationService(postgres_session_factory, FixedTrialClock())

    created = service.confirm_offer(comparison_id)
    repeated = service.confirm_offer(comparison_id)
    approval = service.approve(created.version_id, created.content_hash, "tester")
    revised = service.revise(created.version_id, quantity=21)
    with pytest.raises(ValueError, match="superseded"):
        service.approve(created.version_id, created.content_hash, "tester")

    with postgres_session_factory() as session:
        quote_count = session.scalar(select(func.count()).select_from(Quotation))
        versions = session.scalars(
            select(QuotationVersion).order_by(QuotationVersion.version_no)
        ).all()
        approvals = session.scalars(select(Approval)).all()

    assert created.status == EnquiryStatus.PENDING_APPROVAL
    assert repeated.version_id == created.version_id
    assert approval.decision == "APPROVED"
    assert revised.version_no == 2
    assert revised.status == EnquiryStatus.PENDING_APPROVAL
    assert revised.content_hash != created.content_hash
    assert quote_count == 1
    assert len(versions) == 2
    assert len(approvals) == 1


def test_approval_rejects_wrong_content_hash(postgres_session_factory) -> None:
    comparison_id = _selected_comparison(postgres_session_factory)
    service = QuotationService(postgres_session_factory, FixedTrialClock())
    created = service.confirm_offer(comparison_id)

    try:
        service.approve(created.version_id, "0" * 64, "tester")
    except ValueError as exc:
        assert "content hash" in str(exc)
    else:
        raise AssertionError("approval with wrong hash must fail")


def test_rejection_is_tied_to_current_exact_content_hash(
    postgres_session_factory,
) -> None:
    comparison_id = _selected_comparison(postgres_session_factory)
    service = QuotationService(postgres_session_factory, FixedTrialClock())
    created = service.confirm_offer(comparison_id)

    rejection = service.reject(
        created.version_id, created.content_hash, "tester", "Needs review"
    )

    with postgres_session_factory() as session:
        version = session.get(QuotationVersion, created.version_id)
    assert rejection.decision == "REJECTED"
    assert version.status == EnquiryStatus.REJECTED


def test_draft_documents_include_customer_values_and_hide_internal_cost(
    postgres_session_factory, tmp_path
) -> None:
    comparison_id = _selected_comparison(postgres_session_factory)
    created = QuotationService(
        postgres_session_factory, FixedTrialClock()
    ).confirm_offer(comparison_id)

    def export_template_pdf(workbook_path: Path, pdf_path: Path) -> None:
        sheet = load_workbook(workbook_path, data_only=False)["Draft Quote"]
        canvas = Canvas(str(pdf_path), pagesize=A4)
        y = 800
        for cell in ("A1", "A3", "B5", "B6", "B7", "A10", "B13", "C13", "D13", "E13", "F13", "A19", "F19", "A20", "F20", "A21", "A22", "F22"):
            value = sheet[cell].value
            if value is not None:
                canvas.drawString(40, y, f"{cell}: {value}")
                y -= 16
        canvas.save()

    paths = QuotationDocumentService(
        postgres_session_factory, pdf_exporter=export_template_pdf
    ).generate(
        created.version_id,
        SAMPLE_ROOT / "04_Quotation_Template" / "Draft_Quotation_Template.xlsx",
        tmp_path,
    )

    sheet = load_workbook(paths.xlsx, data_only=False)["Draft Quote"]
    pdf_text = "\n".join(
        page.extract_text() or "" for page in PdfReader(paths.pdf).pages
    )
    visible = " ".join(
        str(cell.value) for row in sheet.iter_rows() for cell in row if cell.value
    )
    from app.persistence.models import QuotationLine

    with postgres_session_factory() as session:
        quote_line = session.scalar(
            select(QuotationLine).where(
                QuotationLine.quotation_version_id == created.version_id
            )
        )
    assert sheet["B5"].value == created.quote_number
    assert sheet["B13"].value == quote_line.sku
    assert sheet["D13"].value == quote_line.quantity
    assert sheet["E13"].value == quote_line.unit_selling_price
    assert "Installed RAM >= 32 GB" in sheet["A10"].value
    assert "Windows 11 Pro" in sheet["A10"].value
    assert sheet["F19"].value == "=SUM(F13:F17)"
    assert "DRAFT - NOT FOR CUSTOMER ISSUE" in visible
    assert "DRAFT - NOT FOR CUSTOMER ISSUE" in pdf_text
    assert "ITEM TOTAL" in pdf_text
    assert "VAT (THB)" in pdf_text
    assert "GRAND TOTAL" in pdf_text
    assert "NOT CALCULATED" not in visible
    assert paths.preview.exists()
    assert paths.preview.suffix == ".png"
    assert paths.preview.read_bytes().startswith(b"\x89PNG\r\n\x1a\n")
    assert "28000" not in visible + pdf_text
    assert "28400" not in visible + pdf_text
    customer_text = (visible + pdf_text).lower()
    for internal_phrase in (
        "supplier cost",
        "margin",
        "markup",
        "internal comparison",
        "rejection",
        "approval must be recorded",
        "commercial / delivery terms",
    ):
        assert internal_phrase not in customer_text


class SaveThenTimeoutProvider:
    name = "MOCK"

    def __init__(self) -> None:
        self.saved = None

    def create(self, payload):
        self.saved = {
            "external_id": "MQ-000001",
            "status": "DRAFT",
            "idempotency_key": payload["idempotency_key"],
        }
        raise ProviderTimeout("lost response")

    def find_by_key(self, key):
        return (
            self.saved if self.saved and self.saved["idempotency_key"] == key else None
        )


def test_save_then_timeout_reconciles_one_external_document(
    postgres_session_factory,
) -> None:
    comparison_id = _selected_comparison(postgres_session_factory)
    created = QuotationService(
        postgres_session_factory, FixedTrialClock()
    ).confirm_offer(comparison_id)
    provider = SaveThenTimeoutProvider()
    service = ExternalQuotationService(
        postgres_session_factory, FixedTrialClock(), provider
    )

    first = service.create_or_reconcile(created.version_id)
    second = service.create_or_reconcile(created.version_id)

    with postgres_session_factory() as session:
        documents = session.scalars(select(ExternalDocument)).all()
        attempts = session.scalars(
            select(ExternalAttempt).order_by(ExternalAttempt.id)
        ).all()
    assert first.external_id == second.external_id == "MQ-000001"
    assert len(documents) == 1
    assert [attempt.result for attempt in attempts] == ["TIMEOUT", "RECONCILED"]


class TimeoutBeforeSaveProvider:
    name = "MOCK"

    def create(self, payload):
        raise ProviderTimeout("no response")

    def find_by_key(self, key):
        return None


def test_timeout_lookup_not_found_is_recorded_for_later_retry(
    postgres_session_factory,
) -> None:
    comparison_id = _selected_comparison(postgres_session_factory)
    created = QuotationService(
        postgres_session_factory, FixedTrialClock()
    ).confirm_offer(comparison_id)
    service = ExternalQuotationService(
        postgres_session_factory, FixedTrialClock(), TimeoutBeforeSaveProvider()
    )

    with pytest.raises(ProviderTimeout):
        service.create_or_reconcile(created.version_id)

    with postgres_session_factory() as session:
        attempts = session.scalars(
            select(ExternalAttempt).order_by(ExternalAttempt.id)
        ).all()
    assert [attempt.result for attempt in attempts] == ["TIMEOUT", "NOT_FOUND"]


class LookupTimeoutProvider(TimeoutBeforeSaveProvider):
    def find_by_key(self, key):
        raise httpx.ReadTimeout("lookup timed out")


def test_lookup_transport_failure_is_recorded(postgres_session_factory) -> None:
    comparison_id = _selected_comparison(postgres_session_factory)
    created = QuotationService(
        postgres_session_factory, FixedTrialClock()
    ).confirm_offer(comparison_id)
    service = ExternalQuotationService(
        postgres_session_factory, FixedTrialClock(), LookupTimeoutProvider()
    )

    with pytest.raises(httpx.ReadTimeout):
        service.create_or_reconcile(created.version_id)

    with postgres_session_factory() as session:
        attempts = session.scalars(
            select(ExternalAttempt).order_by(ExternalAttempt.id)
        ).all()
    assert [attempt.result for attempt in attempts] == ["TIMEOUT", "HTTP_ERROR"]


class ConcurrentProvider:
    name = "MOCK"

    def __init__(self) -> None:
        self.barrier = Barrier(2)

    def create(self, payload):
        self.barrier.wait(timeout=5)
        return {
            "external_id": "MQ-CONCURRENT",
            "status": "DRAFT",
            "idempotency_key": payload["idempotency_key"],
        }

    def find_by_key(self, key):
        return None


def test_concurrent_reconciliation_returns_one_external_document(
    postgres_session_factory,
) -> None:
    comparison_id = _selected_comparison(postgres_session_factory)
    created = QuotationService(
        postgres_session_factory, FixedTrialClock()
    ).confirm_offer(comparison_id)
    service = ExternalQuotationService(
        postgres_session_factory, FixedTrialClock(), ConcurrentProvider()
    )

    with ThreadPoolExecutor(max_workers=2) as executor:
        documents = list(
            executor.map(
                lambda _: service.create_or_reconcile(created.version_id), range(2)
            )
        )

    assert {document.id for document in documents} == {documents[0].id}
    with postgres_session_factory() as session:
        assert session.scalar(select(func.count()).select_from(ExternalDocument)) == 1


class ExactSkuParser:
    parser_type = "TEST_EXACT_SKU"
    parser_version = "1"

    def __init__(self, sku, quantity):
        from app.domain.schemas import RequirementSet

        self.requirement = RequirementSet(
            request_type="EXACT_SKU", exact_sku=sku, quantity=quantity
        )

    def parse_many(self, source):
        return [self.requirement]


def _mixed_source_comparison(factory, tmp_path, *, quantity=5, stock_a=2, stock_b=3):
    from tests.fixtures.workbooks import (
        catalogue_workbook,
        supplier_a_workbook,
        supplier_b_workbook,
    )

    clock = FixedTrialClock()
    CatalogueImportService(factory, clock, CatalogueImporter()).import_file(
        catalogue_workbook(tmp_path / "catalogue.xlsx")
    )
    imports = SupplierImportService(factory, clock, default_registry())
    imports.import_file(
        "SUPPLIER_A",
        supplier_a_workbook(
            tmp_path / "supplier-a.xlsx", cost=100, stock=stock_a, metadata="mixed-a"
        ),
    )
    imports.import_file(
        "SUPPLIER_B",
        supplier_b_workbook(
            tmp_path / "supplier-b.xlsx", cost="THB 200.00", stock=stock_b, metadata="mixed-b"
        ),
    )
    return EnquiryDecisionService(
        factory,
        clock,
        parser=ExactSkuParser("TRIAL-AT14-U7-32-512-P3", quantity),
    ).process_enquiries({"request_id": f"MIXED-{quantity}"})[0]


def test_mixed_supplier_confirmation_persists_allocations_and_blended_price(
    postgres_session_factory, tmp_path
):
    from app.persistence.models import (
        ComparisonCandidate,
        QuotationLine,
        QuotationLineSupplierAllocation,
    )

    result = _mixed_source_comparison(postgres_session_factory, tmp_path)

    assert result.status == EnquiryStatus.OFFER_SELECTED
    assert result.supplier_code is None
    assert result.supplier_cost is None
    assert [allocation.quantity for allocation in result.allocations] == [2, 3]
    assert [allocation.unit_cost_thb for allocation in result.allocations] == [100, 200]
    quote = QuotationService(
        postgres_session_factory, FixedTrialClock()
    ).confirm_offer(result.comparison_id)

    with postgres_session_factory() as session:
        version = session.get(QuotationVersion, quote.version_id)
        lines = session.scalars(
            select(QuotationLine).where(
                QuotationLine.quotation_version_id == version.id
            )
        ).all()
        allocations = session.scalars(
            select(QuotationLineSupplierAllocation)
            .where(QuotationLineSupplierAllocation.quotation_line_id == lines[0].id)
            .order_by(QuotationLineSupplierAllocation.id)
        ).all()
        selected = session.scalars(
            select(ComparisonCandidate).where(
                ComparisonCandidate.comparison_id == result.comparison_id,
                ComparisonCandidate.is_selected.is_(True),
            )
        ).all()

    assert version.selected_supplier_id is None
    assert version.unit_supplier_cost_internal == 160
    assert version.unit_selling_price == 176
    assert version.line_total == 880
    assert len(lines) == 1
    assert lines[0].supplier_observation_id is None
    assert [(row.quantity, row.unit_cost_thb) for row in allocations] == [
        (2, 100),
        (3, 200),
    ]
    assert sorted(candidate.allocated_quantity for candidate in selected) == [2, 3]


def test_price_only_revision_keeps_allocations_and_quantity_revision_reallocates(
    postgres_session_factory, tmp_path
):
    from app.persistence.models import QuotationLine, QuotationLineSupplierAllocation

    result = _mixed_source_comparison(postgres_session_factory, tmp_path)
    service = QuotationService(postgres_session_factory, FixedTrialClock())
    original = service.confirm_offer(result.comparison_id)
    price_only = service.revise(
        original.version_id, unit_selling_price=Decimal("180.00")
    )
    quantity_changed = service.revise(price_only.version_id, quantity=4)

    with postgres_session_factory() as session:
        versions = [
            session.get(QuotationVersion, version_id)
            for version_id in (original.version_id, price_only.version_id, quantity_changed.version_id)
        ]
        lines = session.scalars(
            select(QuotationLine).where(
                QuotationLine.quotation_version_id.in_(
                    [version.id for version in versions]
                )
            )
        ).all()
        allocations = {
            line.quotation_version_id: session.scalars(
                select(QuotationLineSupplierAllocation)
                .where(QuotationLineSupplierAllocation.quotation_line_id == line.id)
                .order_by(QuotationLineSupplierAllocation.supplier_observation_id)
            ).all()
            for line in lines
        }

    original_allocations = allocations[original.version_id]
    price_allocations = allocations[price_only.version_id]
    revised_allocations = allocations[quantity_changed.version_id]
    assert [row.quantity for row in price_allocations] == [row.quantity for row in original_allocations]
    assert [row.supplier_observation_id for row in price_allocations] == [
        row.supplier_observation_id for row in original_allocations
    ]
    assert [row.quantity for row in revised_allocations] == [2, 2]
    assert versions[-1].unit_supplier_cost_internal == 150
    assert versions[-1].line_total == 660


def test_supplier_constraint_revision_reallocates_to_one_supplier(
    postgres_session_factory, tmp_path
):
    from app.persistence.models import QuotationLine, QuotationLineSupplierAllocation, Supplier

    result = _mixed_source_comparison(postgres_session_factory, tmp_path)
    service = QuotationService(postgres_session_factory, FixedTrialClock())
    original = service.confirm_offer(result.comparison_id)
    with postgres_session_factory() as session:
        supplier_id = session.scalar(
            select(Supplier.id).where(Supplier.code == "SUPPLIER_A")
        )

    revised = service.revise(original.version_id, quantity=2, supplier_id=supplier_id)

    with postgres_session_factory() as session:
        version = session.get(QuotationVersion, revised.version_id)
        line = session.scalar(
            select(QuotationLine).where(
                QuotationLine.quotation_version_id == revised.version_id
            )
        )
        allocations = session.scalars(
            select(QuotationLineSupplierAllocation).where(
                QuotationLineSupplierAllocation.quotation_line_id == line.id
            )
        ).all()
    assert version.selected_supplier_id == supplier_id
    assert line.supplier_observation_id == allocations[0].supplier_observation_id
    assert len(allocations) == 1
    assert allocations[0].quantity == 2


def test_sku_revision_reallocates_from_current_catalogue_and_inventory(
    postgres_session_factory, tmp_path
):
    from app.persistence.models import (
        CatalogueProduct,
        QuotationLine,
        QuotationLineSupplierAllocation,
    )
    from tests.fixtures.workbooks import catalogue_workbook, supplier_a_workbook

    result = _mixed_source_comparison(postgres_session_factory, tmp_path)
    service = QuotationService(postgres_session_factory, FixedTrialClock())
    original = service.confirm_offer(result.comparison_id)
    revised_sku = "TRIAL-REVISED-U7-32-512-P3"
    clock = FixedTrialClock()
    CatalogueImportService(
        postgres_session_factory, clock, CatalogueImporter()
    ).import_file(
        catalogue_workbook(tmp_path / "revised-catalogue.xlsx", sku=revised_sku)
    )
    SupplierImportService(
        postgres_session_factory, clock, default_registry()
    ).import_file(
        "SUPPLIER_A",
        supplier_a_workbook(
            tmp_path / "revised-supplier-a.xlsx",
            sku=revised_sku,
            cost=90,
            stock=3,
            metadata="revised-sku",
        ),
    )

    revised = service.revise(original.version_id, sku=revised_sku, quantity=3)

    with postgres_session_factory() as session:
        version = session.get(QuotationVersion, revised.version_id)
        line = session.scalar(
            select(QuotationLine).where(
                QuotationLine.quotation_version_id == revised.version_id
            )
        )
        allocation = session.scalar(
            select(QuotationLineSupplierAllocation).where(
                QuotationLineSupplierAllocation.quotation_line_id == line.id
            )
        )
        current_product = session.scalar(
            select(CatalogueProduct).where(
                CatalogueProduct.sku_normalized == revised_sku
            )
        )
    assert version.selected_sku == revised_sku
    assert line.catalogue_product_id == current_product.id
    assert line.quantity == 3
    assert allocation.quantity == 3
    assert allocation.unit_cost_thb == 90
    assert version.unit_selling_price == 99
    assert version.line_total == 297


def test_snapshot_change_blocks_confirmation_but_keeps_archived_allocations(
    postgres_session_factory, tmp_path
):
    import pytest

    from app.persistence.models import QuotationLine, QuotationLineSupplierAllocation
    from tests.fixtures.workbooks import supplier_a_workbook

    result = _mixed_source_comparison(postgres_session_factory, tmp_path)
    service = QuotationService(postgres_session_factory, FixedTrialClock())
    quote = service.confirm_offer(result.comparison_id)
    with postgres_session_factory() as session:
        line = session.scalar(
            select(QuotationLine).where(
                QuotationLine.quotation_version_id == quote.version_id
            )
        )
        before = session.scalars(
            select(QuotationLineSupplierAllocation).where(
                QuotationLineSupplierAllocation.quotation_line_id == line.id
            )
        ).all()
    SupplierImportService(
        postgres_session_factory, FixedTrialClock(), default_registry()
    ).import_file(
        "SUPPLIER_A",
        supplier_a_workbook(
            tmp_path / "supplier-a-new.xlsx", cost=101, stock=2, metadata="changed"
        ),
    )
    with pytest.raises(ValueError, match="refresh"):
        service.confirm_offer(result.comparison_id)
    with postgres_session_factory() as session:
        after = session.scalars(
            select(QuotationLineSupplierAllocation).where(
                QuotationLineSupplierAllocation.quotation_line_id == line.id
            )
        ).all()
    assert [(row.supplier_observation_id, row.quantity) for row in after] == [
        (row.supplier_observation_id, row.quantity) for row in before
    ]
