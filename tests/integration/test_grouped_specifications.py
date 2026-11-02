from sqlalchemy import select

from app.clock import FixedTrialClock
from app.domain.schemas import RequirementSet
from app.persistence.models import CatalogueKnowledgeLink, CatalogueProduct, ComparisonCandidate, EnquiryItem, ProductDocumentSection
from app.services.decisions import EnquiryDecisionService
from app.services.jobs import DurableJobQueue
from app.services.product_knowledge import ProductKnowledgeService
from app.services.quotations import QuotationService
from tests.integration.test_enquiry_batch import BatchParser
from tests.integration.test_quotations import _selected_comparison


def test_grouped_capability_gap_is_researched_and_verified_before_quote(postgres_session_factory, tmp_path):
    factory, clock = postgres_session_factory, FixedTrialClock()
    comparison_id = _selected_comparison(factory)
    with factory.begin() as session:
        selected = session.scalar(select(ComparisonCandidate).where(ComparisonCandidate.comparison_id == comparison_id,
            ComparisonCandidate.is_selected.is_(True)))
        product = session.get(CatalogueProduct, selected.catalogue_product_id)
        product.category, product.attributes_json = "Mouse", {"connectivity": "Bluetooth"}
        product_id, sku = product.id, product.sku_normalized
        identity = session.get(CatalogueKnowledgeLink, product_id).product_id
    grouped = "(Bluetooth or 2.4GHz) and USB receiver included"
    requirement = RequirementSet(request_type="SPECIFICATION", category="Mouse", quantity=2,
        extra_constraints={"connection": grouped})
    service = EnquiryDecisionService(factory, clock, parser=BatchParser([requirement]), research_queue=DurableJobQueue(factory, clock))
    result = service.process_enquiry({"request_id": "GROUPED-CAPABILITY", "body": "two wireless mice including receivers"})
    assert result.status == "NO_VALID_OFFER"
    with factory() as session:
        candidate = session.scalar(select(ComparisonCandidate).where(ComparisonCandidate.comparison_id == result.comparison_id))
        assert candidate.validation_details_json["requirement_checks"][0]["status"] == "unknown"
        research = candidate.validation_details_json["knowledge_research"]
        assert research["product_id"] == identity and research["missing"] == ["connection"]
        assert research["status"] == "PENDING"
    knowledge = ProductKnowledgeService(factory, clock, tmp_path / "documents")
    quote = "Bluetooth; USB receiver included"
    version_id = knowledge.store_document("https://maker.example/grouped", quote.encode(), "text/html",
        [{"text": sku + "\n" + quote}])
    with factory() as session:
        section_id = session.scalar(select(ProductDocumentSection.id).where(ProductDocumentSection.document_version_id == version_id))
    assertion = knowledge.propose(identity, section_id, "connection", quote, quote=quote,
        identity_quote=sku, applicability={}, extractor="test")
    assert service.reevaluate(result.enquiry_id, revision="proposed-capability")[0].status == "NO_VALID_OFFER"
    knowledge.review(assertion, accepted=True, actor="test-reviewer", note="Confirmed exact model and included receiver")
    verified = service.reevaluate(result.enquiry_id, revision="verified-capability")[0]
    assert verified.status == "OFFER_SELECTED"
    with factory() as session:
        assert session.get(CatalogueProduct, product_id).attributes_json == {"connectivity": "Bluetooth"}
        item = session.get(EnquiryItem, result.enquiry_item_id)
        assert QuotationService._requirements(session, item).extra_constraints == {"connection": grouped}
    quotes = QuotationService(factory, clock)
    draft = quotes.confirm_offer(verified.comparison_id)
    revised = quotes.revise(draft.version_id, quantity=3)
    assert quotes.approve(revised.version_id, revised.content_hash, "test-reviewer") is not None
