from bs4 import BeautifulSoup
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from app.clock import FixedTrialClock
from app.main import create_app
from app.persistence.models import CatalogueKnowledgeLink, Job, KnowledgeProduct, WorkflowEvent
from app.services.jobs import DurableJobQueue
from tests.integration.test_quotations import _selected_comparison


def test_operator_can_research_again_without_duplicate_or_overlapping_work(postgres_session_factory, monkeypatch):
    factory, clock = postgres_session_factory, FixedTrialClock()
    _selected_comparison(factory)
    monkeypatch.setattr("app.services.knowledge_rollout.research_mode_for", lambda _: "active")
    with factory() as session:
        product_id = session.scalar(select(CatalogueKnowledgeLink.product_id))
        original_count = session.scalar(select(func.count()).select_from(Job))
    client = TestClient(create_app(factory, clock))

    def form():
        page = client.get(f"/knowledge/{product_id}")
        assert page.status_code == 200
        return {"request_id": BeautifulSoup(page.text, "html.parser").select_one('input[name="request_id"]')["value"]}

    def submit(data):
        response = client.post(f"/knowledge/{product_id}/research", data=data, follow_redirects=False)
        assert response.status_code == 303 and response.headers["location"] == f"/knowledge/{product_id}"

    first = form()
    submit(first)
    submit(first)
    with factory.begin() as session:
        jobs = session.scalars(select(Job).where(Job.entity_type == "KNOWLEDGE_PRODUCT", Job.entity_id == product_id)).all()
        assert len(jobs) == 1 and jobs[0].status == "PENDING"
        jobs[0].status = "FAILED"
        first_id = jobs[0].id
    submit(first)
    with factory() as session:
        assert session.get(Job, first_id).status == "FAILED"
        assert session.scalar(select(func.count()).select_from(Job)) == original_count + 1
    submit(form())
    with factory.begin() as session:
        new = session.scalar(select(Job).where(Job.entity_id == product_id, Job.id != first_id,
            Job.job_type == "DISCOVER_PRODUCT_DOCUMENTS"))
        new.status = "SUCCEEDED"
        payload = new.payload_json
    child = DurableJobQueue(factory, clock).enqueue("ANALYSE_PRODUCT_DOCUMENT", payload,
        entity_type="KNOWLEDGE_PRODUCT", entity_id=product_id, dedupe_key="operator-active-document")
    waiting_request = form()
    submit(waiting_request)
    with factory.begin() as session:
        session.get(Job, child.id).status = "SUCCEEDED"
    submit(waiting_request)
    with factory() as session:
        assert session.scalar(select(func.count()).select_from(Job)) == original_count + 3
        requests = session.scalars(select(WorkflowEvent).where(WorkflowEvent.event_type == "RESEARCH_REQUESTED").order_by(WorkflowEvent.id)).all()
        assert len(requests) == 3
        assert requests[-1].payload_json["reused"] is True
        assert requests[-1].payload_json["job_id"] == child.id
        assert all(row.payload_json["priority"] == "interactive" for row in requests)
        assert all(row.actor_id == "local-web" for row in requests)
    assert client.post(f"/knowledge/{product_id}/research", data={"request_id": "invalid"}).status_code == 422
    disabled_request = form()
    monkeypatch.setattr("app.services.knowledge_rollout.research_mode_for", lambda _: "off")
    assert client.post(f"/knowledge/{product_id}/research", data=disabled_request).status_code == 409
    assert 'name="request_id"' not in client.get(f"/knowledge/{product_id}").text


def test_historical_identity_cannot_schedule_supplier_research(postgres_session_factory, monkeypatch):
    factory, clock = postgres_session_factory, FixedTrialClock()
    monkeypatch.setattr("app.services.knowledge_rollout.research_mode_for", lambda _: "active")
    with factory.begin() as session:
        product = KnowledgeProduct(identity_key="old", identity_basis="historical", category="Printer", created_at=clock.now())
        session.add(product)
        session.flush()
        product_id = product.id
    response = TestClient(create_app(factory, clock)).post(f"/knowledge/{product_id}/research",
        data={"request_id": "a" * 32})
    assert response.status_code == 409
    with factory() as session:
        assert session.scalar(select(func.count()).select_from(Job)) == 0
