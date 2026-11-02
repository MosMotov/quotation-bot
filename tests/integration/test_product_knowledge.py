from sqlalchemy import func, select
import pytest

from app.clock import FixedTrialClock
from app.persistence.models import (CatalogueKnowledgeLink, CatalogueProduct, CatalogueVersion, KnowledgeProduct,
    SupplierObservation, SupplierProduct, ProductDocumentSection, ProductAttributeAssertion)
from app.services.product_identity import synchronize_identities
from app.services.product_knowledge import ProductKnowledgeService
from tests.integration.test_quotations import _selected_comparison


def test_document_analysis_persists_only_reviewable_idempotent_proposals(postgres_session_factory, tmp_path):
    from app.parsers.codex_datasheets import DatasheetAnalysis
    from unittest.mock import Mock

    factory = postgres_session_factory
    _selected_comparison(factory)
    with factory.begin() as session:
        product = session.scalar(select(KnowledgeProduct))
        product.model = "X100"
        product_id = product.id
    service = ProductKnowledgeService(factory, FixedTrialClock(), tmp_path)
    version = service.store_document("https://example.com/spec", b"<p>X100 volume 5000 pages</p>",
        "text/html", [{"text": "X100 volume 5000 pages"}])
    with factory() as session:
        section_id = session.scalar(select(ProductDocumentSection.id).where(
            ProductDocumentSection.document_version_id == version))
    analyser = Mock()
    analyser.analyse.return_value = DatasheetAnalysis.model_validate({"facts": [{
        "section_id": section_id, "key": "recommended_monthly_volume", "value": 5000,
        "unit": "pages/month/device", "quote": "volume 5000 pages", "identity_quote": "X100",
        "applicability": "X100 specification"}], "unresolved": ["Warranty not stated"]})
    result = service.analyse_document(product_id, version, analyser)
    assert service.analyse_document(product_id, version, analyser) == result
    assert result["unresolved"] == ["Warranty not stated"]
    with factory() as session:
        assertion = session.get(ProductAttributeAssertion, result["assertion_ids"][0])
        assert assertion.status == "PROPOSED"
        assert service.facts(session, product_id) == {}
    service.review(assertion.id, accepted=True, actor="test", note="Confirmed model and volume")
    with factory() as session:
        assert service.facts(session, product_id)["recommended_monthly_volume"]["value"] == 5000


def test_identity_backfill_preserves_unknown_supplier_skus_and_is_idempotent(postgres_session_factory):
    factory = postgres_session_factory
    _selected_comparison(factory)
    now = FixedTrialClock().now()
    with factory.begin() as session:
        source = session.scalar(select(SupplierObservation))
        values = {c.name: getattr(source, c.name) for c in SupplierObservation.__table__.columns if c.name != "id"}
        values.update(sku_normalized="NEW-UNMAPPED", sku_raw="NEW-UNMAPPED", observation_hash="f" * 64)
        session.add(SupplierObservation(**values))
        session.flush()
        first = synchronize_identities(session, now)
        second = synchronize_identities(session, now)
        assert first == second
        assert first["catalogue_rows"] == first["linked_catalogue_rows"]
        assert first["PENDING"] >= 1
        pending = session.scalar(select(SupplierProduct).where(SupplierProduct.sku_normalized == "NEW-UNMAPPED"))
        assert pending.mapping_status == "PENDING" and pending.product_id is None
        assert session.scalar(select(func.count()).select_from(CatalogueKnowledgeLink)) == first["catalogue_rows"]


def test_catalogue_versions_reuse_identity_without_rewriting_history(postgres_session_factory):
    factory = postgres_session_factory
    _selected_comparison(factory)
    now = FixedTrialClock().now()
    with factory.begin() as session:
        product = session.scalar(select(CatalogueProduct))
        original_link = session.get(CatalogueKnowledgeLink, product.id).product_id
        old_version = session.get(CatalogueVersion, product.catalogue_version_id)
        old_version.is_current = False
        session.flush()
        version = CatalogueVersion(original_filename="revision.xlsx", file_sha256="a"*64,
            stored_path="revision.xlsx", status="COMPLETED", published_at=now,
            effective_from=now, is_current=True, created_at=now)
        session.add(version)
        session.flush()
        values = {c.name: getattr(product, c.name) for c in CatalogueProduct.__table__.columns
                  if c.name != "id" and c.computed is None}
        values.update(catalogue_version_id=version.id, product_name="Updated display name")
        revised = CatalogueProduct(**values)
        session.add(revised)
        session.flush()
        synchronize_identities(session, now)
        assert session.get(CatalogueKnowledgeLink, revised.id).product_id == original_link
        assert session.get(CatalogueKnowledgeLink, product.id).product_id == original_link
        assert product.product_name != revised.product_name


def test_documents_require_real_quotes_and_do_not_apply_proposals(postgres_session_factory, tmp_path):
    factory = postgres_session_factory
    _selected_comparison(factory)
    with factory() as session:
        product_id = session.scalar(select(KnowledgeProduct.id))
    service = ProductKnowledgeService(factory, FixedTrialClock(), tmp_path)
    sections = [{"page_number": 1, "text": "Printer P100 recommended volume 5000 pages/month"}]
    version = service.store_document("https://manufacturer.example/p100.pdf", b"document bytes", "application/pdf", sections)
    assert service.store_document("https://manufacturer.example/p100.pdf", b"document bytes", "application/pdf", sections) == version
    with factory() as session:
        section_id = session.scalar(select(ProductDocumentSection.id).where(ProductDocumentSection.document_version_id == version))
    with pytest.raises(ValueError, match="quotes"):
        service.propose(product_id, section_id, "recommended_monthly_volume", 5000,
            quote="invented", identity_quote="Printer P100", applicability={}, extractor="test")
    kwargs = dict(unit="pages/month/device", quote="recommended volume 5000 pages/month",
                  identity_quote="Printer P100", applicability={"model": "P100"}, extractor="test")
    assertion = service.propose(product_id, section_id, "recommended_monthly_volume", 5000, **kwargs)
    assert service.propose(product_id, section_id, "recommended_monthly_volume", 5000, **kwargs) == assertion
    with factory.begin() as session:
        assert service.facts(session, product_id) == {}
        session.get(ProductAttributeAssertion, assertion).status = "VERIFIED"
    with factory() as session:
        fact = service.facts(session, product_id)["recommended_monthly_volume"]
        assert fact["value"] == 5000 and fact["status"] == "verified"
    service.store_document("https://manufacturer.example/p100.pdf", b"revised document", "application/pdf", sections)
    with factory() as session:
        assert service.facts(session, product_id) == {}
    service.store_document("https://manufacturer.example/p100.pdf", b"document bytes", "application/pdf", sections)
    with factory() as session:
        assert service.facts(session, product_id)["recommended_monthly_volume"]["value"] == 5000
