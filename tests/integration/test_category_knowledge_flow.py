import pytest
from sqlalchemy import select

from app.clock import FixedTrialClock
from app.config import get_settings
from app.domain.schemas import RequirementSet
from app.persistence.models import (CatalogueKnowledgeLink, CatalogueProduct, ComparisonCandidate,
    KnowledgeProduct, ProductDocumentSection, Job)
from app.services.decisions import EnquiryDecisionService
from app.services.jobs import DurableJobQueue
from app.services.product_knowledge import ProductKnowledgeService
from app.services.quotations import QuotationService
from tests.integration.test_enquiry_batch import BatchParser
from tests.integration.test_quotations import _selected_comparison


@pytest.mark.parametrize("product_type", ["Mouse", "Mouse pad"])
def test_accessory_is_researched_before_category_is_decided(postgres_session_factory, tmp_path, monkeypatch, product_type):
    factory, clock = postgres_session_factory, FixedTrialClock()
    comparison_id = _selected_comparison(factory)
    with factory.begin() as session:
        candidate = session.scalar(select(ComparisonCandidate).where(
            ComparisonCandidate.comparison_id == comparison_id, ComparisonCandidate.is_selected.is_(True)))
        product = session.get(CatalogueProduct, candidate.catalogue_product_id)
        product.category, product.attributes_json = "Accessory", {}
        product_id, sku = product.id, product.sku_normalized
        identity = session.get(CatalogueKnowledgeLink, product_id).product_id
        session.get(KnowledgeProduct, identity).category = "Accessory"
    monkeypatch.setenv("SUPPLIER_KNOWLEDGE_MODE", "active")
    monkeypatch.setenv("SUPPLIER_KNOWLEDGE_CATEGORIES", "Mouse")
    get_settings.cache_clear()
    try:
        service = EnquiryDecisionService(factory, clock, parser=BatchParser([
            RequirementSet(request_type="SPECIFICATION", category="Mouse", quantity=2)]),
            research_queue=DurableJobQueue(factory, clock))
        unknown = service.process_enquiry({"request_id": "MOUSE-UNKNOWN", "body": "two mice"})
        assert unknown.status == "NO_VALID_OFFER"
        with factory() as session:
            candidate = session.scalar(select(ComparisonCandidate).where(ComparisonCandidate.comparison_id == unknown.comparison_id))
            assert candidate.catalogue_product_id == product_id
            checks = candidate.validation_details_json["requirement_checks"]
            assert next(row for row in checks if row["requirement"] == "category")["status"] == "unknown"
            research = candidate.validation_details_json["knowledge_research"]
            assert session.get(Job, research["job_id"]).payload_json["requested_keys"] == ["product_type"]
        knowledge = ProductKnowledgeService(factory, clock, tmp_path)
        source = f"{sku}. Product type: {product_type}."
        version_id = knowledge.store_document("https://example.com/type", source.encode(), "text/html", [{"text": source}])
        with factory() as session:
            section_id = session.scalar(select(ProductDocumentSection.id).where(ProductDocumentSection.document_version_id == version_id))
        assertion = knowledge.propose(identity, section_id, "product_type", product_type,
            quote=f"Product type: {product_type}", identity_quote=sku, applicability={}, extractor="test")
        knowledge.review(assertion, accepted=True, actor="test", note="Verified exact product type")
        result = service.reevaluate(unknown.enquiry_id, revision="product-type-reviewed")[0]
        assert result.status == ("OFFER_SELECTED" if product_type == "Mouse" else "NO_VALID_OFFER")
        with factory() as session:
            assert session.get(CatalogueProduct, product_id).category == "Accessory"
        if product_type == "Mouse":
            assert QuotationService(factory, clock).confirm_offer(result.comparison_id).version_id > 0
    finally:
        get_settings.cache_clear()
