from unittest.mock import Mock

import pytest
from sqlalchemy import select

from app.clock import FixedTrialClock
from app.parsers.codex_datasheet_verifier import FactVerdict
from app.persistence.models import KnowledgeProduct, ProductDocumentSection, ProductAttributeAssertion, WorkflowEvent
from app.services.product_knowledge import ProductKnowledgeService
from app.services.datasheet_verification import verify_document


@pytest.mark.parametrize("context_kind", ["supported", "contradictory", "oversized", "ocr"])
def test_cross_page_verification_uses_complete_document(postgres_session_factory, tmp_path, context_kind):
    factory, clock = postgres_session_factory, FixedTrialClock()
    with factory.begin() as session:
        product = KnowledgeProduct(identity_key="c" * 64, identity_basis="test", brand="Example", model="P100",
            name="Printer", category="Printer", created_at=clock.now())
        session.add(product)
        session.flush()
        product_id = product.id
    knowledge = ProductKnowledgeService(factory, clock, tmp_path)
    middle = "Specifications apply to P200 only." if context_kind == "contradictory" else "Specifications apply to P100."
    if context_kind == "oversized":
        middle += "x" * 120000
    sections = [{"text": "Example P100", "page_number": 1},
                {"text": middle, "page_number": 2, "heading": "OCR transcription" if context_kind == "ocr" else None},
                {"text": "Recommended monthly volume: 5000 pages per device", "page_number": 3}]
    version_id = knowledge.store_document("https://example.com/multipage", b"multipage", "text/html", sections)
    with factory() as session:
        ids = session.scalars(select(ProductDocumentSection.id).where(
            ProductDocumentSection.document_version_id == version_id).order_by(ProductDocumentSection.position)).all()
    arguments = dict(unit="pages/month/device", quote=sections[2]["text"], identity_quote="Example P100", extractor="test")
    assertion_id = knowledge.propose(product_id, ids[2], "recommended_monthly_volume", 5000,
        applicability={"identity_section_id": ids[0]}, **arguments)
    other_version = knowledge.store_document("https://example.com/other", b"other", "text/html", [sections[0]])
    with factory() as session:
        foreign_id = session.scalar(select(ProductDocumentSection.id).where(ProductDocumentSection.document_version_id == other_version))
    with pytest.raises(ValueError, match="same document version"):
        knowledge.propose(product_id, ids[2], "recommended_monthly_volume", 5000,
            applicability={"identity_section_id": foreign_id}, **arguments)
    verifier = Mock(revision="cross-page-test", model="test")
    def verify(product, supplied_sections, facts, source):
        assert [row["id"] for row in supplied_sections] == ids
        assert supplied_sections[1]["text"] == middle
        assert facts[0]["identity_section_id"] == ids[0]
        return [FactVerdict(assertion_id=assertion_id, exact_model=True, brand_supported=True,
            value_supported=True, unit_supported=True, scope_supported=context_kind == "supported",
            verified_value=5000, verified_unit="pages/month/device", quote=sections[2]["text"], reason="Checked full scope")]
    verifier.verify.side_effect = verify
    result = verify_document(knowledge, product_id, version_id, verifier)
    assert result["verified"] == (1 if context_kind == "supported" else 0)
    assert verifier.verify.call_count == (0 if context_kind in {"oversized", "ocr"} else 1)
    with factory() as session:
        assert session.get(ProductAttributeAssertion, assertion_id).status == ("VERIFIED" if context_kind == "supported" else "PROPOSED")


def test_ocr_evidence_requires_original_page_review(postgres_session_factory, tmp_path):
    factory, clock = postgres_session_factory, FixedTrialClock()
    with factory.begin() as session:
        product = KnowledgeProduct(identity_key="b"*64, identity_basis="test", brand="Example", model="P100",
            name="Printer", category="Printer", created_at=clock.now())
        session.add(product)
        session.flush()
        product_id = product.id
    knowledge = ProductKnowledgeService(factory, clock, tmp_path)
    source = "Example P100. Recommended monthly volume: 5000 pages per device."
    version_id = knowledge.store_document("https://example.com/scan", b"%PDF-synthetic-test", "application/pdf",
        [{"text": source, "page_number": 2, "heading": "OCR transcription — verify against original page"}])
    with factory() as session:
        section_id = session.scalar(select(ProductDocumentSection.id))
    assertion_id = knowledge.propose(product_id, section_id, "recommended_monthly_volume", 5000,
        unit="pages/month/device", quote="Recommended monthly volume: 5000 pages per device",
        identity_quote="Example P100", applicability={}, extractor="test")
    verifier = Mock(revision="test", model="test")
    result = verify_document(knowledge, product_id, version_id, verifier)
    assert result["checked"] == 0 and result["remaining_proposals"] == 1
    verifier.verify.assert_not_called()
    with factory() as session:
        assert not knowledge.facts(session, product_id)
    knowledge.review(assertion_id, accepted=True, actor="operator", note="Compared the original scanned page",
                     expected_status="PROPOSED")
    with factory() as session:
        assert knowledge.facts(session, product_id)["recommended_monthly_volume"]["value"] == 5000


def test_machine_verification_applies_only_supported_facts_and_caches_uncertain_checks(postgres_session_factory, tmp_path):
    factory, clock = postgres_session_factory, FixedTrialClock()
    with factory.begin() as session:
        product = KnowledgeProduct(identity_key="a"*64, identity_basis="test", brand="Example", model="P100",
            name="Printer", category="Printer", created_at=clock.now())
        session.add(product)
        session.flush()
        product_id = product.id
    knowledge = ProductKnowledgeService(factory, clock, tmp_path)
    source = "Example P100. Recommended monthly volume: 5000 pages. Maximum monthly duty cycle: 50000 pages."
    version_id = knowledge.store_document("https://example.com/p100", source.encode(), "text/html", [{"text": source}])
    with factory() as session:
        section_id = session.scalar(select(ProductDocumentSection.id))
    assertions = []
    for value, quote in [(5000, "Recommended monthly volume: 5000 pages"),
                         (50000, "Maximum monthly duty cycle: 50000 pages"),
                         (6000, "Recommended monthly volume: 5000 pages")]:
        assertions.append(knowledge.propose(product_id, section_id, "recommended_monthly_volume", value,
            unit="pages/month/device", quote=quote, identity_quote="Example P100", applicability={}, extractor="test"))
    verifier = Mock(revision="test-verifier-v1", model="test-model")
    def verify(product, sections, facts, source):
        return [FactVerdict.model_validate({"assertion_id": fact["assertion_id"], "exact_model": True,
            "brand_supported": True, "value_supported": True, "unit_supported": True, "scope_supported": True,
            "verified_value": fact["value"], "verified_unit": fact["unit"], "quote": fact["quote"],
            "reason": "Checked source"}) for fact in facts]
    verifier.verify.side_effect = verify
    result = verify_document(knowledge, product_id, version_id, verifier)
    assert result["verified"] == 1 and result["remaining_proposals"] == 2
    with factory() as session:
        assert session.get(ProductAttributeAssertion, assertions[0]).status == "VERIFIED"
        assert all(session.get(ProductAttributeAssertion, value).status == "PROPOSED" for value in assertions[1:])
        assert knowledge.facts(session, product_id)["recommended_monthly_volume"]["value"] == 5000
        event = session.scalar(select(WorkflowEvent).where(WorkflowEvent.event_type == "KNOWLEDGE_REVIEWED"))
        assert event.actor_type == "MODEL" and event.payload_json["verification"]["verifier"] == "test-verifier-v1"
    assert verify_document(knowledge, product_id, version_id, verifier)["checked"] == 0
    verifier.verify.assert_called_once()
    knowledge.store_document("https://example.com/p100", b"revised", "text/html", [{"text": "Example P100 revised"}])
    with pytest.raises(ValueError, match="current product evidence"):
        verify_document(knowledge, product_id, version_id, verifier)


def test_research_retry_reuses_extraction_before_automatic_verification(postgres_session_factory, tmp_path):
    from app.jobs.product_research import ProductResearchJobs
    from app.parsers.codex_datasheets import DatasheetAnalysis
    from app.services.jobs import DurableJobQueue, InfrastructureJobError

    factory, clock = postgres_session_factory, FixedTrialClock()
    with factory.begin() as session:
        product = KnowledgeProduct(identity_key="b"*64, identity_basis="test", brand="Example", model="P100",
            name="Printer", category="Printer", created_at=clock.now())
        session.add(product)
        session.flush()
        product_id = product.id
    knowledge = ProductKnowledgeService(factory, clock, tmp_path)
    source = "Example P100. Recommended monthly volume: 5000 pages per device."
    version_id = knowledge.store_document("https://example.com/p100", source.encode(), "text/html", [{"text": source}])
    knowledge.capture_document = Mock(return_value=version_id)
    analyser = Mock()
    analyser.analyse.side_effect = lambda product, sections, keys: DatasheetAnalysis.model_validate({"facts": [{
        "section_id": sections[0]["id"], "key": "recommended_monthly_volume", "value": 5000,
        "unit": "pages/month/device", "quote": "Recommended monthly volume: 5000 pages per device",
        "identity_quote": "Example P100", "applicability": "Explicit per-device specification"}], "unresolved": []})
    verifier = Mock(revision="test-v1", model="test-model")
    verifier.verify.side_effect = ValueError("Codex verification interrupted")
    research = ProductResearchJobs(factory, clock, DurableJobQueue(factory, clock), Mock(), knowledge, analyser, verifier)
    payload = {"product_id": product_id, "url": "https://example.com/p100", "requested_keys": ["recommended_monthly_volume"], "run_key": "test"}
    with pytest.raises(InfrastructureJobError):
        research.analyse(payload)
    def verified(product, sections, facts, source):
        return [FactVerdict.model_validate({"assertion_id": fact["assertion_id"], "exact_model": True,
            "brand_supported": True, "value_supported": True, "unit_supported": True, "scope_supported": True,
            "verified_value": fact["value"], "verified_unit": fact["unit"], "quote": fact["quote"],
            "reason": "Supported by source"}) for fact in facts]
    verifier.verify.side_effect = verified
    research.analyse(payload)
    research.analyse(payload)
    analyser.analyse.assert_called_once()
    assert verifier.verify.call_count == 2
    with factory() as session:
        assert knowledge.facts(session, product_id)["recommended_monthly_volume"]["value"] == 5000
        event = session.scalar(select(WorkflowEvent).where(WorkflowEvent.event_type == "RESEARCH_DOCUMENT_ANALYSED"))
        assert event.payload_json["outcome"] == "FACTS_VERIFIED"
