from unittest.mock import Mock

import pytest
from sqlalchemy import select

from app.clock import FixedTrialClock
from app.jobs.product_research import ProductResearchJobs
from app.persistence.models import Job, KnowledgeProduct, WorkflowEvent
from app.services.jobs import DomainJobError, DurableJobQueue, InfrastructureJobError
from tests.integration.test_quotations import _selected_comparison


def setup_research(factory):
    _selected_comparison(factory)
    clock = FixedTrialClock()
    with factory.begin() as session:
        product = session.scalar(select(KnowledgeProduct))
        product.model, product.manufacturer_part_number = "X100", None
        product_id = product.id
    discovery, knowledge, analyser = Mock(), Mock(), Mock()
    research = ProductResearchJobs(factory, clock, DurableJobQueue(factory, clock), discovery, knowledge, analyser)
    return research, product_id


def test_research_retries_dedupe_children_and_skip_completed_analysis(postgres_session_factory):
    factory = postgres_session_factory
    research, product_id = setup_research(factory)
    job_id = research.schedule(product_id, requested_keys=["monthly_volume"])
    assert research.schedule(product_id, requested_keys=["monthly_volume"]) == job_id
    with factory() as session:
        payload = session.get(Job, job_id).payload_json
    research.discovery.search.return_value = {"results": [{"url": "https://example.com/spec"}]}
    research.discover(payload)
    research.discover(payload)
    with factory() as session:
        children = session.scalars(select(Job).where(Job.job_type == "ANALYSE_PRODUCT_DOCUMENT")).all()
        assert len(children) == 1
        child_payload = children[0].payload_json
    research.knowledge.capture_document.return_value = 123
    research.knowledge.analyse_document.return_value = {"assertion_ids": [456], "unresolved": []}
    research.analyse(child_payload)
    research.analyse(child_payload)
    research.knowledge.analyse_document.assert_called_once()
    with factory() as session:
        event = session.scalar(select(WorkflowEvent).where(WorkflowEvent.event_type == "RESEARCH_DOCUMENT_ANALYSED"))
        assert event.payload_json["outcome"] == "REVIEW_REQUIRED"
    research.knowledge.capture_document.return_value = 124
    research.analyse(child_payload)
    assert research.knowledge.analyse_document.call_count == 2


@pytest.mark.parametrize("code,error", [("SERPER_TIMEOUT", InfrastructureJobError),
    ("SERPER_NOT_CONFIGURED", DomainJobError)])
def test_discovery_failure_does_not_report_no_products(postgres_session_factory, code, error):
    research, product_id = setup_research(postgres_session_factory)
    research.discovery.search.return_value = {"error_code": code, "results": []}
    with pytest.raises(error, match=code):
        research.discover({"product_id": product_id, "requested_keys": [], "run_key": "test"})
    with postgres_session_factory() as session:
        assert session.scalar(select(WorkflowEvent.id).where(
            WorkflowEvent.event_type == "RESEARCH_NO_DOCUMENTS")) is None


@pytest.mark.parametrize('first_found,second_result', [
    (True, 'unused'), (False, 'found'), (False, 'empty'), (False, 'error')])
def test_part_number_miss_tries_model_once_without_relaxing_identity(postgres_session_factory, first_found, second_result):
    factory = postgres_session_factory
    research, product_id = setup_research(factory)
    with factory.begin() as session:
        product = session.get(KnowledgeProduct, product_id)
        product.brand, product.model, product.manufacturer_part_number = 'HP', 'Laser MFP 136w', '4ZB86A#BBU'
    found = {'results': [{'url': 'https://manufacturer.example/136w'}]}
    research.discovery.search.side_effect = [found if first_found else {'results': []},
        found if second_result == 'found' else {'results': [], **({'error_code': 'SERPER_TIMEOUT'} if second_result == 'error' else {})}]
    payload = {'product_id': product_id, 'requested_keys': ['recommended_monthly_volume'], 'run_key': 'fallback-test'}
    if second_result == 'error':
        with pytest.raises(InfrastructureJobError, match='SERPER_TIMEOUT'):
            research.discover(payload)
    else:
        research.discover(payload)
    queries = [call.args[0] for call in research.discovery.search.call_args_list]
    assert queries == ['HP "4ZB86A#BBU" datasheet specifications'] + (
        [] if first_found else ['HP "Laser MFP 136w" datasheet specifications'])
    with factory() as session:
        product = session.get(KnowledgeProduct, product_id)
        assert product.manufacturer_part_number == '4ZB86A#BBU'
        children = session.scalars(select(Job).where(Job.job_type == 'ANALYSE_PRODUCT_DOCUMENT')).all()
        assert len(children) == int(first_found or second_result == 'found')
        if children:
            assert children[0].entity_id == product_id and children[0].payload_json['requested_keys'] == payload['requested_keys']
        events = session.scalars(select(WorkflowEvent).where(
            WorkflowEvent.event_type.in_(['RESEARCH_DISCOVERED', 'RESEARCH_NO_DOCUMENTS']))).all()
        assert len(events) == int(second_result != 'error')
        if events:
            assert events[0].payload_json['queries_attempted'] == queries
        usage = session.scalars(select(WorkflowEvent).where(WorkflowEvent.entity_id == product_id,
            WorkflowEvent.event_type == 'RESEARCH_DISCOVERY_USAGE').order_by(WorkflowEvent.id)).all()
        assert [row.payload_json['query'] for row in usage] == queries
        assert len({row.payload_json['execution_id'] for row in usage}) == len(queries)
        assert all(row.payload_json['duration_ms'] >= 0 and row.payload_json['billed_cost'] is None for row in usage)
        assert usage[-1].payload_json['status'] == ('failed' if second_result == 'error' else 'completed')


def test_discovery_exception_records_attempt_without_persisting_exception_secrets(postgres_session_factory):
    from fastapi.testclient import TestClient
    from app.main import create_app
    factory = postgres_session_factory
    research, product_id = setup_research(factory)
    research.discovery.search.side_effect = RuntimeError('private-provider-secret')
    with pytest.raises(InfrastructureJobError):
        research.discover({'product_id': product_id, 'requested_keys': [], 'run_key': 'failed-run'})
    with factory() as session:
        event = session.scalar(select(WorkflowEvent).where(WorkflowEvent.event_type == 'RESEARCH_DISCOVERY_USAGE'))
        assert event.payload_json['status'] == 'failed'
        assert event.payload_json['result_count'] is None
        assert 'private-provider-secret' not in str(event.payload_json)
    page = TestClient(create_app(factory, FixedTrialClock())).get(f'/knowledge/{product_id}')
    assert page.status_code == 200 and 'การค้นหาลิงก์เอกสาร' in page.text
    assert 'private-provider-secret' not in page.text


@pytest.mark.parametrize("reason,error", [("OCR_REQUIRED: no readable text", DomainJobError),
    ("Storage reserve: at least 512 MiB must remain after saving a datasheet", InfrastructureJobError)])
def test_capture_failure_remains_auditable(postgres_session_factory, reason, error):
    factory = postgres_session_factory
    research, product_id = setup_research(factory)
    research.knowledge.capture_document.side_effect = ValueError(reason)
    with pytest.raises(error, match=reason):
        research.analyse({"product_id": product_id, "url": "https://example.com/spec", "requested_keys": []})
    with factory() as session:
        event = session.scalar(select(WorkflowEvent).where(WorkflowEvent.event_type == "RESEARCH_DOCUMENT_UNAVAILABLE"))
        assert reason == event.payload_json["reason"]


def test_worker_processes_discovery_and_document_jobs(postgres_session_factory):
    from app.domain.enums import JobStatus
    from app.jobs.product_research import ProductDocumentJobHandler
    from app.services.jobs import JobWorker

    factory = postgres_session_factory
    research, product_id = setup_research(factory)
    research.discovery.search.return_value = {"results": [{"url": "https://example.com/spec"}]}
    research.knowledge.capture_document.return_value = 123
    research.knowledge.analyse_document.return_value = {"assertion_ids": [], "unresolved": ["Wrong model"]}
    research.schedule(product_id)
    worker = JobWorker(research.queue, "research-test", {
        "DISCOVER_PRODUCT_DOCUMENTS": research.discover,
        "ANALYSE_PRODUCT_DOCUMENT": ProductDocumentJobHandler(research)})
    assert worker.run_once() and worker.last_error is None
    assert worker.run_once() and worker.last_error is None
    assert not worker.run_once()
    with factory() as session:
        jobs = session.scalars(select(Job)).all()
        assert len(jobs) == 2 and all(job.status == JobStatus.SUCCEEDED for job in jobs)
        event = session.scalar(select(WorkflowEvent).where(WorkflowEvent.event_type == "RESEARCH_DOCUMENT_ANALYSED"))
        assert event.payload_json["outcome"] == "NO_VERIFIABLE_FACTS"
