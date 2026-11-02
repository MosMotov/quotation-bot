from datetime import UTC, datetime
from pathlib import Path
import pytest

from sqlalchemy import func, select

from app.clock import FixedTrialClock
from app.email.provider import ProviderAttachment, ProviderEmail
from app.domain.enums import JobStatus
from app.persistence.models import Email, EmailAttachment, Job
from app.services.email_ingestion import EmailIngestionService
from app.services.jobs import DurableJobQueue


def _message() -> ProviderEmail:
    return ProviderEmail(
        provider="GMAIL",
        provider_message_id="gmail-1",
        provider_thread_id="thread-1",
        from_address="buyer@example.com",
        to_addresses=("sales@example.com",),
        subject="Need laptops",
        body_text="Please quote 10 laptops",
        body_html="<p>Please quote 10 laptops</p>",
        received_at=datetime(2026, 9, 22, 2, 3, tzinfo=UTC),
        raw_metadata={"historyId": "99", "headers": {"Message-ID": "source-1"}},
        attachments=(
            ProviderAttachment("requirements/../spec.txt", "text/plain", b"RAM 16GB"),
        ),
    )


def test_ingestion_persists_message_attachment_and_notifies_once(
    postgres_session_factory, tmp_path
) -> None:
    queue = DurableJobQueue(postgres_session_factory, FixedTrialClock())
    service = EmailIngestionService(
        factory=postgres_session_factory,
        clock=FixedTrialClock(),
        attachment_dir=tmp_path / "attachments",
        job_queue=queue,
    )

    first = service.ingest(_message())
    second = service.ingest(_message())
    assert service.existing_message_ids(["gmail-1", "missing"]) == {"gmail-1"}

    assert first.email_id == second.email_id
    assert first.created is True
    assert second.created is False
    with postgres_session_factory() as session:
        assert session.scalar(select(func.count()).select_from(Email)) == 1
        assert session.scalar(select(func.count()).select_from(EmailAttachment)) == 1
        jobs = session.scalars(select(Job)).all()
        assert len(jobs) == 1
        assert jobs[0].job_type == "CLASSIFY_EMAIL"
        assert jobs[0].dedupe_key == f"EMAIL_CLASSIFY:{first.email_id}"
        assert jobs[0].payload_json == {"email_id": first.email_id}
        assert jobs[0].status == JobStatus.PENDING
        email = session.get(Email, first.email_id)
        attachment = session.scalar(select(EmailAttachment))
        assert email.from_address == "buyer@example.com"
        assert email.body_html == "<p>Please quote 10 laptops</p>"
        assert email.raw_metadata_json["historyId"] == "99"
        assert Path(attachment.stored_path).read_bytes() == b"RAM 16GB"
        assert (
            Path(attachment.stored_path)
            .parent.resolve()
            .is_relative_to((tmp_path / "attachments").resolve())
        )
def test_duplicate_ingestion_preserves_failed_job_until_explicit_retry(
    postgres_session_factory, tmp_path
) -> None:
    queue = DurableJobQueue(postgres_session_factory, FixedTrialClock())
    service = EmailIngestionService(
        factory=postgres_session_factory,
        clock=FixedTrialClock(),
        attachment_dir=tmp_path,
        job_queue=queue,
    )

    first = service.ingest(_message())
    job = queue.claim("classifier")
    queue.fail(job.id, RuntimeError("temporary CLI failure"), retryable=False)
    repeated = service.ingest(_message())

    assert repeated.email_id == first.email_id
    assert repeated.created is False
    with postgres_session_factory() as session:
        assert session.scalar(select(func.count()).select_from(Email)) == 1
        jobs = session.scalars(select(Job)).all()
        assert len(jobs) == 1
        assert jobs[0].status == JobStatus.FAILED
        assert jobs[0].attempt_count == 1
    queue.retry_failed(f"EMAIL_CLASSIFY:{first.email_id}")
    with postgres_session_factory() as session:
        assert session.get(Job, job.id).status == JobStatus.PENDING
        assert session.get(Job, job.id).attempt_count == 0


def test_ingestion_and_job_enqueue_commit_atomically(postgres_session_factory, tmp_path, monkeypatch):
    queue = DurableJobQueue(postgres_session_factory, FixedTrialClock())
    service = EmailIngestionService(factory=postgres_session_factory, clock=FixedTrialClock(),
                                   attachment_dir=tmp_path, job_queue=queue)

    def fail(*args, **kwargs):
        raise RuntimeError("queue unavailable")

    monkeypatch.setattr(queue, "enqueue_in_session", fail)
    with pytest.raises(RuntimeError, match="queue unavailable"):
        service.ingest(_message())
    with postgres_session_factory() as session:
        assert session.scalar(select(func.count()).select_from(Email)) == 0
        assert session.scalar(select(func.count()).select_from(Job)) == 0
