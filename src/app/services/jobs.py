from __future__ import annotations

import logging
from collections.abc import Callable
from contextlib import contextmanager
from datetime import timedelta
from threading import Event, Thread
from typing import Any

import httpx
from sqlalchemy import and_, case, or_, select, text, tuple_, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker

from app.clock import Clock
from app.domain.enums import JobStatus
from app.persistence.models import AuditEvent, Job, WorkflowEvent
from app.services.external_quotations import ExternalQuotationService, ProviderTimeout

RETRY_DELAYS_SECONDS = (1, 5, 15, 60)
logger = logging.getLogger(__name__)


class InfrastructureJobError(RuntimeError):
    """A transient dependency failure that may be retried."""


class DomainJobError(RuntimeError):
    """A business-rule failure that must not be retried automatically."""


class DurableJobQueue:
    def __init__(
        self,
        factory: sessionmaker[Session],
        clock: Clock,
        *,
        lease_seconds: int = 120,
        job_types=None,
    ) -> None:
        self.factory = factory
        self.clock = clock
        self.lease_seconds = lease_seconds
        self.job_types = tuple(job_types) if job_types is not None else None

    def enqueue_reevaluation(self, session, enquiry_id, revision):
        session.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
                        {"key": f"reevaluation:{enquiry_id}"})
        pending = session.scalars(select(Job).where(Job.job_type == "REEVALUATE_ENQUIRY",
            Job.entity_type == "ENQUIRY", Job.entity_id == enquiry_id, Job.status == JobStatus.PENDING,
            ~Job.payload_json.has_key("research_deadline")).order_by(Job.id).with_for_update()).all()
        if pending:
            job = pending[0]
            job.payload_json = {**job.payload_json, "revision": revision}
            for duplicate in pending[1:]:
                duplicate.status = JobStatus.CANCELLED
                duplicate.finished_at = self.clock.now()
                duplicate.last_error = f"Merged into reevaluation job {job.id}"
                self._record(session, duplicate, "JOB_COALESCED", JobStatus.PENDING, JobStatus.CANCELLED)
            return job
        job = self.enqueue_in_session(session, "REEVALUATE_ENQUIRY",
            {"enquiry_id": enquiry_id, "revision": revision}, entity_type="ENQUIRY", entity_id=enquiry_id,
            dedupe_key=f"reevaluate:{enquiry_id}:{revision}")
        if job.status == JobStatus.PENDING:
            job.available_at = max(job.available_at, self.clock.now() + timedelta(seconds=5))
        return job

    def enqueue_in_session(self, session, job_type, payload, *, entity_type, entity_id, dedupe_key):
        now = self.clock.now()
        job_id = session.scalar(pg_insert(Job).values(job_type=job_type,
            payload_json=payload, entity_type=entity_type, entity_id=entity_id,
            dedupe_key=dedupe_key, status=JobStatus.PENDING, attempt_count=0,
            max_attempts=5, available_at=now, created_at=now)
            .on_conflict_do_nothing(index_elements=["dedupe_key"], index_where=Job.dedupe_key.is_not(None))
            .returning(Job.id))
        if job_id is not None:
            job = session.get(Job, job_id)
            self._record(session, job, "JOB_ENQUEUED", None, JobStatus.PENDING)
            return job
        return session.scalar(select(Job).where(Job.dedupe_key == dedupe_key))

    def heartbeat(self, job_id, worker_id):
        with self.factory.begin() as session:
            result = session.execute(
                update(Job)
                .where(
                    Job.id == job_id,
                    Job.status == JobStatus.RUNNING,
                    Job.locked_by == worker_id,
                )
                .values(locked_at=self.clock.now())
            )
            return result.rowcount == 1

    @contextmanager
    def keep_alive(self, job_id, worker_id):
        stop = Event()
        lost = Event()

        def check_active():
            if lost.is_set() or not self.heartbeat(job_id, worker_id):
                lost.set()
                raise InfrastructureJobError("Worker no longer owns the job lease")

        def renew():
            while not stop.wait(max(1, self.lease_seconds / 3)):
                try:
                    if not self.heartbeat(job_id, worker_id):
                        lost.set()
                        return
                except SQLAlchemyError:
                    logger.warning("Could not renew job lease %s", job_id)

        thread = Thread(target=renew, daemon=True)
        thread.start()
        try:
            yield check_active
        finally:
            stop.set()
            thread.join(timeout=5)

    def retry_failed(self, dedupe_key):
        with self.factory.begin() as session:
            job = session.scalar(
                select(Job)
                .where(
                    Job.dedupe_key == dedupe_key,
                    Job.status == JobStatus.FAILED,
                )
                .with_for_update()
            )
            if job is not None:
                job.status = JobStatus.PENDING
                job.attempt_count = 0
                job.available_at = self.clock.now()
                job.finished_at = None
                job.last_error = None
                self._record(
                    session, job, "JOB_MANUAL_RETRY", JobStatus.FAILED, job.status
                )

    def enqueue(
        self,
        job_type: str,
        payload: dict[str, Any] | None = None,
        *,
        entity_type: str | None = None,
        entity_id: int | None = None,
        dedupe_key: str | None = None,
        max_attempts: int = 5,
    ) -> Job:
        if dedupe_key:
            with self.factory() as session:
                existing = session.scalar(
                    select(Job).where(Job.dedupe_key == dedupe_key)
                )
                if existing:
                    return existing
        now = self.clock.now()
        try:
            with self.factory.begin() as session:
                job = Job(
                    job_type=job_type,
                    entity_type=entity_type,
                    entity_id=entity_id,
                    payload_json=dict(payload or {}),
                    status=JobStatus.PENDING,
                    attempt_count=0,
                    max_attempts=max_attempts,
                    available_at=now,
                    dedupe_key=dedupe_key,
                    created_at=now,
                )
                session.add(job)
                session.flush()
                self._record(session, job, "JOB_ENQUEUED", None, JobStatus.PENDING)
                return job
        except IntegrityError:
            if not dedupe_key:
                raise
            with self.factory() as session:
                existing = session.scalar(
                    select(Job).where(Job.dedupe_key == dedupe_key)
                )
                if existing is None:
                    raise
                return existing

    def claim(self, worker_id: str) -> Job | None:
        now = self.clock.now()
        requested_runs = select(WorkflowEvent.entity_id, WorkflowEvent.payload_json["run_key"].astext).where(
            WorkflowEvent.entity_type == "KNOWLEDGE_PRODUCT", WorkflowEvent.event_type == "RESEARCH_REQUESTED",
            WorkflowEvent.payload_json["priority"].astext == "interactive",
            WorkflowEvent.payload_json["run_key"].astext.is_not(None)).distinct()
        # Interactive requests must not sit behind a whole-catalogue enrichment backlog.
        priority = case(
            (Job.job_type == 'ENRICH_SUPPLIER_CATALOGUE', 3),
            (Job.job_type == "REEVALUATE_ENQUIRY", 1),
            (Job.job_type.not_in(("DISCOVER_PRODUCT_DOCUMENTS", "ANALYSE_PRODUCT_DOCUMENT")), 0),
            (Job.payload_json["requested_keys"].astext != "[]", 2),
            (and_(Job.entity_type == "KNOWLEDGE_PRODUCT",
                tuple_(Job.entity_id, Job.payload_json["run_key"].astext).in_(requested_runs)), 2),
            else_=3,
        )
        with self.factory.begin() as session:
            job = session.scalar(
                select(Job)
                .where(
                    Job.status == JobStatus.PENDING,
                    Job.available_at <= now,
                    *([Job.job_type.in_(self.job_types)] if self.job_types is not None else []),
                )
                .order_by(priority, Job.available_at, Job.id)
                .with_for_update(skip_locked=True)
                .limit(1)
            )
            if job is None:
                return None
            previous = job.status
            job.status = JobStatus.RUNNING
            job.attempt_count += 1
            job.started_at = now
            job.locked_at = now
            job.locked_by = worker_id
            job.finished_at = None
            self._record(session, job, "JOB_CLAIMED", previous, job.status)
            return job

    def recover_stale(self, *, batch_size=100) -> int:
        cutoff = self.clock.now() - timedelta(seconds=self.lease_seconds)
        with self.factory.begin() as session:
            jobs = session.scalars(
                select(Job)
                .where(
                    Job.status == JobStatus.RUNNING,
                    or_(Job.locked_at.is_(None), Job.locked_at < cutoff),
                    *([Job.job_type.in_(self.job_types)] if self.job_types is not None else []),
                )
                .order_by(Job.id)
                .with_for_update(skip_locked=True)
                .limit(batch_size)
            ).all()
            for job in jobs:
                previous = job.status
                job.locked_by = None
                job.locked_at = None
                job.last_error = "Recovered stale worker lease"
                if job.attempt_count >= job.max_attempts:
                    job.status = JobStatus.FAILED
                    job.finished_at = self.clock.now()
                    event = "JOB_FAILED"
                else:
                    job.status = JobStatus.PENDING
                    job.available_at = self.clock.now()
                    event = "JOB_RECOVERED"
                self._record(session, job, event, previous, job.status)
            return len(jobs)

    def succeed(self, job_id: int, *, worker_id=None) -> None:
        with self.factory.begin() as session:
            job = self._locked_job(session, job_id)
            if worker_id is not None and (
                job.locked_by != worker_id or job.status != JobStatus.RUNNING
            ):
                return
            previous = job.status
            job.status = JobStatus.SUCCEEDED
            job.finished_at = self.clock.now()
            job.locked_by = None
            job.locked_at = None
            job.last_error = None
            self._record(session, job, "JOB_SUCCEEDED", previous, job.status)

    def fail(
        self, job_id: int, error: Exception, *, retryable: bool, worker_id=None
    ) -> bool:
        with self.factory.begin() as session:
            job = self._locked_job(session, job_id)
            if worker_id is not None and (
                job.locked_by != worker_id or job.status != JobStatus.RUNNING
            ):
                return False
            previous = job.status
            job.last_error = str(error)
            job.locked_by = None
            job.locked_at = None
            if retryable and job.attempt_count < job.max_attempts:
                delay_index = min(job.attempt_count - 1, len(RETRY_DELAYS_SECONDS) - 1)
                job.status = JobStatus.PENDING
                job.available_at = self.clock.now() + timedelta(
                    seconds=RETRY_DELAYS_SECONDS[delay_index]
                )
                event = "JOB_RETRY_SCHEDULED"
            else:
                job.status = JobStatus.FAILED
                job.finished_at = self.clock.now()
                event = "JOB_FAILED"
            self._record(session, job, event, previous, job.status)
            return job.status == JobStatus.FAILED

    @staticmethod
    def _locked_job(session: Session, job_id: int) -> Job:
        job = session.scalar(select(Job).where(Job.id == job_id).with_for_update())
        if job is None:
            raise ValueError("job not found")
        return job

    def _record(
        self, session: Session, job: Job, event: str, before: str | None, after: str
    ) -> None:
        now = self.clock.now()
        session.add(
            WorkflowEvent(
                entity_type="JOB",
                entity_id=job.id,
                event_type=event,
                from_state=before,
                to_state=after,
                payload_json={"job_type": job.job_type, "attempt": job.attempt_count},
                actor_type="WORKER",
                actor_id=job.locked_by,
                created_at=now,
            )
        )
        session.add(
            AuditEvent(
                entity_type="JOB",
                entity_id=job.id,
                action=event,
                actor_type="WORKER",
                actor_identifier=job.locked_by,
                before_json={"status": before} if before else None,
                after_json={"status": after},
                metadata_json={"job_type": job.job_type, "attempt": job.attempt_count},
                created_at=now,
            )
        )
        if after in {JobStatus.SUCCEEDED, JobStatus.FAILED} and job.job_type in {
                "DISCOVER_PRODUCT_DOCUMENTS", "ANALYSE_PRODUCT_DOCUMENT"}:
            from app.services.research_queue import settle_research_job
            settle_research_job(session, self, job)


class JobWorker:
    def __init__(
        self,
        queue: DurableJobQueue,
        worker_id: str,
        handlers: dict[str, Callable[[dict[str, Any]], None]],
        *, monitor=None,
    ) -> None:
        self.queue = queue
        self.worker_id = worker_id
        self.handlers = dict(handlers)
        self.monitor = monitor
        self.last_error = None

    def recover_stale_jobs(self) -> int:
        count = self.queue.recover_stale()
        if self.monitor:
            self.monitor.increment('jobs_recovered_total', count)
        return count

    def run_once(self) -> bool:
        self.last_error = None
        job = self.queue.claim(self.worker_id)
        if job is None:
            return False
        try:
            handler = self.handlers.get(job.job_type)
            if handler is None:
                raise DomainJobError(f"No handler registered for {job.job_type}")
            with self.queue.keep_alive(job.id, self.worker_id) as check_active:
                check_active()
                if hasattr(handler, "run_claimed"):
                    handler.run_claimed(dict(job.payload_json), check_active)
                else:
                    handler(dict(job.payload_json))
                check_active()
        except DomainJobError as exc:
            self.last_error = exc
            self._fail(job, exc, retryable=False)
        except InfrastructureJobError as exc:
            self.last_error = exc
            self._fail(job, exc, retryable=True)
        else:
            self.queue.succeed(job.id, worker_id=self.worker_id)
            if self.monitor:
                self.monitor.increment('jobs_succeeded_total')
        return True

    def _fail(self, job: Job, error: Exception, *, retryable: bool) -> None:
        if self.monitor:
            self.monitor.increment('jobs_attempt_errors_total')
        exhausted = self.queue.fail(
            job.id, error, retryable=retryable, worker_id=self.worker_id
        )
        if not exhausted:
            return
        handler = self.handlers.get(job.job_type)
        on_exhausted = getattr(handler, "on_exhausted", None)
        if on_exhausted is None:
            return
        try:
            on_exhausted(dict(job.payload_json), error)
        except Exception:
            logger.exception("Job failure notification failed for job %s", job.id)


class ExternalQuotationJobHandlers:
    def __init__(self, service: ExternalQuotationService, notification_queue=None) -> None:
        self.service = service
        self.notification_queue = notification_queue

    def call_provider(self, payload: dict[str, Any]) -> None:
        self._create_or_reconcile(payload)

    def reconcile(self, payload: dict[str, Any]) -> None:
        self._create_or_reconcile(payload)

    def _create_or_reconcile(self, payload: dict[str, Any]) -> None:
        try:
            version_id = int(payload["quotation_version_id"])
            document = self.service.create_or_reconcile(version_id)
        except (KeyError, TypeError, ValueError) as exc:
            raise DomainJobError(str(exc)) from exc
        except ProviderTimeout as exc:
            raise InfrastructureJobError(str(exc)) from exc
        except httpx.HTTPError as exc:
            raise InfrastructureJobError(str(exc)) from exc
        if self.notification_queue is not None:
            try:
                self.notification_queue.enqueue("NOTIFY_QUOTE_CREATED", {"document_id": document.id},
                    entity_type="EXTERNAL_DOCUMENT", entity_id=document.id,
                    dedupe_key=f"EXTERNAL_DOCUMENT:{document.id}:TELEGRAM_CREATED")
            except SQLAlchemyError as exc:
                raise InfrastructureJobError("Could not queue the saved quotation's Telegram notification") from exc
