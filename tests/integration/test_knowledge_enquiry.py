import pytest
from sqlalchemy import select

from app.clock import FixedTrialClock
from app.domain.enums import EnquiryStatus
from app.domain.schemas import RequirementSet
from app.persistence.models import (CatalogueKnowledgeLink, CatalogueProduct, ComparisonCandidate,
    ProductDocumentSection, WorkflowEvent, EnquiryItem, Comparison, Job)
from app.services.decisions import EnquiryDecisionService
from app.services.product_knowledge import ProductKnowledgeService
from app.services.quotations import QuotationService
from app.services.jobs import DurableJobQueue
from tests.integration.test_enquiry_batch import BatchParser
from tests.integration.test_quotations import _selected_comparison


def test_unchanged_no_offer_results_do_not_send_repeated_telegram_summaries(postgres_session_factory, tmp_path):
    from app.jobs.reevaluate_enquiry import ReevaluateEnquiryJobHandler
    from app.persistence.models import Enquiry
    from app.telegram.fake import FakeTelegramGateway
    from tests.integration.test_telegram_workflow import _service, _email
    factory, clock = postgres_session_factory, FixedTrialClock()
    _selected_comparison(factory)
    requirement = RequirementSet(request_type="EXACT_SKU", exact_sku="UNKNOWN-PART", quantity=1)
    decision = EnquiryDecisionService(factory, clock, parser=BatchParser([requirement])).process_enquiry(
        {"request_id": "NO-OFFER-DEDUPLICATION", "body": "UNKNOWN-PART 1"})
    email_id = _email(factory, {"request_id": "NO-OFFER-EMAIL", "body": "UNKNOWN-PART 1"})
    with factory.begin() as session:
        session.get(Enquiry, decision.enquiry_id).email_id = email_id
    gateway = FakeTelegramGateway()
    workflow = _service(factory, gateway, tmp_path)
    handler = ReevaluateEnquiryJobHandler(factory, clock, DurableJobQueue(factory, clock), workflow)
    handler({"enquiry_id": decision.enquiry_id, "revision": "review:1"})
    count = len(gateway.messages)
    assert count > 0
    handler({"enquiry_id": decision.enquiry_id, "revision": "review:2"})
    assert len(gateway.messages) == count


def test_supplier_unknown_becomes_eligible_with_reviewed_datasheet(postgres_session_factory, tmp_path):
    factory = postgres_session_factory
    clock = FixedTrialClock()
    comparison = _selected_comparison(factory)
    with factory.begin() as session:
        candidate = session.scalar(select(ComparisonCandidate).where(
            ComparisonCandidate.comparison_id == comparison, ComparisonCandidate.is_selected.is_(True)))
        product = session.get(CatalogueProduct, candidate.catalogue_product_id)
        product.category = "Printer"
        product.attributes_json = {}
        identity = session.get(CatalogueKnowledgeLink, product.id).product_id
        product_id, sku = product.id, product.sku_normalized
    req = RequirementSet(request_type="SPECIFICATION", category="Printer", quantity=2,
        extra_constraints={"recommended_monthly_volume_min": "3000 pages/month/device"})
    service = EnquiryDecisionService(factory, clock, parser=BatchParser([req]),
                                     research_queue=DurableJobQueue(factory, clock))
    unknown = service.process_enquiries({"request_id": "PRINTER-BEFORE", "body": "3000 pages per month per printer, two printers"})[0]
    assert unknown.status == EnquiryStatus.NO_VALID_OFFER
    with factory() as session:
        candidate = session.scalar(select(ComparisonCandidate).where(
            ComparisonCandidate.comparison_id == unknown.comparison_id,
            ComparisonCandidate.catalogue_product_id == product_id))
        assert candidate.validation_details_json["requirement_checks"][0]["status"] == "unknown"
        research = candidate.validation_details_json["knowledge_research"]
        assert research["product_id"] == identity
        assert research["missing"] == ["recommended_monthly_volume"]
        assert research["status"] == "PENDING"
    repeated = service.process_enquiries({"request_id": "PRINTER-REPEATED", "body": "same request"})[0]
    with factory() as session:
        repeated_candidate = session.scalar(select(ComparisonCandidate).where(
            ComparisonCandidate.comparison_id == repeated.comparison_id,
            ComparisonCandidate.catalogue_product_id == product_id))
        assert repeated_candidate.validation_details_json["knowledge_research"]["job_id"] == research["job_id"]

    knowledge = ProductKnowledgeService(factory, clock, tmp_path)
    quote = "Recommended monthly volume: 5000 pages/month per device"
    version = knowledge.store_document("https://maker.example/printer.html", quote.encode(), "text/html",
        [{"text": sku + "\n" + quote, "page_number": 1}])
    with factory() as session:
        section_id = session.scalar(select(ProductDocumentSection.id).where(ProductDocumentSection.document_version_id == version))
    assertion = knowledge.propose(identity, section_id, "recommended_monthly_volume", 5000,
        unit="pages/month/device", quote=quote, identity_quote=sku,
        applicability={"sku": sku}, extractor="test")
    from unittest.mock import Mock
    from app.services.enquiry_report import EnquiryReportService
    DurableJobQueue(factory, clock).succeed(research["job_id"])
    external = Mock()
    parts, _ = EnquiryReportService(factory, clock, external).build([unknown])
    assert "รอตรวจยืนยัน" in "\n".join(parts)
    external.search.assert_not_called()
    knowledge.review(assertion, accepted=True, actor="test-operator", note="Checked model, monthly volume and per-device scope")
    from app.jobs.reevaluate_enquiry import ReevaluateEnquiryJobHandler
    with factory() as session:
        job = session.scalar(select(Job).where(Job.job_type == "REEVALUATE_ENQUIRY", Job.entity_id == unknown.enquiry_id,
            Job.payload_json["revision"].astext.like("evidence-review:%")))
        assert job is not None
        payload = job.payload_json
    handler = ReevaluateEnquiryJobHandler(factory, clock, DurableJobQueue(factory, clock))
    handler(payload)
    found = service.reevaluate(unknown.enquiry_id, revision=payload["revision"])[0]
    assert found.status == EnquiryStatus.OFFER_SELECTED
    assert found.enquiry_item_id == unknown.enquiry_item_id
    assert found.comparison_id != unknown.comparison_id
    assert service.reevaluate(unknown.enquiry_id, revision=payload["revision"])[0] == found
    with factory() as session:
        assert session.get(CatalogueProduct, product_id).attributes_json == {}
        assert session.scalar(select(WorkflowEvent).where(WorkflowEvent.event_type == "KNOWLEDGE_REVIEWED"))
        old = session.get(Comparison, unknown.comparison_id)
        assert old.status == EnquiryStatus.NO_VALID_OFFER
        assert len(session.scalars(select(EnquiryItem).where(EnquiryItem.enquiry_id == unknown.enquiry_id)).all()) == 1
    refreshed = service.reevaluate(unknown.enquiry_id, revision="refresh:2")[0]
    assert refreshed.comparison_id == found.comparison_id
    draft = QuotationService(factory, clock).confirm_offer(refreshed.comparison_id)
    assert draft.version_id > 0
    with factory() as session:
        timer = session.scalar(select(Job).where(Job.dedupe_key == f"research-deadline:{unknown.enquiry_item_id}"))
        timer_payload = timer.payload_json
    ReevaluateEnquiryJobHandler(factory, clock, DurableJobQueue(factory, clock))(timer_payload)
    quotes = QuotationService(factory, clock)
    revised = quotes.revise(draft.version_id, quantity=3)
    from app.persistence.models import QuotationVersion
    with factory() as session:
        assert session.get(QuotationVersion, draft.version_id).quantity == 2
        assert session.get(QuotationVersion, revised.version_id).quantity == 3
        other_sku = session.scalar(select(CatalogueProduct.sku_normalized).where(
            CatalogueProduct.id != product_id, CatalogueProduct.category != "Printer"))
    assert revised.content_hash != draft.content_hash
    with pytest.raises(ValueError, match="eligible supplier allocation"):
        quotes.revise(revised.version_id, quantity=1000000)
    assert other_sku
    with pytest.raises(ValueError, match="eligible supplier allocation"):
        quotes.revise(revised.version_id, sku=other_sku)
    with pytest.raises(ValueError, match="Quoted enquiries"):
        service.reevaluate(unknown.enquiry_id, revision="after-quote")

    pending = service.process_enquiries({"request_id": "PRINTER-STALE", "body": "same request"})[0]
    pending_draft = quotes.confirm_offer(pending.comparison_id)
    approved = quotes.approve(revised.version_id, revised.content_hash, "test")
    knowledge.store_document("https://maker.example/printer.html", b"new specification", "text/html",
        [{"text": "Revised printer specification"}])
    with pytest.raises(ValueError, match="eligible"):
        QuotationService(factory, clock).confirm_offer(pending.comparison_id)
    with pytest.raises(ValueError, match="eligible supplier allocation"):
        quotes.revise(revised.version_id, quantity=4)
    with pytest.raises(ValueError, match="evidence is no longer eligible"):
        quotes.approve(pending_draft.version_id, pending_draft.content_hash, "test")
    assert quotes.approve(revised.version_id, revised.content_hash, "test").id == approved.id


def test_reevaluation_delivers_new_buttons_once_and_keeps_quote_flow(postgres_session_factory, tmp_path):
    from app.jobs.reevaluate_enquiry import ReevaluateEnquiryJobHandler
    from app.persistence.models import Enquiry, Quotation, SupplierObservation
    from app.telegram.fake import FakeTelegramGateway
    from tests.integration.test_telegram_workflow import _service, _email, _callback

    factory, clock = postgres_session_factory, FixedTrialClock()
    old_comparison = _selected_comparison(factory)
    email_id = _email(factory, {"request_id": "REVIEW-NOTIFICATION", "body": "test"})
    with factory.begin() as session:
        comparison = session.get(Comparison, old_comparison)
        chosen = session.get(ComparisonCandidate, comparison.selected_candidate_id)
        session.get(SupplierObservation, chosen.supplier_observation_id).unit_cost_thb += 10
        item = session.get(EnquiryItem, comparison.enquiry_item_id)
        enquiry = session.get(Enquiry, item.enquiry_id)
        enquiry.email_id = email_id
        enquiry_id = enquiry.id
    gateway = FakeTelegramGateway()
    workflow = _service(factory, gateway, tmp_path)
    handler = ReevaluateEnquiryJobHandler(factory, clock, DurableJobQueue(factory, clock), workflow)
    payload = {"enquiry_id": enquiry_id, "revision": "review-notification:1"}
    handler(payload)
    count = len(gateway.messages)
    handler(payload)
    assert len(gateway.messages) == count
    with factory() as session:
        event = session.scalar(select(WorkflowEvent).where(WorkflowEvent.event_type == "KNOWLEDGE_REEVALUATED"))
        new_comparison = event.payload_json["results"][0]["comparison_id"]
    assert new_comparison != old_comparison
    workflow.handle_update(_callback(800, f"c:{new_comparison}:u"))
    with factory() as session:
        assert session.scalar(select(Quotation.id).where(Quotation.enquiry_id == enquiry_id)) is not None
    count = len(gateway.messages)
    handler(payload)
    assert len(gateway.messages) == count


def test_reviewed_monthly_range_matches_workload_and_keeps_per_device_scope(postgres_session_factory, tmp_path):
    factory, clock = postgres_session_factory, FixedTrialClock()
    initial = _selected_comparison(factory)
    with factory.begin() as session:
        candidate = session.scalar(select(ComparisonCandidate).where(
            ComparisonCandidate.comparison_id == initial, ComparisonCandidate.is_selected.is_(True)))
        product = session.get(CatalogueProduct, candidate.catalogue_product_id)
        product.category, product.attributes_json = "Printer", {}
        identity = session.get(CatalogueKnowledgeLink, product.id).product_id
        sku = product.sku_normalized
    req = RequirementSet(request_type="SPECIFICATION", category="Printer", quantity=2,
        extra_constraints={"monthly_print_volume": "3000 pages/month/device"})
    service = EnquiryDecisionService(factory, clock, parser=BatchParser([req]), research_queue=DurableJobQueue(factory, clock))
    unknown = service.process_enquiry({"request_id": "RANGED-PRINT-VOLUME", "body": "3000 pages per month per device; two printers"})
    with factory() as session:
        job = session.scalar(select(Job).where(Job.job_type == "DISCOVER_PRODUCT_DOCUMENTS"))
        assert job.payload_json["requested_keys"] == ["recommended_monthly_volume"]
    knowledge = ProductKnowledgeService(factory, clock, tmp_path)
    quote = "Recommended monthly volume: 500 to 5000 pages/month per device"
    version = knowledge.store_document("https://example.com/ranged-printer", quote.encode(), "text/html",
        [{"text": sku + "\n" + quote}])
    with factory() as session:
        section_id = session.scalar(select(ProductDocumentSection.id).where(ProductDocumentSection.document_version_id == version))
    for endpoint, value in (("min", 500), ("max", 5000)):
        assertion = knowledge.propose(identity, section_id, "recommended_monthly_volume_" + endpoint, value,
            unit="pages/month/device", quote=quote, identity_quote=sku, applicability={"sku": sku}, extractor="test")
        knowledge.review(assertion, accepted=True, actor="operator", note="Confirmed both recommended range endpoints")
    found = service.reevaluate(unknown.enquiry_id, revision="range-reviewed")[0]
    assert found.status == EnquiryStatus.OFFER_SELECTED
    with factory() as session:
        candidate = session.scalar(select(ComparisonCandidate).where(
            ComparisonCandidate.comparison_id == found.comparison_id, ComparisonCandidate.is_selected.is_(True)))
        check = candidate.validation_details_json["requirement_checks"][0]
        assert check["status"] == "pass" and check["actual"] == {"min": 500, "max": 5000, "unit": "pages/month/device"}
    draft = QuotationService(factory, clock).confirm_offer(found.comparison_id)
    assert draft.version_id > 0
