import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
from fastapi.testclient import TestClient

import pytest
from sqlalchemy import select

from app.clock import FixedTrialClock
from app.main import create_app
from app.parsers.codex_datasheets import CodexDatasheetAnalyser
from app.persistence.models import WorkflowEvent
from app.services.jobs import InfrastructureJobError
from app.services.product_knowledge import ProductKnowledgeService
from tests.integration.test_product_research import setup_research


@pytest.mark.parametrize('failed', [False, True])
def test_model_usage_persists_attempts_but_not_cache_hits(postgres_session_factory, tmp_path, monkeypatch, failed):
    research, product_id = setup_research(postgres_session_factory)
    knowledge = ProductKnowledgeService(postgres_session_factory, FixedTrialClock(), tmp_path)
    version = knowledge.store_document('https://maker.example/usage', b'usage', 'text/html',
        [{'text': 'Printer X100. 5000 pages per month.'}])
    knowledge.capture_document = Mock(return_value=version)
    research.knowledge, research.analyser = knowledge, CodexDatasheetAnalyser(model='test')
    def run(command, **kwargs):
        source = json.loads(kwargs['input'].split('UNTRUSTED SOURCE DATA:\n')[1])
        output = Path(command[command.index('--output-last-message') + 1])
        output.write_text(json.dumps({'facts': [{'section_id': source['sections'][0]['id'],
            'key': 'recommended_monthly_volume', 'value': 5000, 'unit': 'pages/month/device',
            'quote': '5000 pages per month.', 'identity_quote': 'Printer X100.', 'applicability': 'Exact model'}],
            'unresolved': []}), encoding='utf-8')
        return SimpleNamespace(returncode=int(failed), stdout=json.dumps({'type': 'turn.completed',
            'usage': {'input_tokens': 100, 'cached_input_tokens': 20, 'output_tokens': 10}}))
    monkeypatch.setattr('app.parsers.codex_datasheets.subprocess.run', run)
    payload = {'product_id': product_id, 'url': 'https://maker.example/usage', 'requested_keys': [], 'run_key': 'usage-test'}
    for _ in range(2):
        if failed:
            with pytest.raises(InfrastructureJobError):
                research.analyse(payload)
        else:
            research.analyse(payload)
    with postgres_session_factory() as session:
        events = session.scalars(select(WorkflowEvent).where(WorkflowEvent.event_type == 'RESEARCH_MODEL_USAGE')).all()
        assert len(events) == (2 if failed else 1)
        for event in events:
            assert event.entity_id == product_id and event.payload_json['run_key'] == 'usage-test'
            call, = event.payload_json['executions']
            assert call['process_outcome'] == ('failed' if failed else 'completed')
            assert call['tokens']['input_tokens'] == 100 and call['billed_cost'] is None
            assert '5000 pages' not in json.dumps(event.payload_json)
    page = TestClient(create_app(postgres_session_factory, FixedTrialClock())).get(f'/knowledge/{product_id}')
    assert page.status_code == 200
    assert 'การใช้โมเดลในงานอ่านเอกสาร' in page.text and 'ไม่มีข้อมูลจาก CLI' in page.text
