from datetime import timedelta

from app.clock import FixedTrialClock, TRIAL_NOW
from app.services.worker_monitoring import WorkerMonitor, worker_status


def test_monitor_counts_failures_and_progress_without_storing_secrets():
    monitor = WorkerMonitor(None, 'gmail-worker', clock=FixedTrialClock())
    monitor.begin_cycle('polling')
    monitor.finish_cycle(error=RuntimeError('secret token and message contents'))
    failed = monitor.snapshot()
    assert failed['cycles_total'] == 1
    assert failed['errors_total'] == 1
    assert failed['consecutive_errors'] == 1
    assert failed['last_error_class'] == 'RuntimeError'
    assert 'secret' not in str(failed)
    monitor.begin_cycle('polling')
    monitor.increment('retailer_cache_hit_total')
    monitor.finish_cycle(units=2)
    healthy = monitor.snapshot()
    assert healthy['cycles_total'] == 2
    assert healthy['units_total'] == 2
    assert healthy['consecutive_errors'] == 0
    assert healthy['counters']['retailer_cache_hit_total'] == 1


def test_liveness_cannot_hide_stalled_work_and_errors_are_degraded():
    state = {'last_seen_at': TRIAL_NOW, 'last_progress_at': TRIAL_NOW,
             'state': 'working', 'consecutive_errors': 0, 'stall_seconds': 60}
    assert worker_status(state, TRIAL_NOW) == 'healthy'
    assert worker_status({**state, 'last_seen_at': TRIAL_NOW + timedelta(seconds=61)},
                         TRIAL_NOW + timedelta(seconds=61)) == 'stalled'
    assert worker_status(state, TRIAL_NOW + timedelta(seconds=46)) == 'stale'
    assert worker_status({**state, 'consecutive_errors': 1}, TRIAL_NOW) == 'degraded'
    assert worker_status({**state, 'state': 'stopped'}, TRIAL_NOW) == 'stopped'
