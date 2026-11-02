import json

import httpx
import pytest

from app.email.gmail import GmailHttpProvider


def test_managed_token_reloads_without_restarting_or_resetting_cursor(tmp_path):
    token_file = tmp_path / "managed.json"
    cursor_file = tmp_path / "cursor.json"
    token_file.write_text(json.dumps({"refresh_token": "managed-1", "email_address": "owner@example.com"}))
    refreshed = []

    def respond(request):
        if request.url.host == "oauth2.googleapis.com":
            from urllib.parse import parse_qs
            token = parse_qs(request.content.decode())["refresh_token"][0]
            refreshed.append(token)
            return httpx.Response(200, json={"access_token": token, "expires_in": 3600})
        return httpx.Response(200, json={})

    provider = GmailHttpProvider(client_id="client", client_secret="secret", refresh_token="legacy",
        managed_token_file=token_file, sync_state_path=cursor_file,
        client=httpx.Client(transport=httpx.MockTransport(respond)))
    provider._save_cursor("123")
    original_scope = provider._scope
    assert provider._token() == "managed-1"
    token_file.write_text(json.dumps({"refresh_token": "managed-2", "email_address": "owner@example.com"}))
    assert provider._token() == "managed-2"
    assert refreshed == ["managed-1", "managed-2"]
    assert provider._history_id == "123"
    assert provider._scope == original_scope
    restarted = GmailHttpProvider(client_id="client", client_secret="secret", refresh_token="legacy",
        managed_token_file=token_file, sync_state_path=cursor_file)
    assert restarted._history_id == "123"


def test_invalid_managed_token_is_rejected_without_exposing_secret(tmp_path):
    token_file = tmp_path / "managed.json"
    token_file.write_text("invalid private-refresh-value")
    with pytest.raises(RuntimeError, match="managed Gmail credential") as error:
        GmailHttpProvider(client_id="client", client_secret="secret", refresh_token="legacy",
            managed_token_file=token_file)
    assert "private-refresh-value" not in str(error.value)


def test_absent_managed_file_preserves_legacy_configuration(tmp_path):
    provider = GmailHttpProvider(client_id="client", client_secret="secret", refresh_token="legacy",
        managed_token_file=tmp_path / "absent.json")
    assert provider.refresh_token == "legacy"
