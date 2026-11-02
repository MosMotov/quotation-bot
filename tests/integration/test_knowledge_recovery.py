"""Destructive recovery drills are restricted to the isolated local test database."""
import hashlib
import json
import subprocess
from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import inspect, select, text

from app.clock import FixedTrialClock
from app.persistence.models import KnowledgeProduct, ProductDocumentSection, ProductDocumentVersion
from app.services.product_identity import synchronize_identities
from app.services.product_knowledge import ProductKnowledgeService
from app.services.quotations import QuotationService
from tests.integration.test_quotations import _selected_comparison


KNOWLEDGE_TABLES = {"knowledge_products", "catalogue_knowledge_links", "supplier_products", "product_documents",
                    "product_document_versions", "product_document_sections", "product_attribute_assertions"}


def table_fingerprints(engine, tables):
    quote = engine.dialect.identifier_preparer.quote
    with engine.connect() as connection:
        return {table: hashlib.sha256(json.dumps(sorted(connection.scalars(text(
            f"SELECT to_jsonb(t)::text FROM {quote(table)} AS t")).all())).encode()).hexdigest()
            for table in sorted(tables)}


def approved_fixture(factory):
    comparison_id = _selected_comparison(factory)
    service = QuotationService(factory, FixedTrialClock())
    draft = service.confirm_offer(comparison_id)
    service.approve(draft.version_id, draft.content_hash, "recovery-test")


def sequence_state(engine):
    quote = engine.dialect.identifier_preparer.quote
    with engine.connect() as connection:
        return {name: tuple(connection.execute(text(f"SELECT last_value, is_called FROM {quote(name)}")).one())
                for name in inspect(engine).get_sequence_names()}


def test_additive_knowledge_migration_preserves_all_existing_business_rows(postgres_session_factory):
    factory, clock = postgres_session_factory, FixedTrialClock()
    approved_fixture(factory)
    engine = factory.kw["bind"]
    assert engine.url.database.endswith("_test")
    # Prepare a populated pre-knowledge schema only in the disposable database.
    command.downgrade(Config("alembic.ini"), "c3f817d920ab")
    legacy = set(inspect(engine).get_table_names()) - {"alembic_version"}
    assert not legacy.intersection(KNOWLEDGE_TABLES)
    before = table_fingerprints(engine, legacy)
    command.upgrade(Config("alembic.ini"), "head")
    assert table_fingerprints(engine, legacy) == before
    assert KNOWLEDGE_TABLES <= set(inspect(engine).get_table_names())
    with factory.begin() as session:
        coverage = synchronize_identities(session, clock.now())
    assert coverage["catalogue_rows"] == coverage["linked_catalogue_rows"] > 0
    assert coverage["current_supplier_products"] > 0
    # Backfill may append its own audit events, but cannot rewrite business records.
    unchanged = legacy - {"workflow_events"}
    assert table_fingerprints(engine, unchanged) == {key: before[key] for key in unchanged}


def test_database_and_evidence_backup_restore_exactly(postgres_session_factory, tmp_path):
    factory, clock = postgres_session_factory, FixedTrialClock()
    engine = factory.kw["bind"]
    url = engine.url
    assert url.database.endswith("_test") and url.host in {"127.0.0.1", "localhost"} and url.port == 5432
    approved_fixture(factory)
    knowledge = ProductKnowledgeService(factory, clock, tmp_path / "evidence")
    with factory() as session:
        product = session.scalar(select(KnowledgeProduct).where(KnowledgeProduct.model.is_not(None)))
    source = f"{product.model} has a test capacity of 5000 pages."
    version_id = knowledge.store_document("https://example.com/recovery", source.encode(), "text/html", [{"text": source}])
    with factory() as session:
        section_id = session.scalar(select(ProductDocumentSection.id).where(ProductDocumentSection.document_version_id == version_id))
        artifact = Path(session.get(ProductDocumentVersion, version_id).stored_path)
    assertion = knowledge.propose(product.id, section_id, "test_capacity", 5000, unit="pages",
        quote="test capacity of 5000 pages", identity_quote=product.model, applicability={}, extractor="recovery-test")
    knowledge.review(assertion, accepted=True, actor="recovery-test", note="Synthetic source checked", expected_status="PROPOSED")
    tables = set(inspect(engine).get_table_names())
    before = table_fingerprints(engine, tables)
    sequences = sequence_state(engine)
    prefix = ["docker", "compose", "exec", "-T", "postgres"]
    archive = subprocess.run([*prefix, "pg_dump", "-U", url.username, "-d", url.database, "-Fc", "--no-owner"],
        capture_output=True, check=True, timeout=60).stdout
    assert archive.startswith(b"PGDMP")
    archive_path = tmp_path / "database.dump"
    archive_path.write_bytes(archive)
    evidence_backup = tmp_path / "evidence-backup.html"
    evidence_backup.write_bytes(artifact.read_bytes())
    artifact.relative_to(tmp_path.resolve())
    artifact.unlink()
    with engine.begin() as connection:
        connection.execute(text("UPDATE product_attribute_assertions SET status='REJECTED'"))
        connection.execute(text("SELECT nextval(pg_get_serial_sequence('product_attribute_assertions', 'id'))"))
    assert table_fingerprints(engine, tables) != before
    assert sequence_state(engine) != sequences
    subprocess.run([*prefix, "pg_restore", "-U", url.username, "-d", url.database,
        "--clean", "--if-exists", "--no-owner", "--exit-on-error"], input=archive_path.read_bytes(),
        capture_output=True, check=True, timeout=60)
    artifact.write_bytes(evidence_backup.read_bytes())
    engine.dispose()
    assert table_fingerprints(engine, tables) == before
    assert sequence_state(engine) == sequences
    with factory() as session:
        version = session.get(ProductDocumentVersion, version_id)
        assert hashlib.sha256(artifact.read_bytes()).hexdigest() == version.sha256
        assert knowledge.facts(session, product.id)["test_capacity"]["value"] == 5000
