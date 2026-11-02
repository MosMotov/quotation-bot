from fastapi.testclient import TestClient
from sqlalchemy import select

from app.clock import FixedTrialClock
from app.main import create_app
from app.persistence.models import WorkflowEvent
from app.services.jobs import DurableJobQueue
from app.services.search_metrics import comparison_research_usage
from tests.integration.test_quotations import _selected_comparison


def test_comparison_usage_scopes_shared_runs_deduplicates_calls_and_exposes_missing_data(postgres_session_factory):
    factory, clock = postgres_session_factory, FixedTrialClock()
    comparison_id = _selected_comparison(factory)
    queue = DurableJobQueue(factory, clock)
    parent = queue.enqueue('DISCOVER_PRODUCT_DOCUMENTS', {'run_key': 'shared-run'},
        entity_type='KNOWLEDGE_PRODUCT', entity_id=1)
    other = queue.enqueue('DISCOVER_PRODUCT_DOCUMENTS', {'run_key': 'other-run'},
        entity_type='KNOWLEDGE_PRODUCT', entity_id=2)
    metrics = {'research_job_ids': [parent.id, parent.id, 999999999]}
    call = {'execution_id': 'same-call', 'model': 'test', 'operation': 'DatasheetAnalysis',
        'duration_ms': 25, 'process_outcome': 'completed',
        'tokens': {'input_tokens': 100, 'cached_input_tokens': 20, 'output_tokens': 10}}
    failed = {**call, 'execution_id': 'failed-call', 'process_outcome': 'timeout',
        'tokens': {'input_tokens': None, 'cached_input_tokens': None, 'output_tokens': None}}
    with factory.begin() as session:
        snapshot = session.scalar(select(WorkflowEvent).where(WorkflowEvent.entity_type == 'COMPARISON',
            WorkflowEvent.entity_id == comparison_id, WorkflowEvent.event_type == 'SUPPLIER_SEARCH_METRICS'))
        snapshot.payload_json = {**snapshot.payload_json, **metrics}
        for product_id, run_key, calls in [(1, 'shared-run', [call, failed]), (1, 'shared-run', [call]),
                                         (2, 'shared-run', [{**call, 'execution_id': 'wrong-product'}]),
                                         (2, 'other-run', [{**call, 'execution_id': 'other-call'}])]:
            session.add(WorkflowEvent(entity_type='KNOWLEDGE_PRODUCT', entity_id=product_id,
                event_type='RESEARCH_MODEL_USAGE', payload_json={'run_key': run_key, 'executions': calls},
                actor_type='SYSTEM', created_at=clock.now()))
        for product_id, run_key, execution, status in [(1, 'shared-run', 'search-a', 'completed'),
                (1, 'shared-run', 'search-a', 'completed'), (1, 'shared-run', 'search-b', 'failed'),
                (2, 'shared-run', 'wrong-product-search', 'completed'), (1, 'other-run', 'wrong-run-search', 'completed')]:
            session.add(WorkflowEvent(entity_type='KNOWLEDGE_PRODUCT', entity_id=product_id,
                event_type='RESEARCH_DISCOVERY_USAGE', payload_json={'run_key': run_key,
                    'execution_id': execution, 'provider': 'serper', 'status': status, 'duration_ms': 12},
                actor_type='SYSTEM', created_at=clock.now()))
    with factory() as session:
        report = comparison_research_usage(session, metrics)
        assert report['linked_runs'] == 1 and report['missing_jobs'] == 1
        assert report['observed_calls'] == 2 and report['billed_cost'] is None
        assert report['discovery'] == [{'provider': 'serper', 'attempts': 2, 'failed_attempts': 1, 'duration_ms': 24}]
        group, = report['groups']
        assert group['duration_ms'] == 50 and group['unsuccessful_calls'] == 1
        assert group['tokens']['input_tokens'] == {'known_total': 100, 'missing_calls': 1}
        assert group['tokens']['cached_input_tokens'] == {'known_total': 20, 'missing_calls': 1}
        assert comparison_research_usage(session, metrics) == report
        assert comparison_research_usage(session, None) is None
        assert comparison_research_usage(session, {'research_job_ids': []})['observed_calls'] == 0
        assert comparison_research_usage(session, {'research_job_ids': [other.id]})['observed_calls'] == 1
    page = TestClient(create_app(factory, clock)).get(f'/comparisons/{comparison_id}')
    assert page.status_code == 200
    assert 'ขาดข้อมูล 1 ครั้ง' in page.text
    assert 'ไม่ใช่ต้นทุนเฉพาะคำขอนี้' in page.text
    assert 'บริการค้นเอกสาร' in page.text and 'serper' in page.text
