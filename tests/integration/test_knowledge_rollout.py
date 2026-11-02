import pytest
from unittest.mock import Mock
from sqlalchemy import select

from app.clock import FixedTrialClock
from app.config import get_settings
from app.domain.schemas import RequirementSet
from app.persistence.models import (CatalogueProduct, CatalogueKnowledgeLink, ComparisonCandidate,
    KnowledgeProduct, EnquiryRequirement, ProductDocumentSection, SupplierProduct, WorkflowEvent)
from app.services.decisions import EnquiryDecisionService
from app.services.jobs import DurableJobQueue
from app.services.product_knowledge import ProductKnowledgeService
from app.services.quotations import QuotationService
from app.services.research_queue import enqueue_product
from tests.integration.test_enquiry_batch import BatchParser
from tests.integration.test_quotations import _selected_comparison


def test_category_shadow_and_rollback_preserve_evidence(postgres_session_factory, tmp_path, monkeypatch):
    factory, clock = postgres_session_factory, FixedTrialClock()
    comparison_id = _selected_comparison(factory)
    with factory.begin() as session:
        candidate = session.scalar(select(ComparisonCandidate).where(
            ComparisonCandidate.comparison_id == comparison_id, ComparisonCandidate.is_selected.is_(True)))
        product = session.get(CatalogueProduct, candidate.catalogue_product_id)
        product.category, product.attributes_json = "Printer", {}
        identity_id = session.get(CatalogueKnowledgeLink, product.id).product_id
        session.get(KnowledgeProduct, identity_id).category = "Printer"
        sku = product.sku_normalized
    knowledge = ProductKnowledgeService(factory, clock, tmp_path)
    quote = "Recommended monthly volume: 5000 pages/month per device"
    version_id = knowledge.store_document("https://example.com/rollout", quote.encode(), "text/html",
        [{"text": sku + " " + quote}])
    with factory() as session:
        section_id = session.scalar(select(ProductDocumentSection.id).where(ProductDocumentSection.document_version_id == version_id))
    assertion_id = knowledge.propose(identity_id, section_id, "recommended_monthly_volume", 5000,
        unit="pages/month/device", quote=quote, identity_quote=sku, applicability={}, extractor="test")
    knowledge.review(assertion_id, accepted=True, actor="test", note="Verified fixture")
    service = EnquiryDecisionService(factory, clock, parser=BatchParser([
        RequirementSet(request_type="SPECIFICATION", category="Printer", quantity=2,
            extra_constraints={"monthly_print_volume": 3000})]), research_queue=DurableJobQueue(factory, clock))
    def configure(mode, categories=""):
        monkeypatch.setenv("SUPPLIER_KNOWLEDGE_MODE", mode)
        monkeypatch.setenv("SUPPLIER_KNOWLEDGE_CATEGORIES", categories)
        get_settings.cache_clear()
    try:
        configure("shadow", "Printer")
        shadow = service.process_enquiry({"request_id": "SHADOW", "body": "printer"})
        assert shadow.status == "NO_VALID_OFFER"
        with factory() as session:
            record = session.scalar(select(EnquiryRequirement).where(EnquiryRequirement.enquiry_item_id == shadow.enquiry_item_id))
            report = record.raw_extraction_json["supplier_knowledge_rollout"]
            assert report["changed"] and report["baseline"]["status"] == "NO_VALID_OFFER"
            assert report["enhanced"]["status"] == "OFFER_SELECTED"
            assert session.scalar(select(WorkflowEvent.id).where(WorkflowEvent.event_type == "SUPPLIER_KNOWLEDGE_SHADOW"))
            assert not record.raw_extraction_json["supplier_knowledge_research"]["job_ids"]
            assert enqueue_product(session, DurableJobQueue(factory, clock), session.get(KnowledgeProduct, identity_id)) is not None
        configure("active", "Notebook")
        assert service.process_enquiry({"request_id": "OUTSIDE-CATEGORY", "body": "printer"}).status == "NO_VALID_OFFER"
        configure("active", "Printer")
        active = service.process_enquiry({"request_id": "ACTIVE", "body": "printer"})
        assert active.status == "OFFER_SELECTED"
        configure("off")
        with factory() as session:
            assert enqueue_product(session, DurableJobQueue(factory, clock), session.get(KnowledgeProduct, identity_id)) is None
        from app.jobs.product_research import ProductResearchJobs
        from app.services.jobs import DomainJobError
        discovery, capture = Mock(), Mock()
        research = ProductResearchJobs(factory, clock, DurableJobQueue(factory, clock), discovery, capture, Mock())
        with pytest.raises(DomainJobError, match="disabled"):
            research.discover({"product_id": identity_id})
        with pytest.raises(DomainJobError, match="disabled"):
            research.analyse({"product_id": identity_id})
        discovery.search.assert_not_called()
        capture.capture_document.assert_not_called()
        with pytest.raises(ValueError, match="no longer eligible"):
            QuotationService(factory, clock).confirm_offer(active.comparison_id)
        assert service.process_enquiry({"request_id": "OFF", "body": "printer"}).status == "NO_VALID_OFFER"
        with factory() as session:
            assert knowledge.facts(session, identity_id)["recommended_monthly_volume"]["value"] == 5000
        configure("active", "Printer")
        assert service.process_enquiry({"request_id": "RESTORED", "body": "printer"}).status == "OFFER_SELECTED"
        with factory.begin() as session:
            for mapping in session.scalars(select(SupplierProduct).where(SupplierProduct.product_id == identity_id)):
                mapping.product_id, mapping.mapping_basis, mapping.mapping_status = None, "manual", "PENDING"
        configure("off")
        exact = EnquiryDecisionService(factory, clock, parser=BatchParser([
            RequirementSet(request_type="EXACT_SKU", exact_sku=sku, quantity=1)]))
        assert exact.process_enquiry({"request_id": "OFF-REVIEW-VETO", "body": sku}).status == "NO_VALID_OFFER"
    finally:
        get_settings.cache_clear()
