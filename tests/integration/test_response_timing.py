from datetime import timedelta
from types import SimpleNamespace

from sqlalchemy import func, select

from app.domain.schemas import RequirementSet
from app.persistence.models import CatalogueProduct, Enquiry, TelegramNotification, TelegramTextRequest, WorkflowEvent
from app.services.response_timing import record_delivery, response_timing
from tests.integration.test_telegram_text_requests import plan, setup
from tests.integration.test_telegram_supplier_uploads import message


def test_research_timing_tracks_children_failures_missing_and_shared_runs(postgres_session_factory):
    from app.clock import FixedTrialClock
    from app.persistence.models import Comparison, EnquiryItem, Job
    from app.services.response_timing import research_timing
    from tests.integration.test_quotations import _selected_comparison

    factory, now = postgres_session_factory, FixedTrialClock().now()
    comparison_id = _selected_comparison(factory)
    with factory.begin() as session:
        comparison = session.get(Comparison, comparison_id)
        enquiry_id = session.get(EnquiryItem, comparison.enquiry_item_id).enquiry_id
        parent = Job(job_type='DISCOVER_PRODUCT_DOCUMENTS', entity_type='KNOWLEDGE_PRODUCT',
            entity_id=123, payload_json={'run_key': 'timing'}, status='SUCCEEDED',
            available_at=now, created_at=now, finished_at=now)
        child = Job(job_type='ANALYSE_PRODUCT_DOCUMENT', entity_type='KNOWLEDGE_PRODUCT',
            entity_id=123, payload_json={'run_key': 'timing'}, status='PENDING',
            available_at=now, created_at=now)
        session.add_all([parent, child])
        session.flush()
        session.add(WorkflowEvent(entity_type='COMPARISON', entity_id=comparison_id,
            event_type='SUPPLIER_SEARCH_METRICS', payload_json={'research_job_ids': [parent.id]},
            actor_type='SYSTEM', created_at=now))
        session.flush()
        result = research_timing(session, enquiry_id, now)
        assert result['status'] == 'PENDING' and result['settled_ms'] is None
        child.status, child.finished_at = 'FAILED', now + timedelta(seconds=20)
        session.flush()
        result = research_timing(session, enquiry_id, now)
        assert result['status'] == 'FAILED' and result['failed_jobs'] == 1
        assert result['settled_ms'] == 20000
        child.status = 'SUCCEEDED'
        session.flush()
        assert research_timing(session, enquiry_id, now + timedelta(seconds=30))['settled_ms'] == 0
        parent.payload_json = {}
        session.flush()
        result = research_timing(session, enquiry_id, now)
        assert result['status'] == 'UNKNOWN' and result['missing_jobs'] == 1
        assert result['settled_ms'] is None


def test_partial_comparison_history_cannot_claim_research_settled(postgres_session_factory):
    from app.clock import FixedTrialClock
    from app.persistence.models import Comparison, EnquiryItem
    from app.services.response_timing import research_timing
    from tests.integration.test_quotations import _selected_comparison

    factory, now = postgres_session_factory, FixedTrialClock().now()
    comparison_id = _selected_comparison(factory)
    with factory.begin() as session:
        original = session.get(Comparison, comparison_id)
        enquiry_id = session.get(EnquiryItem, original.enquiry_item_id).enquiry_id
        missing = Comparison(enquiry_item_id=original.enquiry_item_id,
            catalogue_version_id=original.catalogue_version_id, evaluation_time=now,
            status=original.status, started_at=now, completed_at=now, created_at=now)
        session.add(missing)
        session.flush()
        result = research_timing(session, enquiry_id, now)
        assert result['status'] == 'UNKNOWN'
        assert result['settled_ms'] is None and result['missing_snapshots'] == 1
        session.add(WorkflowEvent(entity_type='COMPARISON', entity_id=missing.id,
            event_type='SUPPLIER_SEARCH_METRICS', payload_json={'research_job_ids': []},
            actor_type='SYSTEM', created_at=now))
        session.flush()
        result = research_timing(session, enquiry_id, now)
        assert result['status'] == 'NOT_REQUIRED' and result['missing_snapshots'] == 0


def test_delivery_timing_ignores_ack_and_deduplicates_completed_batch(postgres_session_factory, tmp_path):
    factory = postgres_session_factory
    gateway, workflow, worker, _ = setup(factory, tmp_path, [])
    with factory() as session:
        sku = session.scalar(select(CatalogueProduct.sku_normalized).where(CatalogueProduct.lifecycle == 'Active'))
    workflow.text_requests.interpreter = SimpleNamespace(interpret=lambda source: plan(
        RequirementSet(request_type='EXACT_SKU', exact_sku=sku, quantity=1)))
    workflow.handle_update(message(100, text='Quote product'))
    assert worker.run_once()
    with factory.begin() as session:
        request = session.scalar(select(TelegramTextRequest))
        enquiry = session.get(Enquiry, request.enquiry_id)
        request.created_at -= timedelta(seconds=12)
        event = session.scalar(select(WorkflowEvent).where(
            WorkflowEvent.event_type == 'ENQUIRY_RESULTS_DELIVERED', WorkflowEvent.entity_id == enquiry.id))
        assert event is not None
        ids = event.payload_json['comparison_ids']
        enquiry_id = enquiry.id
    record_delivery(factory, workflow.clock, enquiry_id, ids)
    with factory() as session:
        timing = response_timing(session, session.get(Enquiry, enquiry_id))
        assert timing['channel'] == 'Telegram'
        assert timing['first_result_ms'] == timing['first_batch_ms'] == 12000
        assert session.scalar(select(func.count()).select_from(WorkflowEvent).where(
            WorkflowEvent.event_type == 'ENQUIRY_RESULTS_DELIVERED', WorkflowEvent.entity_id == enquiry_id)) == 1
    with factory.begin() as session:
        for row in session.scalars(select(TelegramNotification).where(
                TelegramNotification.entity_id == enquiry_id, TelegramNotification.message_kind == 'ENQUIRY_RESULT')):
            row.status = 'FAILED'
    with factory() as session:
        assert response_timing(session, session.get(Enquiry, enquiry_id))['first_result_ms'] is None
        assert response_timing(session, None) is None


def test_failed_delivery_has_first_result_but_no_completed_batch(postgres_session_factory, tmp_path, monkeypatch):
    factory = postgres_session_factory
    gateway, workflow, worker, _ = setup(factory, tmp_path, [])
    with factory() as session:
        sku = session.scalar(select(CatalogueProduct.sku_normalized).where(CatalogueProduct.lifecycle == 'Active'))
    workflow.text_requests.interpreter = SimpleNamespace(interpret=lambda source: plan(
        RequirementSet(request_type='EXACT_SKU', exact_sku=sku, quantity=1)))
    def fail(*args, **kwargs):
        raise RuntimeError('delivery interrupted')
    original = workflow._send_action_message
    def send_then_fail(*args, **kwargs):
        original(*args, **kwargs)
        fail()
    monkeypatch.setattr(workflow, '_send_action_message', send_then_fail)
    workflow.handle_update(message(100, text='Quote product'))
    assert worker.run_once()
    with factory() as session:
        request = session.scalar(select(TelegramTextRequest))
        timing = response_timing(session, session.get(Enquiry, request.enquiry_id))
        assert timing['first_result_ms'] == 0
        assert timing['first_batch_ms'] is None
