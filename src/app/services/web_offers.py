"""Review retailer evidence without turning it into catalogue inventory."""
from datetime import datetime
from decimal import Decimal, InvalidOperation

from sqlalchemy import select

from app.persistence.models import Comparison, Enquiry, EnquiryItem, WebSupplierOffer, WorkflowEvent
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
