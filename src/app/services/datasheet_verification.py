"""Apply independent model checks only to current, unchanged proposed evidence."""
import json
import re

from sqlalchemy import func, select

from app.parsers.codex_datasheet_verifier import supported
from app.parsers.codex_datasheets import DatasheetAnalysis, validate_evidence
from app.persistence.models import (KnowledgeProduct, ProductAttributeAssertion, ProductDocument,
    ProductDocumentSection, ProductDocumentVersion, WorkflowEvent)


def verify_document(knowledge, product_id, version_id, verifier, *, check_active=lambda: None):
    with knowledge.factory() as session:
        product = session.get(KnowledgeProduct, product_id)
        version = session.get(ProductDocumentVersion, version_id)
        if product is None or version is None or not version.is_current:
            raise ValueError("Verification requires current product evidence")
        document = session.get(ProductDocument, version.document_id)
        from app.services.lenovo_psref import sibling_configuration
        if sibling_configuration(document.source_url, product.brand, product.manufacturer_part_number):
            raise ValueError("PSREF sheet belongs to a different manufacturer part number")
        identity = {key: getattr(product, key) for key in
                    ("brand", "model", "manufacturer_part_number", "category", "name", "identity_scope")}
        source = {"url": document.source_url, "kind": document.source_kind}
        rows = session.execute(select(ProductAttributeAssertion, ProductDocumentSection).join(ProductDocumentSection,
            ProductDocumentSection.id == ProductAttributeAssertion.section_id).where(
            ProductAttributeAssertion.product_id == product_id, ProductAttributeAssertion.status == "PROPOSED",
            ProductDocumentSection.document_version_id == version_id).order_by(ProductAttributeAssertion.id)).all()
        document_sections = {row.id: row for row in session.scalars(select(ProductDocumentSection).where(
            ProductDocumentSection.document_version_id == version_id).order_by(ProductDocumentSection.position))}
        cached = {(event.entity_id, event.payload_json.get("evidence_hash")) for event in session.scalars(
            select(WorkflowEvent).where(WorkflowEvent.entity_type == "PRODUCT_ASSERTION",
                WorkflowEvent.entity_id.in_([row.id for row, _ in rows]), WorkflowEvent.event_type == "KNOWLEDGE_MACHINE_CHECK",
                WorkflowEvent.payload_json["verifier"].astext == verifier.revision))}
    verified, checked = 0, 0
    batch, sections, size = [], {}, 0

    def apply_batch():
        nonlocal verified, checked
        if not batch:
            return
        check_active()
        verdicts = verifier.verify(identity, list(sections.values()), batch, source)
        by_id = {row["assertion_id"]: row for row in batch}
        if len(verdicts) != len(batch) or {row.assertion_id for row in verdicts} != set(by_id):
            raise ValueError("Codex verification coverage mismatch")
        for verdict in verdicts:
            check_active()
            fact = by_id[verdict.assertion_id]
            check = {"verifier": verifier.revision, "model": verifier.model,
                "evidence_hash": fact["evidence_hash"], "verdict": verdict.model_dump(mode="json")}
            if supported(verdict, fact, sections[fact["section_id"]]["text"]):
                knowledge.review(fact["assertion_id"], accepted=True, actor=verifier.revision,
                    actor_type="MODEL", note=verdict.reason, expected_status="PROPOSED", verification=check)
                verified += 1
            else:
                with knowledge.factory.begin() as session:
                    assertion = session.get(ProductAttributeAssertion, fact["assertion_id"], with_for_update=True)
                    if assertion.status == "PROPOSED" and assertion.evidence_hash == fact["evidence_hash"]:
                        session.add(WorkflowEvent(entity_type="PRODUCT_ASSERTION", entity_id=assertion.id,
                            event_type="KNOWLEDGE_MACHINE_CHECK", payload_json=check, actor_type="MODEL",
                            actor_id=verifier.revision, created_at=knowledge.clock.now()))
            checked += 1

    for assertion, section in rows:
        # Text-only verification cannot establish that OCR transcribed a scanned number correctly.
        if (section.heading or "").startswith("OCR transcription"):
            continue
        if (assertion.id, assertion.evidence_hash) in cached:
            continue
        fact = {"assertion_id": assertion.id, "section_id": section.id, "key": assertion.attribute_key,
            "value": assertion.value_json, "unit": assertion.unit, "quote": assertion.evidence_quote,
            "identity_quote": assertion.identity_quote, "applicability": assertion.applicability,
            "evidence_hash": assertion.evidence_hash,
            "identity_section_id": assertion.applicability.get("identity_section_id")}
        anchor = document_sections.get(fact["identity_section_id"] or section.id)
        if anchor is None or (anchor.heading or "").startswith("OCR transcription"):
            continue
        context = document_sections.values() if anchor.id != section.id else [section]
        if any((row.heading or "").startswith("OCR transcription") for row in context):
            continue
        context = {row.id: {"id": row.id, "page": row.page_number, "text": row.content} for row in context}
        try:
            validate_evidence(DatasheetAnalysis.model_validate({"facts": [{key: fact[key] for key in
                ("section_id", "key", "value", "unit", "quote", "identity_quote", "identity_section_id")} | {
                "applicability": json.dumps(assertion.applicability, ensure_ascii=False)}], "unresolved": []}),
                identity, list(context.values()))
        except ValueError:
            continue
        if identity["brand"] and not re.search(r"(?<!\w)" + re.escape(identity["brand"]) + r"(?!\w)", anchor.content, re.I):
            continue
        fact_size = len(json.dumps(fact, ensure_ascii=False))
        additional_size = sum(len(json.dumps(value, ensure_ascii=False)) for key, value in context.items() if key not in sections)
        if batch and (len(batch) >= 10 or size + fact_size + additional_size > 100000):
            apply_batch()
            batch, sections, size = [], {}, 0
        additional_size = sum(len(json.dumps(value, ensure_ascii=False)) for key, value in context.items() if key not in sections)
        if size + fact_size + additional_size > 110000:
            continue
        size += fact_size + additional_size
        batch.append(fact)
        sections.update(context)
    apply_batch()
    with knowledge.factory() as session:
        remaining = len(session.scalars(select(ProductAttributeAssertion.id).join(ProductDocumentSection,
            ProductDocumentSection.id == ProductAttributeAssertion.section_id).where(
            ProductAttributeAssertion.product_id == product_id, ProductAttributeAssertion.status == "PROPOSED",
            ProductDocumentSection.document_version_id == version_id)).all())
        verified_total = session.scalar(select(func.count()).select_from(ProductAttributeAssertion).join(ProductDocumentSection,
            ProductDocumentSection.id == ProductAttributeAssertion.section_id).where(
            ProductAttributeAssertion.product_id == product_id, ProductAttributeAssertion.status == "VERIFIED",
            ProductDocumentSection.document_version_id == version_id))
    return {"checked": checked, "verified": verified, "verified_total": verified_total,
            "remaining_proposals": remaining, "verifier": verifier.revision}
