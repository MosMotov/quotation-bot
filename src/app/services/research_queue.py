"""Enqueue knowledge research in the transaction publishing product data."""
import hashlib
import json
from datetime import datetime, timedelta

from sqlalchemy import and_, false, or_, select

from app.persistence.models import (CatalogueKnowledgeLink, CatalogueProduct, CatalogueVersion, KnowledgeProduct,
    SupplierImport, SupplierObservation, SupplierProduct)


def enqueue_candidate_gaps(session, queue, candidates):
    from app.domain.attribute_queries import base_attribute_key
    from app.domain.catalogue_contract import attribute_key
    from app.domain.specifications import NUMERIC_ATTRIBUTES

    catalogue_ids = {row.catalogue_product_id for row in candidates if row.catalogue_product_id is not None}
    identities = dict(session.execute(select(CatalogueKnowledgeLink.catalogue_product_id, KnowledgeProduct)
        .join(KnowledgeProduct, KnowledgeProduct.id == CatalogueKnowledgeLink.product_id)
        .where(CatalogueKnowledgeLink.catalogue_product_id.in_(catalogue_ids))).all())
    groups = {}
    for candidate in candidates:
        if candidate.catalogue_product_id is None:
            candidate.validation_details["knowledge_research"] = {"status": "IDENTITY_REVIEW_REQUIRED", "missing": ["product_identity"]}
            continue
        checks = candidate.validation_details.get("requirement_checks", [])
        gaps = [key for row in checks if row["status"] in {"unknown", "conflict"}
                for key in row.get('missing_requirements', [row['requirement']])]
        if not gaps or any(row["status"] == "fail" for row in checks):
            continue
        product = identities.get(candidate.catalogue_product_id)
        if product is None or "brand" in gaps:
            candidate.validation_details["knowledge_research"] = {"status": "IDENTITY_REVIEW_REQUIRED", "missing": gaps}
            continue
        group = groups.setdefault(product.id, {"product": product, "keys": set(), "candidates": []})
        group["keys"].update("product_type" if key == "category" else
            "recommended_monthly_volume" if attribute_key(key) == "monthly_print_volume" else
            NUMERIC_ATTRIBUTES.get(attribute_key(key), base_attribute_key(attribute_key(key))) for key in gaps)
        group["candidates"].append(candidate)
    jobs = []
    for group in groups.values():
        job = enqueue_product(session, queue, group["product"], requested_keys=group["keys"])
        if job is None:
            continue
        jobs.append(job.id)
        for candidate in group["candidates"]:
            candidate.validation_details["knowledge_research"] = {"product_id": group["product"].id,
                "job_id": job.id, "status": job.status, "missing": sorted(group["keys"])}
    return {"job_ids": sorted(set(jobs)), "product_count": len(jobs),
            "identity_review_count": sum(row.validation_details.get("knowledge_research", {}).get("status") ==
                "IDENTITY_REVIEW_REQUIRED" for row in candidates)}


def research_key(*parts):
    return hashlib.sha256(json.dumps(parts, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def schedule_research_deadline(session, queue, coverage, previous, *, enquiry_id, item_id, now):
    from app.config import get_settings
    if not coverage.get("job_ids"):
        return coverage
    deadline = (datetime.fromisoformat(previous["wait_until"]) if previous.get("wait_until") else
                now + timedelta(seconds=get_settings().supplier_research_wait_seconds))
    coverage = {**coverage, "wait_until": deadline.isoformat()}
    if deadline > now:
        revision = f"research-deadline:{item_id}"
        job = queue.enqueue_in_session(session, "REEVALUATE_ENQUIRY",
            {"enquiry_id": enquiry_id, "enquiry_item_id": item_id, "revision": revision, "research_deadline": True},
            entity_type="ENQUIRY", entity_id=enquiry_id, dedupe_key=revision)
        if job.status == "PENDING" and job.attempt_count == 0:
            job.available_at = deadline
    return coverage


def enqueue_product(session, queue, product, *, requested_keys=(), revision="v1"):
    from app.services.knowledge_rollout import research_mode_for
    from app.persistence.models import Job
    if research_mode_for(product.category) == "off":
        return None
    keys = sorted(set(requested_keys))
    run_key = research_key(product.identity_key, keys, revision)
    if keys and revision == "v1":
        # Old extraction failures are terminal in the durable queue. Give a newly
        # requested gap one run with the corrected schema, retaining its audit trail.
        jobs = select(Job.id).where(Job.entity_type == "KNOWLEDGE_PRODUCT", Job.entity_id == product.id,
            Job.job_type.in_(["DISCOVER_PRODUCT_DOCUMENTS", "ANALYSE_PRODUCT_DOCUMENT"]),
            Job.payload_json["run_key"].astext == run_key)
        failed_extraction = jobs.where(Job.job_type == "ANALYSE_PRODUCT_DOCUMENT", Job.status == "FAILED",
            Job.last_error == "Codex datasheet analysis failed").exists()
        working = jobs.where(Job.status.in_(["RUNNING", "PENDING"])).exists()
        if session.scalar(select(failed_extraction & ~working)):
            run_key = research_key(product.identity_key, keys, "datasheet-schema-v2")
    return queue.enqueue_in_session(session, "DISCOVER_PRODUCT_DOCUMENTS",
        {"product_id": product.id, "requested_keys": keys, "run_key": run_key},
        entity_type="KNOWLEDGE_PRODUCT", entity_id=product.id,
        dedupe_key=f"product-research:{run_key}")


def request_product_research(session, queue, product_id, request_id, *, actor, interactive=True):
    from sqlalchemy import text
    from app.persistence.models import Job, WorkflowEvent
    from app.services.knowledge_rollout import research_mode_for

    session.execute(text("SELECT pg_advisory_xact_lock(853107192)"))
    product = session.scalar(select(KnowledgeProduct).where(KnowledgeProduct.id == product_id,
        KnowledgeProduct.id.in_(current_product_ids())))
    if product is None:
        raise ValueError("Research requires a current inventory product")
    if research_mode_for(product.category) == "off":
        raise ValueError("Product research is disabled for this category")
    previous = session.scalar(select(WorkflowEvent).where(WorkflowEvent.entity_type == "KNOWLEDGE_PRODUCT",
        WorkflowEvent.entity_id == product_id, WorkflowEvent.event_type == "RESEARCH_REQUESTED",
        WorkflowEvent.payload_json["request_id"].astext == request_id))
    if previous is not None:
        return session.get(Job, previous.payload_json["job_id"])
    revision = f"operator:{request_id}"
    run_key = research_key(product.identity_key, [], revision)
    existing = session.scalar(select(Job).where(Job.dedupe_key == f"product-research:{run_key}"))
    active = session.scalar(select(Job).where(Job.entity_type == "KNOWLEDGE_PRODUCT", Job.entity_id == product_id,
        Job.job_type.in_(["DISCOVER_PRODUCT_DOCUMENTS", "ANALYSE_PRODUCT_DOCUMENT"]),
        Job.status.in_(["PENDING", "RUNNING"])).order_by(Job.id).limit(1))
    job = existing or active or enqueue_product(session, queue, product, revision=revision)
    session.add(WorkflowEvent(entity_type="KNOWLEDGE_PRODUCT", entity_id=product_id,
        event_type="RESEARCH_REQUESTED", payload_json={"job_id": job.id, "run_key": job.payload_json.get("run_key"),
            "request_id": request_id, "reused": bool(existing or active),
            "priority": "interactive" if interactive else "background"},
        actor_type="OPERATOR", actor_id=actor, created_at=queue.clock.now()))
    return job


def enqueue_evidence_reevaluations(session, queue, product_id, *, revision, research_job_id=None, supplier_product_id=None,
                                 changed_attribute=None):
    from sqlalchemy import func
    from app.persistence.models import Comparison, ComparisonCandidate, Enquiry, EnquiryItem, EnquiryRequirement, Quotation

    latest = select(func.max(Comparison.id)).group_by(Comparison.enquiry_item_id)
    identity_filter = CatalogueKnowledgeLink.product_id == product_id if product_id is not None else false()
    if supplier_product_id is not None:
        mapping = session.get(SupplierProduct, supplier_product_id)
        if mapping is not None:
            identity_filter = or_(identity_filter, and_(ComparisonCandidate.supplier_id == mapping.supplier_id,
                                                       ComparisonCandidate.sku_normalized == mapping.sku_normalized))
    query = select(Enquiry.id).join(EnquiryItem, EnquiryItem.enquiry_id == Enquiry.id)
    if research_job_id is not None:
        query = query.join(EnquiryRequirement, EnquiryRequirement.enquiry_item_id == EnquiryItem.id).where(
            EnquiryRequirement.raw_extraction_json["supplier_knowledge_research"].contains({"job_ids": [research_job_id]}))
    enquiries = session.scalars(query
        .join(Comparison, Comparison.enquiry_item_id == EnquiryItem.id)
        .join(ComparisonCandidate, ComparisonCandidate.comparison_id == Comparison.id)
        .outerjoin(CatalogueKnowledgeLink, CatalogueKnowledgeLink.catalogue_product_id == ComparisonCandidate.catalogue_product_id)
        .where(Comparison.id.in_(latest), identity_filter,
            Enquiry.status.in_(["NEW", "NO_VALID_OFFER", "NEEDS_CLARIFICATION", "OFFER_SELECTED", "WAITING_OFFER_CONFIRMATION"]),
            ~select(Quotation.id).where(Quotation.enquiry_id == Enquiry.id).exists()).distinct()).all()
    if changed_attribute and enquiries:
        from app.domain.attribute_queries import base_attribute_key
        from app.domain.catalogue_contract import attribute_key
        from app.domain.schemas import RequirementSet
        from app.services.supplier_recovery import requested_knowledge_keys
        key = base_attribute_key(attribute_key(changed_attribute))
        key = {"monthly_print_volume": "recommended_monthly_volume", "category": "product_type"}.get(key, key)
        relevant = set()
        rows = session.execute(select(EnquiryItem.enquiry_id, EnquiryRequirement.raw_extraction_json)
            .join(EnquiryRequirement, EnquiryRequirement.enquiry_item_id == EnquiryItem.id)
            .where(EnquiryItem.enquiry_id.in_(enquiries))).all()
        for enquiry_id, raw in rows:
            if not raw.get("requirements") or key in requested_knowledge_keys(RequirementSet.model_validate(raw["requirements"])):
                relevant.add(enquiry_id)
        enquiries = [enquiry_id for enquiry_id in enquiries if enquiry_id in relevant]
    for enquiry_id in enquiries:
        queue.enqueue_reevaluation(session, enquiry_id, revision)


def settle_research_job(session, queue, job):
    from sqlalchemy import text
    from app.persistence.models import Job

    run_key = job.payload_json.get("run_key")
    if not run_key:
        return
    session.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
                    {"key": "research-settle:" + run_key})
    session.flush()
    related = select(Job).where(Job.job_type.in_(["DISCOVER_PRODUCT_DOCUMENTS", "ANALYSE_PRODUCT_DOCUMENT"]),
        Job.payload_json["run_key"].astext == run_key)
    jobs = session.scalars(related).all()
    if any(row.status in {"PENDING", "RUNNING"} for row in jobs):
        return
    parent = next((row for row in jobs if row.job_type == "DISCOVER_PRODUCT_DOCUMENTS"
                   and row.payload_json.get("research_phase") != "web_fallback"), None)
    if parent:
        revision = "research-settled:" + research_key([(row.id, row.attempt_count, row.status,
            row.finished_at.isoformat() if row.finished_at else None) for row in sorted(jobs, key=lambda row: row.id)])
        enqueue_evidence_reevaluations(session, queue, parent.entity_id, revision=revision, research_job_id=parent.id)


def research_state(session, coverage):
    from app.persistence.models import Job, ProductAttributeAssertion, ProductDocumentSection, ProductDocumentVersion

    ids = coverage.get("job_ids", [])
    if not ids:
        return {"status": "NOT_REQUIRED", "pending_jobs": 0, "failed_jobs": 0, "review_count": 0}
    parents = session.scalars(select(Job).where(Job.id.in_(ids), Job.job_type == "DISCOVER_PRODUCT_DOCUMENTS")).all()
    keys = [row.payload_json["run_key"] for row in parents]
    jobs = session.scalars(select(Job).where(Job.job_type.in_(["DISCOVER_PRODUCT_DOCUMENTS", "ANALYSE_PRODUCT_DOCUMENT"]),
        Job.payload_json["run_key"].astext.in_(keys))).all()
    pending = sum(row.status in {"PENDING", "RUNNING"} for row in jobs)
    failed = sum(row.status == "FAILED" for row in jobs)
    reviews = set()
    for parent in parents:
        reviews.update(session.scalars(select(ProductAttributeAssertion.id).join(ProductDocumentSection,
            ProductDocumentSection.id == ProductAttributeAssertion.section_id).join(ProductDocumentVersion,
            ProductDocumentVersion.id == ProductDocumentSection.document_version_id).where(
            ProductAttributeAssertion.product_id == parent.entity_id, ProductAttributeAssertion.status == "PROPOSED",
            ProductAttributeAssertion.attribute_key.in_([variant for key in parent.payload_json.get("requested_keys", [])
                for variant in (key, key + "_min", key + "_max")]),
            ProductDocumentVersion.is_current.is_(True))).all())
    status = "PENDING" if pending else "REVIEW_REQUIRED" if reviews else "FAILED" if failed or len(parents) != len(ids) else "COMPLETE"
    from app.config import get_settings
    wait_until = coverage.get("wait_until")
    if not wait_until and parents:
        wait_until = (min(row.created_at for row in parents) + timedelta(
            seconds=get_settings().supplier_research_wait_seconds)).isoformat()
    return {"status": status, "pending_jobs": pending, "failed_jobs": failed, "review_count": len(reviews),
            "wait_until": wait_until}


def enqueue_import_products(session, queue, *, catalogue_version_id=None, supplier_import_id=None):
    if queue is None:
        return
    if supplier_import_id is not None:
        from app.services.supplier_enrichment import enqueue_supplier_enrichment
        enqueue_supplier_enrichment(session, queue, supplier_import_id)
    if catalogue_version_id is not None:
        ids = select(CatalogueKnowledgeLink.product_id).join(CatalogueProduct,
            CatalogueProduct.id == CatalogueKnowledgeLink.catalogue_product_id).where(
            CatalogueProduct.catalogue_version_id == catalogue_version_id)
    elif supplier_import_id is not None:
        ids = select(SupplierProduct.product_id).join(SupplierObservation,
            SupplierObservation.id == SupplierProduct.latest_observation_id).where(
            SupplierObservation.supplier_import_id == supplier_import_id,
            SupplierProduct.mapping_status == "MATCHED")
    else:
        raise ValueError("A catalogue version or supplier import is required")
    for product in session.scalars(select(KnowledgeProduct).where(KnowledgeProduct.id.in_(ids))):
        enqueue_product(session, queue, product)


def current_product_ids():
    catalogue_ids = select(CatalogueKnowledgeLink.product_id).join(CatalogueProduct,
        CatalogueProduct.id == CatalogueKnowledgeLink.catalogue_product_id).join(CatalogueVersion,
        CatalogueVersion.id == CatalogueProduct.catalogue_version_id).where(CatalogueVersion.is_current.is_(True))
    supplier_ids = select(SupplierProduct.product_id).join(SupplierObservation,
        SupplierObservation.id == SupplierProduct.latest_observation_id).join(SupplierImport,
        SupplierImport.id == SupplierObservation.supplier_import_id).where(
        SupplierImport.is_current.is_(True), SupplierProduct.mapping_status == "MATCHED")
    return catalogue_ids.union(supplier_ids)


def enqueue_current_products(session, queue, *, limit=25, after_id=0, revision="v1"):
    if not 1 <= limit <= 500 or after_id < 0:
        raise ValueError("Batch limit must be 1..500 and after_id must be nonnegative")
    products = session.scalars(select(KnowledgeProduct).where(
        KnowledgeProduct.id.in_(current_product_ids()), KnowledgeProduct.id > after_id)
        .order_by(KnowledgeProduct.id).limit(limit)).all()
    jobs = [job.id for product in products if (job := enqueue_product(session, queue, product, revision=revision)) is not None]
    return {"job_ids": jobs, "products_considered": len(products),
            "last_product_id": products[-1].id if products else after_id}


def main():
    import argparse
    from app.clock import SystemBangkokClock
    from app.config import get_settings
    from app.persistence.db import create_engine_from_settings, create_session_factory
    from app.services.jobs import DurableJobQueue

    parser = argparse.ArgumentParser(description="Queue a bounded batch of current products for datasheet research")
    parser.add_argument("--limit", type=int, default=25)
    parser.add_argument("--after-id", type=int, default=0)
    parser.add_argument("--revision", default="v1")
    args = parser.parse_args()
    factory = create_session_factory(create_engine_from_settings(get_settings()))
    queue = DurableJobQueue(factory, SystemBangkokClock())
    with factory.begin() as session:
        result = enqueue_current_products(session, queue, limit=args.limit, after_id=args.after_id, revision=args.revision)
    print(json.dumps(result))


if __name__ == "__main__":
    main()
