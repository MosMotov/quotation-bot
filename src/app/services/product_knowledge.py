"""Immutable source documents and reviewable product facts."""
import hashlib
import json
import re
import shutil
from pathlib import Path

from sqlalchemy import select, text, update
from sqlalchemy.orm import load_only

from app.persistence.models import (KnowledgeProduct, ProductAttributeAssertion, ProductDocument,
    ProductDocumentSection, ProductDocumentVersion, WorkflowEvent)
from app.services.public_web import public_url


def contains_quote(quote, source):
    return bool(quote and " ".join(quote.split()) in " ".join(source.split()))


def identity_section(session, section, applicability):
    identifier = applicability.get("identity_section_id", section.id)
    if type(identifier) is not int:
        raise ValueError("Identity evidence requires a section ID")
    identity = session.get(ProductDocumentSection, identifier)
    if identity is None or identity.document_version_id != section.document_version_id:
        raise ValueError("Identity and specification must come from the same document version")
    return identity


class ProductKnowledgeService:
    def __init__(self, factory, clock, artifact_dir="data/product-knowledge", *, ocr=None):
        self.factory, self.clock = factory, clock
        self.artifact_dir = Path(artifact_dir).resolve()
        self.ocr = ocr

    def capture_document(self, source_url, *, source_kind="unclassified"):
        from app.services.datasheet_capture import extract_sections, fetch_document
        from app.services.lenovo_psref import capture_model, page_model

        code = page_model(source_url)
        if code:
            captured = capture_model(source_url, code)
            source_kind = "manufacturer"
        else:
            captured = fetch_document(source_url)
        sections = extract_sections(captured["content"], captured["media_type"], ocr=self.ocr)
        return self.store_document(captured["url"], captured["content"], captured["media_type"],
                                   sections, source_kind=source_kind)

    def analyse_document(self, product_id, version_id, analyser, *, requested_keys=()):
        from app.parsers.codex_datasheets import filter_evidence
        from app.services.lenovo_psref import sibling_configuration

        with self.factory() as session:
            product = session.get(KnowledgeProduct, product_id)
            version = session.get(ProductDocumentVersion, version_id)
            if product is None or version is None or not version.is_current:
                raise ValueError("An existing product and current document version are required")
            if sibling_configuration(session.get(ProductDocument, version.document_id).source_url,
                                     product.brand, product.manufacturer_part_number):
                raise ValueError("PSREF sheet belongs to a different manufacturer part number")
            identity = {key: getattr(product, key) for key in
                        ("brand", "model", "manufacturer_part_number", "name", "category", "identity_scope")}
            sections = [{"id": row.id, "text": row.content, "page": row.page_number, "heading": row.heading}
                for row in session.scalars(select(ProductDocumentSection).where(
                    ProductDocumentSection.document_version_id == version_id)
                    .order_by(ProductDocumentSection.position))]
        # Keep full source sections: clipping can separate model columns from their values.
        batches, batch, size = [], [], 0
        for section in sections:
            section_size = len(json.dumps(section, ensure_ascii=False))
            if section_size > 100000:
                raise ValueError("Document section exceeds analysis limit")
            if batch and size + section_size > 100000:
                batches.append(batch)
                batch, size = [], 0
            batch.append(section)
            size += section_size
        if batch:
            batches.append(batch)
        assertions, unresolved = [], []
        for batch in batches:
            result = filter_evidence(analyser.analyse(identity, batch, requested_keys), identity, batch)
            for fact in result.facts:
                assertions.append(self.propose(product_id, fact.section_id, fact.key, fact.value,
                    unit=fact.unit, quote=fact.quote, identity_quote=fact.identity_quote,
                    applicability={"explanation": fact.applicability,
                        **({"identity_section_id": fact.identity_section_id} if fact.identity_section_id else {})},
                    extractor="codex-datasheet-v3"))
            unresolved.extend(result.unresolved)
        return {"assertion_ids": sorted(set(assertions)), "unresolved": unresolved}

    def cached_document_version(self, version_id, source_url):
        with self.factory() as session:
            row = session.execute(select(ProductDocumentVersion, ProductDocument)
                .join(ProductDocument, ProductDocument.id == ProductDocumentVersion.document_id)
                .where(ProductDocumentVersion.id == version_id)).first()
            if row is None or not row[0].is_current or row[1].source_url != source_url:
                raise ValueError("Cached document is missing, superseded or has a different source")
            version = row[0]
            path = Path(version.stored_path).resolve()
            if (not path.is_relative_to(self.artifact_dir) or not path.is_file()
                    or hashlib.sha256(path.read_bytes()).hexdigest() != version.sha256):
                raise ValueError("Cached document evidence is unavailable or has changed")
            return version.id

    def store_document(self, source_url, content, media_type, sections, *, source_kind="manufacturer"):
        if not public_url(source_url):
            raise ValueError("Document requires a public source URL")
        if not content or len(content) > 20_000_000:
            raise ValueError("Document must contain between 1 byte and 20 MB")
        if media_type not in {"application/pdf", "text/html"}:
            raise ValueError("Only PDF and HTML documents are supported")
        if not sections or any(not isinstance(row.get("text"), str) or not row["text"].strip() for row in sections):
            raise ValueError("Readable document sections are required")
        if len(sections) > 1000 or sum(len(row["text"]) for row in sections) > 2_000_000:
            raise ValueError("Document extraction exceeds the section/text limit")
        digest = hashlib.sha256(content).hexdigest()
        suffix = ".pdf" if media_type == "application/pdf" else ".html"
        path = self.artifact_dir / digest[:2] / (digest + suffix)
        path.parent.mkdir(parents=True, exist_ok=True)
        if not path.exists() and shutil.disk_usage(path.parent).free < len(content) + 512 * 1024**2:
            raise ValueError("Storage reserve: at least 512 MiB must remain after saving a datasheet")
        try:
            with path.open("xb") as file:
                file.write(content)
        except FileExistsError:
            if hashlib.sha256(path.read_bytes()).hexdigest() != digest:
                raise ValueError("Stored document content has changed") from None
        with self.factory.begin() as session:
            session.execute(text("SELECT pg_advisory_xact_lock(853107193)"))
            doc = session.scalar(select(ProductDocument).where(ProductDocument.source_url == source_url))
            if doc is None:
                doc = ProductDocument(source_url=source_url, source_kind=source_kind, created_at=self.clock.now())
                session.add(doc)
                session.flush()
            version = session.scalar(select(ProductDocumentVersion).where(
                ProductDocumentVersion.document_id == doc.id, ProductDocumentVersion.sha256 == digest))
            session.execute(update(ProductDocumentVersion).where(ProductDocumentVersion.document_id == doc.id)
                .values(is_current=False))
            if version:
                version.is_current = True
                return version.id
            version = ProductDocumentVersion(document_id=doc.id, sha256=digest, stored_path=str(path),
                media_type=media_type, fetched_at=self.clock.now(), extraction_status="EXTRACTED", is_current=True)
            session.add(version)
            session.flush()
            for position, section in enumerate(sections):
                session.add(ProductDocumentSection(document_version_id=version.id, position=position,
                    page_number=section.get("page_number"), heading=section.get("heading"), content=section["text"]))
            return version.id

    def propose(self, product_id, section_id, key, value, *, unit=None, quote, identity_quote,
                applicability, extractor):
        if not re.fullmatch(r"[a-z][a-z0-9_]*", key):
            raise ValueError("Attribute key must be a canonical English identifier")
        if value is None:
            raise ValueError("Unknown facts must not become assertions")
        encoded = json.dumps([value, unit, quote, identity_quote, applicability], sort_keys=True,
                             ensure_ascii=False, allow_nan=False)
        digest = hashlib.sha256(encoded.encode()).hexdigest()
        with self.factory.begin() as session:
            session.execute(text("SELECT pg_advisory_xact_lock(853107194)"))
            section = session.get(ProductDocumentSection, section_id)
            product = session.get(KnowledgeProduct, product_id)
            if product is None or section is None:
                raise ValueError("Product and evidence section must exist")
            identity = identity_section(session, section, applicability)
            if not contains_quote(quote, section.content) or not contains_quote(identity_quote, identity.content):
                raise ValueError("Fact and identity quotes must appear in the cited section")
            existing = session.scalar(select(ProductAttributeAssertion).where(
                ProductAttributeAssertion.product_id == product_id, ProductAttributeAssertion.section_id == section_id,
                ProductAttributeAssertion.attribute_key == key, ProductAttributeAssertion.evidence_hash == digest))
            if existing:
                return existing.id
            assertion = ProductAttributeAssertion(product_id=product_id, section_id=section_id,
                attribute_key=key, value_json=value, unit=unit, evidence_quote=quote, identity_quote=identity_quote,
                applicability=applicability, evidence_hash=digest, status="PROPOSED", extractor=extractor,
                created_at=self.clock.now())
            session.add(assertion)
            session.flush()
            return assertion.id

    @staticmethod
    def facts(session, product_id):
        return ProductKnowledgeService.facts_many(session, [product_id]).get(product_id, {})

    def review(self, assertion_id, *, accepted, actor, note, expected_status=None, actor_type="OPERATOR", verification=None):
        if not actor.strip() or not note.strip():
            raise ValueError("A reviewer and review note are required")
        with self.factory.begin() as session:
            assertion = session.get(ProductAttributeAssertion, assertion_id, with_for_update=True)
            if assertion is None:
                raise ValueError("Unknown assertion")
            if expected_status is not None and assertion.status != expected_status:
                raise ValueError("This assertion was reviewed by another request; reload before reviewing")
            section = session.get(ProductDocumentSection, assertion.section_id)
            version = session.get(ProductDocumentVersion, section.document_version_id)
            if accepted:
                if not version.is_current:
                    raise ValueError("The document has been superseded")
                path = Path(version.stored_path).resolve()
                if not path.is_relative_to(self.artifact_dir) or hashlib.sha256(path.read_bytes()).hexdigest() != version.sha256:
                    raise ValueError("Document evidence has changed")
                identity = identity_section(session, section, assertion.applicability)
                if not contains_quote(assertion.evidence_quote, section.content) or not contains_quote(assertion.identity_quote, identity.content):
                    raise ValueError("Source evidence could not be verified")
            previous = assertion.status
            assertion.status = "VERIFIED" if accepted else "REJECTED"
            event = WorkflowEvent(entity_type="PRODUCT_ASSERTION", entity_id=assertion.id,
                event_type="KNOWLEDGE_REVIEWED", payload_json={"previous_status": previous,
                    "status": assertion.status, "note": note, "evidence_hash": assertion.evidence_hash},
                actor_type=actor_type, actor_id=actor, created_at=self.clock.now())
            if verification is not None:
                event.payload_json = {**event.payload_json, "verification": verification}
            session.add(event)
            session.flush()
            if previous != assertion.status:
                from app.services.jobs import DurableJobQueue
                from app.services.research_queue import enqueue_evidence_reevaluations
                enqueue_evidence_reevaluations(session, DurableJobQueue(self.factory, self.clock),
                    assertion.product_id, revision=f"evidence-review:{event.id}", changed_attribute=assertion.attribute_key)

    @staticmethod
    def facts_many(session, product_ids):
        latest = select(ProductDocumentVersion.id).where(ProductDocumentVersion.is_current.is_(True))
        rows = session.execute(select(ProductAttributeAssertion, ProductDocumentSection, ProductDocument.source_url)
            .join(ProductDocumentSection,
            ProductDocumentSection.id == ProductAttributeAssertion.section_id).where(
            ProductAttributeAssertion.product_id.in_(product_ids),
            ProductAttributeAssertion.status.in_(["VERIFIED", "CONFLICT"]),
            ProductDocumentSection.document_version_id.in_(latest))
            .join(ProductDocumentVersion, ProductDocumentVersion.id == ProductDocumentSection.document_version_id)
            .join(ProductDocument, ProductDocument.id == ProductDocumentVersion.document_id)).all()
        anchor_ids = {row.applicability.get("identity_section_id", section.id) for row, section, _ in rows}
        anchors = {section.id: section for _, section, _ in rows}
        missing = anchor_ids - anchors.keys()
        if missing:
            anchors.update((s.id, s) for s in session.scalars(select(ProductDocumentSection).where(
                ProductDocumentSection.id.in_(missing)).options(load_only(ProductDocumentSection.page_number))))
        grouped = {}
        for row, section, url in rows:
            grouped.setdefault((row.product_id, row.attribute_key), []).append((row, section, url))
        result = {}
        for (product_id, key), evidence in grouped.items():
            assertions = [item[0] for item in evidence]
            from app.services.knowledge_consistency import consistent_assertion
            consistent = consistent_assertion(key, assertions)
            conflict = consistent is None
            result.setdefault(product_id, {})[key] = {"status": "conflict" if conflict else "verified",
                "value": None if conflict else consistent.value_json,
                "unit": None if conflict else consistent.unit,
                "assertion_ids": [r.id for r in assertions],
                "sources": [{"assertion_id": row.id, "url": url, "page": section.page_number,
                    "quote": row.evidence_quote, "identity_quote": row.identity_quote,
                    "identity_section_id": row.applicability.get("identity_section_id", section.id),
                    "identity_page": anchors[row.applicability.get("identity_section_id", section.id)].page_number,
                    "document_version_id": section.document_version_id} for row, section, url in evidence]}
        return result
