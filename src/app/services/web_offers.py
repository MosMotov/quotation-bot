"""Review retailer evidence without turning it into catalogue inventory."""
from datetime import datetime
from decimal import Decimal, InvalidOperation

from sqlalchemy import select

from app.persistence.models import Comparison, Enquiry, EnquiryItem, Quotation, WebSupplierOffer, WorkflowEvent
from app.domain.web_offer_evidence import digest, validate_evidence
from app.services.public_web import public_url

RETAILER_HOSTS = {"www.jib.co.th", "www.advice.co.th", "www.bnn.in.th"}


def requirements_hash(session, item):
    from app.services.quotations import QuotationService
    return digest(QuotationService._requirements(session, item).model_dump(mode="json", exclude={"preferences"}))


class WebOfferService:
    def __init__(self, factory, clock):
        self.factory, self.clock = factory, clock

    def record(self, item_id, evidence):
        with self.factory.begin() as session:
            item = session.get(EnquiryItem, item_id)
            if item is None:
                raise ValueError("Enquiry item not found")
            session.scalar(select(Enquiry).where(Enquiry.id == item.enquiry_id).with_for_update())
            return self._record(session, item, evidence)

    def _record(self, session, item, evidence):
        evidence = dict(evidence)
        if not public_url(evidence.get("url", "")):
            raise ValueError("Offer must reference a public product-page URL")
        evidence.pop("offer_id", None)
        # Only raster data URIs can be embedded on the review page.
        image = evidence.get("evidence_image", "") or ""
        if not image.startswith(("data:image/jpeg;base64,", "data:image/png;base64,")) or len(image) > 4_000_000:
            evidence.pop("evidence_image", None)
        req_hash = requirements_hash(session, item)
        fingerprint = digest({"evidence": evidence, "requirements": req_hash, "item_id": item.id})
        existing = session.scalar(select(WebSupplierOffer).where(
            WebSupplierOffer.enquiry_item_id == item.id, WebSupplierOffer.evidence_hash == fingerprint))
        if existing:
            return existing
        try:
            cost = Decimal(str(evidence["unit_cost_thb"]))
            if not cost.is_finite() or cost <= 0 or cost > Decimal("9999999999999999.99"):
                cost = None
        except (KeyError, InvalidOperation, TypeError):
            cost = None
        try:
            checked = datetime.fromisoformat(evidence["checked_at"].replace("Z", "+00:00"))
            if checked.tzinfo is None:
                checked = None
        except (KeyError, ValueError, TypeError, AttributeError):
            checked = None
        row = WebSupplierOffer(enquiry_item_id=item.id, supplier=evidence.get("supplier", ""),
            product=evidence.get("product", ""), url=evidence["url"], unit_cost_thb=cost,
            checked_at=checked, evidence_json=evidence, evidence_hash=fingerprint,
            requirements_hash=req_hash, is_current=True, is_selected=False, created_at=self.clock.now())
        session.add(row)
        session.flush()
        return row

    def replace(self, item_id, offers):
        with self.factory.begin() as session:
            item = session.get(EnquiryItem, item_id)
            if item is None:
                raise ValueError("Enquiry item not found")
            session.scalar(select(Enquiry).where(Enquiry.id == item.enquiry_id).with_for_update())
            current = session.scalars(select(WebSupplierOffer).where(WebSupplierOffer.enquiry_item_id == item.id)).all()
            rows = [self._record(session, item, evidence) for evidence in offers]
            retained = {row.id for row in rows}
            for row in current:
                if row.id not in retained:
                    row.is_current, row.is_selected = False, False
            for row in rows:
                row.is_current = True
            return rows

    @staticmethod
    def validate(session, row, item, now, *, confirmed=True):
        enquiry = session.get(Enquiry, item.enquiry_id)
        if enquiry is None or enquiry.status in {"CANCELLED", "REJECTED"}:
            raise ValueError("Enquiry is closed")
        validate_evidence(row, item.quantity, now, requirements_hash(session, item), confirmed=confirmed)

    def confirm(self, offer_id, evidence_hash, quantity, *, acknowledged, note, actor):
        now = self.clock.now()
        with self.factory.begin() as session:
            row = session.get(WebSupplierOffer, offer_id)
            item = session.get(EnquiryItem, row.enquiry_item_id) if row else None
            if item is None:
                raise ValueError("Web offer not found")
            session.scalar(select(Enquiry).where(Enquiry.id == item.enquiry_id).with_for_update())
            session.refresh(row)
            session.refresh(item)
            if row.evidence_hash != evidence_hash or quantity != item.quantity:
                raise ValueError("Evidence or requested quantity changed")
            self.validate(session, row, item, now, confirmed=False)
            unresolved = row.evidence_json.get("unverified") or row.evidence_json.get("stock_count") is None
            if not acknowledged or (unresolved and not note.strip()):
                raise ValueError("Explicit confirmation and a note for unresolved evidence are required")
            if row.confirmed_at is not None:
                if row.confirmed_by != actor or row.confirmation_note != note.strip()[:2000]:
                    raise ValueError("Confirmation is immutable; refresh the web evidence before changing it")
                self._select(session, item, row, actor)
                return item.enquiry_id
            self._select(session, item, row, actor)
            row.confirmed_at, row.confirmed_quantity = now, quantity
            row.confirmed_by, row.confirmation_note = actor, note.strip()[:2000]
            session.add(WorkflowEvent(entity_type="WEB_OFFER", entity_id=row.id, event_type="WEB_OFFER_CONFIRMED",
                payload_json={"evidence_hash": row.evidence_hash, "quantity": quantity, "note": row.confirmation_note},
                actor_type="LOCAL_USER", actor_id=actor, created_at=now))
            return item.enquiry_id

    def review_and_select(self, offer_id, evidence_hash, quantity, *, unit_cost_thb, available_quantity,
                          acknowledged, specifications_confirmed, note, actor):
        now = self.clock.now()
        actor, note = actor.strip(), note.strip()
        try:
            cost = Decimal(str(unit_cost_thb))
        except (InvalidOperation, TypeError, ValueError):
            raise ValueError("กรุณาระบุต้นทุนต่อหน่วยเป็นเงินบาท") from None
        if not cost.is_finite() or not 0 < cost <= Decimal("9999999999999999.99") or cost != cost.quantize(Decimal("0.01")):
            raise ValueError("ต้นทุนต้องมากกว่า 0 และมีทศนิยมไม่เกิน 2 ตำแหน่ง")
        if not acknowledged or not specifications_confirmed or not actor or len(actor) > 100 or not note or len(note) > 2000:
            raise ValueError("กรุณาระบุผู้ตรวจ รายละเอียดหลักฐาน และยืนยันราคา สต็อก รุ่นและสเปกให้ครบ")
        if type(available_quantity) is not int or available_quantity < 1:
            raise ValueError("กรุณาระบุจำนวนพร้อมขายที่ตรวจสอบแล้ว")
        with self.factory.begin() as session:
            source = session.get(WebSupplierOffer, offer_id)
            item = session.get(EnquiryItem, source.enquiry_item_id) if source else None
            if item is None:
                raise ValueError("ไม่พบข้อเสนอจากเว็บ")
            enquiry = session.get(Enquiry, item.enquiry_id, with_for_update=True)
            session.refresh(source)
            session.refresh(item)
            if enquiry.status not in {"NEW", "NO_VALID_OFFER", "NEEDS_CLARIFICATION", "OFFER_SELECTED", "WAITING_OFFER_CONFIRMATION"} or session.scalar(
                    select(Quotation.id).where(Quotation.enquiry_id == enquiry.id).limit(1)):
                raise ValueError("คำขอนี้ปิดแล้วหรือสร้างใบเสนอราคาแล้ว")
            req_hash = requirements_hash(session, item)
            if source.evidence_hash != evidence_hash or source.requirements_hash != req_hash or quantity != item.quantity:
                raise ValueError("ข้อเสนอหรือจำนวนที่ต้องการเปลี่ยนแล้ว กรุณาเปิดรายการใหม่")
            if source.evidence_hash != digest({"evidence": source.evidence_json, "requirements": source.requirements_hash,
                                               "item_id": item.id}):
                raise ValueError("หลักฐานต้นทางเปลี่ยนแล้ว กรุณาค้นเว็บใหม่")
            if available_quantity < quantity:
                raise ValueError("จำนวนพร้อมขายไม่พอกับจำนวนที่ลูกค้าต้องการ")
            submission_key = digest({"offer": offer_id, "evidence_hash": evidence_hash, "quantity": quantity,
                "cost": str(cost.quantize(Decimal("0.01"))), "available_quantity": available_quantity,
                "actor": actor, "note": note})
            existing = session.scalar(select(WebSupplierOffer).where(WebSupplierOffer.enquiry_item_id == item.id,
                WebSupplierOffer.evidence_json["operator_review"]["submission_key"].astext == submission_key))
            if existing:
                self.validate(session, existing, item, now)
                self._select(session, item, existing, actor)
                return item.enquiry_id
            if not source.is_current:
                raise ValueError("ข้อเสนอนี้ถูกแทนที่แล้ว กรุณาตรวจรายการล่าสุด")
            data = source.evidence_json
            hard_mismatches = set(data.get("mismatched", [])) | {
                check["requirement"] for check in data.get("checks", []) if check.get("status") == "mismatch"}
            if hard_mismatches - {"stock_status", "quantity", "budget"}:
                raise ValueError("หลักฐานระบุว่ารุ่นหรือสเปกไม่ตรงคำขอ กรุณาเลือกสินค้าที่ตรงก่อน")
            from app.services.quotations import QuotationService
            from app.services.google_supplier_search import required_checks
            requirements = QuotationService._requirements(session, item)
            if requirements.budget is not None and cost * quantity > requirements.budget:
                raise ValueError("ต้นทุนรวมเกินงบที่ลูกค้าระบุ")
            review = {"source_offer_id": source.id, "source_evidence_hash": source.evidence_hash,
                "source_checked_at": source.checked_at.isoformat() if source.checked_at else None,
                "actor": actor, "note": note, "checked_at": now.isoformat(), "submission_key": submission_key}
            evidence = {**data, "unit_cost_thb": str(cost), "price_text": f"ผู้ตรวจยืนยันต้นทุน {cost} THB/หน่วย",
                "stock_status": "in_stock", "stock_count": available_quantity,
                "stock_text": f"In stock: {available_quantity} units (operator verified)",
                "checked_at": now.isoformat(), "unverified": [], "mismatched": [],
                "checks": [{"requirement": key, "status": "matched", "evidence": f"ผู้ตรวจ {actor} ยืนยัน: {note}"}
                           for key in sorted(required_checks(requirements))], "operator_review": review}
            row = self._record(session, item, evidence)
            self.validate(session, row, item, now, confirmed=False)
            source.is_current, source.is_selected = False, False
            self._select(session, item, row, actor)
            row.confirmed_at, row.confirmed_quantity = now, quantity
            row.confirmed_by, row.confirmation_note = actor, note
            session.add(WorkflowEvent(entity_type="WEB_OFFER", entity_id=row.id, event_type="WEB_OFFER_CONFIRMED",
                payload_json={"evidence_hash": row.evidence_hash, "quantity": quantity, "note": note,
                    "operator_review": review}, actor_type="LOCAL_USER", actor_id=actor, created_at=now))
            return item.enquiry_id

    def add_to_quote(self, offer_id, *, actor, unit_cost_thb=None, evidence_hash=None, quantity=None):
        with self.factory() as session:
            source = session.get(WebSupplierOffer, offer_id)
            item = session.get(EnquiryItem, source.enquiry_item_id) if source else None
            if item is None:
                raise ValueError("ไม่พบรายการสินค้า")
            if ((evidence_hash is not None and evidence_hash != source.evidence_hash)
                    or (quantity is not None and quantity != item.quantity)):
                raise ValueError("รายการหรือจำนวนเปลี่ยนแล้ว กรุณาเปิดรายการล่าสุด")
            cost = source.unit_cost_thb if unit_cost_thb is None else unit_cost_thb
            fingerprint, requested, item_id = source.evidence_hash, item.quantity, item.id
            if cost is None:
                raise ValueError("รายการนี้ยังไม่มีราคา กรุณาระบุต้นทุนต่อหน่วย")
        self.review_and_select(offer_id, fingerprint, requested, unit_cost_thb=cost,
            available_quantity=requested, acknowledged=True, specifications_confirmed=True,
            note="ผู้ใช้งานยืนยันข้อมูลและกดเพิ่มเข้าใบเสนอราคา", actor=actor)
        with self.factory() as session:
            selected = session.scalar(select(WebSupplierOffer).where(WebSupplierOffer.enquiry_item_id == item_id,
                WebSupplierOffer.evidence_json['operator_review']['source_offer_id'].as_integer() == offer_id,
                WebSupplierOffer.confirmed_by == actor,
                WebSupplierOffer.confirmation_note == "ผู้ใช้งานยืนยันข้อมูลและกดเพิ่มเข้าใบเสนอราคา"))
            return selected.id

    def _select(self, session, item, row, actor):
        for other in session.scalars(select(WebSupplierOffer).where(WebSupplierOffer.enquiry_item_id == item.id)):
            other.is_selected = other.id == row.id
        comparison_id = session.scalar(select(Comparison.id).where(Comparison.enquiry_item_id == item.id)
                                       .order_by(Comparison.id.desc()).limit(1))
        if comparison_id:
            session.add(WorkflowEvent(entity_type="COMPARISON", entity_id=comparison_id,
                event_type="QUOTE_ITEM_UNSELECTED", payload_json={"web_offer_id": row.id},
                actor_type="LOCAL_USER", actor_id=actor, created_at=self.clock.now()))

    def unselect(self, offer_id, *, actor="local"):
        with self.factory.begin() as session:
            row = session.get(WebSupplierOffer, offer_id)
            item = session.get(EnquiryItem, row.enquiry_item_id) if row else None
            if item is None:
                raise ValueError("Web offer not found")
            session.scalar(select(Enquiry).where(Enquiry.id == item.enquiry_id).with_for_update())
            session.refresh(row)
            row.is_selected = False
            session.add(WorkflowEvent(entity_type="WEB_OFFER", entity_id=row.id,
                event_type="WEB_OFFER_UNSELECTED", payload_json={}, actor_type="LOCAL_USER",
                actor_id=actor, created_at=self.clock.now()))

    def select_confirmed(self, offer_id, *, actor):
        with self.factory.begin() as session:
            row = session.get(WebSupplierOffer, offer_id)
            item = session.get(EnquiryItem, row.enquiry_item_id) if row else None
            if item is None:
                raise ValueError("Web offer not found")
            session.scalar(select(Enquiry).where(Enquiry.id == item.enquiry_id).with_for_update())
            session.refresh(row)
            session.refresh(item)
            self.validate(session, row, item, self.clock.now())
            self._select(session, item, row, actor)
            session.add(WorkflowEvent(entity_type="WEB_OFFER", entity_id=row.id,
                event_type="WEB_OFFER_SELECTED", payload_json={}, actor_type="LOCAL_USER",
                actor_id=actor, created_at=self.clock.now()))


def selected_web_ids(session, enquiry_id):
    return list(session.scalars(select(WebSupplierOffer.id).join(EnquiryItem,
        EnquiryItem.id == WebSupplierOffer.enquiry_item_id).where(
        EnquiryItem.enquiry_id == enquiry_id, WebSupplierOffer.is_current.is_(True),
        WebSupplierOffer.is_selected.is_(True))))


def selected_comparison_ids(session, enquiry_id):
    from sqlalchemy import func
    from app.persistence.models import Comparison
    latest = set(session.scalars(select(func.max(Comparison.id)).join(EnquiryItem,
        EnquiryItem.id == Comparison.enquiry_item_id).where(EnquiryItem.enquiry_id == enquiry_id)
        .group_by(Comparison.enquiry_item_id)))
    events = session.scalars(select(WorkflowEvent).where(
        WorkflowEvent.entity_type == "COMPARISON", WorkflowEvent.entity_id.in_(latest),
        WorkflowEvent.event_type.in_(["QUOTE_ITEM_SELECTED", "QUOTE_ITEM_UNSELECTED"]))
        .order_by(WorkflowEvent.id.desc()))
    states = {}
    for event in events:
        states.setdefault(event.entity_id, event.event_type)
    return [key for key, state in states.items() if state == "QUOTE_ITEM_SELECTED"]
