from __future__ import annotations

import logging
import time
from email.utils import parsedate_to_datetime
from math import isfinite
from collections.abc import Callable
from pathlib import Path

import httpx

from app.clock import SystemBangkokClock
from app.config import Settings, get_settings
from app.email.gmail import GmailHttpProvider
from app.email.provider import EmailProvider
from app.persistence.db import create_engine_from_settings, create_session_factory
from app.services.email_ingestion import EmailIngestionService
from app.services.jobs import DurableJobQueue
from app.services.worker_monitoring import WorkerMonitor

logger = logging.getLogger(__name__)


def read_secret(value: str | None, file_path: str | None, label: str) -> str:
    if value and value.strip():
        return value.strip()
    if file_path:
        try:
            secret = Path(file_path).read_text(encoding="utf-8").strip()
        except OSError as exc:
            raise RuntimeError(f"Unable to read {label} file: {file_path}") from exc
        if secret:
            return secret
    raise RuntimeError(f"{label} is required")


class EmailPollingWorker:
    def __init__(
        self,
        provider: EmailProvider,
        ingestion,
        *,
        poll_interval_seconds: int,
        max_backoff_seconds: int = 60,
        sleep: Callable[[float], None] = time.sleep,
        clock=None,
        monitor=None,
    ) -> None:
        self.provider = provider
        self.ingestion = ingestion
        self.poll_interval_seconds = poll_interval_seconds
        self.max_backoff_seconds = max_backoff_seconds
        self.sleep = sleep
        self.clock = clock or SystemBangkokClock()
        self.monitor = monitor

    def poll_once(self) -> int:
        fetch = getattr(self.provider, "iter_messages", self.provider.fetch_messages)
        messages = fetch()
        count = 0
        for message in messages:
            self.ingestion.ingest(message)
            count += 1
        return count

    def run(self, max_cycles: int | None = None) -> None:
        if self.monitor:
            self.monitor.start()
        try:
            self._run(max_cycles)
        finally:
            if self.monitor:
                self.monitor.close()

    def _run(self, max_cycles):
        failures = 0
        cycles = 0
        while max_cycles is None or cycles < max_cycles:
            if self.monitor:
                self.monitor.begin_cycle('polling Gmail')
            try:
                count = self.poll_once()
                if self.monitor:
                    self.monitor.finish_cycle(units=count)
                failures = 0
                delay = self.poll_interval_seconds
            except Exception as exc:
                if self.monitor:
                    self.monitor.finish_cycle(error=exc)
                failures = min(failures + 1, 30)
                delay = min(
                    self.poll_interval_seconds * (2 ** (failures - 1)),
                    self.max_backoff_seconds,
                )
                if isinstance(exc, httpx.HTTPStatusError):
                    retry_after = exc.response.headers.get("Retry-After", "")
                    try:
                        server_delay = float(retry_after)
                    except ValueError:
                        try:
                            server_delay = (parsedate_to_datetime(retry_after)
                                            - self.clock.now()).total_seconds()
                        except (TypeError, ValueError, OverflowError):
                            server_delay = 0
                    if isfinite(server_delay):
                        delay = max(delay, server_delay)
                    try:
                        reasons = [item.get("reason", "unknown") for item in
                                   exc.response.json().get("error", {}).get("errors", [])]
                    except (ValueError, AttributeError, TypeError):
                        reasons = []
                    logger.warning("Gmail API returned HTTP %s (%s); retrying in %s seconds",
                                   exc.response.status_code, ", ".join(reasons) or "unknown", delay)
                else:
                    logger.exception("Gmail polling cycle failed; retrying in %s seconds", delay)
            cycles += 1
            self.sleep(delay)


def build_worker(settings: Settings | None = None) -> EmailPollingWorker:
    config = settings or get_settings()
    if not config.email_intake_enabled:
        raise RuntimeError("Email intake is disabled; submit requests through Telegram")
    if not all(
        (
            config.telegram_bot_token,
            config.telegram_allowed_user_id,
            config.telegram_allowed_chat_id,
        )
    ):
        raise RuntimeError(
            "Telegram token, allowed user ID, and allowed chat ID are required"
        )
    managed_token = Path(config.gmail_managed_token_file)
    try:
        legacy_token = read_secret(config.gmail_refresh_token, config.gmail_refresh_token_file, "Gmail refresh token")
    except RuntimeError:
        if not managed_token.is_file():
            raise
        legacy_token = ""
    provider = GmailHttpProvider(
        client_id=read_secret(
            config.gmail_client_id, config.gmail_client_id_file, "Gmail client ID"
        ),
        client_secret=read_secret(
            config.gmail_client_secret,
            config.gmail_client_secret_file,
            "Gmail client secret",
        ),
        refresh_token=legacy_token,
        managed_token_file=managed_token,
        user_id=config.gmail_user_id,
        query=config.gmail_query,
        sync_state_path=config.gmail_sync_state_file or
            Path(config.gmail_attachment_dir).parent / "sync-state.json",
    )
    clock = SystemBangkokClock()
    factory = create_session_factory(create_engine_from_settings(config))
    queue = DurableJobQueue(factory, clock, lease_seconds=config.job_lease_seconds)
    ingestion = EmailIngestionService(
        factory=factory,
        clock=clock,
        attachment_dir=Path(config.gmail_attachment_dir),
        job_queue=queue,
    )
    provider.existing_message_ids = ingestion.existing_message_ids
    return EmailPollingWorker(
        provider,
        ingestion,
        poll_interval_seconds=config.gmail_poll_interval_seconds,
        max_backoff_seconds=config.gmail_max_backoff_seconds,
        monitor=WorkerMonitor(factory, 'gmail-worker', clock=clock,
            interval_seconds=config.worker_heartbeat_interval_seconds,
            stall_seconds=config.gmail_worker_stall_seconds),
    )


def main() -> None:
    from app.ops.logging import configure_service_logging
    configure_service_logging("gmail-worker")
    logging.basicConfig(level=logging.WARNING)
    logging.getLogger("app.email.gmail").setLevel(logging.INFO)
    build_worker().run()


if __name__ == "__main__":
    main()
