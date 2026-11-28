import pytest
import httpx
import io

from app.config import Settings
from app.telegram.fake import FakeTelegramGateway
from app.telegram.worker import TelegramWorker, build_worker
from app.telegram.http_gateway import HttpTelegramGateway


class RecordingWorkflow:
    def __init__(self) -> None:
        self.seen = []

    def handle_update(self, update) -> None:
        self.seen.append(update)


@pytest.mark.parametrize("registered,standby", [("another", True), ("this", False)])
def test_poll_conflict_yields_only_to_a_registered_replacement(tmp_path, monkeypatch, registered, standby):
    monkeypatch.chdir(tmp_path)
    data = tmp_path / "data"
    data.mkdir()
    (data / "telegram-installation-id").write_text("this")
    import json
    monkeypatch.setattr("app.telegram.worker.urlopen", lambda *a, **kw: io.BytesIO(
        json.dumps([{"payload": {"installation": registered}}]).encode()))
    calls = []
    def conflict(request):
        calls.append(request)
        return httpx.Response(409, json={"ok": False, "description": "Conflict"})
    worker = TelegramWorker(HttpTelegramGateway("test", httpx.Client(transport=httpx.MockTransport(conflict))),
                            RecordingWorkflow(), 1, sleep=lambda _: None, standby_file=data / "telegram-standby")
    worker.run(max_cycles=2)
    assert (data / "telegram-standby").exists() == standby
    assert len(calls) == (1 if standby else 2)


def test_worker_advances_offset_after_each_handled_update() -> None:
    gateway = FakeTelegramGateway()
    gateway.updates = [{"update_id": 4}, {"update_id": 7}]
    workflow = RecordingWorkflow()
    worker = TelegramWorker(gateway, workflow, timeout=1)

    assert worker.poll_once() == 2
    assert workflow.seen == gateway.updates
    assert worker.offset == 8


def test_worker_run_honours_cycle_limit() -> None:
    gateway = FakeTelegramGateway()
    workflow = RecordingWorkflow()
    worker = TelegramWorker(gateway, workflow, timeout=1)

    worker.run(max_cycles=2)

    assert workflow.seen == []


def test_telegram_monitor_exposes_handling_failure_despite_offset_advance():
    from app.services.worker_monitoring import WorkerMonitor
    monitor = WorkerMonitor(None, 'telegram-worker')
    gateway = FakeTelegramGateway()
    gateway.updates = [{'update_id': 5}]
    class BrokenWorkflow:
        def handle_update(self, update):
            raise ValueError('sensitive message')
    worker = TelegramWorker(gateway, BrokenWorkflow(), 1, monitor=monitor)
    worker.run(max_cycles=1)
    state = monitor.snapshot()
    assert state['errors_total'] == 1
    assert state['last_error_class'] == 'ValueError'
    assert state['consecutive_errors'] == 1
    assert worker.offset == 6


def test_build_worker_requires_all_live_credentials() -> None:
    settings = Settings(_env_file=None, database_url="postgresql://example")

    with pytest.raises(RuntimeError, match="Telegram token"):
        build_worker(settings)


def test_build_worker_wires_config_without_connecting_database(monkeypatch) -> None:
    from app.services.telegram_team import TelegramTeam
    monkeypatch.setattr(TelegramTeam, "active_chat_id", property(lambda self: self.default_chat_id))
    settings = Settings(
        database_url="postgresql+psycopg://quotation:quotation@localhost/test",
        telegram_bot_token="token",
        telegram_allowed_user_id=101,
        telegram_allowed_chat_id=202,
        telegram_poll_timeout_seconds=7,
        codex_enquiry_model="candidate-model",
        codex_enquiry_reasoning_effort="high",
    )

    worker = build_worker(settings)

    assert worker.timeout == 7
    assert worker.workflow.allowed_user_id == 101
    assert worker.workflow.allowed_chat_id == 202
    assert worker.workflow.enquiry_parser.model == "candidate-model"
    assert worker.workflow.enquiry_parser.reasoning_effort == "high"
    assert worker.workflow.gmail_reconnect is None
    assert worker.workflow.email_intake_enabled is False


def test_build_worker_wires_private_gmail_reconnection():
    from app.services.gmail_reconnect import GmailReconnect
    settings = Settings(_env_file=None, email_intake_enabled=True,
        database_url="postgresql+psycopg://quotation:quotation@localhost/test",
        telegram_bot_token="token", telegram_allowed_user_id=101, telegram_allowed_chat_id=202)
    worker = build_worker(settings)
    assert isinstance(worker.workflow.gmail_reconnect, GmailReconnect)
    assert worker.workflow.gmail_reconnect.gateway is worker.gateway
    assert worker.workflow.gmail_reconnect.config.telegram_allowed_user_id == 101


def test_polling_recovers_with_capped_backoff_and_resets_after_success():
    outcomes = iter([False, False, False, True, False, True])
    def respond(request):
        if not next(outcomes):
            raise httpx.ConnectError("offline", request=request)
        return httpx.Response(200, json={"ok": True, "result": [{"update_id": 9}]})
    sleeps = []
    workflow = RecordingWorkflow()
    worker = TelegramWorker(HttpTelegramGateway("secret", httpx.Client(
        transport=httpx.MockTransport(respond))), workflow, 1,
        sleep=sleeps.append, retry_seconds=2, max_backoff_seconds=4)
    worker.run(max_cycles=6)
    assert sleeps == [2, 4, 4, 2]
    assert worker.offset == 10
    assert len(workflow.seen) == 2


def test_telegram_rate_limit_honors_server_retry_delay():
    outcomes = iter([429, 200])
    def respond(request):
        status = next(outcomes)
        return httpx.Response(status, json={"ok": status == 200, "result": [],
            "parameters": {"retry_after": 90}, "description": "Too many requests"})
    sleeps = []
    worker = TelegramWorker(HttpTelegramGateway("secret", httpx.Client(
        transport=httpx.MockTransport(respond))), RecordingWorkflow(), 1,
        sleep=sleeps.append)
    worker.run(max_cycles=2)
    assert sleeps == [90]
