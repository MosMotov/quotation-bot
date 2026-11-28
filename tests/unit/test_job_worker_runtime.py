import pytest
from threading import Event
from contextlib import contextmanager
from types import SimpleNamespace
from pydantic import ValidationError

from app.config import Settings
from app.jobs.worker import build_worker, run_worker
from app.services.jobs import JobWorker


class _Worker:
    def __init__(self, outcomes: list[bool]) -> None:
        self.outcomes = list(outcomes)
        self.recovered = 0

    def recover_stale_jobs(self) -> int:
        self.recovered += 1
        return 2

    def run_once(self) -> bool:
        return self.outcomes.pop(0)


def test_runtime_recovers_once_and_only_sleeps_when_idle() -> None:
    worker = _Worker([True, False, False])
    sleeps = []

    run_worker(worker, poll_interval_seconds=3, sleep=sleeps.append, max_cycles=3)

    assert worker.recovered == 1
    assert sleeps == [3, 3]


def test_build_worker_registers_external_provider_handlers() -> None:
    settings = Settings(
        _env_file=None,
        database_url="postgresql+psycopg://quotation:quotation@localhost/quotation_test",
        quotation_provider_url="http://mock.invalid",
    )

    worker = build_worker(settings)

    assert isinstance(worker, JobWorker)
    assert set(worker.handlers) == {
        "CALL_QUOTE_PROVIDER",
        "RECONCILE_EXTERNAL_QUOTE",
        "DISCOVER_PRODUCT_DOCUMENTS",
        "ANALYSE_PRODUCT_DOCUMENT",
        "REEVALUATE_ENQUIRY",
        "ENRICH_SUPPLIER_CATALOGUE",
    }
    assert worker.queue.lease_seconds == 120


def test_worker_lanes_claim_disjoint_job_types():
    settings = Settings(_env_file=None, database_url="postgresql+psycopg://unused/test")
    interactive = build_worker(settings, lane="interactive")
    background = build_worker(settings, lane="background")
    catalogue = build_worker(settings, lane='catalogue')
    assert set(background.queue.job_types) == {"DISCOVER_PRODUCT_DOCUMENTS", "ANALYSE_PRODUCT_DOCUMENT",
        "REEVALUATE_ENQUIRY"}
    assert set(catalogue.queue.job_types) == {'ENRICH_SUPPLIER_CATALOGUE'}
    assert not set(interactive.queue.job_types) & set(catalogue.queue.job_types)
    assert not set(interactive.queue.job_types) & set(background.queue.job_types)
    assert "CALL_QUOTE_PROVIDER" in interactive.queue.job_types
    assert background.monitor.service == "research-worker"


def test_configured_job_worker_can_process_enquiries():
    settings = Settings(
        _env_file=None,
        database_url="postgresql+psycopg://quotation:quotation@localhost/quotation_test",
        telegram_bot_token="test-token",
        telegram_allowed_user_id=101,
        telegram_allowed_chat_id=202,
    )
    worker = build_worker(settings)
    assert "PROCESS_ENQUIRY" not in worker.handlers
    assert "CLASSIFY_EMAIL" not in worker.handlers
    assert "PROCESS_ENQUIRY" not in worker.queue.job_types
    assert "PROCESS_TELEGRAM_TEXT" in worker.handlers
    assert "NOTIFY_QUOTE_CREATED" in worker.handlers
    external = worker.handlers["CALL_QUOTE_PROVIDER"].__self__
    assert external.notification_queue is worker.queue
    workflow = worker.handlers["PROCESS_TELEGRAM_TEXT"].service.workflow
    from app.services.google_supplier_search import GoogleSupplierSearch
    assert isinstance(workflow.supplier_search, GoogleSupplierSearch)
    assert workflow.supplier_search.analyser.model == settings.codex_web_product_model
    assert callable(workflow.enquiry_parser.parse_many)
    assert workflow.enquiry_parser.model == settings.codex_enquiry_model
    assert workflow.enquiry_parser.reasoning_effort == settings.codex_enquiry_reasoning_effort
    assert workflow.text_requests.interpreter.model == settings.codex_enquiry_model


def test_runtime_honours_shutdown_signal_between_cycles() -> None:
    worker = _Worker([False, False])
    checks = iter([False, True])
    sleeps = []

    run_worker(
        worker,
        poll_interval_seconds=2,
        sleep=sleeps.append,
        should_stop=lambda: next(checks),
    )

    assert sleeps == [2]


def test_job_worker_config_rejects_unsafe_poll_and_lease_values() -> None:
    with pytest.raises(ValidationError):
        Settings(
            database_url="postgresql://example",
            job_poll_interval_seconds=0,
        )
    with pytest.raises(ValidationError):
        Settings(database_url="postgresql://example", job_lease_seconds=29)


def test_recovery_continues_during_long_running_handler_and_after_sweep_failure():
    recovered = Event()
    class BusyWorker:
        sweeps = 0
        def recover_stale_jobs(self):
            self.sweeps += 1
            if self.sweeps == 2:
                raise RuntimeError('temporary recovery failure')
            if self.sweeps >= 3:
                recovered.set()
            return 0
        def run_once(self):
            assert recovered.wait(2), 'recovery stopped while the handler was running'
            return True
    worker = BusyWorker()
    run_worker(worker, poll_interval_seconds=1, recovery_interval_seconds=0.02,
               max_cycles=1)
    assert worker.sweeps >= 3


def test_job_runtime_monitor_distinguishes_idle_cycles_from_work():
    from app.services.worker_monitoring import WorkerMonitor
    monitor = WorkerMonitor(None, 'job-worker')
    worker = _Worker([True, False])
    run_worker(worker, poll_interval_seconds=1, sleep=lambda _: None, max_cycles=2, monitor=monitor)
    state = monitor.snapshot()
    assert state['cycles_total'] == 2
    assert state['units_total'] == 1
    assert state['state'] == 'stopped'


def test_failed_job_attempts_remain_visible_through_idle_polling():
    from app.services.worker_monitoring import WorkerMonitor
    from app.services.jobs import InfrastructureJobError
    class Queue:
        count = 0
        def recover_stale(self):
            return 0
        def claim(self, worker_id):
            self.count += 1
            return SimpleNamespace(id=self.count, job_type='TEST', payload_json={}) if self.count in (1, 3) else None
        @contextmanager
        def keep_alive(self, *args):
            yield lambda: None
        def fail(self, *args, **kwargs):
            return False
    def broken(payload):
        raise InfrastructureJobError('dependency unavailable')
    monitor = WorkerMonitor(None, 'job-worker')
    worker = JobWorker(Queue(), 'test-worker', {'TEST': broken}, monitor=monitor)
    run_worker(worker, poll_interval_seconds=1, sleep=lambda _: None, max_cycles=4)
    state = monitor.snapshot()
    assert state['errors_total'] == 2
    assert state['units_total'] == 0
    assert state['consecutive_errors'] == 2
    assert state['last_error_class'] == 'InfrastructureJobError'
