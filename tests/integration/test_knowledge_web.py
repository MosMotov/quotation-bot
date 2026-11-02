from pathlib import Path

from fastapi.testclient import TestClient
from sqlalchemy import select

from app.clock import FixedTrialClock
from app.main import create_app
from app.persistence.models import (KnowledgeProduct, ProductDocumentSection,
    ProductDocumentVersion, WorkflowEvent)
from app.services.product_knowledge import ProductKnowledgeService
from app.services.jobs import DurableJobQueue
from app.services.research_queue import enqueue_product


def test_review_ui_preserves_evidence_and_rejects_stale_actions(postgres_session_factory, tmp_path, monkeypatch):
    factory, clock = postgres_session_factory, FixedTrialClock()
    monkeypatch.chdir(tmp_path)
    with factory.begin() as session:
        product = KnowledgeProduct(identity_key="a"*64, identity_basis="test", brand="Example",
            model="P100", name="Printer P100", category="Printer", created_at=clock.now())
        session.add(product)
        session.flush()
        product_id = product.id
        enqueue_product(session, DurableJobQueue(factory, clock), product)
        session.add(WorkflowEvent(entity_type="KNOWLEDGE_PRODUCT", entity_id=product_id,
            event_type="RESEARCH_DOCUMENT_ANALYSED", payload_json={"outcome": "REVIEW_REQUIRED",
                "unresolved": ["Warranty not stated"]}, created_at=clock.now()))
    knowledge = ProductKnowledgeService(factory, clock)
    content = b'<p>P100 volume 5000 pages</p><script>alert(1)</script>'
    sections = [{"text": "P100 identity cover", "page_number": 1},
                {"text": "volume 5000 pages <script>alert(1)</script>", "page_number": 2}]
    version_id = knowledge.store_document("https://example.com/spec", content, "text/html", sections)
    with factory() as session:
        identity_id, section_id = session.scalars(select(ProductDocumentSection.id).order_by(ProductDocumentSection.position)).all()
    assertion_id = knowledge.propose(product_id, section_id, "recommended_monthly_volume", 5000,
        unit="pages/month/device", quote="volume 5000 pages", identity_quote="P100",
        applicability={"model": "P100", "identity_section_id": identity_id}, extractor="test")
    client = TestClient(create_app(factory, clock))
    assert "Printer P100" in client.get("/knowledge?q=P100").text
    assert "Printer P100" not in client.get("/knowledge?q=unrelated").text
    response = client.get(f"/knowledge/{product_id}")
    assert response.status_code == 200 and "PROPOSED" in response.text
    assert "Warranty not stated" in response.text
    assert "ค้นหาเอกสาร" in response.text and "มีสเปกรอตรวจยืนยัน" in response.text
    assert "<script>alert(1)</script>" not in response.text
    assert "&lt;script&gt;" in response.text
    assert "P100 identity cover" in response.text
    assert "หลักฐานรุ่น · หน้า 1" in response.text and "หน้า 2" in response.text
    download = client.get(f"/knowledge/documents/{version_id}/download")
    assert download.content == content and "attachment" in download.headers["content-disposition"]
    review_url = f"/knowledge/assertions/{assertion_id}/review"
    form = {"decision": "accept", "note": "Confirmed model and volume", "expected_status": "PROPOSED"}
    assert client.post(review_url, data=form, follow_redirects=False).status_code == 303
    assert client.post(review_url, data=form, follow_redirects=False).status_code == 409
    with factory() as session:
        assert knowledge.facts(session, product_id)["recommended_monthly_volume"]["value"] == 5000
        source = knowledge.facts(session, product_id)["recommended_monthly_volume"]["sources"][0]
        assert source["page"] == 2 and source["identity_page"] == 1
        assert source["identity_section_id"] == identity_id
        events = session.scalars(select(WorkflowEvent).where(WorkflowEvent.event_type == "KNOWLEDGE_REVIEWED")).all()
        assert len(events) == 1 and events[0].actor_id == "local-web"
    knowledge.store_document("https://example.com/spec", b"changed", "text/html", sections)
    form["expected_status"] = "VERIFIED"
    assert client.post(review_url, data=form).status_code == 409
    form["decision"] = "reject"
    assert client.post(review_url, data=form, follow_redirects=False).status_code == 303
    with factory() as session:
        path = session.get(ProductDocumentVersion, version_id).stored_path
    Path(path).write_bytes(b"tampered")
    assert client.get(f"/knowledge/documents/{version_id}/download").status_code == 409
    assert client.get("/knowledge/999999").status_code == 404
