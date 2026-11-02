"""Retrieve source passages; search matches never establish product applicability."""
import re

from sqlalchemy import exists, func, or_, select

from app.persistence.models import (ProductAttributeAssertion, ProductDocument, ProductDocumentSection,
    ProductDocumentSearchChunk, ProductDocumentVersion)


def search_document_sections(session, query, *, after_id=0, limit=25, version_id=None):
    terms = list(dict.fromkeys(query.split()))
    if len(query) > 200 or len(terms) > 20:
        raise ValueError("ใช้คำค้นไม่เกิน 200 ตัวอักษรและ 20 คำ")
    if not terms:
        return {"rows": [], "has_more": False}
    if not 1 <= limit <= 50 or after_id < 0:
        raise ValueError("Invalid search page")
    section, chunk, version, document = (ProductDocumentSection, ProductDocumentSearchChunk,
        ProductDocumentVersion, ProductDocument)
    start = func.greatest(func.strpos(func.lower(section.content), terms[0].lower()) - 100, 1)
    statement = select(section.id.label("section_id"), version.id.label("version_id"),
        section.page_number.label("page"), section.heading, document.source_url, version.fetched_at,
        func.substr(section.content, start, 700).label("excerpt"), start.label("excerpt_start"),
        func.length(section.content).label("content_length")).select_from(section).join(version,
        version.id == section.document_version_id).join(document,
        document.id == version.document_id).where(version.is_current.is_(True), section.id > after_id)
    if version_id is not None:
        statement = statement.where(version.id == version_id)
    for term in terms:
        literal = "%" + term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        # All terms must occur in the same original section, even across chunk boundaries.
        statement = statement.where(exists(select(1).where(chunk.section_id == section.id, or_(
            chunk.search_vector.op("@@")(func.plainto_tsquery("simple", term)),
            chunk.content.ilike(literal, escape="\\")))))
    matches = session.execute(statement.order_by(section.id).limit(limit + 1)).mappings().all()
    rows = []
    for match in matches[:limit]:
        row = dict(match)
        start, length = row.pop("excerpt_start"), row.pop("content_length")
        row["excerpt"] = ("…" if start > 1 else "") + row["excerpt"] + ("…" if start + 699 < length else "")
        rows.append(row)
    return {"rows": rows, "has_more": len(matches) > limit}


def cached_product_documents(session, product, *, limit=8):
    identifiers = {value.strip() for value in (product.manufacturer_part_number, product.model)
                   if value and value.strip() and len(value.strip()) <= 200}
    if not identifiers:
        return {"rows": [], "has_more": False}
    chunk, section = ProductDocumentSearchChunk, ProductDocumentSection
    patterns = [r"(^|[^[:alnum:]_-])" + re.escape(value) + r"($|[^[:alnum:]_-])" for value in sorted(identifiers)]
    matches = exists(select(1).select_from(section).join(chunk, chunk.section_id == section.id).where(
        section.document_version_id == ProductDocumentVersion.id,
        or_(*(chunk.content.op("~*")(pattern) for pattern in patterns))))
    linked = exists(select(1).select_from(ProductAttributeAssertion).join(section,
        section.id == ProductAttributeAssertion.section_id).where(
        ProductAttributeAssertion.product_id == getattr(product, "id", None),
        ProductAttributeAssertion.status == "VERIFIED", section.document_version_id == ProductDocumentVersion.id))
    rows = session.execute(select(ProductDocumentVersion.id.label("version_id"), ProductDocument.source_url)
        .join(ProductDocument, ProductDocument.id == ProductDocumentVersion.document_id)
        .where(ProductDocumentVersion.is_current.is_(True), or_(linked, matches))
        .order_by(linked.desc(), ProductDocumentVersion.id.desc()).limit(limit + 1)).mappings().all()
    return {"rows": [dict(row) for row in rows[:limit]], "has_more": len(rows) > limit}
