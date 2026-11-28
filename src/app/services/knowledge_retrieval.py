"""Rank source sections by requested capabilities; retrieval never proves specification compliance."""
import re

from sqlalchemy import func, or_, select, tuple_

from app.parsers.catalogue_context import mentions_reference
from app.persistence.models import (CatalogueKnowledgeLink, ComparisonCandidate, ProductAttributeAssertion,
    ProductDocument, ProductDocumentSection, ProductDocumentVersion, ProductDocumentSearchChunk)
from app.services.supplier_recovery import requested_knowledge_keys

CAPABILITY_TERMS = {
    "recommended_monthly_volume": ["recommended monthly", "monthly print volume", "pages/month", "ปริมาณพิมพ์"],
    "installed_ram_gb": ["ram", "memory", "หน่วยความจำ"], "ssd_gb": ["ssd", "solid state"],
    "screen_size_inches": ["screen", "display", "panel size", "inch"],
    "paper_capacity_sheets": ["paper capacity", "input tray", "sheet", "ถาด"],
    "connection": ["bluetooth", "wireless", "wired", "receiver"],
    "interface": ["hdmi", "usb", "displayport", "nvme", "sata"],
    "keyboard_layout": ["keyboard", "layout", "thai", "ภาษาไทย"],
    "storage_capacity_gb": ["capacity", "storage", "tb", "gb"],
    "cable_length_m": ["cable length", "length", "ความยาวสาย"],
    "connector_type": ["connector", "male", "female", "หัวต่อ"],
}


def ranked_supplier_sections(session, requirements, comparison_id, *, limit=8):
    section, version = ProductDocumentSection, ProductDocumentVersion
    terms = set()
    for key in requested_knowledge_keys(requirements):
        terms.update(CAPABILITY_TERMS.get(key, [key.replace("_", " ")]))
    identifiers = []
    for value in (requirements.exact_sku, requirements.extra_constraints.get("model")):
        if isinstance(value, str) and value.strip():
            identifiers.append(value.strip().casefold())
    for value in (requirements.category, requirements.brand):
        if isinstance(value, str) and value.strip():
            terms.add(value.lower().strip())
    for value in requirements.extra_constraints.values():
        if isinstance(value, str):
            terms.update(word.lower() for word in re.findall(r"[a-zA-Z][a-zA-Z0-9.-]{2,}", value)
                if word.lower() not in {"and", "per", "device", "min", "max"})
    terms = list(dict.fromkeys([*identifiers, *sorted(terms)]))[:40]
    catalogue_ids = select(ComparisonCandidate.catalogue_product_id).where(
        ComparisonCandidate.comparison_id == comparison_id, ComparisonCandidate.catalogue_product_id.is_not(None))
    product_ids = select(CatalogueKnowledgeLink.product_id).where(CatalogueKnowledgeLink.catalogue_product_id.in_(catalogue_ids))
    linked_ids = select(ProductAttributeAssertion.section_id).where(
        ProductAttributeAssertion.product_id.in_(product_ids), ProductAttributeAssertion.status != 'REJECTED')
    linked = set(session.scalars(linked_ids.distinct()))
    chunk = ProductDocumentSearchChunk
    # Reuse the existing indexed search vectors; scoring repeated ILIKE scans of full documents is costly.
    query = func.plainto_tsquery('simple', terms[0] if terms else '')
    for term in terms[1:]:
        query = query.op('||')(func.plainto_tsquery('simple', term))
    matches = session.execute(select(chunk.section_id, func.max(func.ts_rank_cd(chunk.search_vector, query)).label('rank'))
        .join(section, section.id == chunk.section_id).join(version, version.id == section.document_version_id)
        .where(version.is_current.is_(True), chunk.search_vector.op('@@')(query))
        .group_by(chunk.section_id).order_by(func.max(func.ts_rank_cd(chunk.search_vector, query)).desc(), chunk.section_id)
        .limit(513)).all() if terms else []
    candidate_ids = {row.section_id for row in matches[:512]}
    literal_sections = []
    if identifiers:
        # Full-text tokenization can split punctuation in part numbers.
        literal_sections = session.scalars(select(chunk.section_id).distinct()
            .join(section, section.id == chunk.section_id).join(version, version.id == section.document_version_id)
            .where(version.is_current.is_(True), or_(*(chunk.content.op("~*")(
                r"(?<![a-z0-9_./#-])" + re.escape(code) + r"(?![a-z0-9_/#-]|\.[a-z0-9])") for code in identifiers)))
            .order_by(chunk.section_id).limit(513)).all()
        candidate_ids.update(literal_sections[:512])
    # Keep linked evidence available even for an unknown capability with no indexed vocabulary yet.
    candidate_ids.update(sorted(linked)[:512])
    sections = session.execute(select(section, version.id.label('version_id'), ProductDocument.source_url)
        .join(version, version.id == section.document_version_id).join(ProductDocument, ProductDocument.id == version.document_id)
        .where(version.is_current.is_(True), section.id.in_(candidate_ids))).all()
    documents = {}
    identities = {}
    for row in sections:
        content = row[0].content.casefold()
        if any(mentions_reference(content, code) for code in identifiers):
            previous = identities.get(row.version_id)
            if previous is None or row[0].position < previous.position:
                identities[row.version_id] = row[0]
        relevance = sum(term in content for term in terms if term not in identifiers) + (2 if row[0].id in linked else 0)
        score = (relevance, -row[0].position)
        if row.version_id not in documents or score > documents[row.version_id][0]:
            documents[row.version_id] = (score, row)
    rows = sorted(documents.values(), key=lambda entry: (
        entry[1].version_id in identities, entry[0][0], entry[1].version_id), reverse=True)
    rows_to_show = rows[:limit]
    if not rows_to_show:
        return []
    first_positions = select(section.document_version_id, func.min(section.position)).where(
        section.document_version_id.in_([row.version_id for _, row in rows_to_show])).group_by(section.document_version_id)
    first_sections = {s.document_version_id: s for s in session.scalars(select(section).where(
        tuple_(section.document_version_id, section.position).in_(first_positions)))}
    pages = []
    for (relevance, _), row in rows_to_show:
        selected = row[0]
        sections = [selected]
        for context in (identities.get(row.version_id), first_sections.get(row.version_id)):
            if context and all(s.id != context.id for s in sections) and sum(len(s.content) for s in sections) + len(context.content) <= 35000:
                sections.insert(0, context)
        pages.append({"id": f"local-{row.version_id}-{selected.id}", "url": row.source_url,
            "title": "Cached supplier document", "text": "\n\n".join(s.content for s in sections)[:36000],
            "structured_data": [], "status": "captured", "document_version_id": row.version_id,
            "section_ids": [s.id for s in sections], "relevance": relevance,
            "retrieval_has_more": len(rows) > limit or len(matches) > 512 or len(linked) > 512 or len(literal_sections) > 512,
            "text_truncated": sum(len(s.content) for s in sections) > 36000})
    return pages
