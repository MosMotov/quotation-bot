from fastapi.testclient import TestClient
from sqlalchemy import select

from app.clock import FixedTrialClock
from app.main import create_app
from app.persistence.models import (CatalogueKnowledgeLink, Job, KnowledgeProduct,
    ProductDocumentSection)
from app.services.jobs import DurableJobQueue
from app.services.knowledge_coverage import knowledge_coverage
from app.services.product_knowledge import ProductKnowledgeService
from tests.integration.test_quotations import _selected_comparison


def test_coverage_uses_current_inventory_documents_and_latest_research(postgres_session_factory, tmp_path):
    factory, clock = postgres_session_factory, FixedTrialClock()
    _selected_comparison(factory)
    with factory.begin() as session:
        product_id = session.scalar(select(CatalogueKnowledgeLink.product_id))
        session.add(KnowledgeProduct(identity_key="historical-only", identity_basis="test",
            category="HistoricalOnly", model="Old", created_at=clock.now()))
        before = knowledge_coverage(session)
    queue = DurableJobQueue(factory, clock)
    old = queue.enqueue("DISCOVER_PRODUCT_DOCUMENTS", {"run_key": "old"},
        entity_type="KNOWLEDGE_PRODUCT", entity_id=product_id, dedupe_key="coverage-old")
    queue.enqueue("DISCOVER_PRODUCT_DOCUMENTS", {"run_key": "new"},
        entity_type="KNOWLEDGE_PRODUCT", entity_id=product_id, dedupe_key="coverage-new")
    failed = queue.enqueue("ANALYSE_PRODUCT_DOCUMENT", {"run_key": "new"},
        entity_type="KNOWLEDGE_PRODUCT", entity_id=product_id, dedupe_key="coverage-new-doc")
    old_fallback = queue.enqueue("DISCOVER_PRODUCT_DOCUMENTS", {"run_key": "old", "research_phase": "web_fallback"},
        entity_type="KNOWLEDGE_PRODUCT", entity_id=product_id, dedupe_key="coverage-old-late-fallback")
    with factory.begin() as session:
        session.get(Job, old.id).status = "FAILED"
        session.get(Job, failed.id).status = "FAILED"
        session.get(Job, old_fallback.id).status = "FAILED"
        session.get(Job, old_fallback.id).last_error = "Obsolete error"
    knowledge = ProductKnowledgeService(factory, clock, tmp_path)
    def add_fact(content):
        version = knowledge.store_document("https://example.com/coverage", content, "text/html",
            [{"text": "P100 RAM 16 GB"}])
        with factory() as session:
            section = session.scalar(select(ProductDocumentSection.id).where(
                ProductDocumentSection.document_version_id == version))
        return knowledge.propose(product_id, section, "installed_ram_gb", 16, unit="GB",
            quote="RAM 16 GB", identity_quote="P100", applicability={}, extractor="test")
    first = add_fact(b"original")
    knowledge.review(first, accepted=True, actor="test", note="Fixture")
    second = add_fact(b"revised")
    with factory() as session:
        report = knowledge_coverage(session)
    assert report["totals"]["products"] == before["totals"]["products"]
    assert "HistoricalOnly" not in {row["category"] for row in report["categories"]}
    assert report["totals"]["with_verified"] == 0
    assert report["totals"]["review"] == 1
    assert report["totals"]["working"] >= 1
    assert report["totals"]["failed_jobs"] == 1
    target = next(row for row in report["products"] if row["id"] == product_id)
    assert target["working"] and target["failed_jobs"] == 1
    assert target["last_error"] != "Obsolete error"
    knowledge.review(second, accepted=True, actor="test", note="Current fixture")
    with factory() as session:
        assert knowledge_coverage(session)["totals"]["with_verified"] == 1
    client = TestClient(create_app(factory, clock))
    page = client.get("/knowledge/coverage")
    assert page.status_code == 200
    assert "ไม่ใช่คะแนนความแม่นยำ" in page.text
    assert "/supplier-mappings?status=CONFLICT" in page.text
    assert "HistoricalOnly" not in page.text


def test_settled_unknowns_are_visible_without_claiming_product_failure(postgres_session_factory):
    factory, clock = postgres_session_factory, FixedTrialClock()
    _selected_comparison(factory)
    with factory() as session:
        product_id = session.scalar(select(CatalogueKnowledgeLink.product_id))
    queue = DurableJobQueue(factory, clock)
    parent = queue.enqueue("DISCOVER_PRODUCT_DOCUMENTS", {"run_key": "no-evidence"},
        entity_type="KNOWLEDGE_PRODUCT", entity_id=product_id, dedupe_key="coverage-empty")
    with factory.begin() as session:
        session.get(Job, parent.id).status = "SUCCEEDED"
    with factory() as session:
        report = knowledge_coverage(session, state="SETTLED_WITHOUT_VERIFIED")
        assert report["matching_count"] == 1
        assert [row["id"] for row in report["products"]] == [product_id]
        assert report["products"][0]["without_verified"] == 1
        assert report["products"][0]["failed_jobs"] == 0
    client = TestClient(create_app(factory, clock))
    page = client.get("/knowledge/coverage?state=SETTLED_WITHOUT_VERIFIED")
    assert page.status_code == 200 and f'/knowledge/{product_id}' in page.text
    assert "ไม่ได้หมายความว่าสินค้าไม่ตรงคำขอลูกค้า" in page.text
    assert client.get("/knowledge/coverage?state=INVALID").status_code == 422
    assert client.get("/knowledge/coverage?after_id=-1").status_code == 422


def test_coverage_drilldown_paginates_only_current_matching_products(postgres_session_factory):
    from copy import deepcopy
    from app.persistence.models import CatalogueProduct
    from app.services.product_identity import synchronize_identities

    factory, clock = postgres_session_factory, FixedTrialClock()
    _selected_comparison(factory)
    with factory.begin() as session:
        original_unscheduled = knowledge_coverage(session, state="UNSCHEDULED")["matching_count"]
        original = session.scalar(select(CatalogueProduct))
        values = {column.name: deepcopy(getattr(original, column.name)) for column in CatalogueProduct.__table__.columns
                  if column.name != "id"}
        for index in range(55):
            session.add(CatalogueProduct(**(values | {"sku_normalized": f"UNSCHEDULED-{index}",
                "manufacturer_part_number": None, "product_name": "<script>unsafe</script>"})))
        session.flush()
        synchronize_identities(session, clock.now())
    with factory() as session:
        first = knowledge_coverage(session, state="UNSCHEDULED")
        assert first["matching_count"] == original_unscheduled + 55 and len(first["products"]) == 50 and first["has_more"]
        second = knowledge_coverage(session, state="UNSCHEDULED", after_id=first["next_after_id"])
        assert len(second["products"]) == original_unscheduled + 5 and not second["has_more"]
        assert not ({row["id"] for row in first["products"]} & {row["id"] for row in second["products"]})
    page = TestClient(create_app(factory, clock)).get("/knowledge/coverage?state=UNSCHEDULED")
    assert page.status_code == 200
    assert "<script>unsafe</script>" not in page.text and "&lt;script&gt;unsafe&lt;/script&gt;" in page.text
    assert "state=UNSCHEDULED&amp;" in page.text or "state=UNSCHEDULED&after_id=" in page.text
