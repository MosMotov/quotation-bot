from app.services.decisions import EnquiryDecisionService
from app.services.jobs import DomainJobError, InfrastructureJobError
from sqlalchemy import func, select
from app.persistence.models import Comparison, Enquiry, EnquiryItem, Quotation


class ReevaluateEnquiryJobHandler:
    def __init__(self, factory, clock, queue, workflow=None):
        self.decisions = EnquiryDecisionService(factory, clock, research_queue=queue)
        self.workflow = workflow

    def __call__(self, payload):
        return self.run_claimed(payload, lambda: None)

    def run_claimed(self, payload, check_active):
        try:
            check_active()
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
                if current and not quoted and notify:
                    self.workflow.deliver_enquiry_results(results, check_active=check_active, revision=payload["revision"])
        except ValueError as exc:
            raise DomainJobError(str(exc)) from exc
        except InfrastructureJobError:
            raise
        except Exception as exc:
            raise InfrastructureJobError("Enquiry reevaluation or result delivery interrupted") from exc
