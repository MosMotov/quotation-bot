from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import func, select, text

from app.clock import FixedTrialClock
from app.main import create_app
from app.persistence.models import ProductDocumentSection, ProductDocumentSearchChunk
from app.services.document_search import search_document_sections
from app.services.product_knowledge import ProductKnowledgeService


def store(service, name, sections):
    return service.store_document(f"https://maker.example/{name}", "\n".join(sections).encode(),
        "text/html", [{"text": value, "page_number": index + 1} for index, value in enumerate(sections)])


def test_search_covers_full_sections_boundaries_thai_and_current_versions(postgres_session_factory, tmp_path):
    factory = postgres_session_factory
    service = ProductKnowledgeService(factory, FixedTrialClock(), tmp_path)
    long_text = "alpha " + "padding " * 27000 + "終端 ปริมาณพิมพ์แนะนำ 3000 monthly omega"
    old = store(service, "long", [long_text])
    boundary = store(service, "boundary", ["x " * 3998 + "BoundaryIdentifier printer"])
    store(service, "separate", ["alpha alone", "omega alone"])
    with factory() as session:
        result = search_document_sections(session, "alpha omega")
        assert [row["version_id"] for row in result["rows"]] == [old]
        assert result["rows"][0]["page"] == 1
        assert search_document_sections(session, "ปริมาณพิมพ์แนะนำ 3000")["rows"][0]["version_id"] == old
        assert search_document_sections(session, "BoundaryIdentifier")["rows"][0]["version_id"] == boundary
        assert search_document_sections(session, "missingkeyword")["rows"] == []
        assert session.scalar(select(func.count()).select_from(ProductDocumentSearchChunk)) > 20
    new = store(service, "long", ["replacement monthly volume 5000"])
    with factory() as session:
        assert search_document_sections(session, "alpha omega")["rows"] == []
        assert search_document_sections(session, "replacement")["rows"][0]["version_id"] == new
        assert search_document_sections(session, "replacement", version_id=boundary)["rows"] == []


def test_search_pagination_and_html_are_safe(postgres_session_factory, tmp_path):
    factory, clock = postgres_session_factory, FixedTrialClock()
    service = ProductKnowledgeService(factory, clock, tmp_path)
    store(service, "pages", [f"printer model {index} <script>alert(1)</script>" for index in range(28)])
    client = TestClient(create_app(factory, clock))
    with factory() as session:
        first = search_document_sections(session, "printer", limit=25)
        second = search_document_sections(session, "printer", after_id=first["rows"][-1]["section_id"])
        assert first["has_more"] and len(first["rows"]) == 25
        assert not second["has_more"] and len(second["rows"]) == 3
        assert not {row["section_id"] for row in first["rows"]} & {row["section_id"] for row in second["rows"]}
        assert search_document_sections(session, "%")["rows"] == []
        assert search_document_sections(session, "' OR 1=1 --")["rows"] == []
    response = client.get("/knowledge/search", params={"q": "printer"})
    assert response.status_code == 200
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in response.text
    assert "<script>alert(1)</script>" not in response.text
    detail = client.get(f"/knowledge/sections/{first['rows'][0]['section_id']}")
    assert detail.status_code == 200 and "&lt;script&gt;" in detail.text
    assert client.get("/knowledge/search", params={"q": " ".join(str(i) for i in range(21))}).status_code == 422
    assert client.get("/knowledge/sections/99999999").status_code == 404


def test_model_identity_and_spec_on_separate_pages_beat_similar_sku(postgres_session_factory, tmp_path):
    from app.domain.schemas import RequirementSet
    from app.services.knowledge_retrieval import ranked_supplier_sections
    factory = postgres_session_factory
    service = ProductKnowledgeService(factory, FixedTrialClock(), tmp_path)
    wanted = store(service, "correct", ["รุ่นP-300/TH", "Recommended monthly print volume 3000 pages/month"])
    store(service, "other", ["P-300/TH-XL printer recommended monthly print volume 6000 pages/month"])
    with factory() as session:
        requirement = RequirementSet(request_type="EXACT_SKU", exact_sku="P-300/TH", quantity=2,
            extra_constraints={"monthly_print_volume": 3000})
        page = ranked_supplier_sections(session, requirement, 0, limit=1)[0]
        assert page["document_version_id"] == wanted and len(page["section_ids"]) == 2
        assert "P-300/TH" in page["text"] and "3000 pages/month" in page["text"]


def test_migration_backfills_without_rewriting_sources_and_refreshes_index(postgres_session_factory, tmp_path):
    factory = postgres_session_factory
    service = ProductKnowledgeService(factory, FixedTrialClock(), tmp_path)
    store(service, "backfill", ["original searchable text"])
    with factory() as session:
        before = [(row.id, row.content, row.document_version_id) for row in session.scalars(select(ProductDocumentSection))]
    command.downgrade(Config("alembic.ini"), "8a10b3c9e621")
    command.upgrade(Config("alembic.ini"), "head")
    with factory.begin() as session:
        assert [(row.id, row.content, row.document_version_id) for row in session.scalars(select(ProductDocumentSection))] == before
        assert search_document_sections(session, "original")["rows"]
        row = session.get(ProductDocumentSection, before[0][0])
        row.content = "changed searchable text"
        session.flush()
        assert not search_document_sections(session, "original")["rows"]
        assert search_document_sections(session, "changed")["rows"]
        session.execute(text("SET LOCAL enable_seqscan = off"))
        plan = session.execute(text("EXPLAIN SELECT section_id FROM product_document_search_chunks "
            "WHERE search_vector @@ plainto_tsquery('simple', 'changed')")).scalars().all()
        assert "ix_document_search_vector" in " ".join(plan)
        literal_plan = session.execute(text("EXPLAIN SELECT section_id FROM product_document_search_chunks "
            "WHERE content ILIKE '%changed%'")).scalars().all()
        assert "ix_document_search_literal" in " ".join(literal_plan)
        session.delete(row)
        session.flush()
        assert session.scalar(select(func.count()).select_from(ProductDocumentSearchChunk)) == 0
