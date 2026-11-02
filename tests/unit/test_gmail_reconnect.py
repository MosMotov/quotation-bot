import base64
import hashlib
import json
import os
import subprocess
import threading
from contextlib import contextmanager
from types import SimpleNamespace
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx
import pytest

from app.services.gmail_reconnect import GmailReconnect


SCOPE = "https://www.googleapis.com/auth/gmail.readonly"
REDIRECT = "https://developers.google.com/oauthplayground"


class Gateway:
    def __init__(self):
        self.messages = []
        self.deleted = []

    def send_message(self, chat_id, text, buttons=None):
        self.messages.append((chat_id, text, buttons))

    def delete_message(self, chat_id, message_id):
        self.deleted.append((chat_id, message_id))


def message(text, user=101, chat=101, kind="private"):
    return {"message_id": 7, "text": text, "from": {"id": user},
            "chat": {"id": chat, "type": kind}}


@pytest.fixture
def setup(tmp_path, monkeypatch):
    monkeypatch.delenv("GMAIL_REFRESH_TOKEN", raising=False)
    config = SimpleNamespace(telegram_allowed_user_id=101, gmail_client_id="client-id",
        gmail_client_secret="CLIENT-SECRET", gmail_refresh_token=None,
        gmail_managed_token_file=str(tmp_path / "secrets" / "gmail-managed-token.json"),
        gmail_expected_email="owner@example.com")
    gateway = Gateway()
    calls = []

    def handler(request):
        calls.append(request)
        if request.url.path == "/token":
            fields = parse_qs(request.content.decode())
            if fields["grant_type"] == ["authorization_code"]:
                return httpx.Response(200, json={"access_token": "ACCESS-SECRET",
                    "refresh_token": "REFRESH-SECRET", "scope": SCOPE})
            return httpx.Response(200, json={"access_token": "REFRESHED-ACCESS"})
        assert request.url.path == "/gmail/v1/users/me/profile"
        return httpx.Response(200, json={"emailAddress": "owner@example.com"})

    service = GmailReconnect(config, gateway, httpx.Client(transport=httpx.MockTransport(handler)))
    return service, config, gateway, calls


def begin(service, gateway, command="/gmail_reconnect"):
    assert service.handle_message(message(command))
    return parse_qs(urlsplit(gateway.messages[-1][2][0][0][1]).query)


def callback(query, **params):
    return REDIRECT + "?" + urlencode({"code": "CODE-SECRET", "state": query["state"][0], **params})


def test_reconnect_generates_secret_free_pkce_link_and_validates_before_activation(setup):
    service, config, gateway, calls = setup
    query = begin(service, gateway)
    assert query["redirect_uri"] == [REDIRECT]
    assert query["scope"] == [SCOPE]
    assert query["access_type"] == ["offline"]
    assert query["prompt"] == ["consent select_account"]
    assert query["code_challenge_method"] == ["S256"]
    assert "CLIENT-SECRET" not in str(gateway.messages)
    session = json.loads(service.session_path.read_text())
    assert query["state"][0] not in service.session_path.read_text()
    assert session["state_hash"] == hashlib.sha256(query["state"][0].encode()).hexdigest()
    assert service.handle_message(message(callback(query)))
    assert gateway.deleted == [(101, 7)]
    stored = json.loads(service.token_path.read_text())
    assert stored["refresh_token"] == "REFRESH-SECRET"
    assert stored["email_address"] == "owner@example.com"
    fields = parse_qs(calls[0].content.decode())
    assert fields["redirect_uri"] == [REDIRECT]
    verifier = fields["code_verifier"][0]
    assert query["code_challenge"] == [base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")]
    assert len(calls) == 4
    assert not service.session_path.exists()
    assert "ยืนยัน" in gateway.messages[-1][1]
    assert not any(secret in str(gateway.messages) for secret in ("CODE-SECRET", "REFRESH-SECRET", "ACCESS-SECRET"))


@pytest.mark.parametrize("user,chat,kind", [(102, 102, "private"), (101, -100, "group"), (102, 101, "private")])
def test_owner_private_boundary_consumes_commands_and_callback_without_exchange(setup, user, chat, kind):
    service, config, gateway, calls = setup
    assert service.handle_message(message("/gmail_reconnect", user, chat, kind))
    assert not service.session_path.exists()
    assert service.handle_message(message(REDIRECT + "?code=CODE-SECRET&state=bad", user, chat, kind))
    assert not calls
    assert gateway.deleted == [(chat, 7)]
    assert "CODE-SECRET" not in str(gateway.messages)


@pytest.mark.parametrize("text", [
    "https://evil.example/oauthplayground?code=CODE-SECRET&state=bad",
    "https://developers.google.com.evil.example/oauthplayground?code=CODE-SECRET&state=bad",
    "https://developers.google.com/oauthplayground/?code=CODE-SECRET&state=bad",
    "http://developers.google.com/oauthplayground?code=CODE-SECRET&state=bad",
    REDIRECT + "?code=CODE-SECRET&state=bad&state=duplicate",
    "Here is " + REDIRECT + "?code=CODE-SECRET&state=bad",
    "code=CODE-SECRET&state=bad",
])
def test_malformed_oauth_text_is_consumed_without_persistence_or_exchange(setup, text):
    service, config, gateway, calls = setup
    begin(service, gateway)
    before = service.session_path.read_bytes()
    assert service.handle_message(message(text))
    assert not calls
    assert service.session_path.read_bytes() == before
    assert gateway.deleted == [(101, 7)]
    assert "CODE-SECRET" not in str(gateway.messages)


def test_callback_is_single_use_and_session_survives_service_restart(setup):
    service, config, gateway, calls = setup
    query = begin(service, gateway)
    restarted = GmailReconnect(config, gateway, service.client)
    assert restarted.handle_message(message(callback(query)))
    assert restarted.handle_message(message(callback(query)))
    assert len(calls) == 4


def test_expired_session_and_cancel_do_not_exchange(setup, monkeypatch):
    service, config, gateway, calls = setup
    query = begin(service, gateway)
    monkeypatch.setattr("app.services.gmail_reconnect.time.time", lambda: 9999999999)
    assert service.handle_message(message(callback(query)))
    assert not calls
    assert not service.session_path.exists()
    begin(service, gateway)
    assert service.handle_message(message("/gmail_cancel"))
    assert not service.session_path.exists()


@pytest.mark.parametrize("failure", ["mailbox", "refresh_missing", "scope", "refresh_invalid", "denied", "transport"])
def test_failed_validation_preserves_existing_credential_and_redacts_errors(setup, failure, caplog):
    service, config, gateway, calls = setup
    service.token_path.parent.mkdir()
    service.token_path.write_text(json.dumps({"refresh_token": "OLD", "email_address": "owner@example.com"}))
    old = service.token_path.read_bytes()
    query = begin(service, gateway)

    def handler(request):
        if failure == "transport":
            raise httpx.ConnectError("CODE-SECRET CLIENT-SECRET REFRESH-SECRET", request=request)
        if request.url.path.endswith("profile"):
            return httpx.Response(200, json={"emailAddress": "other@example.com" if failure == "mailbox" else "owner@example.com"})
        fields = parse_qs(request.content.decode())
        if failure == "refresh_invalid" and fields["grant_type"] == ["refresh_token"]:
            return httpx.Response(400, json={"error": "CODE-SECRET"})
        result = {"access_token": "ACCESS-SECRET", "scope": "openid" if failure == "scope" else SCOPE}
        if failure != "refresh_missing":
            result["refresh_token"] = "REFRESH-SECRET"
        return httpx.Response(200, json=result)

    service.client = httpx.Client(transport=httpx.MockTransport(handler))
    text = callback(query, error="access_denied") if failure == "denied" else callback(query)
    assert service.handle_message(message(text))
    assert service.token_path.read_bytes() == old
    assert not service.session_path.exists()
    assert not any(secret in str(gateway.messages) + caplog.text for secret in ("CODE-SECRET", "CLIENT-SECRET", "REFRESH-SECRET", "ACCESS-SECRET"))


def test_failed_atomic_activation_preserves_old_token(setup, monkeypatch):
    service, config, gateway, calls = setup
    query = begin(service, gateway)
    service.token_path.write_text(json.dumps({"refresh_token": "OLD", "email_address": "owner@example.com"}))
    old = service.token_path.read_bytes()
    original = __import__("os").replace

    def fail(source, destination):
        if str(destination) == str(service.token_path):
            raise OSError("REFRESH-SECRET")
        return original(source, destination)

    monkeypatch.setattr("app.services.gmail_reconnect.os.replace", fail)
    assert service.handle_message(message(callback(query)))
    assert service.token_path.read_bytes() == old
    assert "REFRESH-SECRET" not in str(gateway.messages)
    assert set(service.token_path.parent.iterdir()) == {service.token_path, service.lock_path}


def test_requires_explicit_mailbox_when_old_token_unusable_and_does_not_infer_me(setup):
    service, config, gateway, calls = setup
    config.gmail_expected_email = None
    config.gmail_user_id = "me"
    assert service.handle_message(message("/gmail_reconnect"))
    assert not service.session_path.exists()
    assert "expected" in gateway.messages[-1][1].lower()
    assert begin(service, gateway, "/gmail_reconnect owner@example.com")["login_hint"] == ["owner@example.com"]


def test_resolves_existing_mailbox_and_reuses_managed_pin(setup):
    service, config, gateway, calls = setup
    config.gmail_expected_email = None
    config.gmail_refresh_token = "OLD"
    begin(service, gateway)
    assert len(calls) == 2
    assert service.handle_message(message("/gmail_cancel"))
    service.token_path.write_text(json.dumps({"refresh_token": "NEW", "email_address": "owner@example.com"}))
    calls.clear()
    assert begin(service, gateway)["login_hint"] == ["owner@example.com"]
    assert calls == []


def test_process_override_is_reported_and_no_session_activated(setup, monkeypatch):
    service, config, gateway, calls = setup
    monkeypatch.setenv("GMAIL_REFRESH_TOKEN", "OVERRIDE-SECRET")
    assert service.handle_message(message("/gmail_reconnect"))
    assert not service.session_path.exists()
    assert "GMAIL_REFRESH_TOKEN" in gateway.messages[-1][1]
    assert "OVERRIDE-SECRET" not in str(gateway.messages)


def test_deletion_failure_warns_without_echo_and_unrelated_text_is_not_consumed(setup):
    service, config, gateway, calls = setup
    query = begin(service, gateway)

    def fail(*args):
        raise RuntimeError("CODE-SECRET")

    gateway.delete_message = fail
    assert service.handle_message(message(callback(query)))
    assert "ลบข้อความ" in str(gateway.messages)
    assert "CODE-SECRET" not in str(gateway.messages)
    assert service.handle_message(message("please quote 10 bolts")) is False


@pytest.mark.skipif(os.name != "nt", reason="Windows ACL protection")
def test_secret_storage_removes_preexisting_explicit_everyone_grants(setup):
    service, config, gateway, calls = setup
    service.token_path.parent.mkdir()
    subprocess.run(["icacls", str(service.token_path.parent), "/grant", "*S-1-1-0:(OI)(CI)R"],
        check=True, stdout=subprocess.DEVNULL, creationflags=subprocess.CREATE_NO_WINDOW)
    begin(service, gateway)
    result = subprocess.check_output(["icacls", str(service.token_path.parent)], text=True,
        creationflags=subprocess.CREATE_NO_WINDOW)
    assert "Everyone" not in result


def test_existing_inline_credentials_take_precedence_over_file_and_pin_cannot_change(setup, tmp_path):
    service, config, gateway, calls = setup
    secret = tmp_path / "client-secret"
    secret.write_text("WRONG-FILE-SECRET")
    config.gmail_client_secret_file = str(secret)
    query = begin(service, gateway)
    assert service.handle_message(message(callback(query)))
    assert parse_qs(calls[0].content.decode())["client_secret"] == ["CLIENT-SECRET"]
    assert service.handle_message(message("/gmail_reconnect other@example.com"))
    assert not service.session_path.exists()


def test_credentials_from_files_are_supported_without_exposing_contents(setup, tmp_path):
    service, config, gateway, calls = setup
    for name, value in (("gmail_client_id", "file-client"), ("gmail_client_secret", "FILE-SECRET")):
        path = tmp_path / name
        path.write_text(value + "\n")
        setattr(config, name, None)
        setattr(config, name + "_file", str(path))
    query = begin(service, gateway)
    assert query["client_id"] == ["file-client"]
    assert service.handle_message(message(callback(query)))
    assert parse_qs(calls[0].content.decode())["client_secret"] == ["FILE-SECRET"]
    assert "FILE-SECRET" not in str(gateway.messages)


def test_configured_mailbox_cannot_override_verified_current_mailbox(setup):
    service, config, gateway, calls = setup
    config.gmail_expected_email = "other@example.com"
    config.gmail_refresh_token = "OLD"
    assert service.handle_message(message("/gmail_reconnect"))
    assert not service.session_path.exists()
    assert not gateway.messages[-1][2]


def test_failed_session_removal_preserves_existing_credential(setup, monkeypatch):
    service, config, gateway, calls = setup
    query = begin(service, gateway)
    service.token_path.write_text(json.dumps({"refresh_token": "OLD", "email_address": "owner@example.com"}))
    old = service.token_path.read_bytes()
    from pathlib import Path
    original = Path.unlink

    def fail(path, *args, **kwargs):
        if path == service.session_path:
            raise OSError("cleanup failed")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", fail)
    assert service.handle_message(message(callback(query)))
    assert service.token_path.read_bytes() == old
    assert not calls
    assert "ไม่สำเร็จ" in gateway.messages[-1][1]


def test_command_prefixed_callback_is_deleted_and_cannot_cancel_session(setup):
    service, config, gateway, calls = setup
    query = begin(service, gateway)
    before = service.session_path.read_bytes()
    assert service.handle_message(message("/gmail_cancel " + callback(query)))
    assert gateway.deleted == [(101, 7)]
    assert service.session_path.read_bytes() == before


@pytest.mark.parametrize("text", [
    "https://shop.example/product?code=SKU123",
    "https://shop.example/product?state=new",
    "https://shop.example/product?error=abc",
    "quote this https://shop.example/product?code=SKU123",
])
def test_normal_product_query_parameters_are_not_oauth_callbacks(setup, text):
    service, config, gateway, calls = setup
    assert service.handle_message(message(text)) is False
    assert gateway.deleted == []


@pytest.mark.parametrize("text", ["refresh_token=SECRET", "access_token=SECRET", "error=access_denied&state=bad"])
def test_credential_assignments_and_denied_oauth_returns_are_consumed(setup, text):
    service, config, gateway, calls = setup
    assert service.handle_message(message(text))
    assert gateway.deleted == [(101, 7)]
    assert not calls


@pytest.mark.parametrize("location", ["reply_to_message", "quote", "external_reply", "nested_reply", "caption"])
@pytest.mark.parametrize("outer", ["please process this", "/gmail_reconnect", "/gmail_cancel"])
def test_quoted_oauth_content_is_consumed_without_exchange_or_session_mutation(setup, location, outer):
    service, config, gateway, calls = setup
    query = begin(service, gateway)
    before = service.session_path.read_bytes()
    incoming = message(outer)
    quoted = {"text": callback(query)}
    if location == "nested_reply":
        incoming["reply_to_message"] = {"reply_to_message": quoted}
    elif location == "caption":
        incoming["reply_to_message"] = {"caption": callback(query)}
    else:
        incoming[location] = quoted
    assert service.is_sensitive_message(incoming)
    assert service.handle_message(incoming)
    assert gateway.deleted == [(101, 7)]
    assert service.session_path.read_bytes() == before
    assert not calls
    assert "CODE-SECRET" not in str(gateway.messages)


@pytest.mark.parametrize("action", ["begin", "cancel"])
def test_session_read_and_consumption_are_serialized_with_other_instances(setup, monkeypatch, action):
    import app.services.gmail_reconnect as module

    service, config, gateway, calls = setup
    old_query = begin(service, gateway)
    second = GmailReconnect(config, gateway, service.client)
    original_read = module._read_json
    original_lock = module._session_lock
    new_queries = []
    read_reached = threading.Event()
    release_read = threading.Event()
    mutation_attempted = threading.Event()

    def paused_read(path):
        result = original_read(path)
        if path == service.session_path and threading.current_thread().name == "callback":
            read_reached.set()
            assert release_read.wait(5)
        return result

    @contextmanager
    def observed_lock(path):
        if threading.current_thread().name == "mutation":
            mutation_attempted.set()
        with original_lock(path):
            yield

    def mutate():
        if action == "begin":
            new_queries.append(begin(second, gateway))
        else:
            second.handle_message(message("/gmail_cancel"))

    monkeypatch.setattr(module, "_read_json", paused_read)
    monkeypatch.setattr(module, "_session_lock", observed_lock)
    completion = threading.Thread(target=lambda: service.handle_message(message(callback(old_query))), name="callback")
    mutation = threading.Thread(target=mutate, name="mutation")
    completion.start()
    assert read_reached.wait(5)
    mutation.start()
    assert mutation_attempted.wait(5)
    release_read.set()
    completion.join(5)
    mutation.join(5)
    assert not completion.is_alive() and not mutation.is_alive()
    assert service.token_path.exists()
    if action == "begin":
        current = json.loads(service.session_path.read_text())
        assert current["state_hash"] == hashlib.sha256(new_queries[0]["state"][0].encode()).hexdigest()
        assert second.handle_message(message(callback(new_queries[0])))
    else:
        assert not service.session_path.exists()
