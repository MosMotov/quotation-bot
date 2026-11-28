from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import timedelta

from fastapi.testclient import TestClient
from sqlalchemy import func, select

from app.clock import TRIAL_NOW, FixedTrialClock
from app.domain.enums import JobStatus
from app.persistence.models import AuditEvent, ExternalDocument, Job, WorkflowEvent
from app.services.external_quotations import (
    ExternalQuotationService,
    HttpQuotationProvider,
)
from app.services.jobs import (
    DomainJobError,
    DurableJobQueue,
    ExternalQuotationJobHandlers,
    InfrastructureJobError,
    JobWorker,
)
from app.services.quotations import QuotationService
from mock_quotation.main import app as mock_app
from mock_quotation.main import store as mock_store
from tests.integration.test_quotations import (
    SaveThenTimeoutProvider,
    _selected_comparison,
)


@dataclass
class MutableClock:
    instant: object = TRIAL_NOW

    def now(self):
        return self.instant

    def advance(self, **kwargs) -> None:
        self.instant += timedelta(**kwargs)


def test_reevaluation_bursts_merge_and_updates_during_running_are_not_lost(postgres_session_factory):
    factory, clock = postgres_session_factory, MutableClock()
    queue = DurableJobQueue(factory, clock)
    with factory.begin() as session:
        first = queue.enqueue_reevaluation(session, 100, "evidence:1")
        first_id, due = first.id, first.available_at
    clock.advance(seconds=1)
    with factory.begin() as session:
        merged = queue.enqueue_reevaluation(session, 100, "evidence:2")
        assert merged.id == first_id and merged.available_at == due
    clock.advance(seconds=4)
    running = queue.claim("first")
    assert running.payload_json["revision"] == "evidence:2"
    with factory.begin() as session:
        next_job = queue.enqueue_reevaluation(session, 100, "evidence:3")
        assert next_job.id != first_id
    queue.succeed(first_id, worker_id="first")
    clock.advance(seconds=5)
    assert queue.claim("next").payload_json["revision"] == "evidence:3"


def test_concurrent_reevaluation_requests_merge_under_one_enquiry_lock(postgres_session_factory):
    queue = DurableJobQueue(postgres_session_factory, MutableClock())
    def enqueue(revision):
        with postgres_session_factory.begin() as session:
            return queue.enqueue_reevaluation(session, 101, revision).id
    with ThreadPoolExecutor(max_workers=3) as pool:
        ids = list(pool.map(enqueue, ["review:1", "review:2", "review:3"]))
    assert len(set(ids)) == 1


def test_worker_lane_claims_and_recovers_only_its_own_jobs(postgres_session_factory):
    clock = MutableClock()
    all_jobs = DurableJobQueue(postgres_session_factory, clock, lease_seconds=30)
    research = all_jobs.enqueue("ANALYSE_PRODUCT_DOCUMENT")
    request = all_jobs.enqueue("PROCESS_TELEGRAM_TEXT")
    foreground = DurableJobQueue(postgres_session_factory, clock, lease_seconds=30, job_types=["PROCESS_TELEGRAM_TEXT"])
    background = DurableJobQueue(postgres_session_factory, clock, lease_seconds=30, job_types=["ANALYSE_PRODUCT_DOCUMENT"])
    assert background.claim("research").id == research.id
    assert foreground.claim("request").id == request.id
    clock.advance(seconds=31)
    assert foreground.recover_stale() == 1
    with postgres_session_factory() as session:
        assert session.get(Job, research.id).status == "RUNNING"
    assert background.recover_stale() == 1


def test_interactive_work_precedes_bulk_enrichment_without_losing_fifo(postgres_session_factory):
    queue = DurableJobQueue(postgres_session_factory, MutableClock())
    bulk = queue.enqueue("DISCOVER_PRODUCT_DOCUMENTS", {"requested_keys": []})
    gap = queue.enqueue("ANALYSE_PRODUCT_DOCUMENT", {"requested_keys": ["monthly_print_volume"]})
    reevaluation = queue.enqueue("REEVALUATE_ENQUIRY")
    text_request = queue.enqueue("PROCESS_TELEGRAM_TEXT")
    quote = queue.enqueue("CALL_QUOTE_PROVIDER")
    assert [queue.claim("priority-test").id for _ in range(5)] == [
        text_request.id, quote.id, reevaluation.id, gap.id, bulk.id]


def test_operator_run_priority_covers_future_children_but_not_other_products_or_retry_delays(postgres_session_factory):
    factory, clock = postgres_session_factory, MutableClock()
    queue = DurableJobQueue(factory, clock)
    def research(product, run, kind='ANALYSE_PRODUCT_DOCUMENT'):
        return queue.enqueue(kind, {'requested_keys': [], 'run_key': run},
            entity_type='KNOWLEDGE_PRODUCT', entity_id=product)
    bulk = research(1, 'bulk')
    other_product = research(2, 'requested')
    other_run = research(1, 'other')
    requested = research(1, 'requested', 'DISCOVER_PRODUCT_DOCUMENTS')
    delayed = research(1, 'requested')
    background = research(3, 'maintenance')
    with factory.begin() as session:
        session.get(Job, delayed.id).available_at = clock.now() + timedelta(minutes=5)
        for product, run, priority in [(1, 'requested', 'interactive'), (3, 'maintenance', 'background')]:
            session.add(WorkflowEvent(entity_type='KNOWLEDGE_PRODUCT', entity_id=product,
                event_type='RESEARCH_REQUESTED', payload_json={'run_key': run, 'priority': priority},
                actor_type='OPERATOR', created_at=clock.now()))
    child = research(1, 'requested')
    interactive = queue.enqueue('PROCESS_TELEGRAM_TEXT')
    reevaluation = queue.enqueue('REEVALUATE_ENQUIRY')
    assert [queue.claim('operator-priority').id for _ in range(8)] == [
        interactive.id, reevaluation.id, requested.id, child.id,
        bulk.id, other_product.id, other_run.id, background.id]
    assert queue.claim('operator-priority') is None
    clock.advance(minutes=5)
    assert queue.claim('operator-priority').id == delayed.id


def test_recovery_is_bounded_and_concurrent_sweeps_respect_attempt_limits(postgres_session_factory):
    clock = MutableClock()
    queue = DurableJobQueue(postgres_session_factory, clock, lease_seconds=30)
    for i in range(5):
        queue.enqueue('TEST', max_attempts=1 if i == 0 else 3)
        queue.claim('dead')
    clock.advance(seconds=31)
    with ThreadPoolExecutor(max_workers=2) as executor:
        counts = list(executor.map(lambda _: queue.recover_stale(batch_size=2), range(2)))
    assert sum(counts) == 4
    assert queue.recover_stale(batch_size=2) == 1
    with postgres_session_factory() as session:
        rows = session.scalars(select(Job).order_by(Job.id)).all()
        assert [row.status for row in rows] == ['FAILED', 'PENDING', 'PENDING', 'PENDING', 'PENDING']
        assert all(row.locked_by is None and row.locked_at is None for row in rows)
        recovered_events = session.scalar(select(func.count()).select_from(WorkflowEvent)
            .where(WorkflowEvent.event_type == 'JOB_RECOVERED'))
        assert recovered_events == 4


def test_heartbeat_protects_active_job_and_failed_job_can_be_retried(
    postgres_session_factory,
):
    clock = MutableClock()
    queue = DurableJobQueue(postgres_session_factory, clock, lease_seconds=30)
    job = queue.enqueue("PROCESS_ENQUIRY", dedupe_key="heartbeat-test")
    queue.claim("live-worker")
    clock.advance(seconds=20)
    assert queue.heartbeat(job.id, "live-worker")
    assert not queue.heartbeat(job.id, "other-worker")
    clock.advance(seconds=20)
    assert queue.recover_stale() == 0
    queue.fail(job.id, ValueError("failure"), retryable=False)
    queue.retry_failed("heartbeat-test")
    assert queue.claim("retry-worker").id == job.id


def test_enqueue_deduplicates_and_two_workers_claim_different_jobs(
    postgres_session_factory,
) -> None:
    clock = MutableClock()
    queue = DurableJobQueue(postgres_session_factory, clock)
    first = queue.enqueue("SEND_TELEGRAM_NOTIFICATION", dedupe_key="EMAIL:1:NOTIFY")
    repeated = queue.enqueue("SEND_TELEGRAM_NOTIFICATION", dedupe_key="EMAIL:1:NOTIFY")
    second = queue.enqueue("GENERATE_PDF", dedupe_key="QUOTE:1:PDF")

    claimed_a = queue.claim("worker-a")
    claimed_b = queue.claim("worker-b")

    assert first.id == repeated.id
    assert {claimed_a.id, claimed_b.id} == {first.id, second.id}
    assert claimed_a.locked_by == "worker-a"
    assert claimed_b.locked_by == "worker-b"


def test_stale_running_job_is_recovered_after_restart_and_runs_once(
    postgres_session_factory,
) -> None:
    clock = MutableClock()
    queue = DurableJobQueue(postgres_session_factory, clock, lease_seconds=30)
    job = queue.enqueue("RESUME_AFTER_COMPARISON", {"comparison_id": 77})
    assert queue.claim("dead-worker").id == job.id
    clock.advance(seconds=31)
    calls = []

    restarted = JobWorker(
        DurableJobQueue(postgres_session_factory, clock, lease_seconds=30),
        "replacement-worker",
        {"RESUME_AFTER_COMPARISON": lambda payload: calls.append(payload)},
    )
    restarted.recover_stale_jobs()

    assert restarted.run_once() is True
    assert restarted.run_once() is False
    assert calls == [{"comparison_id": 77}]
    with postgres_session_factory() as session:
        stored = session.get(Job, job.id)
        assert stored.status == JobStatus.SUCCEEDED
        assert stored.attempt_count == 2


def test_infrastructure_error_retries_with_backoff_then_succeeds(
    postgres_session_factory,
) -> None:
    clock = MutableClock()
    queue = DurableJobQueue(postgres_session_factory, clock)
    job = queue.enqueue("CALL_QUOTE_PROVIDER", max_attempts=3)
    attempts = 0

    def handler(payload) -> None:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise InfrastructureJobError("temporary network failure")

    worker = JobWorker(queue, "quote-worker", {"CALL_QUOTE_PROVIDER": handler})

    assert worker.run_once() is True
    assert worker.run_once() is False
    clock.advance(seconds=1)
    assert worker.run_once() is True

    with postgres_session_factory() as session:
        stored = session.get(Job, job.id)
        assert stored.status == JobStatus.SUCCEEDED
        assert stored.attempt_count == 2
        assert session.scalar(select(func.count()).select_from(WorkflowEvent)) >= 3
        assert session.scalar(select(func.count()).select_from(AuditEvent)) >= 3


def test_domain_error_fails_without_retry(postgres_session_factory) -> None:
    clock = MutableClock()
    queue = DurableJobQueue(postgres_session_factory, clock)
    job = queue.enqueue("GENERATE_QUOTE")
    worker = JobWorker(
        queue,
        "quote-worker",
        {
            "GENERATE_QUOTE": lambda payload: (_ for _ in ()).throw(
                DomainJobError("stale offer")
            )
        },
    )

    assert worker.run_once() is True
    clock.advance(minutes=10)
    assert worker.run_once() is False

    with postgres_session_factory() as session:
        stored = session.get(Job, job.id)
        assert stored.status == JobStatus.FAILED
        assert stored.attempt_count == 1
        assert stored.last_error == "stale offer"


def test_quote_provider_job_reconciles_saved_response_lost_once(
    postgres_session_factory,
) -> None:
    comparison_id = _selected_comparison(postgres_session_factory)
    quote = QuotationService(postgres_session_factory, FixedTrialClock()).confirm_offer(
        comparison_id
    )
    provider = SaveThenTimeoutProvider()
    service = ExternalQuotationService(
        postgres_session_factory, FixedTrialClock(), provider
    )
    queue = DurableJobQueue(postgres_session_factory, FixedTrialClock())
    job = queue.enqueue(
        "CALL_QUOTE_PROVIDER",
        {"quotation_version_id": quote.version_id},
        dedupe_key=f"QUOTE:{quote.version_id}:MOCK_CREATE",
    )
    handlers = ExternalQuotationJobHandlers(service)
    worker = JobWorker(
        queue,
        "external-worker",
        {
            "CALL_QUOTE_PROVIDER": handlers.call_provider,
            "RECONCILE_EXTERNAL_QUOTE": handlers.reconcile,
        },
    )

    assert worker.run_once() is True
    assert worker.run_once() is False

    with postgres_session_factory() as session:
        assert session.get(Job, job.id).status == JobStatus.SUCCEEDED
        assert session.scalar(select(func.count()).select_from(ExternalDocument)) == 1


def test_skip_locked_claims_next_job_while_first_row_is_locked(
    postgres_session_factory,
) -> None:
    clock = MutableClock()
    queue = DurableJobQueue(postgres_session_factory, clock)
    first = queue.enqueue("FIRST")
    second = queue.enqueue("SECOND")

    with postgres_session_factory.begin() as locking_session:
        locking_session.scalar(select(Job).where(Job.id == first.id).with_for_update())
        with ThreadPoolExecutor(max_workers=1) as executor:
            claimed = executor.submit(queue.claim, "parallel-worker").result(timeout=5)

    assert claimed.id == second.id


def test_retry_schedule_is_bounded_and_stops_at_max_attempts(
    postgres_session_factory,
) -> None:
    clock = MutableClock()
    queue = DurableJobQueue(postgres_session_factory, clock)
    job = queue.enqueue("ALWAYS_FAILS", max_attempts=5)
    worker = JobWorker(
        queue,
        "worker",
        {
            "ALWAYS_FAILS": lambda payload: (_ for _ in ()).throw(
                InfrastructureJobError("offline")
            )
        },
    )

    for delay in (1, 5, 15, 60):
        assert worker.run_once() is True
        with postgres_session_factory() as session:
            stored = session.get(Job, job.id)
            assert stored.status == JobStatus.PENDING
            assert (stored.available_at - clock.now()).total_seconds() == delay
        clock.advance(seconds=delay)
    assert worker.run_once() is True

    with postgres_session_factory() as session:
        stored = session.get(Job, job.id)
        assert stored.status == JobStatus.FAILED
        assert stored.attempt_count == 5


def test_recovery_fails_stale_job_that_exhausted_attempts(
    postgres_session_factory,
) -> None:
    clock = MutableClock()
    queue = DurableJobQueue(postgres_session_factory, clock, lease_seconds=30)
    job = queue.enqueue("CRASH", max_attempts=1)
    queue.claim("dead-worker")
    clock.advance(seconds=31)

    assert queue.recover_stale() == 1

    with postgres_session_factory() as session:
        stored = session.get(Job, job.id)
        assert stored.status == JobStatus.FAILED
        assert "lease" in stored.last_error.lower()


def test_unexpected_handler_crash_is_recovered_after_lease(
    postgres_session_factory,
) -> None:
    clock = MutableClock()
    queue = DurableJobQueue(postgres_session_factory, clock, lease_seconds=30)
    job = queue.enqueue("BUG", max_attempts=2)
    crashing = JobWorker(
        queue,
        "crashing-worker",
        {"BUG": lambda payload: (_ for _ in ()).throw(RuntimeError("bug"))},
    )

    try:
        crashing.run_once()
    except RuntimeError:
        pass
    clock.advance(seconds=31)
    queue.recover_stale()
    healthy = JobWorker(queue, "healthy-worker", {"BUG": lambda payload: None})
    assert healthy.run_once() is True

    with postgres_session_factory() as session:
        assert session.get(Job, job.id).status == JobStatus.SUCCEEDED


def test_only_one_recovery_worker_recovers_a_stale_job(
    postgres_session_factory,
) -> None:
    clock = MutableClock()
    queue = DurableJobQueue(postgres_session_factory, clock, lease_seconds=30)
    queue.enqueue("STALE")
    queue.claim("dead-worker")
    clock.advance(seconds=31)

    with ThreadPoolExecutor(max_workers=2) as executor:
        counts = list(executor.map(lambda _: queue.recover_stale(), range(2)))

    assert sorted(counts) == [0, 1]


def test_http_500_is_retried_then_creates_one_external_document(
    postgres_session_factory, tmp_path
) -> None:
    comparison_id = _selected_comparison(postgres_session_factory)
    quote = QuotationService(postgres_session_factory, FixedTrialClock()).confirm_offer(
        comparison_id
    )
    mock_store.configure(tmp_path / "mock.sqlite3")
    client = TestClient(mock_app)
    client.post("/admin/failure-mode", json={"mode": "HTTP_500"})
    service = ExternalQuotationService(
        postgres_session_factory,
        FixedTrialClock(),
        HttpQuotationProvider(client),
    )
    clock = MutableClock()
    queue = DurableJobQueue(postgres_session_factory, clock)
    job = queue.enqueue(
        "CALL_QUOTE_PROVIDER",
        {"quotation_version_id": quote.version_id},
        max_attempts=2,
    )
    handlers = ExternalQuotationJobHandlers(service)
    worker = JobWorker(queue, "worker", {"CALL_QUOTE_PROVIDER": handlers.call_provider})

    assert worker.run_once() is True
    with postgres_session_factory() as session:
        assert session.get(Job, job.id).status == JobStatus.PENDING
    client.post("/admin/failure-mode", json={"mode": "NORMAL"})
    clock.advance(seconds=1)
    assert worker.run_once() is True

    with postgres_session_factory() as session:
        assert session.get(Job, job.id).status == JobStatus.SUCCEEDED
        assert session.scalar(select(func.count()).select_from(ExternalDocument)) == 1


def test_lost_worker_cannot_finish_another_workers_claim(postgres_session_factory):
    clock = MutableClock()
    queue = DurableJobQueue(postgres_session_factory, clock, lease_seconds=30)
    job = queue.enqueue("PROCESS_ENQUIRY")
    queue.claim("old")
    clock.advance(seconds=31)
    queue.recover_stale()
    queue.claim("new")
    queue.succeed(job.id, worker_id="old")
    queue.fail(job.id, ValueError("old failure"), retryable=False, worker_id="old")
    with postgres_session_factory() as session:
        stored = session.get(Job, job.id)
        assert stored.status == JobStatus.RUNNING
        assert stored.locked_by == "new"
    queue.succeed(job.id, worker_id="new")
    with postgres_session_factory() as session:
        assert session.get(Job, job.id).status == JobStatus.SUCCEEDED
