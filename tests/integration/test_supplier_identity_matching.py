import pytest
from bs4 import BeautifulSoup
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.clock import FixedTrialClock
from app.domain.schemas import RequirementSet
from app.importers.catalogue import CatalogueImporter
from app.importers.registry import default_registry
from app.persistence.models import (CatalogueProduct, CatalogueKnowledgeLink, SupplierProduct,
    SupplierObservation, ComparisonCandidate, WorkflowEvent)
from app.services.decisions import EnquiryDecisionService
from app.services.imports import CatalogueImportService, SupplierImportService
from app.services.product_identity import review_supplier_mapping, mapping_review_token
from app.services.quotations import QuotationService
from app.main import create_app
from tests.fixtures.workbooks import catalogue_workbook, supplier_a_workbook, supplier_b_workbook
from tests.integration.test_enquiry_batch import BatchParser


def test_supplier_aliases_combine_stock_and_quote_without_rewriting_sources(postgres_session_factory, tmp_path):
    factory, clock = postgres_session_factory, FixedTrialClock()
    CatalogueImportService(factory, clock, CatalogueImporter()).import_file(catalogue_workbook(tmp_path / "catalogue.xlsx"))
    imports = SupplierImportService(factory, clock, default_registry())
    imports.import_file("SUPPLIER_A", supplier_a_workbook(tmp_path / "a.xlsx", sku="SHOP-A-001", stock=1))
    imports.import_file("SUPPLIER_B", supplier_b_workbook(tmp_path / "b.xlsx", stock=1))
    with factory() as session:
        product = session.scalar(select(CatalogueProduct))
        stable_id = session.get(CatalogueKnowledgeLink, product.id).product_id
        mapping = session.scalar(select(SupplierProduct).where(SupplierProduct.sku_normalized == "SHOP-A-001"))
        mapping_id, observation_id = mapping.id, mapping.latest_observation_id
        assert mapping.mapping_status == "PENDING"
    client = TestClient(create_app(factory, clock))
    assert "SHOP-A-001" in client.get("/supplier-mappings").text
    page = client.get(f"/supplier-mappings/{mapping_id}?q=AT14").text
    assert "AT14" in page
    token = BeautifulSoup(page, "html.parser").select_one('input[name="mapping_token"]')["value"]
    response = client.post(f"/supplier-mappings/{mapping_id}/review", data={"product_id": stable_id,
        "observation_id": observation_id, "mapping_token": token, "note": "Verified manufacturer model"}, follow_redirects=False)
    assert response.status_code == 303
    stale = client.post(f"/supplier-mappings/{mapping_id}/review", data={"product_id": 0,
        "observation_id": observation_id, "mapping_token": token, "note": "Another reviewer"}, follow_redirects=False)
    assert stale.status_code == 409 and "mapping changed" in stale.text
    assert "SHOP-A-001" not in client.get("/supplier-mappings").text
    req = RequirementSet(request_type="EXACT_SKU", exact_sku="SHOP-A-001", quantity=2)
    service = EnquiryDecisionService(factory, clock, parser=BatchParser([req]))
    result = service.process_enquiry({"request_id": "CROSS-SKU", "body": "two units"})
    assert result.status == "OFFER_SELECTED" and len(result.allocations) == 2
    assert {row.sku_normalized for row in result.allocations} == {"SHOP-A-001", product.sku_normalized}
    with factory() as session:
        assert session.get(SupplierObservation, observation_id).sku_normalized == "SHOP-A-001"
        candidates = session.scalars(select(ComparisonCandidate).where(ComparisonCandidate.comparison_id == result.comparison_id)).all()
        assert {row.catalogue_product_id for row in candidates} == {product.id}
        assert session.scalar(select(WorkflowEvent.id).where(WorkflowEvent.event_type == "IDENTITY_REVIEWED"))
    draft = QuotationService(factory, clock).confirm_offer(result.comparison_id)
    assert draft.version_id > 0
    pending = service.process_enquiry({"request_id": "CROSS-SKU-PENDING", "body": "two units"})
    with factory() as session:
        token = mapping_review_token(session.get(SupplierProduct, mapping_id))
    review_supplier_mapping(factory, clock, mapping_id, None, actor="operator", note="Identity needs correction",
                            expected_observation_id=observation_id, expected_mapping_token=token)
    with pytest.raises(ValueError, match="mapping changed"):
        review_supplier_mapping(factory, clock, mapping_id, None, actor="operator", note="Identity needs correction",
                                expected_observation_id=observation_id, expected_mapping_token=token)
    with pytest.raises(ValueError, match="eligible"):
        QuotationService(factory, clock).confirm_offer(pending.comparison_id)
    with pytest.raises(ValueError, match="evidence changed"):
        review_supplier_mapping(factory, clock, mapping_id, stable_id, actor="operator", note="stale review",
                                expected_observation_id=observation_id + 1, expected_mapping_token=token)
