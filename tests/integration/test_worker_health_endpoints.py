from datetime import timedelta
import time

from fastapi.testclient import TestClient
from sqlalchemy import select

from app.clock import FixedTrialClock, TRIAL_NOW
from app.main import create_app
from app.persistence.models import WorkerHeartbeat
from app.services.worker_monitoring import WorkerMonitor


def test_heartbeats_progress_metrics_and_missing_workers(postgres_session_factory):
    clock = FixedTrialClock()
    monitor = WorkerMonitor(postgres_session_factory, 'job-worker', clock=clock)
    monitor.begin_cycle('processing')
    monitor.finish_cycle(units=1)
    monitor.increment('jobs_recovered_total', 2)
    monitor.persist()
    with postgres_session_factory() as session:
        row = session.scalar(select(WorkerHeartbeat))
        assert row.pid > 0
        assert row.last_progress_at == TRIAL_NOW
    client = TestClient(create_app(postgres_session_factory, clock))
    health = client.get('/health/workers')
    assert health.status_code == 200
    workers = health.json()['workers']
    assert workers['job-worker']['status'] == 'healthy'
    assert workers['gmail-worker']['status'] == 'missing'
    metrics = client.get('/metrics')
    assert 'quotation_worker_cycles_total{worker="job-worker"} 1' in metrics.text
    assert 'quotation_jobs_recovered_total{worker="job-worker"} 2' in metrics.text
    assert 'quotation_jobs{status="PENDING"} 0' in metrics.text
    with postgres_session_factory.begin() as session:
        row = session.scalar(select(WorkerHeartbeat))
        row.last_seen_at = TRIAL_NOW - timedelta(seconds=46)
    assert client.get('/health/workers').json()['workers']['job-worker']['status'] == 'stale'
    monitor.close()


def test_background_heartbeat_does_not_advance_a_blocked_worker(postgres_session_factory):
    from tests.integration.test_job_queue import MutableClock
    clock = MutableClock()
    monitor = WorkerMonitor(postgres_session_factory, 'gmail-worker', clock=clock,
                            interval_seconds=0.02, stall_seconds=60)
    monitor.start()
    try:
        monitor.begin_cycle('blocked poll')
        clock.advance(seconds=61)
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            with postgres_session_factory() as session:
                row = session.get(WorkerHeartbeat, monitor.instance_id)
                if row.last_seen_at == clock.now():
                    break
            time.sleep(0.02)
        client = TestClient(create_app(postgres_session_factory, clock))
        state = client.get('/health/workers').json()['workers']['gmail-worker']
        assert state['heartbeat_age_seconds'] == 0
        assert state['progress_age_seconds'] == 61
        assert state['status'] == 'stalled'
        assert 'gmail-worker' in client.get('/dashboard').text
        assert 'stalled' in client.get('/dashboard').text
    finally:
        monitor.close()
