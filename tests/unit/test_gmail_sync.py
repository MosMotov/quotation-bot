import json

import httpx
import pytest

from app.email.gmail import GmailHttpProvider
from app.email.worker import EmailPollingWorker


class Mailbox:
    def __init__(self):
        self.requests = []
        self.cursor = "100"
        self.initial = ["old"]
        self.history_pages = [{"historyId": "101"}]
        self.messages = {
            "old": self.message("old"), "new": self.message("new"),
            "outside": self.message("outside", labels=["SENT"]),
            "before": self.message("before", timestamp="999000"),
        }

    @staticmethod
    def message(message_id, labels=None, timestamp="2000000"):
        return {"id": message_id, "internalDate": timestamp, "labelIds": labels or ["INBOX"],
            "payload": {"mimeType": "text/plain", "body": {"data": "SGVsbG8"},
                        "headers": [{"name": "Message-ID", "value": f"<{message_id}@example.com>"}]}}

    def respond(self, request):
        self.requests.append(request)
        path = request.url.path
        if request.url.host == "oauth2.googleapis.com":
            return httpx.Response(200, json={"access_token": "test"})
        if path.endswith("/profile"):
            return httpx.Response(200, json={"historyId": self.cursor})
        if path.endswith("/history"):
            page = self.history_pages[int(request.url.params.get("pageToken", "0"))]
            if isinstance(page, int):
                return httpx.Response(page, json={"error": {"message": "history expired"}})
            return httpx.Response(200, json=page)
        if path.endswith("/messages"):
            return httpx.Response(200, json={"messages": [{"id": x} for x in self.initial]})
        message_id = path.rsplit("/", 1)[-1]
        return httpx.Response(200, json=self.messages[message_id])

    def provider(self, path, known=None, query="in:inbox after:1000"):
        return GmailHttpProvider(client_id="client", client_secret="secret", refresh_token="refresh",
            query=query, sync_state_path=path, existing_message_ids=known,
            client=httpx.Client(transport=httpx.MockTransport(self.respond)))


def added(*ids):
    return {"messagesAdded": [{"message": {"id": x}} for x in ids]}


def test_incremental_sync_survives_restart_and_avoids_listing_known_mail(tmp_path):
    mailbox = Mailbox()
    path = tmp_path / "sync.json"
    provider = mailbox.provider(path)
    assert [m.provider_message_id for m in provider.fetch_messages()] == ["old"]
    assert json.loads(path.read_text())["history_id"] == "100"
    mailbox.requests.clear()
    provider = mailbox.provider(path, known=lambda ids: {"old"})
    mailbox.history_pages = [{"historyId": "105", "history": [added("old", "new", "new")]}]
    assert [m.provider_message_id for m in provider.fetch_messages()] == ["new"]
    assert not any(r.url.path.endswith("/messages") for r in mailbox.requests)
    assert json.loads(path.read_text())["history_id"] == "105"
    mailbox.requests.clear()
    mailbox.history_pages = [{"historyId": "106"}]
    assert provider.fetch_messages() == []
    assert [r.url.path for r in mailbox.requests] == ["/gmail/v1/users/me/history"]


def test_history_pagination_preserves_demo_filter_and_inbox_label_events(tmp_path):
    mailbox = Mailbox()
    provider = mailbox.provider(tmp_path / "sync.json")
    provider.fetch_messages()
    mailbox.history_pages = [
        {"historyId": "110", "nextPageToken": "1", "history": [added("outside", "before")]},
        {"historyId": "110", "history": [{"labelsAdded": [
            {"message": {"id": "new"}, "labelIds": ["INBOX"]}]}]},
    ]
    assert [m.provider_message_id for m in provider.fetch_messages()] == ["new"]


def test_cursor_does_not_advance_when_ingestion_fails(tmp_path):
    mailbox = Mailbox()
    path = tmp_path / "sync.json"
    provider = mailbox.provider(path)
    provider.fetch_messages()
    mailbox.history_pages = [{"historyId": "110", "history": [added("new")]}]
    class Ingestion:
        def ingest(self, message):
            raise RuntimeError("transaction failed")
    worker = EmailPollingWorker(provider, Ingestion(), poll_interval_seconds=5)
    with pytest.raises(RuntimeError, match="transaction failed"):
        worker.poll_once()
    assert json.loads(path.read_text())["history_id"] == "100"
    assert [m.provider_message_id for m in mailbox.provider(path).fetch_messages()] == ["new"]


def test_expired_history_resyncs_but_transient_failure_does_not(tmp_path):
    mailbox = Mailbox()
    path = tmp_path / "sync.json"
    provider = mailbox.provider(path)
    provider.fetch_messages()
    mailbox.history_pages = [503]
    mailbox.requests.clear()
    with pytest.raises(httpx.HTTPStatusError):
        provider.fetch_messages()
    assert not any(r.url.path.endswith("/messages") for r in mailbox.requests)
    assert json.loads(path.read_text())["history_id"] == "100"
    mailbox.cursor = "200"
    mailbox.history_pages = [404]
    mailbox.initial = ["new"]
    assert [m.provider_message_id for m in provider.fetch_messages()] == ["new"]
    assert json.loads(path.read_text())["history_id"] == "200"


def test_query_change_bootstraps_again(tmp_path):
    mailbox = Mailbox()
    path = tmp_path / "sync.json"
    mailbox.provider(path).fetch_messages()
    mailbox.requests.clear()
    mailbox.provider(path, query="in:inbox after:1500").fetch_messages()
    assert any(r.url.path.endswith("/profile") for r in mailbox.requests)
    assert any(r.url.params.get("q") == "in:inbox after:1500" for r in mailbox.requests)


def test_failed_second_history_page_keeps_checkpoint_for_replay(tmp_path):
    mailbox = Mailbox()
    path = tmp_path / "sync.json"
    provider = mailbox.provider(path)
    provider.fetch_messages()
    mailbox.history_pages = [
        {"historyId": "120", "nextPageToken": "1", "history": [added("new")]}, 503]
    stream = provider.iter_messages()
    assert next(stream).provider_message_id == "new"
    with pytest.raises(httpx.HTTPStatusError):
        next(stream)
    assert json.loads(path.read_text())["history_id"] == "100"


def test_failed_bootstrap_does_not_write_cursor(tmp_path):
    mailbox = Mailbox()
    path = tmp_path / "sync.json"
    stream = mailbox.provider(path).iter_messages()
    assert next(stream).provider_message_id == "old"
    stream.close()
    assert not path.exists()


def test_corrupt_state_and_account_change_resync_with_original_query(tmp_path):
    mailbox = Mailbox()
    path = tmp_path / "sync.json"
    path.write_text("invalid json")
    assert [m.provider_message_id for m in mailbox.provider(path).fetch_messages()] == ["old"]
    mailbox.requests.clear()
    state = json.loads(path.read_text())
    state["scope"] = "other-account"
    path.write_text(json.dumps(state))
    mailbox.provider(path).fetch_messages()
    assert any(r.url.path.endswith("/profile") for r in mailbox.requests)


def test_arbitrary_filter_is_evaluated_by_gmail_for_changed_messages(tmp_path):
    mailbox = Mailbox()
    path = tmp_path / "sync.json"
    provider = mailbox.provider(path, query="is:unread from:buyer@example.com")
    provider.fetch_messages()
    mailbox.history_pages = [{"historyId": "110", "history": [added("new", "outside")]}]
    original_response = mailbox.respond
    def respond(request):
        query = request.url.params.get("q", "")
        if request.url.path.endswith("/messages") and "rfc822msgid:" in query:
            mailbox.requests.append(request)
            assert query in {"(is:unread from:buyer@example.com) rfc822msgid:new@example.com",
                             "(is:unread from:buyer@example.com) rfc822msgid:outside@example.com"}
            return httpx.Response(200, json={"messages": [{"id": "new"}]} if "new@" in query else {})
        return original_response(request)
    provider.client = httpx.Client(transport=httpx.MockTransport(respond))
    assert [m.provider_message_id for m in provider.fetch_messages()] == ["new"]


def test_failed_cursor_write_replays_instead_of_skipping_mail(tmp_path, monkeypatch):
    mailbox = Mailbox()
    path = tmp_path / "sync.json"
    provider = mailbox.provider(path)
    provider.fetch_messages()
    mailbox.history_pages = [{"historyId": "110", "history": [added("new")]}]
    with monkeypatch.context() as patch:
        patch.setattr("app.email.gmail.os.replace", lambda *args: (_ for _ in ()).throw(OSError("disk full")))
        with pytest.raises(OSError, match="disk full"):
            provider.fetch_messages()
    assert json.loads(path.read_text())["history_id"] == "100"
    assert [m.provider_message_id for m in provider.fetch_messages()] == ["new"]


def test_missing_attachment_does_not_skip_message_or_advance_cursor(tmp_path):
    mailbox = Mailbox()
    path = tmp_path / "sync.json"
    provider = mailbox.provider(path)
    provider.fetch_messages()
    mailbox.history_pages = [{"historyId": "110", "history": [added("new")]}]
    mailbox.messages["new"]["payload"] = {"filename": "spec.pdf", "mimeType": "application/pdf",
                                          "body": {"attachmentId": "missing"}}
    original = mailbox.respond
    def respond(request):
        if "/attachments/" in request.url.path:
            return httpx.Response(404, json={"error": {"message": "attachment unavailable"}})
        return original(request)
    provider.client = httpx.Client(transport=httpx.MockTransport(respond))
    with pytest.raises(httpx.HTTPStatusError):
        provider.fetch_messages()
    assert json.loads(path.read_text())["history_id"] == "100"
