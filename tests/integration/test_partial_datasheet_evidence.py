from unittest.mock import Mock

import pytest
from sqlalchemy import func, select

from app.clock import FixedTrialClock
from app.parsers.codex_datasheets import DatasheetAnalysis
from app.persistence.models import ProductAttributeAssertion, ProductDocumentSection, WorkflowEvent
from app.services.product_knowledge import ProductKnowledgeService
from tests.integration.test_product_research import setup_research


@pytest.mark.parametrize("include_supported", [True, False])
def test_document_records_rejected_proposals_and_preserves_only_reviewable_evidence(
    postgres_session_factory, tmp_path, include_supported
):
    factory = postgres_session_factory
    research, product_id = setup_research(factory)
    knowledge = ProductKnowledgeService(factory, FixedTrialClock(), tmp_path)
    version = knowledge.store_document("https://maker.example/x100", b"mixed source", "text/html",
        [{"text": "Printer X100. Recommended monthly volume: 5000 pages. Printer X1000. Price: 99."}])
    with factory() as session:
        section_id = session.scalar(select(ProductDocumentSection.id).where(ProductDocumentSection.document_version_id == version))
    good = {"section_id": section_id, "key": "recommended_monthly_volume", "value": 5000,
        "unit": "pages/month/device", "quote": "Recommended monthly volume: 5000 pages.",
        "identity_quote": "Printer X100.", "applicability": "Exact X100 specification"}
    invalid = [good | {"key": "price", "value": 99, "quote": "Price: 99."},
               good | {"identity_quote": "Printer X1000."},
               good | {"key": "dpi", "quote": "DPI 1600", "value": 1600}]
    research.analyser.analyse.return_value = DatasheetAnalysis.model_validate({
        "facts": ([good] if include_supported else []) + invalid, "unresolved": ["Warranty unknown"]})
    knowledge.capture_document = Mock(return_value=version)
    research.knowledge = knowledge
    payload = {"product_id": product_id, "url": "https://maker.example/x100", "requested_keys": [], "run_key": "partial-source"}
    research.analyse(payload)
    research.analyse(payload)
    assert research.analyser.analyse.call_count == 1
    with factory() as session:
        assertions = session.scalars(select(ProductAttributeAssertion).where(ProductAttributeAssertion.product_id == product_id)).all()
        assert len(assertions) == int(include_supported)
        assert all(row.status == "PROPOSED" and row.attribute_key == "recommended_monthly_volume" for row in assertions)
        assert not knowledge.facts(session, product_id)
        events = session.scalars(select(WorkflowEvent).where(WorkflowEvent.entity_id == product_id,
            WorkflowEvent.event_type == "RESEARCH_DOCUMENT_ANALYSED")).all()
        assert len(events) == 1
        assert events[0].payload_json["outcome"] == ("REVIEW_REQUIRED" if include_supported else "NO_VERIFIABLE_FACTS")
        unresolved = events[0].payload_json["unresolved"]
        assert "Warranty unknown" in unresolved
        assert "Rejected 3 unsupported proposals" in unresolved[-1]
        assert all(word in unresolved[-1] for word in ("price", "exact product", "missing source evidence"))
        assert session.scalar(select(func.count()).select_from(WorkflowEvent).where(
            WorkflowEvent.event_type == "RESEARCH_DOCUMENT_UNAVAILABLE")) == 0
