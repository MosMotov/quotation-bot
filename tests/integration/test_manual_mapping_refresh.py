from datetime import datetime

from fastapi.testclient import TestClient
from openpyxl import load_workbook
import pytest
from sqlalchemy import func, select

from app.clock import FixedTrialClock
from app.domain.schemas import RequirementSet
from app.importers.catalogue import CatalogueImporter
from app.importers.registry import default_registry
from app.main import create_app
from app.persistence.models import CatalogueKnowledgeLink, CatalogueProduct, SupplierObservation, SupplierProduct, WorkflowEvent
from app.services.decisions import EnquiryDecisionService
from app.services.imports import CatalogueImportService, SupplierImportService
from app.services.product_identity import mapping_review_token, review_supplier_mapping, synchronize_identities
from app.services.quotations import QuotationService
from tests.fixtures.workbooks import catalogue_workbook, supplier_a_workbook
from tests.integration.test_enquiry_batch import BatchParser


@pytest.mark.parametrize("description,changed", [
    ("Notebook TH standalone", False),
    ("  NOTEBOOK  TH standalone  ", False),
    ("Notebook US standalone", True),
    ("Notebook TH bundled with printer", True),
    ("Different notebook model", True),
])
def test_manual_mapping_checks_new_identity_without_invalidating_price_updates(
    postgres_session_factory, tmp_path, description, changed
):
    factory, clock = postgres_session_factory, FixedTrialClock()
    CatalogueImportService(factory, clock, CatalogueImporter()).import_file(catalogue_workbook(tmp_path / "catalogue.xlsx"))
    imports = SupplierImportService(factory, clock, default_registry())

    def upload(name, detail, day, cost):
        path = supplier_a_workbook(tmp_path / name, sku="SHOP-ALIAS", cost=cost, stock=5,
            source_timestamp=datetime(2026, 9, day, 9))
        book = load_workbook(path)
        book.active.cell(7, 2, detail)
        book.save(path)
        imports.import_file("SUPPLIER_A", path)

    upload("first.xlsx", "Notebook TH standalone", 17, 28000)
    with factory() as session:
        product = session.scalar(select(CatalogueProduct))
        stable_id = session.get(CatalogueKnowledgeLink, product.id).product_id
        mapping = session.scalar(select(SupplierProduct))
        mapping_id, original_id, token = mapping.id, mapping.latest_observation_id, mapping_review_token(mapping)
        original = session.get(SupplierObservation, original_id)
        fingerprint = original.observation_hash
    review_supplier_mapping(factory, clock, mapping_id, stable_id, actor="test",
        note="Verified exact configuration from supplier", expected_observation_id=original_id, expected_mapping_token=token)
    service = EnquiryDecisionService(factory, clock, parser=BatchParser([
        RequirementSet(request_type="EXACT_SKU", exact_sku="SHOP-ALIAS", quantity=2)]))
    before = service.process_enquiry({"request_id": "BEFORE-REFRESH", "body": "two units"})
    assert before.status == "OFFER_SELECTED"
    upload("second.xlsx", description, 18, 29000)
    with factory.begin() as session:
        mapping = session.get(SupplierProduct, mapping_id)
        assert mapping.mapping_basis == "manual"
        assert mapping.mapping_status == ("CONFLICT" if changed else "MATCHED")
        assert mapping.product_id == (None if changed else stable_id)
        assert mapping.latest_observation_id != original_id
        original = session.get(SupplierObservation, original_id)
        assert (original.observation_hash, original.description_raw, original.unit_cost_thb) == (
            fingerprint, "Notebook TH standalone", 28000)
        if changed:
            assert mapping.mapping_evidence["reviewed_product_id"] == stable_id
            assert mapping.mapping_evidence["observation_id"] == original_id
            assert mapping.mapping_evidence["review_invalidated"] is True
        events_before = session.scalar(select(func.count()).select_from(WorkflowEvent).where(
            WorkflowEvent.event_type == "IDENTITY_SYNCHRONIZED"))
        synchronize_identities(session, clock.now())
        assert session.scalar(select(func.count()).select_from(WorkflowEvent).where(
            WorkflowEvent.event_type == "IDENTITY_SYNCHRONIZED")) == events_before
    after = service.process_enquiry({"request_id": "AFTER-REFRESH", "body": "two units"})
    assert after.status == ("NO_VALID_OFFER" if changed else "OFFER_SELECTED")
    if changed:
        with pytest.raises(ValueError, match="eligible"):
            QuotationService(factory, clock).confirm_offer(before.comparison_id)
        page = TestClient(create_app(factory, clock)).get(f"/supplier-mappings/{mapping_id}")
        assert "การยืนยันเดิมใช้กับรายการล่าสุดไม่ได้" in page.text
        assert "Notebook TH standalone" in page.text
    else:
        assert after.allocations[0].unit_cost_thb == 29000
