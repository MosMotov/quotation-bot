"""Observed parsing calls survive failure before an enquiry is created."""
from contextlib import contextmanager
from hashlib import sha256

from sqlalchemy import select

from app.parsers.model_usage import collect_model_usage
from app.persistence.models import WorkflowEvent


def request_usage_key(request_id):
    return sha256(request_id.encode('utf-8')).hexdigest()


@contextmanager
def request_model_usage(factory, clock, request_id):
    with collect_model_usage() as calls:
        try:
            yield
        finally:
            if calls:
                with factory.begin() as session:
                    session.add(WorkflowEvent(entity_type='ENQUIRY_REQUEST', entity_id=0,
                        event_type='ENQUIRY_MODEL_USAGE', payload_json={
                            'request_key': request_usage_key(request_id), 'executions': calls},
                        actor_type='SYSTEM', created_at=clock.now()))


def parsing_usage(session, request_id):
    events = session.scalars(select(WorkflowEvent).where(
        WorkflowEvent.entity_type == 'ENQUIRY_REQUEST', WorkflowEvent.event_type == 'ENQUIRY_MODEL_USAGE',
        WorkflowEvent.payload_json['request_key'].astext == request_usage_key(request_id))
        .order_by(WorkflowEvent.id)).all()
    seen, calls = set(), []
    for event in events:
        for index, call in enumerate(event.payload_json.get('executions', [])):
            key = call.get('execution_id') or f'{event.id}:{index}'
            if key not in seen:
                seen.add(key)
                calls.append(call)
    return calls
