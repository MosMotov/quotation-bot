from datetime import UTC, datetime
from pathlib import Path

import pytest
import httpx
from email.utils import format_datetime
from pydantic import ValidationError

from app.config import Settings
from app.email.fake import FakeEmailProvider
from app.email.provider import ProviderEmail
from app.email.worker import EmailPollingWorker, read_secret


class _Ingestion:
    def __init__(self) -> None:
        self.messages = []

    def ingest(self, message):
        self.messages.append(message)


def _message() -> ProviderEmail:
    return ProviderEmail(
        provider="GMAIL",
        provider_message_id="m-1",
        provider_thread_id="t-1",
        from_address="buyer@example.com",
        to_addresses=("sales@example.com",),
        subject="Quote",
        body_text="Please quote",
        body_html=None,
        received_at=datetime(2026, 1, 1, tzinfo=UTC),
        raw_metadata={},
    )


def test_poll_once_passes_each_provider_message_to_ingestion() -> None:
    provider = FakeEmailProvider([_message()])
    ingestion = _Ingestion()
    worker = EmailPollingWorker(provider, ingestion, poll_interval_seconds=5)

    assert worker.poll_once() == 1
    assert ingestion.messages == [_message()]


def test_run_backs_off_after_transient_failure_then_recovers() -> None:
    provider = FakeEmailProvider([_message()], failures=[RuntimeError("temporary")])
    ingestion = _Ingestion()
    sleeps = []
    worker = EmailPollingWorker(
        provider,
        ingestion,
        poll_interval_seconds=5,
        max_backoff_seconds=20,
        sleep=sleeps.append,
    )

    worker.run(max_cycles=2)

    assert sleeps == [5, 5]
    assert ingestion.messages == [_message()]


def test_gmail_monitor_records_failed_poll_and_completed_messages():
    from app.services.worker_monitoring import WorkerMonitor
    monitor = WorkerMonitor(None, 'gmail-worker')
    worker = EmailPollingWorker(FakeEmailProvider([_message()], failures=[RuntimeError('secret')]),
        _Ingestion(), poll_interval_seconds=5, sleep=lambda _: None, monitor=monitor)
    worker.run(max_cycles=2)
    state = monitor.snapshot()
    assert state['cycles_total'] == 2
    assert state['errors_total'] == 1
    assert state['units_total'] == 1
    assert state['consecutive_errors'] == 0


def test_secret_can_be_loaded_from_docker_secret_file(tmp_path: Path) -> None:
    path = tmp_path / "refresh-token"
    path.write_text(" token-value\n", encoding="utf-8")

    assert read_secret(None, str(path), "Gmail refresh token") == "token-value"


def test_missing_secret_has_actionable_error() -> None:
    with pytest.raises(RuntimeError, match="Gmail client ID"):
        read_secret(None, None, "Gmail client ID")


def test_gmail_poll_interval_is_limited_to_demo_range() -> None:
    with pytest.raises(ValidationError):
        Settings(database_url="postgresql://example", gmail_poll_interval_seconds=4)


@pytest.mark.parametrize("retry_after", ["180", format_datetime(datetime(2099, 1, 1, tzinfo=UTC)), "invalid"])
def test_polling_honors_retry_after_and_recovers(retry_after):
    response = httpx.Response(429, headers={"Retry-After": retry_after},
                              request=httpx.Request("GET", "https://gmail.googleapis.com"))
    error = httpx.HTTPStatusError("rate limited", request=response.request, response=response)
    sleeps = []
    worker = EmailPollingWorker(FakeEmailProvider([_message()], failures=[error]),
                                _Ingestion(), poll_interval_seconds=5,
                                sleep=sleeps.append)
    worker.run(max_cycles=2)
    if retry_after == "invalid":
        assert sleeps[0] == 5
    else:
        assert sleeps[0] >= 180
    assert sleeps[1] == 5


def test_completed_messages_are_ingested_before_later_fetch_failure():
    class Provider:
        def fetch_messages(self):
            raise AssertionError("Use streaming ingestion")

        def iter_messages(self):
            yield _message()
            raise RuntimeError("later attachment failed")

    ingestion = _Ingestion()
    worker = EmailPollingWorker(Provider(), ingestion, poll_interval_seconds=5)
    with pytest.raises(RuntimeError, match="later attachment failed"):
        worker.poll_once()
    assert ingestion.messages == [_message()]
