import pytest
from openpyxl import load_workbook
from sqlalchemy import select

from app.clock import FixedTrialClock
from app.domain.schemas import RequirementSet
from app.importers.catalogue import CatalogueImporter
from app.importers.registry import default_registry
from app.persistence.models import Comparison, QuotationLine, QuotationVersion, SupplierObservation
from app.services.decisions import EnquiryDecisionService
from app.services.imports import CatalogueImportService, SupplierImportService
from app.services.quotations import QuotationService
from app.services.supplier_options import choose_product, comparison_options
from app.telegram.fake import FakeTelegramGateway
from tests.fixtures.workbooks import catalogue_workbook, supplier_a_workbook
from tests.integration.test_enquiry_batch import BatchParser
from tests.integration.test_telegram_workflow import _service, _callback


def test_telegram_product_pages_cover_all_options_without_duplicate_messages(postgres_session_factory, tmp_path):
    factory, clock = postgres_session_factory, FixedTrialClock()
    catalogue = catalogue_workbook(tmp_path / "catalogue.xlsx")
    supplier = supplier_a_workbook(tmp_path / "supplier.xlsx", stock=8)
    for path in (catalogue, supplier):
        book = load_workbook(path)
        values = [cell.value for cell in book.active[7]]
        for index in range(6):
            row = values.copy()
            row[0] = f"ALTERNATIVE-{index}"
            if path == catalogue:
                row[2] = f"Alternative {index}"
            book.active.append(row)
        book.save(path)
    CatalogueImportService(factory, clock, CatalogueImporter()).import_file(catalogue)
    SupplierImportService(factory, clock, default_registry()).import_file("SUPPLIER_A", supplier)
    decisions = EnquiryDecisionService(factory, clock, parser=BatchParser([
        RequirementSet(request_type="SPECIFICATION", quantity=2, category="Notebook")]))
    result = decisions.process_enquiry({"request_id": "PAGED-PRODUCTS", "body": "two notebooks"})
    gateway = FakeTelegramGateway()
    workflow = _service(factory, gateway, tmp_path / "quotes")
    workflow.deliver_enquiry_results([result])
    def choices():
        return [button[1] for message in gateway.messages for row in (message[2] or []) for button in row
                if button[1].startswith("p:")]
    assert len(choices()) == 0 and len(gateway.messages) == 1
    workflow.handle_update(_callback(8200, f"o:{result.comparison_id}:0"))
    assert len(choices()) == 5 and len(gateway.messages) == 2
    assert workflow._notification_exists(f"product-options-next:{result.comparison_id}:5")
    assert not workflow._notification_exists(f"product-options-next:{result.comparison_id}:10")
    workflow.handle_update(_callback(8201, f"o:{result.comparison_id}:5"))
    assert len(choices()) == len(set(choices())) == 7
    count = len(gateway.messages)
    workflow.handle_update(_callback(8202, f"o:{result.comparison_id}:5"))
    assert len(gateway.messages) == count
    with factory.begin() as session:
        observation = session.scalar(select(SupplierObservation).order_by(SupplierObservation.id))
        observation.stock_qty = 1
    decisions.reevaluate(result.enquiry_id, revision="page-stale-check")
    with pytest.raises(ValueError, match="callback is stale"):
        workflow._send_product_options(result.comparison_id, offset=5)
    assert len(gateway.messages) == count


@pytest.mark.parametrize("item_count", [1, 2])
def test_telegram_selects_alternative_product_and_preserves_original_prices(postgres_session_factory, tmp_path, item_count):
    factory, clock = postgres_session_factory, FixedTrialClock()
    catalogue = catalogue_workbook(tmp_path / "catalogue.xlsx")
    supplier = supplier_a_workbook(tmp_path / "supplier.xlsx", stock=8)
    for path in (catalogue, supplier):
        book = load_workbook(path)
        sheet = book.active
        values = [cell.value for cell in sheet[7]]
        values[0] = "SECOND-MODEL"
        if path == catalogue:
            values[2] = "Second model"
        else:
            values[1], values[2] = "Second model", 29000
        sheet.append(values)
        book.save(path)
    CatalogueImportService(factory, clock, CatalogueImporter()).import_file(catalogue)
    SupplierImportService(factory, clock, default_registry()).import_file("SUPPLIER_A", supplier)
    decisions = EnquiryDecisionService(factory, clock, parser=BatchParser([
        RequirementSet(request_type="SPECIFICATION", quantity=2, category="Notebook")] * item_count))
    results = decisions.process_enquiries({"request_id": "MULTIPLE-PRODUCTS", "body": "two notebooks"})
    result = results[0]
    with factory() as session:
        options = comparison_options(session, result.comparison_id)
    assert len(options) == 2
    alternative = next(row for row in options if row["sku"] == "SECOND-MODEL")
    assert not alternative["selected"]
    candidate_id = alternative["allocations"][0]["candidate_id"]
    observation_id = alternative["allocations"][0]["supplier_observation_id"]
    with factory.begin() as session:
        observation = session.get(SupplierObservation, observation_id)
        stock = observation.stock_qty
        observation.stock_qty = 0
    with pytest.raises(ValueError, match="Product option changed"):
        choose_product(factory, clock, candidate_id)
    with factory.begin() as session:
        assert session.get(Comparison, result.comparison_id).selected_candidate_id != candidate_id
        session.get(SupplierObservation, observation_id).stock_qty = stock
    gateway = FakeTelegramGateway()
    workflow = _service(factory, gateway, tmp_path / "quotes")
    workflow.deliver_enquiry_results(results)
    workflow.handle_update(_callback(8100, f"o:{result.comparison_id}:0"))
    assert workflow._notification_exists(f"product-option:{candidate_id}")
    workflow.handle_update(_callback(8101, f"p:{candidate_id}:u"))
    if item_count == 2:
        workflow.handle_update(_callback(8102, f"c:{results[1].comparison_id}:u"))
        workflow.handle_update(_callback(8103, f"b:{result.comparison_id}:u"))
    with factory() as session:
        assert session.get(Comparison, result.comparison_id).selected_candidate_id == candidate_id
        line = session.scalar(select(QuotationLine).where(QuotationLine.enquiry_item_id == result.enquiry_item_id))
        assert line is not None and line.sku == "SECOND-MODEL"
        assert line.unit_selling_price == alternative["unit_selling_price"]
        version = session.scalar(select(QuotationVersion))
        assert version.status == "PENDING_APPROVAL"
    assert gateway.documents
    assert any(button[1].endswith(":a") for photo in gateway.photos for row in (photo[3] or []) for button in row)
    restored = decisions.process_enquiries({"request_id": "MULTIPLE-PRODUCTS", "body": "two notebooks"})
    assert restored[0].sku_normalized == "SECOND-MODEL"
    assert restored[0].line_total == alternative["line_total"]
    assert choose_product(factory, clock, candidate_id) == result.comparison_id
    original = next(row for row in options if row["selected"])["allocations"][0]["candidate_id"]
    with pytest.raises(ValueError, match="quotation already exists"):
        choose_product(factory, clock, original)
    with pytest.raises(ValueError, match="selection changed"):
        QuotationService(factory, clock).confirm_offer(result.comparison_id, expected_candidate_id=original)
