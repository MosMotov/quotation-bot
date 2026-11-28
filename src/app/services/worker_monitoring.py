"""Worker liveness is independent of business-loop progress."""
import logging
import os
import re
import time
from copy import deepcopy
from datetime import timedelta
from threading import Event, Lock, Thread
from uuid import uuid4

from sqlalchemy import delete, func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import SQLAlchemyError

from app.clock import SystemBangkokClock
from app.persistence.models import Job, WorkerHeartbeat

logger = logging.getLogger(__name__)
WORKERS = ('job-worker', 'research-worker', 'catalogue-worker', 'gmail-worker', 'telegram-worker')
JOB_STATUSES = ('PENDING', 'RUNNING', 'SUCCEEDED', 'FAILED', 'CANCELLED')


def worker_status(state, now, *, stale_seconds=45):
    if (now - state['last_seen_at']).total_seconds() > stale_seconds:
        return 'stale'
    if state['state'] == 'stopped':
        return 'stopped'
    if (now - state['last_progress_at']).total_seconds() > state['stall_seconds']:
        return 'stalled'
    if state['consecutive_errors']:
        return 'degraded'
    return 'starting' if state['state'] == 'starting' else 'healthy'


class WorkerMonitor:
    def __init__(self, factory, service, *, clock=None, interval_seconds=10, stall_seconds=300):
        if service not in WORKERS:
            raise ValueError('Unknown worker service')
        self.factory = factory
        self.service = service
        self.clock = clock or SystemBangkokClock()
        self.interval_seconds = interval_seconds
        self.instance_id = uuid4().hex
        self.started_at = self.clock.now()
        self._last_progress = self.started_at
        self._lock = Lock()
        self._stop = Event()
        self._thread = None
        self._cycle_started = None
        self._details = dict(state='starting', activity='starting', stall_seconds=stall_seconds,
            cycles_total=0, units_total=0, errors_total=0, consecutive_errors=0,
            last_error_class=None, work_seconds_total=0.0, counters={})

    def begin_cycle(self, activity='polling'):
        with self._lock:
            self._details.update(state='working', activity=activity)
            self._cycle_started = time.monotonic()

    def finish_cycle(self, *, units=0, error=None, reset_errors=True):
        with self._lock:
            self._last_progress = self.clock.now()
            self._details['cycles_total'] += 1
            self._details['units_total'] += units
            self._details['state'] = 'waiting'
            self._details['activity'] = 'retrying' if error else 'waiting'
            if self._cycle_started is not None:
                self._details['work_seconds_total'] += time.monotonic() - self._cycle_started
                self._cycle_started = None
            if error:
                self._details['errors_total'] += 1
                self._details['consecutive_errors'] += 1
                self._details['last_error_class'] = type(error).__name__
            elif reset_errors:
                self._details['consecutive_errors'] = 0
                self._details['last_error_class'] = None

    def increment(self, name, value=1):
        if not re.fullmatch('[a-z][a-z0-9_]*', name):
            raise ValueError('Invalid counter name')
        with self._lock:
            counters = self._details['counters']
            counters[name] = counters.get(name, 0) + value

    def snapshot(self):
        with self._lock:
            return {**deepcopy(self._details), 'last_progress_at': self._last_progress,
                    'last_seen_at': self.clock.now()}

    def persist(self):
        if self.factory is None:
            return
        state = self.snapshot()
        values = dict(instance_id=self.instance_id, service=self.service, pid=os.getpid(),
            started_at=self.started_at, last_seen_at=state.pop('last_seen_at'),
            last_progress_at=state.pop('last_progress_at'), details=state)
        try:
            with self.factory.begin() as session:
                session.execute(insert(WorkerHeartbeat).values(**values).on_conflict_do_update(
                    index_elements=['instance_id'], set_={key: values[key]
                        for key in ('last_seen_at', 'last_progress_at', 'details')}))
        except SQLAlchemyError as exc:
            logger.warning('Worker heartbeat unavailable (%s)', type(exc).__name__)

    def start(self):
        if self._thread is not None:
            return self
        self.persist()
        if self.factory is not None:
            try:
                with self.factory.begin() as session:
                    session.execute(delete(WorkerHeartbeat).where(
                        WorkerHeartbeat.last_seen_at < self.clock.now() - timedelta(days=7)))
            except SQLAlchemyError as exc:
                logger.warning('Heartbeat retention unavailable (%s)', type(exc).__name__)
        def beat():
            while not self._stop.wait(self.interval_seconds):
                self.persist()
        self._thread = Thread(target=beat, name=self.service + '-heartbeat', daemon=True)
        self._thread.start()
        return self

    def close(self):
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5)
        with self._lock:
            self._details.update(state='stopped', activity='stopped')
        self.persist()


def worker_health(factory, now, *, stale_seconds=45):
    from app.config import get_settings
    services = [service for service in WORKERS if service != 'gmail-worker' or get_settings().email_intake_enabled]
    workers = {}
    for service in services:
        with factory() as session:
            instances = session.scalars(select(WorkerHeartbeat).where(WorkerHeartbeat.service == service)
                .order_by(WorkerHeartbeat.started_at.desc()).limit(10)).all()
        if not instances:
            workers[service] = {'status': 'missing', 'instances': []}
            continue
        states = []
        for row in instances:
            state = {**row.details, 'instance_id': row.instance_id, 'pid': row.pid,
                     'started_at': row.started_at, 'last_seen_at': row.last_seen_at,
                     'last_progress_at': row.last_progress_at}
            state['status'] = worker_status(state, now, stale_seconds=stale_seconds)
            state['heartbeat_age_seconds'] = max(0, (now - row.last_seen_at).total_seconds())
            state['progress_age_seconds'] = max(0, (now - row.last_progress_at).total_seconds())
            states.append(state)
        # Prefer a live instance over historical records left by earlier restarts.
        current = next((state for state in states if state['status'] not in {'stale', 'stopped'}), states[0])
        workers[service] = {**current, 'instances': states[:10]}
    return {'status': 'ok' if all(w['status'] == 'healthy' for w in workers.values()) else 'degraded',
            'workers': workers}


def prometheus_metrics(factory, now):
    health = worker_health(factory, now)
    lines = []
    for service, state in health['workers'].items():
        labels = '{worker="' + service + '"}'
        lines.append('quotation_worker_healthy' + labels + ' ' + str(int(state['status'] == 'healthy')))
        lines.append('quotation_worker_start_time_seconds' + labels + ' ' +
                     str(state['started_at'].timestamp() if state.get('started_at') else 0))
        for field in ('cycles_total', 'units_total', 'errors_total', 'consecutive_errors',
                      'work_seconds_total', 'heartbeat_age_seconds', 'progress_age_seconds'):
            lines.append('quotation_worker_' + field + labels + ' ' + str(state.get(field, 0)))
        for key, value in state.get('counters', {}).items():
            if re.fullmatch('[a-z][a-z0-9_]*', key):
                lines.append('quotation_' + key + labels + ' ' + str(value))
    with factory() as session:
        counts = dict(session.execute(select(Job.status, func.count()).group_by(Job.status)).all())
        oldest = session.scalar(select(func.min(Job.created_at)).where(Job.status == 'PENDING'))
    for status in JOB_STATUSES:
        lines.append(f'quotation_jobs{{status="{status}"}} {counts.get(status, 0)}')
    lines.append('quotation_oldest_pending_job_seconds ' + str(max(0, (now - oldest).total_seconds()) if oldest else 0))
    return '\n'.join(lines) + '\n'
