from __future__ import annotations

from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from app.clock import Clock
from app.domain.enums import EnquiryStatus, ImportStatus
from app.domain.matching import select_offer
from app.domain.pricing import configured_pricing
from app.services.production_prices import validate_observation_prices, validate_quotation_prices
from app.domain.quotations import (
    QuoteContent,
    QuoteLineContent,
    QuoteSupplierAllocation,
    content_hash,
)
from app.domain.schemas import PriceCalculation, QuoteVersionResult, RequirementSet
from app.importers.normalization import normalize_sku
from app.persistence.models import (
    Approval,
    AuditEvent,
    CatalogueProduct,
    CatalogueVersion,
    Comparison,
    ComparisonCandidate,
    Enquiry,
    EnquiryItem,
    EnquiryRequirement,
    Quotation,
    QuotationLine,
    QuotationLineSupplierAllocation,
    QuotationVersion,
    SupplierObservation,
    WebSupplierOffer,
    WorkflowEvent,
)
from app.services.decisions import EnquiryDecisionService
from app.config import get_settings
from app.domain.peak import tax_totals
from app.services.manual_quotation import active_manual_items, manual_sku


class QuotationService:
    def __init__(self, factory: sessionmaker[Session], clock: Clock, job_queue=None) -> None:
        self.factory = factory
        self.clock = clock
        self.job_queue = job_queue
        settings = get_settings()
        self.settings = settings
        self.tax_status, self.vat_type = settings.peak_tax_status, settings.peak_vat_type
        if self.tax_status == 2 and self.vat_type != 1:
            raise ValueError("No-VAT quotations require VAT-exempt items")
        self.pricing = configured_pricing(settings)

    def confirm_offer(self, comparison_id: int, *, expected_candidate_id=None) -> QuoteVersionResult:
        return self.confirm_offers([comparison_id], combined=False,
            expected_candidates={comparison_id: expected_candidate_id} if expected_candidate_id is not None else {})

    def confirm_offers(self, comparison_ids, *, combined=True, web_offer_ids=(), enquiry_id=None, expected_candidates=None):
        ids = list(dict.fromkeys(comparison_ids))
        web_ids = list(dict.fromkeys(web_offer_ids))
        if not ids and not web_ids and (not combined or enquiry_id is None):
            raise ValueError("Select at least one item")
        if web_ids and not combined:
            raise ValueError("Web offers use the combined quotation workflow")
        now = self.clock.now()
        with self.factory.begin() as session:
            comparisons = [session.get(Comparison, value) for value in ids]
            if any(row is None or row.selected_candidate_id is None for row in comparisons):
                raise ValueError("comparison has no selected offer")
            items = [session.get(EnquiryItem, row.enquiry_item_id) for row in comparisons]
            web_offers = [session.get(WebSupplierOffer, value) for value in web_ids]
            if any(row is None for row in web_offers):
                raise ValueError("Web offer not found")
            web_items = [session.get(EnquiryItem, row.enquiry_item_id) for row in web_offers]
            all_items = items + web_items
            if any(item is None for item in all_items) or len({item.enquiry_id for item in all_items}) > 1:
                raise ValueError("All items must belong to the same enquiry")
            if len({item.id for item in all_items}) != len(all_items):
                raise ValueError("Only one offer per enquiry item can be selected")
            owner_id = all_items[0].enquiry_id if all_items else enquiry_id
            enquiry = session.get(Enquiry, owner_id, with_for_update=True)
            if enquiry is None or enquiry.status in {"CANCELLED", "REJECTED"}:
                raise ValueError("Enquiry is closed")
            if enquiry_id is not None and enquiry.id != enquiry_id:
                raise ValueError("Selected items do not belong to this enquiry")
            for row in web_offers + web_items:
                session.refresh(row)
            manual_items = active_manual_items(session, enquiry.id)
            combined_quote = session.scalar(select(Quotation).where(
                Quotation.enquiry_id == enquiry.id, Quotation.quote_number.like("%-C"))
                .order_by(Quotation.id.desc()).limit(1))
            combined = combined or bool(manual_items) or combined_quote is not None
            replaced = {row.enquiry_item_id for row in manual_items if row.enquiry_item_id}
            ids = [row.id for row, item in zip(comparisons, items) if item.id not in replaced]
            web_ids = [row.id for row, item in zip(web_offers, web_items) if item.id not in replaced]
            prepared = []
            quantities = {}
            for comparison, item in sorted(zip(comparisons, items), key=lambda pair: pair[1].line_no):
                if item.id in replaced:
                    continue
                session.refresh(comparison)
                if comparison.id in (expected_candidates or {}) and comparison.selected_candidate_id != expected_candidates[comparison.id]:
                    raise ValueError("Product selection changed; choose the product again")
                latest_id = session.scalar(select(func.max(Comparison.id)).where(Comparison.enquiry_item_id == item.id))
                if latest_id != comparison.id:
                    raise ValueError("comparison callback is stale")
                candidates = session.scalars(select(ComparisonCandidate).where(
                    ComparisonCandidate.comparison_id == comparison.id,
                    ComparisonCandidate.is_selected.is_(True)
                ).order_by(ComparisonCandidate.rank_order, ComparisonCandidate.id)).all()
                candidate = session.get(ComparisonCandidate, comparison.selected_candidate_id)
                product = session.get(CatalogueProduct, candidate.catalogue_product_id) if candidate else None
                if not candidate or not product or not candidates or candidate.comparison_id != comparison.id:
                    raise ValueError("comparison source evidence is incomplete")
                if not candidate.is_eligible or not candidate.is_selected:
                    raise ValueError("comparison offer is not eligible")
                requirements = self._requirements(session, item)
                plan = self._validate_current_offer(session, comparison, candidates, product, requirements, now)
                validate_observation_prices(session,
                    [row.supplier_observation_id for row in plan.allocations], self.settings)
                allocations = [QuoteSupplierAllocation(
                    supplier_observation_id=row.supplier_observation_id, supplier_id=row.supplier_id,
                    quantity=row.allocated_quantity, unit_cost_thb=row.unit_cost_thb
                ) for row in plan.allocations]
                for allocation in allocations:
                    observation_id = allocation.supplier_observation_id
                    quantities[observation_id] = quantities.get(observation_id, 0) + allocation.quantity
                cost = self._weighted_cost(allocations, item.quantity)
                price = self.pricing.calculate(cost, item.quantity)
                _, item_total = tax_totals(price.line_total, self.tax_status, self.vat_type)
                if requirements.budget is not None and item_total > requirements.budget:
                    raise ValueError("Quotation including VAT exceeds customer budget")
                supplier_id = allocations[0].supplier_id if len(allocations) == 1 else None
                prepared.append(dict(comparison=comparison, item=item, product=product,
                                     allocations=allocations, cost=cost, price=price,
                                     supplier_id=supplier_id, sku=plan.selected.sku_normalized,
                                     description=self._description(product), web_offer=None, quantity=item.quantity))
            from app.services.web_offers import WebOfferService
            from app.domain.web_offer_evidence import digest as evidence_digest
            web_quantities = {}
            for offer, item in zip(web_offers, web_items):
                if item.id in replaced:
                    continue
                WebOfferService.validate(session, offer, item, now)
                price = self.pricing.calculate(offer.unit_cost_thb, item.quantity)
                requirements = self._requirements(session, item)
                _, item_total = tax_totals(price.line_total, self.tax_status, self.vat_type)
                if requirements.budget is not None and item_total > requirements.budget:
                    raise ValueError("Quotation including VAT exceeds customer budget")
                web_quantities.setdefault(offer.url, []).append((offer, item.quantity))
                prepared.append(dict(comparison=None, item=item, product=None, allocations=[],
                    cost=offer.unit_cost_thb, price=price, supplier_id=None,
                    sku="WEB-" + evidence_digest({"url": offer.url})[:16].upper(),
                    description=offer.product, web_offer=offer, quantity=item.quantity))
            for entries in web_quantities.values():
                total_quantity = sum(quantity for _, quantity in entries)
                counts = [offer.evidence_json.get("stock_count") for offer, _ in entries]
                if any(count is not None and total_quantity > count for count in counts):
                    raise ValueError("Combined quantity exceeds available web stock")
                if len(entries) > 1 and any(count is None for count in counts):
                    raise ValueError("Confirm total stock for repeated web products with a displayed stock count")
            for manual in manual_items:
                item = session.get(EnquiryItem, manual.enquiry_item_id) if manual.enquiry_item_id else None
                if item and item.quantity != manual.quantity:
                    raise ValueError("จำนวนในคำขอเปลี่ยน กรุณาแก้รายการที่เพิ่มเอง")
                total = manual.unit_selling_price * manual.quantity
                if item:
                    budget = self._requirements(session, item).budget
                    if budget is not None and tax_totals(total, self.tax_status, self.vat_type)[1] > budget:
                        raise ValueError("Quotation including VAT exceeds customer budget")
                prepared.append(dict(comparison=None, item=item, product=None, allocations=[],
                    cost=Decimal("0.00"), price=PriceCalculation(unit_selling_price=manual.unit_selling_price, line_total=total),
                    supplier_id=None, sku=manual_sku(manual), description=manual.description,
                    web_offer=None, manual=manual, quantity=manual.quantity))
            if not prepared:
                raise ValueError("Select at least one item")
            prepared.sort(key=lambda row: (row['item'] is None, row['item'].line_no if row['item'] else 0))
            # Individually valid lines can still exceed stock when they share one observation.
            for observation_id, quantity in quantities.items():
                observation = session.get(SupplierObservation, observation_id)
                if observation.stock_qty is None or quantity > observation.stock_qty:
                    raise ValueError("Combined quantity exceeds available stock; refresh the enquiry summary")
            digest = content_hash(QuoteContent(tax_status=self.tax_status, vat_type=self.vat_type,
                lines=[QuoteLineContent(sku=row['sku'], supplier_id=row['supplier_id'],
                    quantity=row['quantity'], unit_selling_price=row['price'].unit_selling_price,
                    allocations=row['allocations'],
                    web_evidence_hash=row['web_offer'].evidence_hash if row['web_offer'] else None,
                    manual_content_hash=evidence_digest({"id": row['manual'].id, "description": row['description'],
                        "enquiry_item_id": row['manual'].enquiry_item_id}) if row.get('manual') else None)
                    for row in prepared]))
            if combined:
                quote_number = f"QT-{now.year}-{enquiry.id:06d}-C"
                quote = combined_quote
                if quote is None:
                    existing = session.scalars(select(Quotation).where(Quotation.enquiry_id == enquiry.id)).all()
                    current_ids = [row.current_version_id for row in existing if row.current_version_id]
                    had_manual = session.scalar(select(QuotationLine.id).where(
                        QuotationLine.quotation_version_id.in_(current_ids),
                        QuotationLine.manual_item_id.is_not(None)).limit(1)) if current_ids else None
                    original_count = session.scalar(select(func.count()).select_from(EnquiryItem)
                        .where(EnquiryItem.enquiry_id == enquiry.id)) if existing else 0
                    if len(existing) == 1 and (manual_items or had_manual or original_count == 1):
                        quote = existing[0]
                    elif existing and manual_items:
                        raise ValueError("คำขอนี้มีใบเสนอราคาหลายใบ กรุณาตรวจใบที่ต้องการแก้")
            else:
                item = prepared[0]['item']
                quote = session.scalar(select(Quotation).join(QuotationVersion,
                    QuotationVersion.id == Quotation.current_version_id).join(Comparison,
                    Comparison.id == QuotationVersion.source_comparison_id).where(
                    Quotation.enquiry_id == enquiry.id, Comparison.enquiry_item_id == item.id,
                    Quotation.quote_number.not_like('%-C')))
                item_count = session.scalar(select(func.count()).select_from(EnquiryItem).where(EnquiryItem.enquiry_id == enquiry.id))
                quote_number = f"QT-{now.year}-{enquiry.id:06d}" + (f"-{item.line_no}" if item_count > 1 else "")
            previous = session.get(QuotationVersion, quote.current_version_id) if quote and quote.current_version_id else None
            if combined:
                latest = session.scalars(select(func.max(Comparison.id)).join(EnquiryItem,
                    EnquiryItem.id == Comparison.enquiry_item_id).where(EnquiryItem.enquiry_id == enquiry.id)
                    .group_by(Comparison.enquiry_item_id)).all()
                for comparison_id in latest:
                    session.add(WorkflowEvent(entity_type="COMPARISON", entity_id=comparison_id,
                        event_type="QUOTE_ITEM_SELECTED" if comparison_id in ids else "QUOTE_ITEM_UNSELECTED",
                        payload_json={}, actor_type="LOCAL_USER", actor_id="quotation", created_at=now))
                for offer in session.scalars(select(WebSupplierOffer).join(EnquiryItem,
                    EnquiryItem.id == WebSupplierOffer.enquiry_item_id).where(EnquiryItem.enquiry_id == enquiry.id)):
                    offer.is_selected = offer.id in web_ids
            if previous and previous.content_hash == digest:
                return self._result(quote, previous)
            if combined and previous and previous.status != EnquiryStatus.PENDING_APPROVAL:
                raise ValueError("The combined quotation has already been decided; create a new enquiry for changes")
            if quote is None:
                quote = Quotation(quote_number=quote_number, enquiry_id=enquiry.id, created_at=now)
                session.add(quote)
                session.flush()
            if previous:
                previous.superseded_at = now
            total = sum((row['price'].line_total for row in prepared), Decimal('0'))
            vat_amount, grand_total = tax_totals(total, self.tax_status, self.vat_type)
            quantity = sum(row['quantity'] for row in prepared)
            if total >= Decimal("10000000000000000") or grand_total >= Decimal("10000000000000000") or quantity >= 2**31:
                raise ValueError("ยอดรวมหรือจำนวนสูงเกินขนาดที่ระบบรองรับ")
            first = prepared[0]
            multiple = len(prepared) > 1
            version = QuotationVersion(
                quotation_id=quote.id, version_no=previous.version_no + 1 if previous else 1,
                status=EnquiryStatus.PENDING_APPROVAL,
                source_comparison_id=next((row['comparison'].id for row in prepared if row['comparison']), None),
                customer_name=enquiry.customer_name, currency='THB',
                selected_supplier_id=None if multiple else first['supplier_id'],
                selected_sku='MULTIPLE' if multiple else first['sku'], quantity=quantity,
                unit_supplier_cost_internal=(sum(row['cost'] * row['quantity'] for row in prepared) / quantity).quantize(Decimal('0.01')),
                unit_selling_price=(total / quantity).quantize(Decimal('0.01')),
                line_total=total, content_hash=digest, tax_status=self.tax_status, vat_type=self.vat_type,
                vat_amount=vat_amount, grand_total=grand_total, created_at=now)
            session.add(version)
            session.flush()
            for line_no, row in enumerate(prepared, 1):
                allocations = row['allocations']
                line = QuotationLine(quotation_version_id=version.id, line_no=line_no,
                    enquiry_item_id=row['item'].id if row['item'] else None,
                    manual_item_id=row['manual'].id if row.get('manual') else None,
                    catalogue_product_id=row['product'].id if row['product'] else None,
                    web_offer_id=row['web_offer'].id if row['web_offer'] else None,
                    supplier_observation_id=allocations[0].supplier_observation_id if len(allocations) == 1 else None,
                    sku=row['sku'], description=row['description'], quantity=row['quantity'],
                    unit_supplier_cost_internal=row['cost'], unit_selling_price=row['price'].unit_selling_price,
                    line_total=row['price'].line_total)
                session.add(line)
                session.flush()
                session.add_all([QuotationLineSupplierAllocation(quotation_line_id=line.id,
                    supplier_observation_id=a.supplier_observation_id, quantity=a.quantity,
                    unit_cost_thb=a.unit_cost_thb) for a in allocations])
            quote.current_version_id = version.id
            enquiry.status = EnquiryStatus.PENDING_APPROVAL
            self._record_pricing(session, version, now)
            return self._result(quote, version)

    def _validate_current_offer(
        self, session, comparison, candidates, product, requirements, now
    ):
        version = session.get(CatalogueVersion, comparison.catalogue_version_id)
        if (
            version is None
            or not version.is_current
            or version.status != ImportStatus.COMPLETED
            or product is None
            or comparison.selected_candidate_id != candidates[0].id
            or any(
                not row.is_eligible
                or not row.is_selected
                or row.allocated_quantity is None
                or row.allocated_quantity <= 0
                for row in candidates
            )
            or sum(row.allocated_quantity or 0 for row in candidates)
            != requirements.quantity
            or {row.catalogue_product_id for row in candidates} != {product.id}
        ):
            raise ValueError("offer evidence changed; refresh the enquiry summary")
        result = self._current_allocation_plan(session, requirements, product, now)
        stored = [
            (row.supplier_observation_id, row.allocated_quantity)
            for row in candidates
        ]
        current = [
            (row.supplier_observation_id, row.allocated_quantity)
            for row in result.allocations
        ]
        if result.selected is None or stored != current:
            raise ValueError("offer is no longer eligible; refresh the enquiry summary")
        return result

    def _current_allocation_plan(
        self, session, requirements, product, now, supplier_id=None
    ):
        from app.services.supplier_catalogue import supplier_offers
        from app.services.knowledge_rollout import mode_for
        use_knowledge = mode_for(requirements.category or product.category) == "active"
        return select_offer(
            requirements,
            EnquiryDecisionService._catalogue_offers(session, [product], use_knowledge=use_knowledge),
            supplier_offers(session, [product], exact_sku=requirements.exact_sku, supplier_id=supplier_id,
                use_knowledge=use_knowledge),
            now,
            pricing=self.pricing,
        )

    @staticmethod
    def _requirements(session, item, *, quantity=None, sku=None):
        record = session.scalar(
            select(EnquiryRequirement).where(
                EnquiryRequirement.enquiry_item_id == item.id
            )
        )
        if record is None:
            raise ValueError("quotation requirements are incomplete")
        return RequirementSet(
            request_type=item.request_type,
            quantity=quantity if quantity is not None else item.quantity,
            exact_sku=sku if sku is not None else item.exact_sku,
            **{
                name: getattr(record, name)
                for name in (
                    "category",
                    "installed_ram_gb_min",
                    "ssd_gb_min",
                    "os_edition",
                    "included_warranty_years_min",
                    "cpu_family",
                    "brand",
                    "screen_size_inches",
                    "budget",
                )
            },
            extra_constraints=record.extra_constraints_json,
            preferences=(record.raw_extraction_json or {}).get("requirements", {}).get("preferences", {}),
        )

    @staticmethod
    def _weighted_cost(allocations, quantity):
        total_cost = sum(
            (row.unit_cost_thb * row.quantity for row in allocations),
            start=Decimal("0"),
        )
        return total_cost / Decimal(quantity)

    def approve(self, version_id: int, expected_hash: str, actor: str) -> Approval:
        return self._decide(version_id, expected_hash, actor, "APPROVED")

    def reject(
        self,
        version_id: int,
        expected_hash: str,
        actor: str,
        comment: str | None = None,
    ) -> Approval:
        return self._decide(version_id, expected_hash, actor, "REJECTED", comment)

    def _decide(
        self,
        version_id: int,
        expected_hash: str,
        actor: str,
        decision: str,
        comment: str | None = None,
    ) -> Approval:
        with self.factory.begin() as session:
            enquiry_id = session.scalar(select(Quotation.enquiry_id).join(QuotationVersion,
                QuotationVersion.quotation_id == Quotation.id).where(QuotationVersion.id == version_id))
            if enquiry_id is not None:
                session.get(Enquiry, enquiry_id, with_for_update=True)
            version = session.get(QuotationVersion, version_id, with_for_update=True)
            if version is None or version.content_hash != expected_hash:
                raise ValueError("content hash does not match quotation version")
            quote = session.get(Quotation, version.quotation_id)
            if quote.current_version_id != version.id:
                raise ValueError("cannot approve a superseded quotation version")
            if version.status != EnquiryStatus.PENDING_APPROVAL:
                existing = session.scalar(select(Approval).where(
                    Approval.quotation_version_id == version.id, Approval.decision == decision)
                    .order_by(Approval.id.desc()))
                if version.status == decision and existing is not None:
                    return existing
                raise ValueError("quotation version has already been decided")
            if decision == "APPROVED":
                from app.services.approval_supply import validate_approval_supply
                validate_quotation_prices(session, version.id, self.settings)
                validate_approval_supply(self, session, version)
            approval = Approval(
                quotation_version_id=version.id,
                content_hash=version.content_hash,
                actor_type="USER",
                actor_identifier=actor,
                decision=decision,
                comment=comment,
                created_at=self.clock.now(),
            )
            session.add(approval)
            version.status = EnquiryStatus(decision)
            if decision == "APPROVED" and self.job_queue is not None:
                self.job_queue.enqueue_in_session(session, "CALL_QUOTE_PROVIDER",
                    {"quotation_version_id": version.id, "actor": actor}, entity_type="QUOTATION_VERSION",
                    entity_id=version.id, dedupe_key=f"QUOTE:{version.id}:EXTERNAL_CREATE")
            session.add(
                AuditEvent(
                    entity_type="QUOTATION_VERSION",
                    entity_id=version.id,
                    entity_version=str(version.version_no),
                    action=f"QUOTATION_{decision}",
                    actor_type="USER",
                    actor_identifier=actor,
                    after_json={
                        "status": decision,
                        "content_hash": version.content_hash,
                    },
                    reason_code=comment,
                    metadata_json={},
                    created_at=self.clock.now(),
                )
            )
            session.flush()
            return approval

    def revise(
        self,
        version_id: int,
        *,
        sku: str | None = None,
        supplier_id: int | None = None,
        quantity: int | None = None,
        unit_selling_price: Decimal | None = None,
    ) -> QuoteVersionResult:
        now = self.clock.now()
        with self.factory.begin() as session:
            old = session.get(QuotationVersion, version_id)
            quote = session.get(Quotation, old.quotation_id) if old else None
            line = session.scalar(
                select(QuotationLine).where(
                    QuotationLine.quotation_version_id == version_id
                )
            )
            if (
                old is None
                or quote is None
                or line is None
                or quote.current_version_id != old.id
            ):
                raise ValueError("quotation version is not current")
            if session.scalar(select(func.count()).select_from(QuotationLine).where(QuotationLine.quotation_version_id == version_id)) > 1:
                raise ValueError("A multi-item quotation cannot use the single-item revision form")
            if line.manual_item_id is not None:
                raise ValueError("แก้รายการที่เพิ่มเองจากฟอร์มใน Telegram แล้วสร้าง Preview ใหม่")
            if line.web_offer_id is not None:
                raise ValueError("Refresh and confirm web offers through the enquiry page before recreating the quotation")
            new_sku = normalize_sku(sku) if sku is not None else old.selected_sku
            new_quantity = quantity if quantity is not None else old.quantity
            new_price = (
                unit_selling_price
                if unit_selling_price is not None
                else old.unit_selling_price
            )
            line_allocations = session.scalars(
                select(QuotationLineSupplierAllocation)
                .where(QuotationLineSupplierAllocation.quotation_line_id == line.id)
                .order_by(QuotationLineSupplierAllocation.id)
            ).all()
            supplier_ids = dict(
                session.execute(
                    select(
                        SupplierObservation.id,
                        SupplierObservation.supplier_id,
                    ).where(
                        SupplierObservation.id.in_(
                            [row.supplier_observation_id for row in line_allocations]
                        )
                    )
                ).all()
            )
            allocations = [
                QuoteSupplierAllocation(
                    supplier_observation_id=row.supplier_observation_id,
                    supplier_id=supplier_ids[row.supplier_observation_id],
                    quantity=row.quantity,
                    unit_cost_thb=row.unit_cost_thb,
                )
                for row in line_allocations
            ]
            if not allocations and line.supplier_observation_id is not None:
                observation = session.get(
                    SupplierObservation, line.supplier_observation_id
                )
                allocations = [
                    QuoteSupplierAllocation(
                        supplier_observation_id=observation.id,
                        supplier_id=observation.supplier_id,
                        quantity=old.quantity,
                        unit_cost_thb=old.unit_supplier_cost_internal,
                    )
                ]

            if sku is not None or supplier_id is not None or quantity is not None:
                comparison = session.get(Comparison, old.source_comparison_id)
                item = session.get(EnquiryItem, line.enquiry_item_id)
                catalogue = session.scalar(
                    select(CatalogueVersion).where(
                        CatalogueVersion.is_current.is_(True),
                        CatalogueVersion.status == ImportStatus.COMPLETED,
                    )
                )
                if (
                    comparison is None
                    or item is None
                    or catalogue is None
                    or not catalogue.is_current
                    or catalogue.status != ImportStatus.COMPLETED
                ):
                    raise ValueError("catalogue changed; refresh the enquiry summary")
                product = session.scalar(
                    select(CatalogueProduct).where(
                        CatalogueProduct.catalogue_version_id == catalogue.id,
                        CatalogueProduct.sku_normalized == new_sku,
                    )
                )
                if product is None:
                    raise ValueError(
                        "revised SKU is unavailable in the current catalogue"
                    )
                requirements = self._requirements(
                    session,
                    item,
                    quantity=new_quantity,
                    sku=(
                        new_sku
                        if item.request_type == "EXACT_SKU" and sku is not None
                        else None
                    ),
                )
                plan = self._current_allocation_plan(
                    session,
                    requirements,
                    product,
                    now,
                    supplier_id=supplier_id,
                )
                if plan.selected is None:
                    raise ValueError("revision has no eligible supplier allocation")
                allocations = [
                    QuoteSupplierAllocation(
                        supplier_observation_id=row.supplier_observation_id,
                        supplier_id=row.supplier_id,
                        quantity=row.allocated_quantity,
                        unit_cost_thb=row.unit_cost_thb,
                    )
                    for row in plan.allocations
                ]
                new_description = self._description(product)
                catalogue_product_id = product.id
            else:
                new_description = line.description
                catalogue_product_id = line.catalogue_product_id
            if not allocations:
                raise ValueError("quotation supplier allocations are missing")
            new_supplier = (
                allocations[0].supplier_id if len(allocations) == 1 else None
            )
            weighted_cost = self._weighted_cost(allocations, new_quantity)
            if (
                (sku is not None or supplier_id is not None or quantity is not None)
                and unit_selling_price is None
            ):
                new_price = self.pricing.calculate(
                    weighted_cost, new_quantity
                ).unit_selling_price
            digest = content_hash(
                QuoteContent(
                    tax_status=old.tax_status, vat_type=old.vat_type,
                    lines=[
                        QuoteLineContent(
                            sku=new_sku,
                            supplier_id=new_supplier,
                            quantity=new_quantity,
                            unit_selling_price=new_price,
                            allocations=allocations,
                        )
                    ]
                )
            )
            if digest == old.content_hash:
                return self._result(quote, old)
            new_line_total = (new_price * Decimal(new_quantity)).quantize(Decimal("0.01"))
            vat_amount, grand_total = tax_totals(new_line_total, old.tax_status, old.vat_type)
            record = session.scalar(select(EnquiryRequirement).where(EnquiryRequirement.enquiry_item_id == line.enquiry_item_id))
            if record and record.budget is not None and grand_total > record.budget:
                raise ValueError("Quotation including VAT exceeds customer budget")
            old.superseded_at = now
            version = QuotationVersion(
                quotation_id=quote.id,
                version_no=old.version_no + 1,
                status=EnquiryStatus.PENDING_APPROVAL,
                source_comparison_id=old.source_comparison_id,
                customer_name=old.customer_name,
                currency=old.currency,
                selected_supplier_id=new_supplier,
                selected_sku=new_sku,
                quantity=new_quantity,
                unit_supplier_cost_internal=weighted_cost,
                unit_selling_price=new_price,
                tax_status=old.tax_status, vat_type=old.vat_type,
                vat_amount=vat_amount, grand_total=grand_total,
                line_total=(new_price * Decimal(new_quantity)).quantize(
                    Decimal("0.01")
                ),
                content_hash=digest,
                created_at=now,
            )
            session.add(version)
            session.flush()
            revised_line = QuotationLine(
                    quotation_version_id=version.id,
                    line_no=1,
                    enquiry_item_id=line.enquiry_item_id,
                    catalogue_product_id=catalogue_product_id,
                    supplier_observation_id=(
                        allocations[0].supplier_observation_id
                        if len(allocations) == 1
                        else None
                    ),
                    sku=new_sku,
                    description=new_description,
                    quantity=new_quantity,
                    unit_supplier_cost_internal=weighted_cost,
                    unit_selling_price=new_price,
                    line_total=version.line_total,
                )
            session.add(revised_line)
            session.flush()
            session.add_all(
                [
                    QuotationLineSupplierAllocation(
                        quotation_line_id=revised_line.id,
                        supplier_observation_id=allocation.supplier_observation_id,
                        quantity=allocation.quantity,
                        unit_cost_thb=allocation.unit_cost_thb,
                    )
                    for allocation in allocations
                ]
            )
            quote.current_version_id = version.id
            validate_quotation_prices(session, version.id, self.settings)
            self._record_pricing(session, version, now, revised=True)
            return self._result(quote, version)

    def _record_pricing(self, session, version, now, *, revised=False):
        session.add(AuditEvent(entity_type="QUOTATION_VERSION", entity_id=version.id,
            entity_version=str(version.version_no), action="QUOTATION_DRAFT_REVISED" if revised else "QUOTATION_DRAFT_CREATED",
            actor_type="SYSTEM", after_json={"content_hash": version.content_hash},
            metadata_json={"pricing_policy": "PRESERVED_OR_EXPLICIT" if revised else "COST_MARKUP",
                           "configured_markup_percent": str(self.pricing.markup_percent)}, created_at=now))

    @staticmethod
    def _description(product: CatalogueProduct) -> str:
        identity = " ".join(str(value).strip() for value in (product.brand, product.model) if value)
        parts = [identity or product.product_name or product.sku_normalized, product.cpu_family]
        parts.extend(f"{value}{suffix}" for value, suffix in (
            (product.installed_ram_gb, "GB RAM"), (product.ssd_gb, "GB SSD")) if value is not None)
        parts.append(product.os_edition)
        if product.included_warranty_years is not None:
            parts.append(f"{product.included_warranty_years}-year included warranty")
        return "; ".join(str(value).strip() for value in parts if value and str(value).strip())

    @staticmethod
    def _result(quote: Quotation, version: QuotationVersion) -> QuoteVersionResult:
        return QuoteVersionResult(
            quotation_id=quote.id,
            version_id=version.id,
            quote_number=quote.quote_number,
            version_no=version.version_no,
            status=version.status,
            content_hash=version.content_hash,
        )
