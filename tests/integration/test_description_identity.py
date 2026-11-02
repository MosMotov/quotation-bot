from openpyxl import load_workbook
import pytest
from sqlalchemy import event, func, select
from fastapi.testclient import TestClient

from app.clock import FixedTrialClock
from app.domain.schemas import RequirementSet
from app.importers.catalogue import CatalogueImporter
from app.importers.registry import default_registry
from app.persistence.models import SupplierObservation, SupplierProduct, WorkflowEvent
from app.main import create_app
from app.services.decisions import EnquiryDecisionService
from app.services.imports import CatalogueImportService, SupplierImportService
from app.services.product_identity import synchronize_identities, mapping_review_token, review_supplier_mapping
from tests.fixtures.workbooks import catalogue_workbook, supplier_a_workbook
from tests.integration.test_enquiry_batch import BatchParser


def test_identity_backfill_batches_identifier_reads(postgres_session_factory, tmp_path):
    factory, clock = postgres_session_factory, FixedTrialClock()
    catalogue = catalogue_workbook(tmp_path / "catalogue.xlsx")
    book = load_workbook(catalogue)
    original = [cell.value for cell in book.active[7]]
    for index in range(60):
        row = original.copy()
        row[0] = f"ADDITIONAL-{index}"
        book.active.append(row)
    book.save(catalogue)
    CatalogueImportService(factory, clock, CatalogueImporter()).import_file(catalogue)
    engine = factory.kw["bind"]
    reads = []
    def record(connection, cursor, statement, parameters, context, executemany):
        if statement.lstrip().upper().startswith("SELECT"):
            reads.append(statement)
    event.listen(engine, "before_cursor_execute", record)
    try:
        with factory.begin() as session:
            counts = synchronize_identities(session, clock.now())
    finally:
        event.remove(engine, "before_cursor_execute", record)
    assert counts["catalogue_rows"] >= 61
    assert len(reads) < 20, "Identity synchronization must not query identifiers once per catalogue row"


def test_free_description_suggestions_require_review_before_stock_is_usable(postgres_session_factory, tmp_path):
    factory, clock = postgres_session_factory, FixedTrialClock()
    catalogue = catalogue_workbook(tmp_path / "catalogue.xlsx")
    CatalogueImportService(factory, clock, CatalogueImporter()).import_file(catalogue)
    supplier = supplier_a_workbook(tmp_path / "supplier.xlsx", sku="SHOP-FREE-TEXT", stock=5)
    book = load_workbook(supplier)
    book.active.cell(7, 2, "Trial AT14 Pro notebook with installation service")
    book.save(supplier)
    SupplierImportService(factory, clock, default_registry()).import_file("SUPPLIER_A", supplier)
    with factory() as session:
        mapping = session.scalar(select(SupplierProduct))
        assert mapping.mapping_status == "PENDING" and mapping.product_id is None
        assert mapping.mapping_evidence["candidate_product_ids"] == []
        suggestions = mapping.mapping_evidence["suggested_product_ids"]
        assert len(suggestions) == 1
        mapping_id, observation_id, token = mapping.id, mapping.latest_observation_id, mapping_review_token(mapping)
    page = TestClient(create_app(factory, clock)).get(f"/supplier-mappings/{mapping_id}")
    assert page.status_code == 200 and "ยังไม่ถือเป็นการยืนยันรุ่น" in page.text
    service = EnquiryDecisionService(factory, clock, parser=BatchParser([
        RequirementSet(request_type="SPECIFICATION", category="Notebook", quantity=2)]))
    before = service.process_enquiry({"request_id": "FREE-DESCRIPTION-BEFORE", "body": "two notebooks"})
    assert before.status == "NO_VALID_OFFER"
    review_supplier_mapping(factory, clock, mapping_id, suggestions[0], actor="test-operator",
        note="Confirmed notebook configuration and included installation with supplier",
        expected_observation_id=observation_id, expected_mapping_token=token)
    after = service.process_enquiry({"request_id": "FREE-DESCRIPTION-AFTER", "body": "two notebooks"})
    assert after.status == "OFFER_SELECTED"
    assert after.allocations[0].sku_normalized == "SHOP-FREE-TEXT"
    with factory.begin() as session:
        observation = session.get(SupplierObservation, observation_id)
        assert observation.unit_cost_thb == 28000 and observation.stock_qty == 5
        synchronize_identities(session, clock.now())
        mapping = session.get(SupplierProduct, mapping_id)
        assert mapping.product_id == suggestions[0] and mapping.mapping_basis == "manual"


@pytest.mark.parametrize("ambiguous", [False, True, "contradiction"])
def test_supplier_description_identity_preserves_source_and_ambiguity(postgres_session_factory, tmp_path, ambiguous):
    factory, clock = postgres_session_factory, FixedTrialClock()
    catalogue = catalogue_workbook(tmp_path / "catalogue.xlsx", extra_columns={"Manufacturer part number": "AT14-TH"})
    if ambiguous:
        book = load_workbook(catalogue)
        values = [cell.value for cell in book.active[7]]
        values[0], values[2] = "OTHER-CONFIGURATION", "AT14 Pro"
        if ambiguous == "contradiction":
            values[0], values[-1] = "SHOP-ONLY-CODE", "DIFFERENT-MPN"
        book.active.append(values)
        book.save(catalogue)
    CatalogueImportService(factory, clock, CatalogueImporter()).import_file(catalogue)
    supplier = supplier_a_workbook(tmp_path / "supplier.xlsx", sku="SHOP-ONLY-CODE", stock=5)
    book = load_workbook(supplier)
    book.active.cell(7, 2, "Trial AT14-TH")
    book.save(supplier)
    SupplierImportService(factory, clock, default_registry()).import_file("SUPPLIER_A", supplier)
    with factory.begin() as session:
        mapping = session.scalar(select(SupplierProduct).where(SupplierProduct.sku_normalized == "SHOP-ONLY-CODE"))
        assert mapping.mapping_basis == ("exact_identifier" if ambiguous == "contradiction" else "exact_brand_mpn_description")
        assert mapping.mapping_status == ("CONFLICT" if ambiguous else "MATCHED")
        assert len(mapping.mapping_evidence["description_product_ids"]) == (2 if ambiguous is True else 1)
        assert len(mapping.mapping_evidence["candidate_product_ids"]) == (2 if ambiguous else 1)
        assert mapping.mapping_evidence["description_quote"] == "Trial AT14-TH"
        observation = session.get(SupplierObservation, mapping.latest_observation_id)
        assert observation.sku_normalized == "SHOP-ONLY-CODE" and observation.unit_cost_thb == 28000
        assert observation.description_raw == "Trial AT14-TH"
        audit_count = session.scalar(select(func.count()).select_from(WorkflowEvent).where(
            WorkflowEvent.event_type == "IDENTITY_SYNCHRONIZED"))
        assert audit_count > 0
        first = synchronize_identities(session, clock.now())
        assert synchronize_identities(session, clock.now()) == first
        assert session.scalar(select(func.count()).select_from(WorkflowEvent).where(
            WorkflowEvent.event_type == "IDENTITY_SYNCHRONIZED")) == audit_count
        mapping_id = mapping.id
    page = TestClient(create_app(factory, clock)).get(f"/supplier-mappings/{mapping_id}")
    assert page.status_code == 200 and "AT14-TH" in page.text
    service = EnquiryDecisionService(factory, clock, parser=BatchParser([
        RequirementSet(request_type="SPECIFICATION", category="Notebook", quantity=2)]))
    result = service.process_enquiry({"request_id": "DESCRIPTION-MATCH", "body": "two notebooks"})
    assert result.status == ("NO_VALID_OFFER" if ambiguous else "OFFER_SELECTED")
    if not ambiguous:
        assert result.allocations[0].sku_normalized == "SHOP-ONLY-CODE"
    with factory.begin() as session:
        mapping = session.scalar(select(SupplierProduct))
        mapping.mapping_basis, mapping.mapping_status, mapping.product_id = "manual", "PENDING", None
        synchronize_identities(session, clock.now())
        assert mapping.mapping_basis == "manual" and mapping.product_id is None
