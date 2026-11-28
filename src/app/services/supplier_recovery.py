"""Close model discovery back into normal supplier evaluation without approving web facts."""
from sqlalchemy import select

from app.domain.attribute_queries import base_attribute_key
from app.domain.catalogue_contract import attribute_key
from app.domain.configuration_constraints import CONFIGURATION_KEYS, configuration_branches
from app.domain.schemas import RequirementSet
from app.domain.specifications import NUMERIC_ATTRIBUTES
from app.persistence.models import (CatalogueKnowledgeLink, CatalogueProduct, CatalogueVersion, Enquiry,
    EnquiryItem, EnquiryRequirement, KnowledgeProduct, Quotation, SupplierImport, SupplierObservation, SupplierProduct)
from app.services.public_web import public_url
from app.services.research_queue import enqueue_product, research_key


def requested_knowledge_keys(requirements):
    keys = set(requirements.extra_constraints)
    for key in CONFIGURATION_KEYS.intersection(keys):
        branches = configuration_branches(requirements.extra_constraints[key])
        if branches:
            keys.remove(key)
            keys.update(field for branch in branches for field in branch)
    keys.update(key for key in ("installed_ram_gb_min", "ssd_gb_min", "cpu_family", "os_edition",
        "included_warranty_years_min", "screen_size_inches", "category") if getattr(requirements, key) is not None)
    return sorted({"product_type" if key == "category" else "recommended_monthly_volume"
        if attribute_key(key) == "monthly_print_volume" else
        NUMERIC_ATTRIBUTES.get(attribute_key(key), base_attribute_key(attribute_key(key))) for key in keys} - {"model"})


def schedule_supplier_recovery(session, queue, item_id, search):
    ids = {row.get("supplier_product_id") for row in search.get("supplier_model_matches", [])
        if type(row.get("supplier_product_id")) is int}
    if not ids:
        return None
    item = session.get(EnquiryItem, item_id)
    if item is None:
        return None
    enquiry = session.get(Enquiry, item.enquiry_id, with_for_update=True)
    if enquiry.status not in {"NEW", "NO_VALID_OFFER", "NEEDS_CLARIFICATION", "OFFER_SELECTED", "WAITING_OFFER_CONFIRMATION"} or session.scalar(
            select(Quotation.id).where(Quotation.enquiry_id == enquiry.id).limit(1)):
        return {"status": "CLOSED_ENQUIRY"}
    record = session.scalar(select(EnquiryRequirement).where(EnquiryRequirement.enquiry_item_id == item_id))
    requirements = RequirementSet.model_validate(record.raw_extraction_json["requirements"])
    products = session.scalars(select(SupplierProduct).join(SupplierObservation,
        SupplierObservation.id == SupplierProduct.latest_observation_id).join(SupplierImport,
        SupplierImport.id == SupplierObservation.supplier_import_id).where(SupplierProduct.id.in_(ids),
            SupplierImport.is_current.is_(True), SupplierImport.status == "COMPLETED")).all()
    identities = {row.product_id for row in products if row.mapping_status == "MATCHED"}
    links = session.execute(select(CatalogueKnowledgeLink.product_id, CatalogueProduct.id)
        .join(CatalogueProduct, CatalogueProduct.id == CatalogueKnowledgeLink.catalogue_product_id)
        .join(CatalogueVersion, CatalogueVersion.id == CatalogueProduct.catalogue_version_id)
        .where(CatalogueKnowledgeLink.product_id.in_(identities), CatalogueVersion.is_current.is_(True),
            CatalogueVersion.status == "COMPLETED", CatalogueProduct.lifecycle == "Active")).all()
    catalogue_ids = sorted({row[1] for row in links})
    linked = {row[0] for row in links}
    urls = sorted({row["source_url"] for row in search.get("model_candidates", [])
        if public_url(row.get("source_url", ""))})[:12]
    revision = "model-recovery:" + research_key(item_id, catalogue_ids, requested_knowledge_keys(requirements), urls)
    previous = record.raw_extraction_json.get("supplier_recovery", {})
    if previous.get("revision") == revision:
        return previous
    jobs = []
    for product in session.scalars(select(KnowledgeProduct).where(KnowledgeProduct.id.in_(linked))):
        job = enqueue_product(session, queue, product, requested_keys=requested_knowledge_keys(requirements))
        if job is None:
            continue
        jobs.append(job.id)
        matching_models = {row.get("model") for row in search.get("supplier_model_matches", [])
            if row.get("supplier_product_id") in {p.id for p in products if p.product_id == product.id}}
        product_urls = {row["source_url"] for row in search.get("model_candidates", [])
            if row.get("model") in matching_models and row.get("source_url") in urls}
        for url in sorted(product_urls):
            # The normal document analyser/verifier must independently bind facts to this product.
            queue.enqueue_in_session(session, "ANALYSE_PRODUCT_DOCUMENT", {**job.payload_json, "url": url},
                entity_type="KNOWLEDGE_PRODUCT", entity_id=product.id,
                dedupe_key="product-document:" + research_key(job.payload_json["run_key"], url))
    audit = {"revision": revision, "status": "QUEUED" if catalogue_ids else "IDENTITY_REVIEW_REQUIRED",
        "catalogue_product_ids": catalogue_ids, "research_job_ids": jobs,
        "identity_review_ids": sorted(row.id for row in products if row.product_id not in linked),
        "supplier_product_ids": sorted(row.id for row in products)}
    if catalogue_ids:
        job = queue.enqueue_reevaluation(session, enquiry.id, revision)
        audit["reevaluation_job_id"] = job.id
    coverage = record.raw_extraction_json.get("supplier_knowledge_research", {})
    record.raw_extraction_json = {**record.raw_extraction_json, "supplier_recovery": audit,
        "supplier_knowledge_research": {**coverage,
            "job_ids": sorted(set(coverage.get("job_ids", [])) | set(jobs))}}
    return audit
