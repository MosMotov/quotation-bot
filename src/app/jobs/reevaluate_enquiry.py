from app.services.decisions import EnquiryDecisionService
from app.services.jobs import DomainJobError, InfrastructureJobError
from sqlalchemy import func, select
from app.persistence.models import Comparison, Enquiry, EnquiryItem, EnquiryRequirement, Quotation, TelegramNotification, WorkflowEvent
from app.domain.schemas import DecisionResult
from app.services.response_timing import result_fingerprint


class ReevaluateEnquiryJobHandler:
    def __init__(self, factory, clock, queue, workflow=None):
        self.decisions = EnquiryDecisionService(factory, clock, research_queue=queue)
        self.workflow = workflow

    def __call__(self, payload):
        return self.run_claimed(payload, lambda: None)

    def run_claimed(self, payload, check_active):
        try:
            check_active()
            with self.decisions.factory() as session:
                enquiry_id = int(payload["enquiry_id"])
                enquiry = session.get(Enquiry, enquiry_id)
                if enquiry is None or enquiry.status not in {"NEW", "NO_VALID_OFFER", "NEEDS_CLARIFICATION",
                        "OFFER_SELECTED", "WAITING_OFFER_CONFIRMATION"} or session.scalar(select(Quotation.id).where(
                            Quotation.enquiry_id == enquiry_id).limit(1)):
                    return
                latest_delivery = session.scalar(select(WorkflowEvent).where(
                    WorkflowEvent.entity_type == "ENQUIRY", WorkflowEvent.entity_id == enquiry_id,
                    WorkflowEvent.event_type == "ENQUIRY_RESULTS_DELIVERED").order_by(WorkflowEvent.id.desc()).limit(1))
                previous_fingerprint = latest_delivery.payload_json.get("result_fingerprint") if latest_delivery else None
                previous_comparisons = set(latest_delivery.payload_json.get("comparison_ids", [])) if latest_delivery else set()
                if previous_fingerprint is None and session.scalar(select(TelegramNotification.id).where(
                        TelegramNotification.entity_type == "ENQUIRY", TelegramNotification.entity_id == enquiry_id,
                        TelegramNotification.message_kind == "ENQUIRY_RESULT", TelegramNotification.status == "SENT").limit(1)):
                    records = session.scalars(select(EnquiryRequirement).join(EnquiryItem,
                        EnquiryItem.id == EnquiryRequirement.enquiry_item_id).where(EnquiryItem.enquiry_id == enquiry_id)).all()
                    decisions = [row.raw_extraction_json.get("decision") for row in records]
                    if decisions and all(decisions):
                        previous_fingerprint = result_fingerprint([DecisionResult.model_validate(row) for row in decisions])
                        previous_comparisons = {row["comparison_id"] for row in decisions if row.get("comparison_id")}
            if payload.get("research_deadline"):
                with self.decisions.factory() as session:
                    enquiry = session.get(Enquiry, int(payload["enquiry_id"]))
                    item = session.get(EnquiryItem, int(payload["enquiry_item_id"]))
                    quoted = session.scalar(select(Quotation.id).where(
                        Quotation.enquiry_id == int(payload["enquiry_id"])).limit(1))
                    if item is None or item.status != "NO_VALID_OFFER" or enquiry is None or quoted or enquiry.status not in {
                            "NEW", "NO_VALID_OFFER", "NEEDS_CLARIFICATION", "OFFER_SELECTED", "WAITING_OFFER_CONFIRMATION"}:
                        return
            results = self.decisions.reevaluate(int(payload["enquiry_id"]), revision=payload["revision"])
            check_active()
            if self.workflow is not None:
                with self.decisions.factory() as session:
                    enquiry = session.get(Enquiry, int(payload["enquiry_id"]))
                    quoted = session.scalar(select(Quotation.id).where(Quotation.enquiry_id == enquiry.id).limit(1))
                    current = all(row.comparison_id == session.scalar(select(func.max(Comparison.id)).where(
                        Comparison.enquiry_item_id == row.enquiry_item_id)) for row in results)
                    notify = self.workflow._requires_summary(session, enquiry)
                unchanged = (result_fingerprint(results) == previous_fingerprint and
                    {row.comparison_id for row in results if row.comparison_id} == previous_comparisons)
                from app.domain.matching import missing_requirement_fields
                from app.domain.schemas import RequirementSet
                from app.services.research_queue import research_state
                from datetime import datetime
                search_due = False
                with self.decisions.factory() as session:
                    for result in results:
                        if result.status != 'NO_VALID_OFFER':
                            continue
                        record = session.scalar(select(EnquiryRequirement).where(
                            EnquiryRequirement.enquiry_item_id == result.enquiry_item_id))
                        raw = record.raw_extraction_json
                        if raw.get('supplier_search') is not None or missing_requirement_fields(
                                RequirementSet.model_validate(raw['requirements'])):
                            continue
                        research = research_state(session, raw.get('supplier_knowledge_research', {}))
                        deadline = research.get('wait_until')
                        search_due |= (research['status'] not in {'PENDING', 'REVIEW_REQUIRED'} or
                            bool(deadline and self.decisions.clock.now() >= datetime.fromisoformat(deadline)))
                if current and not quoted and notify and (not unchanged or search_due):
                    self.workflow.deliver_enquiry_results(results, check_active=check_active, revision=payload["revision"])
        except ValueError as exc:
            raise DomainJobError(str(exc)) from exc
        except InfrastructureJobError:
            raise
        except Exception as exc:
            raise InfrastructureJobError("Enquiry reevaluation or result delivery interrupted") from exc
