from unittest.mock import Mock

import pytest
from sqlalchemy import select

from app.clock import FixedTrialClock
from app.domain.schemas import RequirementSet
from app.jobs.product_research import ProductDocumentJobHandler, ProductResearchJobs
from app.jobs.reevaluate_enquiry import ReevaluateEnquiryJobHandler
from app.persistence.models import ComparisonCandidate, EnquiryRequirement, Job
from app.services.decisions import EnquiryDecisionService
from app.services.enquiry_report import EnquiryReportService
from app.services.jobs import DurableJobQueue, JobWorker
from app.services.research_queue import research_state
from tests.integration.test_enquiry_batch import BatchParser
from tests.integration.test_quotations import _selected_comparison


@pytest.mark.parametrize("review_required", [False, True])
def test_deadline_resumes_web_without_discarding_supplier_research(postgres_session_factory, tmp_path, review_required):
    from datetime import timedelta
    from types import SimpleNamespace
    from app.clock import TRIAL_NOW
    from app.persistence.models import CatalogueKnowledgeLink, ProductDocumentSection
    from app.services.product_knowledge import ProductKnowledgeService

    factory = postgres_session_factory
    clock = SimpleNamespace(instant=TRIAL_NOW)
    clock.now = lambda: clock.instant
    initial = _selected_comparison(factory)
    with factory() as session:
        candidate = session.scalar(select(ComparisonCandidate).where(
            ComparisonCandidate.comparison_id == initial, ComparisonCandidate.is_selected.is_(True)))
        sku = candidate.sku_normalized
        product_id = session.get(CatalogueKnowledgeLink, candidate.catalogue_product_id).product_id
    queue = DurableJobQueue(factory, clock)
    requirement = RequirementSet(request_type="EXACT_SKU", exact_sku=sku, quantity=1,
        extra_constraints={"battery_life_hours_min": "10"})
    decisions = EnquiryDecisionService(factory, clock, parser=BatchParser([requirement]), research_queue=queue)
    source = {"request_id": "RESEARCH-DEADLINE", "body": "10 hours battery"}
    results = decisions.process_enquiries(source)
    with factory() as session:
        record = session.scalar(select(EnquiryRequirement).where(EnquiryRequirement.enquiry_item_id == results[0].enquiry_item_id))
        coverage = record.raw_extraction_json["supplier_knowledge_research"]
        timer = session.scalar(select(Job).where(Job.dedupe_key == f"research-deadline:{results[0].enquiry_item_id}"))
        assert timer.available_at == clock.now() + timedelta(seconds=90)
        timer_id, timer_payload = timer.id, timer.payload_json
    if review_required:
        knowledge = ProductKnowledgeService(factory, clock, tmp_path)
        quote = f"{sku} Battery life: 12 hours"
        version_id = knowledge.store_document("https://example.com/deadline", quote.encode(), "text/html", [{"text": quote}])
        with factory.begin() as session:
            section = session.scalar(select(ProductDocumentSection.id).where(ProductDocumentSection.document_version_id == version_id))
            for job_id in coverage["job_ids"]:
                session.get(Job, job_id).status = "SUCCEEDED"
        knowledge.propose(product_id, section, "battery_life_hours", 12, unit="hours",
            quote="Battery life: 12 hours", identity_quote=sku, applicability={}, extractor="test")
    external = Mock()
    external.search.return_value = {"status": "NOT_FOUND", "offers": []}
    report = EnquiryReportService(factory, clock, external)
    clock.instant += timedelta(seconds=89)
    report.build(results)
    external.search.assert_not_called()
    clock.instant += timedelta(seconds=1)
    workflow = Mock()
    workflow._requires_summary.return_value = True
    workflow.deliver_enquiry_results.side_effect = lambda values, **kwargs: report.build(values)
    worker = JobWorker(queue, "deadline-worker", {"REEVALUATE_ENQUIRY":
        ReevaluateEnquiryJobHandler(factory, clock, queue, workflow)})
    assert worker.run_once()
    external.search.assert_called_once()
    latest = decisions.process_enquiries(source)
    parts, _ = report.build(latest)
    assert "ครบเวลารอเบื้องต้น" in "\n".join(parts)
    external.search.assert_called_once()
    with factory() as session:
        assert session.get(Job, timer_id).status == "SUCCEEDED"
        record = session.scalar(select(EnquiryRequirement).where(EnquiryRequirement.enquiry_item_id == results[0].enquiry_item_id))
        updated = record.raw_extraction_json["supplier_knowledge_research"]
        assert updated["wait_until"] == coverage["wait_until"]
        assert updated["job_ids"] == coverage["job_ids"]
        assert research_state(session, updated)["status"] == ("REVIEW_REQUIRED" if review_required else "PENDING")
        assert len(session.scalars(select(Job).where(Job.dedupe_key == f"research-deadline:{results[0].enquiry_item_id}")).all()) == 1


@pytest.mark.parametrize("discovery_failure", [False, True, "exhausted_lease"])
def test_external_search_waits_for_supplier_research_then_resumes(postgres_session_factory, discovery_failure):
    factory, clock = postgres_session_factory, FixedTrialClock()
    initial = _selected_comparison(factory)
    with factory() as session:
        candidate = session.scalar(select(ComparisonCandidate).where(
            ComparisonCandidate.comparison_id == initial, ComparisonCandidate.is_selected.is_(True)))
        sku = candidate.sku_normalized
    queue = DurableJobQueue(factory, clock)
    req = RequirementSet(request_type="EXACT_SKU", exact_sku=sku, quantity=1,
        extra_constraints={"battery_life_hours_min": "10"})
    decisions = EnquiryDecisionService(factory, clock, parser=BatchParser([req]), research_queue=queue)
    source = {"request_id": "WAIT-FOR-SUPPLIER", "body": "10 hours battery"}
    results = decisions.process_enquiries(source)
    external = Mock()
    external.search.return_value = {"status": "NOT_FOUND", "offers": []}
    report = EnquiryReportService(factory, clock, external)
    parts, controls = report.build(results)
    external.search.assert_not_called()
    assert "datasheet" in "\n".join(parts) and not controls
    discovery, knowledge = Mock(), Mock()
    discovery.search.return_value = ({"results": [], "error_code": "SERPER_AUTH_FAILED"} if discovery_failure
        else {"results": [{"url": "https://example.com/spec"}]})
    knowledge.capture_document.return_value = 123
    knowledge.analyse_document.return_value = {"assertion_ids": [], "unresolved": ["Battery life not stated"]}
    research = ProductResearchJobs(factory, clock, queue, discovery, knowledge, Mock())
    worker = JobWorker(queue, "gate-test", {"DISCOVER_PRODUCT_DOCUMENTS": research.discover,
        "ANALYSE_PRODUCT_DOCUMENT": ProductDocumentJobHandler(research),
        "REEVALUATE_ENQUIRY": ReevaluateEnquiryJobHandler(factory, clock, queue)})
    if discovery_failure == "exhausted_lease":
        from datetime import timedelta
        with factory.begin() as session:
            job = session.scalar(select(Job).where(Job.job_type == "DISCOVER_PRODUCT_DOCUMENTS"))
            job.status, job.attempt_count = "RUNNING", job.max_attempts
            job.locked_by, job.locked_at = "lost-worker", clock.now() - timedelta(hours=1)
        assert queue.recover_stale() == 1
    else:
        assert worker.run_once()
    if not discovery_failure:
        report.build(results)
        external.search.assert_not_called()
        assert worker.run_once()
    with factory() as session:
        resume = session.scalar(select(Job).where(Job.job_type == "REEVALUATE_ENQUIRY"))
        assert resume is not None and resume.entity_id == results[0].enquiry_id
    assert worker.run_once()
    assert not worker.run_once()
    latest = decisions.process_enquiries(source)
    assert latest[0].comparison_id != results[0].comparison_id
    with factory() as session:
        record = session.scalar(select(EnquiryRequirement).where(EnquiryRequirement.enquiry_item_id == latest[0].enquiry_item_id))
        state = research_state(session, record.raw_extraction_json["supplier_knowledge_research"])
        assert state["status"] == ("FAILED" if discovery_failure else "COMPLETE")
    report.build(latest)
    external.search.assert_called_once()
