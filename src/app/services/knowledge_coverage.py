"""Current-inventory evidence coverage; job success never implies complete specs."""
from collections import Counter

from sqlalchemy import func, or_, select

from app.persistence.models import (Job, KnowledgeProduct, ProductAttributeAssertion,
    ProductDocumentSection, ProductDocumentVersion, SupplierImport, SupplierObservation, SupplierProduct)
from app.services.research_queue import current_product_ids


FILTERS = {
    "ALL": None, "WITHOUT_VERIFIED": "without_verified", "REVIEW": "review",
    "WORKING": "working", "FAILED": "failed_jobs", "UNSCHEDULED": "unscheduled",
    "SETTLED_WITHOUT_VERIFIED": "settled_without_verified",
}


def knowledge_coverage(session, *, state="ALL", after_id=0):
    if state not in FILTERS or after_id < 0:
        raise ValueError("Unknown coverage filter or invalid cursor")
    products = {row.id: row for row in session.execute(select(KnowledgeProduct.id, KnowledgeProduct.category,
        KnowledgeProduct.name, KnowledgeProduct.model, KnowledgeProduct.manufacturer_part_number).where(
        KnowledgeProduct.id.in_(current_product_ids())))}
    assertions = session.execute(select(ProductAttributeAssertion.product_id, ProductAttributeAssertion.status)
        .join(ProductDocumentSection, ProductDocumentSection.id == ProductAttributeAssertion.section_id)
        .join(ProductDocumentVersion, ProductDocumentVersion.id == ProductDocumentSection.document_version_id)
        .where(ProductAttributeAssertion.product_id.in_(products), ProductDocumentVersion.is_current.is_(True))
        .distinct()).all()
    states = {}
    for product_id, status in assertions:
        states.setdefault(product_id, set()).add(status)
    latest_ids = select(func.max(Job.id)).where(Job.job_type == "DISCOVER_PRODUCT_DOCUMENTS",
        Job.entity_type == "KNOWLEDGE_PRODUCT",
        or_(Job.payload_json["research_phase"].astext.is_(None),
            Job.payload_json["research_phase"].astext != "web_fallback"),
        Job.entity_id.in_(products)).group_by(Job.entity_id)
    parents = session.scalars(select(Job).where(Job.id.in_(latest_ids))).all()
    run_keys = [job.payload_json["run_key"] for job in parents if job.payload_json.get("run_key")]
    jobs = session.execute(select(Job.entity_id, Job.status, Job.last_error).where(
        Job.entity_type == "KNOWLEDGE_PRODUCT",
        Job.job_type.in_(["DISCOVER_PRODUCT_DOCUMENTS", "ANALYSE_PRODUCT_DOCUMENT"]),
        Job.payload_json["run_key"].astext.in_(run_keys)).order_by(Job.id)).all()
    job_states = {}
    errors = {}
    for product_id, status, error in jobs:
        job_states.setdefault(product_id, Counter())[status] += 1
        if error and status in {"FAILED", "PENDING"}:
            errors[product_id] = error
    scheduled = {job.entity_id for job in parents}
    categories = {}
    details = []
    matching_count = 0
    for product_id, product in sorted(products.items()):
        category = product.category or "Unclassified"
        row = categories.setdefault(category, Counter())
        facts, work = states.get(product_id, set()), job_states.get(product_id, Counter())
        working = bool(work["PENDING"] + work["RUNNING"])
        flags = dict(products=1, with_verified=int("VERIFIED" in facts),
            without_verified=int("VERIFIED" not in facts), review=int(bool(facts & {"PROPOSED", "CONFLICT"})),
            unscheduled=int(product_id not in scheduled),
            working=int(working), failed_jobs=work["FAILED"],
            settled_without_verified=int(bool(work) and not working and "VERIFIED" not in facts))
        row.update(flags)
        if FILTERS[state] is None or flags[FILTERS[state]]:
            matching_count += 1
            if product_id > after_id and len(details) < 51:
                details.append({"id": product_id, "category": category, "name": product.name,
                    "model": product.model, "mpn": product.manufacturer_part_number,
                    **flags, "last_error": errors.get(product_id)})
    mappings = dict(session.execute(select(SupplierProduct.mapping_status, func.count())
        .join(SupplierObservation, SupplierObservation.id == SupplierProduct.latest_observation_id)
        .join(SupplierImport, SupplierImport.id == SupplierObservation.supplier_import_id)
        .where(SupplierImport.is_current.is_(True)).group_by(SupplierProduct.mapping_status)).all())
    totals = Counter()
    for row in categories.values():
        totals.update(row)
    return {"categories": [{"category": name, **row} for name, row in sorted(categories.items())],
        "totals": dict(totals), "mappings": mappings, "products": details[:50], "state": state,
        "matching_count": matching_count, "has_more": len(details) > 50,
        "next_after_id": details[49]["id"] if len(details) > 50 else None}
