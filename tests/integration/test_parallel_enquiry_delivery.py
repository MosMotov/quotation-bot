from concurrent.futures import ThreadPoolExecutor
from threading import Event, Lock
from types import SimpleNamespace
import pytest

from sqlalchemy import func, select

from app.clock import FixedTrialClock
from app.domain.schemas import RequirementSet
from app.persistence.models import Enquiry, WorkflowEvent
from app.services.decisions import EnquiryDecisionService
from app.services.response_timing import response_timing
from app.telegram.fake import FakeTelegramGateway
from tests.integration.test_enquiry_batch import BatchParser
from tests.integration.test_quotations import _selected_comparison
from tests.integration.test_telegram_workflow import _service, _email


def test_parallel_items_deliver_fast_result_before_slow_and_retry_without_duplicates(postgres_session_factory, tmp_path):
    factory = postgres_session_factory
    _selected_comparison(factory)
    requirements = [RequirementSet(request_type='EXACT_SKU', exact_sku=sku, quantity=1)
                    for sku in ('FIRST-SLOW', 'SECOND-FAST', 'THIRD-FAST')]
    results = EnquiryDecisionService(factory, FixedTrialClock(), parser=BatchParser(requirements)).process_enquiries(
        {'request_id': 'PARALLEL-DELIVERY'})
    email_id = _email(factory, {'request_id': 'PARALLEL-EMAIL', 'body': 'Three items'})
    with factory.begin() as session:
        session.get(Enquiry, results[0].enquiry_id).email_id = email_id
    slow_started, release_slow, fast_sent = Event(), Event(), Event()
    lock, state, calls = Lock(), {'active': 0, 'peak': 0}, []
    def search(req):
        with lock:
            calls.append(req.exact_sku)
            state['active'] += 1
            state['peak'] = max(state['peak'], state['active'])
        try:
            if req.exact_sku == 'FIRST-SLOW':
                slow_started.set()
                assert release_slow.wait(10)
            else:
                assert slow_started.wait(5)
            return {'status': 'NOT_FOUND', 'offers': []}
        finally:
            with lock:
                state['active'] -= 1
    gateway = FakeTelegramGateway()
    send = gateway.send_message
    fail_summary = [True]
    def observe(chat_id, text, buttons=None):
        if text.startswith('ตรวจครบ') and fail_summary[0]:
            fail_summary[0] = False
            raise OSError('Temporary delivery failure')
        result = send(chat_id, text, buttons)
        if text.startswith('ผลหาแหล่งสินค้า') and 'SECOND-FAST' in text:
            fast_sent.set()
        return result
    gateway.send_message = observe
    workflow = _service(factory, gateway, tmp_path)
    workflow.supplier_search = SimpleNamespace(search=search)
    with ThreadPoolExecutor(max_workers=1) as executor:
        running = executor.submit(workflow.deliver_enquiry_results, results)
        try:
            assert fast_sent.wait(8)
            assert not any(text.startswith('ตรวจครบ') for _, text, _ in gateway.messages)
        finally:
            release_slow.set()
        with pytest.raises(OSError, match='Temporary delivery failure'):
            running.result(timeout=15)
    assert state['peak'] == 2 and len(calls) == 3
    partial_count = len(gateway.messages)
    workflow.deliver_enquiry_results(results)
    assert len(gateway.messages) == partial_count + 1 and len(calls) == 3
    assert sum(text.startswith('ตรวจครบ 3 รายการ') for _, text, _ in gateway.messages) == 1
    count = len(gateway.messages)
    workflow.deliver_enquiry_results(results)
    assert len(gateway.messages) == count and len(calls) == 3
    with factory() as session:
        assert session.scalar(select(func.count()).select_from(WorkflowEvent).where(
            WorkflowEvent.event_type == 'ENQUIRY_ITEM_RESULTS_DELIVERED')) == 3
        timing = response_timing(session, session.get(Enquiry, results[0].enquiry_id))
        assert len(timing['items']) == 3 and timing['first_batch_ms'] is not None
