"""Audit a broader supplier pool before treating a specification search as exhausted."""
from collections import Counter

from sqlalchemy import func, select

from app.domain.enums import EnquiryStatus
from app.persistence.models import CatalogueProduct


def second_pass(session, version_id, requirements, products, result, evaluate, *, enabled, limit=5000):
    audit = {"status": "NOT_NEEDED", "initial_products": len(products), "added_products": 0,
        "recovered_eligible_products": [], "remaining_products": 0}
    if not enabled:
        audit["status"] = "DISABLED"
        return products, result, audit
    if requirements.request_type.value == "EXACT_SKU":
        audit["status"] = "EXACT_IDENTIFIER_PRESERVED"
        return products, result, audit
    if result.status == EnquiryStatus.OFFER_SELECTED:
        return products, result, audit
    if limit < 1:
        raise ValueError("Second-pass product limit must be positive")
    existing = {p.id for p in products}
    filters = [CatalogueProduct.catalogue_version_id == version_id,
        CatalogueProduct.lifecycle == "Active", CatalogueProduct.id.not_in(existing)]
    omitted = session.scalar(select(func.count()).select_from(CatalogueProduct).where(*filters))
    extra = session.scalars(select(CatalogueProduct).where(*filters)
        .order_by(CatalogueProduct.id).limit(limit)).all()
    audit.update(status="PARTIAL" if omitted > len(extra) else "COMPLETE",
        added_products=len(extra), remaining_products=omitted - len(extra))
    if not extra:
        return products, result, audit
    expanded = [*products, *extra]
    checked = evaluate(expanded)
    added_ids = {p.id for p in extra}
    audit["recovered_eligible_products"] = sorted({c.catalogue_product_id for c in checked.candidates
        if c.is_eligible and c.catalogue_product_id in added_ids})
    audit["rejection_counts"] = dict(Counter(str(code.value) for c in checked.candidates
        if c.catalogue_product_id in added_ids for code in set(c.rejection_codes)))
    audit["additional_supplier_candidates"] = sum(c.catalogue_product_id in added_ids for c in checked.candidates)
    return expanded, checked, audit
