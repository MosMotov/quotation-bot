from unittest.mock import Mock

from sqlalchemy import select

from app.clock import FixedTrialClock
from app.domain.schemas import RequirementSet
from app.importers.catalogue import CatalogueImporter
from app.importers.registry import default_registry
from app.jobs.reevaluate_enquiry import ReevaluateEnquiryJobHandler
from app.persistence.models import (CatalogueProduct, CatalogueKnowledgeLink, ComparisonCandidate,
    EnquiryRequirement, Job, SupplierProduct)
from app.services.decisions import EnquiryDecisionService
from app.services.enquiry_report import EnquiryReportService
from app.services.imports import CatalogueImportService, SupplierImportService
from app.services.jobs import DurableJobQueue
from app.services.product_identity import review_supplier_mapping, mapping_review_token
from app.services.quotations import QuotationService
from tests.fixtures.workbooks import catalogue_workbook, supplier_a_workbook, supplier_b_workbook
from tests.integration.test_enquiry_batch import BatchParser


def test_unmapped_supplier_rows_remain_visible_and_mapping_resumes_enquiries(postgres_session_factory, tmp_path):
    factory, clock = postgres_session_factory, FixedTrialClock()
    CatalogueImportService(factory, clock, CatalogueImporter()).import_file(catalogue_workbook(tmp_path / "catalogue.xlsx"))
    imports = SupplierImportService(factory, clock, default_registry())
    imports.import_file("SUPPLIER_A", supplier_a_workbook(tmp_path / "a.xlsx", sku="NEW-SUPPLIER-CODE", stock=5))
    imports.import_file("SUPPLIER_B", supplier_b_workbook(tmp_path / "b.xlsx", stock=0))
    queue = DurableJobQueue(factory, clock)
    results = []
    for category in ("Notebook", "Printer"):
        decision = EnquiryDecisionService(factory, clock, parser=BatchParser([
            RequirementSet(request_type="SPECIFICATION", category=category, quantity=2)]), research_queue=queue)
        result = decision.process_enquiry({"request_id": category, "body": category})
        assert result.status == "NO_VALID_OFFER"
        results.append(result)
        with factory() as session:
            candidate = session.scalar(select(ComparisonCandidate).where(
                ComparisonCandidate.comparison_id == result.comparison_id, ComparisonCandidate.sku_normalized == "NEW-SUPPLIER-CODE"))
            assert candidate is not None and candidate.catalogue_product_id is None and not candidate.is_eligible
            assert "UNKNOWN_SKU" in candidate.rejection_codes_json
            assert candidate.validation_details_json["knowledge_research"]["status"] == "IDENTITY_REVIEW_REQUIRED"
            record = session.scalar(select(EnquiryRequirement).where(EnquiryRequirement.enquiry_item_id == result.enquiry_item_id))
            assert record.raw_extraction_json["unmapped_supplier_count"] == 1
    exact_service = EnquiryDecisionService(factory, clock, parser=BatchParser([
        RequirementSet(request_type="EXACT_SKU", exact_sku="NEW-SUPPLIER-CODE", quantity=2)]), research_queue=queue)
    exact = exact_service.process_enquiry({"request_id": "Exact", "body": "NEW-SUPPLIER-CODE"})
    results.append(exact)
    assert exact.status == "NO_VALID_OFFER"
    with factory() as session:
        assert session.scalar(select(ComparisonCandidate.id).where(ComparisonCandidate.comparison_id == exact.comparison_id))
    external = Mock()
    external.search.return_value = {"status": "NOT_FOUND", "offers": []}
    parts, _ = EnquiryReportService(factory, clock, external).build([results[0]])
    assert "ยังยืนยันรุ่นไม่ได้" in "\n".join(parts)
    assert "/supplier-mappings" in "\n".join(parts)
    with factory() as session:
        mapping = session.scalar(select(SupplierProduct).where(SupplierProduct.sku_normalized == "NEW-SUPPLIER-CODE"))
        product = session.scalar(select(CatalogueProduct))
        stable_id = session.get(CatalogueKnowledgeLink, product.id).product_id
    review_supplier_mapping(factory, clock, mapping.id, stable_id, actor="test", note="Verified exact model",
        expected_observation_id=mapping.latest_observation_id, expected_mapping_token=mapping_review_token(mapping))
    with factory() as session:
        resumes = session.scalars(select(Job).where(Job.job_type == "REEVALUATE_ENQUIRY")).all()
        assert {row.entity_id for row in resumes} == {row.enquiry_id for row in results}
    handler = ReevaluateEnquiryJobHandler(factory, clock, queue)
    for job in resumes:
        handler(job.payload_json)
    service = EnquiryDecisionService(factory, clock)
    notebook = service.process_enquiry({"request_id": "Notebook"})
    assert notebook.status == "OFFER_SELECTED"
    assert service.process_enquiry({"request_id": "Exact"}).status == "OFFER_SELECTED"
    assert QuotationService(factory, clock).confirm_offer(notebook.comparison_id).version_id > 0
    printer = service.process_enquiry({"request_id": "Printer"})
    assert printer.status == "NO_VALID_OFFER"
    with factory() as session:
        candidates = session.scalars(select(ComparisonCandidate).where(
            ComparisonCandidate.comparison_id == printer.comparison_id)).all()
        assert all(not candidate.is_eligible for candidate in candidates)
