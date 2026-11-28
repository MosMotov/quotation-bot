"""Observed server receipt to Telegram delivery, excluding unobserved client reads."""
from sqlalchemy import func, select, tuple_
from hashlib import sha256
import json

from app.persistence.models import Comparison, Email, Enquiry, EnquiryItem, Job, TelegramNotification, TelegramTextRequest, WorkflowEvent


def research_timing(session, enquiry_id, started):
    comparisons = set(session.scalars(select(Comparison.id).join(EnquiryItem,
        EnquiryItem.id == Comparison.enquiry_item_id).where(EnquiryItem.enquiry_id == enquiry_id)).all())
    events = session.execute(select(WorkflowEvent.entity_id, WorkflowEvent.payload_json).where(
        WorkflowEvent.entity_type == 'COMPARISON', WorkflowEvent.entity_id.in_(comparisons),
        WorkflowEvent.event_type == 'SUPPLIER_SEARCH_METRICS')).all()
    snapshots = [payload for _, payload in events]
    missing_snapshots = len(comparisons - {comparison_id for comparison_id, _ in events})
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
    incomplete = missing or missing_snapshots or not snapshots or any(
        row.status not in {'SUCCEEDED', 'FAILED'} or row.finished_at is None for row in jobs)
    settled = max((row.finished_at for row in jobs), default=None) if not incomplete else None
    # Shared research can finish before this request arrived; its remaining wait is zero.
    elapsed = max(0, round((settled - started).total_seconds() * 1000)) if settled else None
    state = ('PENDING' if pending else 'UNKNOWN' if incomplete else 'FAILED' if failed
        else 'SETTLED' if jobs else 'NOT_REQUIRED')
    return {'status': state, 'pending_jobs': pending, 'failed_jobs': failed,
        'missing_jobs': missing, 'missing_snapshots': missing_snapshots, 'settled_ms': elapsed}


def result_fingerprint(results):
    fields = {"enquiry_item_id", "status", "sku_normalized", "supplier_code", "supplier_cost",
              "unit_selling_price", "line_total", "explanation"}
    rows = [row.model_dump(mode="json", include=fields) for row in results]
    rows.sort(key=lambda row: row["enquiry_item_id"])
    return sha256(json.dumps(rows, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def record_delivery(factory, clock, enquiry_id, comparison_ids, *, results=None):
    key = sorted({value for value in comparison_ids if value is not None})
    with factory.begin() as session:
        session.get(Enquiry, enquiry_id, with_for_update=True)
        exists = session.scalar(select(WorkflowEvent.id).where(
            WorkflowEvent.entity_type == 'ENQUIRY', WorkflowEvent.entity_id == enquiry_id,
            WorkflowEvent.event_type == 'ENQUIRY_RESULTS_DELIVERED',
            WorkflowEvent.payload_json['comparison_ids'] == key).limit(1))
        if exists is None:
            session.add(WorkflowEvent(entity_type='ENQUIRY', entity_id=enquiry_id,
                event_type='ENQUIRY_RESULTS_DELIVERED', payload_json={'comparison_ids': key,
                    **({'result_fingerprint': result_fingerprint(results)} if results is not None else {})},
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
    request_ids = select(TelegramTextRequest.id).where(TelegramTextRequest.enquiry_id == enquiry.id)
    initial_job = session.scalar(select(Job).where(Job.job_type == 'PROCESS_TELEGRAM_TEXT',
        Job.entity_type == 'TELEGRAM_TEXT_REQUEST', Job.entity_id.in_(request_ids)).order_by(Job.id).limit(1))
    item_events = session.execute(select(EnquiryItem.id, EnquiryItem.line_no, WorkflowEvent)
        .join(WorkflowEvent, WorkflowEvent.entity_id == EnquiryItem.id).where(
            EnquiryItem.enquiry_id == enquiry.id, WorkflowEvent.entity_type == 'ENQUIRY_ITEM',
            WorkflowEvent.event_type == 'ENQUIRY_ITEM_RESULTS_DELIVERED').order_by(WorkflowEvent.id)).all()
    items = {}
    for item_id, line_no, event in item_events:
        items.setdefault(item_id, {'item_id': item_id, 'line_no': line_no, 'first_result_ms': elapsed(event.created_at),
            'queue_seconds': event.payload_json.get('queue_seconds'), 'work_seconds': event.payload_json.get('work_seconds')})
    return {'channel': channel, 'first_result_ms': elapsed(first), 'first_batch_ms': elapsed(batch),
        'queue_ms': round((initial_job.started_at - initial_job.created_at).total_seconds() * 1000)
            if initial_job and initial_job.started_at else None,
        'processing_ms': round((initial_job.finished_at - initial_job.started_at).total_seconds() * 1000)
            if initial_job and initial_job.started_at and initial_job.finished_at else None,
        'items': sorted(items.values(), key=lambda row: row['line_no']),
        'research': research_timing(session, enquiry.id, started)}
