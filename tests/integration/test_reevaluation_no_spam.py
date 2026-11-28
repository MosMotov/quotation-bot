import pytest
from sqlalchemy import select, func

from app.clock import FixedTrialClock
from app.domain.schemas import DecisionResult
from app.jobs.reevaluate_enquiry import ReevaluateEnquiryJobHandler
from app.persistence.models import (Comparison, ComparisonCandidate, Enquiry, EnquiryItem, EnquiryRequirement,
    CatalogueKnowledgeLink, Job, SupplierObservation, WorkflowEvent, Quotation)
from app.services.decisions import EnquiryDecisionService
from app.services.jobs import DurableJobQueue
from app.services.research_queue import enqueue_evidence_reevaluations
from app.telegram.fake import FakeTelegramGateway
from tests.integration.test_quotations import _selected_comparison
from tests.integration.test_telegram_workflow import _service, _email, _callback


def selected_request(factory, tmp_path):
    cid = _selected_comparison(factory)
    email = _email(factory, {"request_id": "NO-SPAM", "body": "test"})
    with factory.begin() as session:
        comparison = session.get(Comparison, cid)
        item = session.get(EnquiryItem, comparison.enquiry_item_id)
        session.get(Enquiry, item.enquiry_id).email_id = email
        enquiry_id = item.enquiry_id
    gateway = FakeTelegramGateway()
    workflow = _service(factory, gateway, tmp_path)
    handler = ReevaluateEnquiryJobHandler(factory, FixedTrialClock(), DurableJobQueue(factory, FixedTrialClock()), workflow)
    return cid, enquiry_id, gateway, workflow, handler


def test_selected_offer_reuses_buttons_and_sends_no_unchanged_revisions(postgres_session_factory, tmp_path):
    factory = postgres_session_factory
    cid, eid, gateway, workflow, handler = selected_request(factory, tmp_path)
    handler({"enquiry_id": eid, "revision": "evidence:initial"})
    count = len(gateway.messages)
    assert count > 0
    with factory() as session:
        candidate_id = session.get(Comparison, cid).selected_candidate_id
    for revision in ("evidence:2", "evidence:3", "evidence:initial"):
        handler({"enquiry_id": eid, "revision": revision})
    assert len(gateway.messages) == count
    with factory() as session:
        item_id = session.get(Comparison, cid).enquiry_item_id
        assert session.scalar(select(func.count()).select_from(Comparison).where(Comparison.enquiry_item_id == item_id)) == 1
        assert session.get(Comparison, cid).selected_candidate_id == candidate_id
    workflow.handle_update(_callback(500, f"c:{cid}:u"))
    with factory() as session:
        assert session.scalar(select(Quotation.id).where(Quotation.enquiry_id == eid)) is not None


def test_changed_price_sends_new_result_then_stops_repeating(postgres_session_factory, tmp_path):
    factory = postgres_session_factory
    cid, eid, gateway, workflow, handler = selected_request(factory, tmp_path)
    handler({"enquiry_id": eid, "revision": "initial"})
    count = len(gateway.messages)
    with factory.begin() as session:
        candidate = session.get(ComparisonCandidate, session.get(Comparison, cid).selected_candidate_id)
        session.get(SupplierObservation, candidate.supplier_observation_id).unit_cost_thb += 10
    handler({"enquiry_id": eid, "revision": "changed-price"})
    assert len(gateway.messages) > count
    changed = len(gateway.messages)
    handler({"enquiry_id": eid, "revision": "unrelated-new-revision"})
    assert len(gateway.messages) == changed


def test_additional_rejected_candidate_does_not_replace_existing_buttons(postgres_session_factory, tmp_path, monkeypatch):
    import app.services.decisions as decisions
    factory = postgres_session_factory
    cid, eid, gateway, workflow, handler = selected_request(factory, tmp_path)
    handler({"enquiry_id": eid, "revision": "initial"})
    count = len(gateway.messages)
    original = decisions.select_offer
    def evaluate(*args, **kwargs):
        result = original(*args, **kwargs)
        rejected = result.candidates[0].model_copy(update={"sku_normalized": "ADDITIONAL-REJECTED",
            "is_eligible": False, "is_selected": False, "allocated_quantity": None, "rank_order": None})
        result.candidates.append(rejected)
        return result
    monkeypatch.setattr(decisions, "select_offer", evaluate)
    handler({"enquiry_id": eid, "revision": "extra-rejected-product"})
    assert len(gateway.messages) == count
    with factory() as session:
        item_id = session.get(Comparison, cid).enquiry_item_id
        assert session.scalar(select(func.max(Comparison.id)).where(Comparison.enquiry_item_id == item_id)) == cid
        assert session.scalar(select(ComparisonCandidate.id).where(ComparisonCandidate.comparison_id == cid,
            ComparisonCandidate.sku_normalized == "ADDITIONAL-REJECTED")) is not None


def test_cancelled_enquiry_rejects_replay_and_direct_delivery(postgres_session_factory, tmp_path):
    factory = postgres_session_factory
    cid, eid, gateway, workflow, handler = selected_request(factory, tmp_path)
    payload = {"enquiry_id": eid, "revision": "before-cancellation"}
    handler(payload)
    count = len(gateway.messages)
    with factory.begin() as session:
        item = session.get(EnquiryItem, session.get(Comparison, cid).enquiry_item_id)
        record = session.scalar(select(EnquiryRequirement).where(EnquiryRequirement.enquiry_item_id == item.id))
        result = DecisionResult.model_validate(record.raw_extraction_json["decision"])
        session.get(Enquiry, eid).status = "CANCELLED"
        item.status = "CANCELLED"
    handler(payload)
    handler({"enquiry_id": eid, "revision": "after-cancellation"})
    with pytest.raises(ValueError, match="no longer open"):
        EnquiryDecisionService(factory, FixedTrialClock()).reevaluate(eid, revision=payload["revision"])
    with pytest.raises(ValueError, match="closed"):
        workflow.deliver_enquiry_results([result], revision="force-send")
    from app.services.quotations import QuotationService
    with pytest.raises(ValueError, match="closed"):
        QuotationService(factory, FixedTrialClock()).confirm_offer(cid)
    assert len(gateway.messages) == count


def test_unrequested_attribute_does_not_queue_enquiry_and_cancelled_requests_stay_closed(postgres_session_factory):
    factory, clock = postgres_session_factory, FixedTrialClock()
    cid = _selected_comparison(factory)
    with factory.begin() as session:
        candidate = session.get(ComparisonCandidate, session.get(Comparison, cid).selected_candidate_id)
        product_id = session.get(CatalogueKnowledgeLink, candidate.catalogue_product_id).product_id
        eid = session.get(EnquiryItem, session.get(Comparison, cid).enquiry_item_id).enquiry_id
        queue = DurableJobQueue(factory, clock)
        for attribute in ("color", "warranty_service_type"):
            enqueue_evidence_reevaluations(session, queue, product_id, revision="irrelevant-" + attribute, changed_attribute=attribute)
        session.flush()
        assert not session.scalar(select(Job.id).where(Job.job_type == "REEVALUATE_ENQUIRY"))
        enqueue_evidence_reevaluations(session, queue, product_id, revision="requested-memory", changed_attribute="installed_ram_gb")
        session.flush()
        assert session.scalar(select(Job.id).where(Job.job_type == "REEVALUATE_ENQUIRY")) is not None
        session.get(Enquiry, eid).status = "CANCELLED"
        enqueue_evidence_reevaluations(session, queue, product_id, revision="after-cancel", changed_attribute="installed_ram_gb")
        assert session.scalar(select(Job.id).where(Job.dedupe_key == f"reevaluate:{eid}:after-cancel")) is None
