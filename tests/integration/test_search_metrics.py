from fastapi.testclient import TestClient
from sqlalchemy import delete, select

from app.clock import FixedTrialClock
from app.domain.schemas import RequirementSet
from app.main import create_app
from app.persistence.models import CatalogueProduct, ComparisonCandidate, WorkflowEvent
from app.services.decisions import EnquiryDecisionService
from app.services.jobs import DurableJobQueue
from tests.integration.test_enquiry_batch import BatchParser
from tests.integration.test_quotations import _selected_comparison


def test_search_snapshot_survives_reevaluation_and_duplicate_delivery(postgres_session_factory):
    factory, clock = postgres_session_factory, FixedTrialClock()
    initial = _selected_comparison(factory)
    with factory.begin() as session:
        selected = session.scalar(select(ComparisonCandidate).where(
            ComparisonCandidate.comparison_id == initial, ComparisonCandidate.is_selected.is_(True)))
        product = session.get(CatalogueProduct, selected.catalogue_product_id)
        product.category, product.attributes_json = "Mouse", {"connection": "Bluetooth"}
    service = EnquiryDecisionService(factory, clock,
        parser=BatchParser([RequirementSet(request_type="SPECIFICATION", category="Mouse", quantity=2,
            extra_constraints={"connection": "Bluetooth and USB receiver included"})]),
        research_queue=DurableJobQueue(factory, clock))
    source = {"request_id": "SEARCH-METRICS", "body": "two mice with receivers"}
    first = service.process_enquiry(source)
    def snapshot(session, comparison_id):
        return session.scalar(select(WorkflowEvent.payload_json).where(
            WorkflowEvent.entity_type == "COMPARISON", WorkflowEvent.entity_id == comparison_id,
            WorkflowEvent.event_type == "SUPPLIER_SEARCH_METRICS"))
    with factory() as session:
        original = snapshot(session, first.comparison_id)
        assert original["evidence_gap_candidates"] > 0
        assert original["untracked_evidence_gap_candidates"] == 0
        assert original["research_job_ids"] and original["evaluation_ms"] >= 0
    assert service.process_enquiry(source).comparison_id == first.comparison_id
    second = service.reevaluate(first.enquiry_id, revision="metrics-repeat")[0]
    assert second.comparison_id != first.comparison_id
    with factory() as session:
        assert snapshot(session, first.comparison_id) == original
        assert snapshot(session, second.comparison_id)["research_job_ids"] == original["research_job_ids"]
        assert len(session.scalars(select(WorkflowEvent).where(WorkflowEvent.entity_type == "COMPARISON",
            WorkflowEvent.entity_id == first.comparison_id,
            WorkflowEvent.event_type == "SUPPLIER_SEARCH_METRICS")).all()) == 1
    client = TestClient(create_app(factory, clock))
    page = client.get(f"/comparisons/{first.comparison_id}")
    assert page.status_code == 200
    assert "ผลการค้น supplier ณ เวลาประเมิน" in page.text
    assert "ไม่ใช่คะแนนความครบถ้วน" in page.text
    with factory.begin() as session:
        session.execute(delete(WorkflowEvent).where(WorkflowEvent.entity_type == "COMPARISON",
            WorkflowEvent.entity_id == initial, WorkflowEvent.event_type == "SUPPLIER_SEARCH_METRICS"))
    assert "การประเมินเดิมยังไม่มีข้อมูลวัดผล" in client.get(f"/comparisons/{initial}").text
    assert client.get("/comparisons/999999999").status_code == 404
