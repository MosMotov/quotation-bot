"""Revalidate the frozen quote allocations without choosing replacement suppliers."""
from collections import defaultdict

from sqlalchemy import select

from app.domain.matching import select_offer
from app.domain.peak import tax_totals
from app.persistence.models import (CatalogueProduct, CatalogueVersion, EnquiryItem, QuotationLine,
    QuotationLineSupplierAllocation, WebSupplierOffer)
from app.services.decisions import EnquiryDecisionService
from app.services.knowledge_rollout import mode_for
from app.services.manual_quotation import draft_readiness
from app.services.supplier_catalogue import supplier_offers
from app.services.web_offers import WebOfferService


def validate_approval_supply(service, session, version):
    now = service.clock.now()
    lines = session.scalars(select(QuotationLine).where(QuotationLine.quotation_version_id == version.id)).all()
    if not lines:
        raise ValueError("Quotation has no lines to validate")
    from app.persistence.models import Quotation
    quote = session.get(Quotation, version.quotation_id)
    readiness = draft_readiness(session, quote.enquiry_id, version.id)
    if readiness["missing"]:
        raise ValueError("ใบเสนอราคายังขาดรายการตามคำขอ " + ", ".join(map(str, readiness["missing"])))
    if readiness["manual_changed"]:
        raise ValueError("รายการที่เพิ่มเองเปลี่ยนแล้ว กรุณาสร้าง Preview ใหม่")
    allocations = defaultdict(list)
    for allocation in session.scalars(select(QuotationLineSupplierAllocation).where(
            QuotationLineSupplierAllocation.quotation_line_id.in_([line.id for line in lines]))):
        allocations[allocation.quotation_line_id].append(allocation)
    quantities, stocks, web_entries = defaultdict(int), {}, defaultdict(list)
    for line in lines:
        if line.manual_item_id is not None and line.enquiry_item_id is None:
            continue
        item = session.get(EnquiryItem, line.enquiry_item_id)
        requirements = service._requirements(session, item, quantity=line.quantity,
            sku=line.sku if item.request_type == "EXACT_SKU" else None)
        if requirements.budget is not None and tax_totals(line.line_total, version.tax_status, version.vat_type)[1] > requirements.budget:
            raise ValueError("Quotation including VAT exceeds customer budget")
        if line.manual_item_id is not None:
            if item.quantity != line.quantity:
                raise ValueError("จำนวนในคำขอเปลี่ยน กรุณาแก้รายการที่เพิ่มเอง")
            continue
        if line.web_offer_id is not None:
            offer = session.get(WebSupplierOffer, line.web_offer_id)
            if offer is None:
                raise ValueError("Web offer is missing; refresh the quotation")
            WebOfferService.validate(session, offer, item, now)
            if offer.unit_cost_thb != line.unit_supplier_cost_internal:
                raise ValueError("Web cost changed; refresh the quotation")
            web_entries[offer.url].append((line.quantity, offer.evidence_json.get("stock_count")))
            continue
        product = session.get(CatalogueProduct, line.catalogue_product_id)
        catalogue = session.get(CatalogueVersion, product.catalogue_version_id) if product else None
        if catalogue is None or not catalogue.is_current or catalogue.status != "COMPLETED":
            raise ValueError("Catalogue changed; refresh the quotation")
        frozen = allocations[line.id]
        if not frozen or sum(row.quantity for row in frozen) != line.quantity:
            raise ValueError("Quotation supplier allocations are incomplete")
        enabled = mode_for(requirements.category or product.category) == "active"
        current = {offer.id: offer for offer in supplier_offers(session, [product],
            exact_sku=requirements.exact_sku, use_knowledge=enabled)}
        capped = []
        for row in frozen:
            offer = current.get(row.supplier_observation_id)
            if (offer is None or offer.unit_cost_thb != row.unit_cost_thb or
                    offer.stock_qty is None or offer.stock_qty < row.quantity):
                raise ValueError("Supplier price or stock changed; refresh the quotation")
            quantities[offer.id] += row.quantity
            stocks[offer.id] = offer.stock_qty
            capped.append(offer.model_copy(update={"stock_qty": row.quantity}))
        # A manual selling price is checked against the budget above, not recomputed here.
        plan = select_offer(requirements.model_copy(update={"budget": None}),
            EnquiryDecisionService._catalogue_offers(session, [product], use_knowledge=enabled),
            capped, now, pricing=service.pricing)
        expected = {(row.supplier_observation_id, row.quantity) for row in frozen}
        actual = {(row.supplier_observation_id, row.allocated_quantity) for row in plan.allocations}
        if plan.selected is None or actual != expected:
            raise ValueError("Supplier evidence is no longer eligible; refresh the quotation")
    if any(quantity > stocks[key] for key, quantity in quantities.items()):
        raise ValueError("Combined quantity exceeds current supplier stock")
    for entries in web_entries.values():
        total = sum(quantity for quantity, _ in entries)
        if any(count is not None and total > count for _, count in entries) or (
                len(entries) > 1 and any(count is None for _, count in entries)):
            raise ValueError("Combined quantity exceeds verified web stock")
