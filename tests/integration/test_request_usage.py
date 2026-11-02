import json
import subprocess

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.clock import FixedTrialClock
from app.domain.schemas import RequirementSet
from app.main import create_app
from app.parsers.codex_enquiries import CodexEnquiryParser
from app.parsers.codex_telegram import CodexTelegramParser
from app.persistence.models import CatalogueProduct, Enquiry, TelegramTextRequest, WorkflowEvent
from app.services.decisions import EnquiryDecisionService
from app.services.request_usage import parsing_usage
from tests.integration.test_quotations import _selected_comparison
from tests.integration.test_telegram_text_requests import setup
from tests.integration.test_telegram_supplier_uploads import message
from tests.unit.test_codex_telegram import install, response


def test_failed_email_parsing_usage_survives_and_retry_does_not_double_count(postgres_session_factory, monkeypatch):
    factory, clock = postgres_session_factory, FixedTrialClock()
    _selected_comparison(factory)
    with factory() as session:
        sku = session.scalar(select(CatalogueProduct.sku_normalized).where(CatalogueProduct.lifecycle == 'Active'))
    service = EnquiryDecisionService(factory, clock, parser=CodexEnquiryParser())
    source = {'request_id': 'USAGE-EMAIL', 'body': 'private-customer-text'}
    def timeout(*args, **kwargs):
        raise subprocess.TimeoutExpired('codex', 120)
    monkeypatch.setattr('app.parsers.codex_enquiries.subprocess.run', timeout)
    with pytest.raises(ValueError, match='timed out'):
        service.process_enquiries(source)
    with factory() as session:
        assert session.scalar(select(Enquiry.id).where(Enquiry.request_id == source['request_id'])) is None
        failed, = parsing_usage(session, source['request_id'])
        assert failed['process_outcome'] == 'timeout'
    query = RequirementSet(request_type='EXACT_SKU', exact_sku=sku, quantity=1).model_dump(
        mode='json', exclude={'raw_extraction', 'preferences'})
    query['extra_constraints'] = []
    monkeypatch.setattr('app.parsers.codex_enquiries.subprocess.run', lambda args, **kwargs:
        subprocess.CompletedProcess(args, 0, json.dumps({'items': [{'query': query, 'clarification_questions': []}]}), ''))
    result = service.process_enquiries(source)[0]
    assert service.process_enquiries(source)[0].comparison_id == result.comparison_id
    with factory.begin() as session:
        event = session.scalar(select(WorkflowEvent).where(WorkflowEvent.event_type == 'ENQUIRY_MODEL_USAGE'))
        session.add(WorkflowEvent(entity_type=event.entity_type, entity_id=0, event_type=event.event_type,
            payload_json=event.payload_json, actor_type='SYSTEM', created_at=clock.now()))
    with factory() as session:
        calls = parsing_usage(session, source['request_id'])
        assert len(calls) == 2
        assert all(call['tokens']['input_tokens'] is None and call['billed_cost'] is None for call in calls)
        assert parsing_usage(session, 'OTHER-REQUEST') == []
        payloads = session.scalars(select(WorkflowEvent.payload_json).where(WorkflowEvent.event_type == 'ENQUIRY_MODEL_USAGE')).all()
        assert source['body'] not in json.dumps(payloads) and source['request_id'] not in json.dumps(payloads)
    page = TestClient(create_app(factory, clock)).get(f'/comparisons/{result.comparison_id}')
    assert page.status_code == 200 and 'EnquiryParsing' in page.text and 'timeout' in page.text


def test_telegram_cli_usage_links_to_created_enquiry_without_recounting_stored_plan(postgres_session_factory, tmp_path, monkeypatch):
    factory = postgres_session_factory
    gateway, workflow, worker, _ = setup(factory, tmp_path, [])
    with factory() as session:
        sku = session.scalar(select(CatalogueProduct.sku_normalized).where(CatalogueProduct.lifecycle == 'Active'))
    output = response()
    output['items'][0]['query']['exact_sku'] = sku
    events = json.dumps({'type': 'turn.completed', 'usage': {
        'input_tokens': 100, 'cached_input_tokens': 20, 'output_tokens': 8}})
    cli_calls = install(monkeypatch, output, events)
    workflow.text_requests.interpreter = CodexTelegramParser()
    update = message(100, text=f'Quote {sku} quantity 2')
    workflow.handle_update(update)
    workflow.handle_update(update)
    assert worker.run_once()
    workflow.handle_update(update)
    with factory() as session:
        request = session.scalar(select(TelegramTextRequest))
        assert request.status == 'COMPLETED'
        enquiry = session.get(Enquiry, request.enquiry_id)
        call, = parsing_usage(session, enquiry.request_id)
        assert call['operation'] == 'TelegramParsing'
        assert call['tokens'] == {'input_tokens': 100, 'cached_input_tokens': 20, 'output_tokens': 8}
    assert len(cli_calls) == 1
