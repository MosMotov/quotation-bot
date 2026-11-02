from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from sqlalchemy import select

from app.clock import FixedTrialClock
from app.jobs.product_research import ProductDocumentJobHandler
from app.jobs.reevaluate_enquiry import ReevaluateEnquiryJobHandler
from app.parsers.codex_datasheets import DatasheetAnalysis
from app.persistence.models import Job, KnowledgeProduct, ProductAttributeAssertion, ProductDocumentSection, ProductDocumentVersion, WorkflowEvent
from app.services.document_search import cached_product_documents
from app.services.jobs import DomainJobError, JobWorker
from app.services.product_knowledge import ProductKnowledgeService
from tests.integration.test_product_research import setup_research


def cached_research(factory, tmp_path):
    research, product_id = setup_research(factory)
    knowledge = ProductKnowledgeService(factory, FixedTrialClock(), tmp_path)
    version = knowledge.store_document("https://maker.example/x100", b"two-page X100 datasheet", "application/pdf",
        [{"text": "Exact product X100", "page_number": 1},
         {"text": "Recommended monthly volume: 5000 pages", "page_number": 2}])
    research.knowledge = knowledge
    knowledge.capture_document = Mock(side_effect=AssertionError("cached source must not be downloaded"))
    with factory() as session:
        sections = session.scalars(select(ProductDocumentSection).where(
            ProductDocumentSection.document_version_id == version).order_by(ProductDocumentSection.position)).all()
    research.analyser.analyse.return_value = DatasheetAnalysis.model_validate({"facts": [{
        "section_id": sections[1].id, "identity_section_id": sections[0].id,
        "key": "recommended_monthly_volume", "value": 5000, "unit": "pages/month/device",
        "quote": "Recommended monthly volume: 5000 pages", "identity_quote": "Exact product X100",
        "applicability": "X100 specification across pages"}], "unresolved": []})
    root_id = research.schedule(product_id, requested_keys=["recommended_monthly_volume"])
    with factory() as session:
        payload = session.get(Job, root_id).payload_json
    return research, product_id, version, payload


def test_cached_research_uses_full_context_and_skips_web_only_after_verified_facts(postgres_session_factory, tmp_path):
    factory = postgres_session_factory
    research, product_id, version, payload = cached_research(factory, tmp_path)
    worker = JobWorker(research.queue, "cached-test", {
        "DISCOVER_PRODUCT_DOCUMENTS": research.discover, "ANALYSE_PRODUCT_DOCUMENT": ProductDocumentJobHandler(research),
        "REEVALUATE_ENQUIRY": ReevaluateEnquiryJobHandler(factory, FixedTrialClock(), research.queue)})
    assert worker.run_once() and worker.last_error is None
    research.discovery.search.assert_not_called()
    research.discover(payload)
    with factory() as session:
        jobs = session.scalars(select(Job).where(Job.payload_json["run_key"].astext == payload["run_key"])).all()
        assert len(jobs) == 3
        assert sum(job.payload_json.get("cached_version_id") == version for job in jobs) == 1
    assert worker.run_once() and worker.last_error is None
    research.knowledge.capture_document.assert_not_called()
    assert len(research.analyser.analyse.call_args.args[1]) == 2
    with factory() as session:
        assertion = session.scalar(select(ProductAttributeAssertion).where(ProductAttributeAssertion.product_id == product_id))
        assert assertion.status == "PROPOSED"
        assert research.knowledge.facts(session, product_id) == {}
    research.knowledge.review(assertion.id, accepted=True, actor="test-reviewer", note="Checked full model and volume evidence")
    for _ in range(10):
        if not worker.run_once():
            break
        assert worker.last_error is None
        with factory() as session:
            fallback = session.scalar(select(Job).where(Job.payload_json["run_key"].astext == payload["run_key"],
                Job.payload_json["research_phase"].astext == "web_fallback"))
            if fallback.status == "SUCCEEDED":
                break
    research.discovery.search.assert_not_called()
    with factory() as session:
        assert session.scalar(select(WorkflowEvent.id).where(WorkflowEvent.event_type == "RESEARCH_CACHE_SATISFIED"))
        assert session.scalar(select(WorkflowEvent.id).where(WorkflowEvent.event_type == "RESEARCH_DISCOVERY_USAGE")) is None


@pytest.mark.parametrize("approved_but_pending", [False, True])
def test_unverified_or_pending_cached_work_still_triggers_web_fallback(postgres_session_factory, tmp_path, approved_but_pending):
    factory = postgres_session_factory
    research, product_id, _, payload = cached_research(factory, tmp_path)
    research.discover(payload)
    with factory() as session:
        cached = session.scalar(select(Job).where(Job.payload_json["cached_version_id"].is_not(None),
            Job.job_type == "ANALYSE_PRODUCT_DOCUMENT"))
        fallback = session.scalar(select(Job).where(Job.payload_json["research_phase"].astext == "web_fallback"))
    research.analyse(cached.payload_json)
    if approved_but_pending:
        with factory() as session:
            assertion = session.scalar(select(ProductAttributeAssertion).where(ProductAttributeAssertion.product_id == product_id))
        research.knowledge.review(assertion.id, accepted=True, actor="test", note="Checked evidence, job still pending")
    else:
        research.queue.succeed(cached.id)
    research.discovery.search.return_value = {"results": [{"url": "https://maker.example/new-source"}]}
    research.discover(fallback.payload_json)
    research.discovery.search.assert_called_once()
    with factory() as session:
        assert bool(research.knowledge.facts(session, product_id)) == approved_but_pending
        assert session.scalar(select(Job.id).where(Job.payload_json["url"].astext == "https://maker.example/new-source"))


@pytest.mark.parametrize("problem", ["corrupt", "superseded", "missing"])
def test_unusable_cached_source_cannot_reach_analyser_and_web_remains_available(postgres_session_factory, tmp_path, problem):
    factory = postgres_session_factory
    research, _, version, payload = cached_research(factory, tmp_path)
    research.discover(payload)
    with factory() as session:
        cached = session.scalar(select(Job).where(Job.job_type == "ANALYSE_PRODUCT_DOCUMENT",
            Job.payload_json["cached_version_id"].astext == str(version)))
        fallback = session.scalar(select(Job).where(Job.payload_json["research_phase"].astext == "web_fallback"))
        path = Path(session.get(ProductDocumentVersion, version).stored_path)
    if problem == "corrupt":
        path.write_bytes(b"corrupted")
    elif problem == "missing":
        path.unlink()
    else:
        research.knowledge.store_document("https://maker.example/x100", b"new X100 source", "text/html", [{"text": "X100 changed"}])
    with pytest.raises(DomainJobError):
        research.analyse(cached.payload_json)
    research.analyser.analyse.assert_not_called()
    research.discovery.search.return_value = {"results": []}
    research.discover(fallback.payload_json)
    research.discovery.search.assert_called_once()


def test_cached_lookup_is_per_version_with_exact_identifiers_and_visible_limit(postgres_session_factory, tmp_path):
    factory = postgres_session_factory
    knowledge = ProductKnowledgeService(factory, FixedTrialClock(), tmp_path)
    for index in range(10):
        knowledge.store_document(f"https://maker.example/{index}", f"X100 revision {index}".encode(), "text/html",
            [{"text": "X100 printer"}] * 30)
    wrong = knowledge.store_document("https://maker.example/wrong", b"other models", "text/html",
        [{"text": "X1000 and X100-Pro"}])
    with factory() as session:
        result = cached_product_documents(session, SimpleNamespace(model="X100", manufacturer_part_number=None))
    assert len(result["rows"]) == 8 and result["has_more"]
    assert len({row["version_id"] for row in result["rows"]}) == 8
    assert wrong not in {row["version_id"] for row in result["rows"]}


def test_verified_document_link_recovers_identity_split_over_lines(postgres_session_factory, tmp_path):
    factory, clock = postgres_session_factory, FixedTrialClock()
    knowledge = ProductKnowledgeService(factory, clock, tmp_path)
    with factory.begin() as session:
        product = KnowledgeProduct(identity_key="a" * 64, identity_basis="test", brand="Maker",
            model="MODEL WITH SPACES", category="Printer", created_at=clock.now())
        session.add(product)
    version = knowledge.store_document("https://maker.example/split", b"split identifier", "text/html",
        [{"text": "MODEL\nWITH SPACES\nVolume 5000"}])
    with factory() as session:
        section_id = session.scalar(select(ProductDocumentSection.id).where(ProductDocumentSection.document_version_id == version))
        assert cached_product_documents(session, product)["rows"] == []
    assertion = knowledge.propose(product.id, section_id, "monthly_volume", 5000, unit="pages/month/device",
        quote="Volume 5000", identity_quote="MODEL WITH SPACES", applicability={}, extractor="test")
    with factory() as session:
        assert cached_product_documents(session, product)["rows"] == []
    knowledge.review(assertion, accepted=True, actor="test", note="Checked the split model heading")
    with factory() as session:
        assert cached_product_documents(session, product)["rows"][0]["version_id"] == version
