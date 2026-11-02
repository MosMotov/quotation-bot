"""Observed server receipt to Telegram delivery, excluding unobserved client reads."""
from sqlalchemy import func, select, tuple_

from app.persistence.models import Comparison, Email, Enquiry, EnquiryItem, Job, TelegramNotification, TelegramTextRequest, WorkflowEvent


def research_timing(session, enquiry_id, started):
    comparisons = select(Comparison.id).join(EnquiryItem,
        EnquiryItem.id == Comparison.enquiry_item_id).where(EnquiryItem.enquiry_id == enquiry_id)
    snapshots = session.scalars(select(WorkflowEvent.payload_json).where(
        WorkflowEvent.entity_type == 'COMPARISON', WorkflowEvent.entity_id.in_(comparisons),
        WorkflowEvent.event_type == 'SUPPLIER_SEARCH_METRICS')).all()
    ids = {value for snapshot in snapshots for value in snapshot.get('research_job_ids', [])}
    parents = session.scalars(select(Job).where(Job.id.in_(ids),
        Job.entity_type == 'KNOWLEDGE_PRODUCT', Job.job_type == 'DISCOVER_PRODUCT_DOCUMENTS')).all()
    pairs = {(row.entity_id, row.payload_json['run_key']) for row in parents if row.payload_json.get('run_key')}
    jobs = session.scalars(select(Job).where(Job.entity_type == 'KNOWLEDGE_PRODUCT',
        Job.job_type.in_(['DISCOVER_PRODUCT_DOCUMENTS', 'ANALYSE_PRODUCT_DOCUMENT']),
        tuple_(Job.entity_id, Job.payload_json['run_key'].astext).in_(pairs))).all() if pairs else []
    missing = len(ids) - sum(bool(row.payload_json.get('run_key')) for row in parents)
    pending = sum(row.status in {'PENDING', 'RUNNING'} for row in jobs)
    failed = sum(row.status == 'FAILED' for row in jobs)
    incomplete = missing or not snapshots or any(
        row.status not in {'SUCCEEDED', 'FAILED'} or row.finished_at is None for row in jobs)
    settled = max((row.finished_at for row in jobs), default=None) if not incomplete else None
    # Shared research can finish before this request arrived; its remaining wait is zero.
    elapsed = max(0, round((settled - started).total_seconds() * 1000)) if settled else None
    state = ('PENDING' if pending else 'UNKNOWN' if incomplete else 'FAILED' if failed
        else 'SETTLED' if jobs else 'NOT_REQUIRED')
    return {'status': state, 'pending_jobs': pending, 'failed_jobs': failed,
        'missing_jobs': missing, 'settled_ms': elapsed}


def record_delivery(factory, clock, enquiry_id, comparison_ids):
    key = sorted({value for value in comparison_ids if value is not None})
    with factory.begin() as session:
        session.get(Enquiry, enquiry_id, with_for_update=True)
        exists = session.scalar(select(WorkflowEvent.id).where(
            WorkflowEvent.entity_type == 'ENQUIRY', WorkflowEvent.entity_id == enquiry_id,
            WorkflowEvent.event_type == 'ENQUIRY_RESULTS_DELIVERED',
            WorkflowEvent.payload_json['comparison_ids'] == key).limit(1))
        if exists is None:
            session.add(WorkflowEvent(entity_type='ENQUIRY', entity_id=enquiry_id,
                event_type='ENQUIRY_RESULTS_DELIVERED', payload_json={'comparison_ids': key},
                actor_type='SYSTEM', created_at=clock.now()))


def response_timing(session, enquiry):
    if enquiry is None:
        return None
    started = session.scalar(select(func.min(TelegramTextRequest.created_at)).where(
        TelegramTextRequest.enquiry_id == enquiry.id))
    channel = 'Telegram'
    if started is None and enquiry.email_id:
        started = session.scalar(select(Email.ingested_at).where(Email.id == enquiry.email_id))
        channel = 'Email'
    if started is None:
        return None
    first = session.scalar(select(func.min(TelegramNotification.sent_at)).where(
        TelegramNotification.entity_type == 'ENQUIRY', TelegramNotification.entity_id == enquiry.id,
        TelegramNotification.message_kind == 'ENQUIRY_RESULT', TelegramNotification.status == 'SENT'))
    batch = session.scalar(select(func.min(WorkflowEvent.created_at)).where(
        WorkflowEvent.entity_type == 'ENQUIRY', WorkflowEvent.entity_id == enquiry.id,
        WorkflowEvent.event_type == 'ENQUIRY_RESULTS_DELIVERED'))
    def elapsed(end):
        return round((end - started).total_seconds() * 1000) if end and end >= started else None
    return {'channel': channel, 'first_result_ms': elapsed(first), 'first_batch_ms': elapsed(batch),
        'research': research_timing(session, enquiry.id, started)}
