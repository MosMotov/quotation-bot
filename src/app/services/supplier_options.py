"""Complete per-product supplier allocations from an enquiry comparison."""
from decimal import Decimal

from sqlalchemy import func, select

from app.persistence.models import (CatalogueProduct, CatalogueVersion, Comparison, ComparisonCandidate, Enquiry, EnquiryItem, EnquiryRequirement,
    Quotation, Supplier, WorkflowEvent)


def comparison_options(session, comparison_id):
    rows = session.execute(select(ComparisonCandidate, CatalogueProduct, Supplier.code)
        .join(CatalogueProduct, CatalogueProduct.id == ComparisonCandidate.catalogue_product_id)
        .join(Supplier, Supplier.id == ComparisonCandidate.supplier_id)
        .where(ComparisonCandidate.comparison_id == comparison_id,
               ComparisonCandidate.is_eligible.is_(True))
        .order_by(CatalogueProduct.sku_normalized, ComparisonCandidate.rank_order, ComparisonCandidate.id)).all()
    options = {}
    for candidate, product, supplier_code in rows:
        plan = candidate.validation_details_json.get("product_option")
        if not plan:
            continue
        option = options.setdefault(product.id, {
            "product_id": product.id, "sku": product.sku_normalized,
            "title": product.product_name or " ".join(v for v in (product.brand, product.model) if v) or product.sku_normalized,
            "quantity": plan["quantity_required"],
            "unit_selling_price": Decimal(plan["unit_selling_price"]),
            "line_total": Decimal(plan["line_total"]), "allocations": [], "selected": False,
        })
        option["allocations"].append({"candidate_id": candidate.id,
            "supplier_observation_id": candidate.supplier_observation_id,
            "supplier_id": candidate.supplier_id,
            "supplier_code": supplier_code, "supplier_sku": candidate.sku_normalized,
            "quantity": plan["allocated_quantity"], "unit_cost_thb": candidate.unit_cost_thb})
        option["selected"] = option["selected"] or candidate.is_selected
    return [option for option in options.values()
            if sum(row["quantity"] for row in option["allocations"]) == option["quantity"]]


def choose_product(factory, clock, candidate_id, *, actor="operator"):
    from app.services.quotations import QuotationService

    service = QuotationService(factory, clock)
    with factory.begin() as session:
        candidate = session.get(ComparisonCandidate, candidate_id)
        if candidate is None:
            raise ValueError("Product option not found")
        comparison = session.get(Comparison, candidate.comparison_id)
        item = session.get(EnquiryItem, comparison.enquiry_item_id)
        enquiry = session.scalar(select(Enquiry).where(Enquiry.id == item.enquiry_id).with_for_update())
        if enquiry.status in {"CANCELLED", "REJECTED"}:
            raise ValueError("Enquiry is closed")
        session.refresh(comparison)
        latest = session.scalar(select(func.max(Comparison.id)).where(Comparison.enquiry_item_id == item.id))
        if latest != comparison.id:
            raise ValueError("comparison callback is stale")
        if session.scalar(select(Quotation.id).where(Quotation.enquiry_id == item.enquiry_id).limit(1)):
            if comparison.selected_candidate_id == candidate_id:
                return comparison.id
            raise ValueError("A quotation already exists; revise it instead of changing product evidence")
        if not session.get(CatalogueVersion, comparison.catalogue_version_id).is_current:
            raise ValueError("Catalogue changed; refresh the enquiry summary")
        option = next((row for row in comparison_options(session, comparison.id)
                       if row["allocations"][0]["candidate_id"] == candidate_id), None)
        if option is None:
            raise ValueError("Product option is not eligible")
        product = session.get(CatalogueProduct, option["product_id"])
        requirements = service._requirements(session, item)
        plan = service._current_allocation_plan(session, requirements, product, clock.now())
        expected = [(row["supplier_observation_id"], row["quantity"]) for row in option["allocations"]]
        if plan.selected is None or [(row.supplier_observation_id, row.allocated_quantity) for row in plan.allocations] != expected:
            raise ValueError("Product option changed; refresh the enquiry summary")
        cost = sum(row.unit_cost_thb * row.allocated_quantity for row in plan.allocations) / requirements.quantity
        price = service.pricing.calculate(cost, requirements.quantity)
        if price.unit_selling_price != option["unit_selling_price"] or price.line_total != option["line_total"]:
            raise ValueError("Product price changed; refresh the enquiry summary")
        allocations = {row["candidate_id"]: row["quantity"] for row in option["allocations"]}
        previous_candidate_id = comparison.selected_candidate_id
        for row in session.scalars(select(ComparisonCandidate).where(ComparisonCandidate.comparison_id == comparison.id)):
            row.is_selected = row.id in allocations
            row.allocated_quantity = allocations.get(row.id)
        comparison.selected_candidate_id = candidate_id
        record = session.scalar(select(EnquiryRequirement).where(EnquiryRequirement.enquiry_item_id == item.id))
        decision = record.raw_extraction_json.get("decision")
        if decision:
            single = len(option["allocations"]) == 1
            first = option["allocations"][0]
            decision = {**decision, "sku_normalized": first["supplier_sku"],
                "supplier_code": first["supplier_code"] if single else None,
                "supplier_cost": str(first["unit_cost_thb"]) if single else None,
                "unit_selling_price": str(option["unit_selling_price"]), "line_total": str(option["line_total"]),
                "allocations": [{"supplier_observation_id": row["supplier_observation_id"],
                    "supplier_id": row["supplier_id"], "supplier_code": row["supplier_code"],
                    "sku_normalized": row["supplier_sku"], "quantity": row["quantity"],
                    "unit_cost_thb": str(row["unit_cost_thb"])} for row in option["allocations"]],
                "explanation": "Product selected by operator"}
            record.raw_extraction_json = {**record.raw_extraction_json, "decision": decision}
        session.add(WorkflowEvent(entity_type="COMPARISON", entity_id=comparison.id,
            event_type="PRODUCT_OPTION_SELECTED", payload_json={"candidate_id": candidate_id,
                "previous_candidate_id": previous_candidate_id, "product_id": product.id},
            actor_type="LOCAL_USER", actor_id=actor, created_at=clock.now()))
        return comparison.id
