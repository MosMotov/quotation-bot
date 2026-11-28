"""Read-only request outcomes; latest supplier evaluation and recorded external searches."""
import json

from sqlalchemy import func, select, text

from app.config import get_settings
from app.persistence.db import create_engine_from_settings, create_session_factory
from app.persistence.models import Comparison, EnquiryItem, EnquiryRequirement, WorkflowEvent
from app.services.search_metrics import request_outcome_summary


def report(session):
    latest = select(Comparison.enquiry_item_id, func.max(Comparison.id).label("id")).group_by(
        Comparison.enquiry_item_id).subquery()
    items = session.execute(select(EnquiryItem.enquiry_id, Comparison.status)
        .outerjoin(latest, latest.c.enquiry_item_id == EnquiryItem.id)
        .outerjoin(Comparison, Comparison.id == latest.c.id)).all()
    events = session.execute(select(EnquiryItem.enquiry_id, WorkflowEvent.payload_json)
        .join(WorkflowEvent, WorkflowEvent.entity_id == EnquiryItem.id)
        .where(WorkflowEvent.entity_type == "ENQUIRY_ITEM",
            WorkflowEvent.event_type == "EXTERNAL_SUPPLIER_SEARCH")).all()
    legacy = session.scalar(select(func.count()).select_from(EnquiryRequirement).where(
        EnquiryRequirement.raw_extraction_json["supplier_search"].has_key("searched_at"),
        ~EnquiryRequirement.raw_extraction_json["supplier_search"].has_key("fallback_reason")))
    summary = request_outcome_summary(items, [(eid, payload.get("reason", "UNKNOWN")) for eid, payload in events])
    if legacy:
        for key in summary["rates"]:
            if key.startswith("external_search"):
                summary["rates"][key] = None
    return {**summary,
        "legacy_search_items_without_reason": legacy,
        "scope": "all stored enquiries; latest comparison per item; automatic report fallback results only",
        "limitations": "Historical uninstrumented searches, interrupted calls and manual web refreshes are not counted."}


if __name__ == "__main__":
    factory = create_session_factory(create_engine_from_settings(get_settings()))
    with factory() as session:
        session.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
        print(json.dumps(report(session), indent=2))
