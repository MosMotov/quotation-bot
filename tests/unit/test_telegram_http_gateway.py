import json

import httpx
import pytest

from app.telegram.http_gateway import HttpTelegramGateway, TelegramAPIError


def test_private_oauth_messages_can_be_deleted_and_links_do_not_preview():
    requests = []
    def respond(request):
        requests.append(request)
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 9}})
    gateway = HttpTelegramGateway("secret", httpx.Client(transport=httpx.MockTransport(respond)))
    gateway.delete_message(101, 12)
    gateway.send_message(101, "Connect", [[("Google", "https://accounts.google.com/o/oauth2/v2/auth")]])
    assert requests[0].url.path.endswith("/deleteMessage")
    assert json.loads(requests[0].content) == {"chat_id": 101, "message_id": 12}
    assert json.loads(requests[1].content)["link_preview_options"] == {"is_disabled": True}


def test_http_gateway_sends_short_inline_callback_payloads() -> None:
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured.update(json.loads(request.content))
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 9}})

    gateway = HttpTelegramGateway(
        "secret", httpx.Client(transport=httpx.MockTransport(handler))
    )

    message_id = gateway.send_message(202, "Review", [[("Approve", "q:56:a")]])

    assert message_id == "9"
    assert captured["reply_markup"] == {
        "inline_keyboard": [[{"text": "Approve", "callback_data": "q:56:a"}]]
    }


def test_gateway_polls_answers_and_sends_document(tmp_path) -> None:
    requests = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path.endswith("getUpdates"):
            return httpx.Response(200, json={"ok": True, "result": [{"update_id": 8}]})
        if request.url.path.endswith("sendDocument"):
            return httpx.Response(200, json={"ok": True, "result": {"message_id": 12}})
        return httpx.Response(200, json={"ok": True, "result": True})

    gateway = HttpTelegramGateway(
        "secret", httpx.Client(transport=httpx.MockTransport(handler))
    )
    document = tmp_path / "quote.pdf"
    document.write_bytes(b"%PDF")

    assert gateway.get_updates(7, 30) == [{"update_id": 8}]
    gateway.answer_callback("cb-1", "Done")
    assert gateway.send_document(202, document, "Draft") == "12"
    assert [request.url.path.rsplit("/", 1)[-1] for request in requests] == [
        "getUpdates",
        "answerCallbackQuery",
        "sendDocument",
    ]
    assert json.loads(requests[0].content)["allowed_updates"] == ["callback_query", "message"]


def test_download_file_uses_getfile_and_bounded_stream():
    requests = []
    def handler(request):
        requests.append(request)
        if request.method == "POST":
            return httpx.Response(200, json={"ok": True, "result": {"file_path": "documents/stock.csv", "file_size": 5}})
        return httpx.Response(200, content=b"hello")
    gateway = HttpTelegramGateway("secret", httpx.Client(transport=httpx.MockTransport(handler)))
    assert gateway.download_file("file-1", max_bytes=5) == b"hello"
    assert json.loads(requests[0].content) == {"file_id": "file-1"}
    assert requests[1].url.path == "/file/botsecret/documents/stock.csv"
    with pytest.raises(ValueError):
        gateway.download_file("file-1", max_bytes=4)


@pytest.mark.parametrize("path", ["../secret", "/etc/passwd", "https://evil.example/a", "documents/../secret"])
def test_download_rejects_unsafe_file_paths(path):
    gateway = HttpTelegramGateway("secret", httpx.Client(transport=httpx.MockTransport(
        lambda req: httpx.Response(200, json={"ok": True, "result": {"file_path": path}}))))
    with pytest.raises(TelegramAPIError):
        gateway.download_file("file")


def test_download_transport_errors_hide_bot_token():
    def handler(request):
        raise httpx.ConnectError(str(request.url), request=request)
    gateway = HttpTelegramGateway("sensitive-token", httpx.Client(transport=httpx.MockTransport(handler)))
    with pytest.raises(TelegramAPIError) as error:
        gateway.download_file("file")
    assert "sensitive-token" not in str(error.value)


def test_download_size_is_enforced_without_reported_size_and_redirects_refused():
    def handler(request):
        if request.method == "POST":
            return httpx.Response(200, json={"ok": True, "result": {"file_path": "documents/file.csv"}})
        return httpx.Response(200, content=b"123456")
    gateway = HttpTelegramGateway("secret", httpx.Client(transport=httpx.MockTransport(handler)))
    with pytest.raises(ValueError):
        gateway.download_file("file", max_bytes=5)
    def redirect(request):
        if request.method == "POST":
            return httpx.Response(200, json={"ok": True, "result": {"file_path": "documents/file.csv"}})
        return httpx.Response(302, headers={"location": "https://evil.example"})
    gateway = HttpTelegramGateway("secret", httpx.Client(transport=httpx.MockTransport(redirect)))
    with pytest.raises(TelegramAPIError):
        gateway.download_file("file")


def test_http_gateway_sends_peak_document_as_url_button():
    captured = {}

    def handler(request):
        captured.update(json.loads(request.content))
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 10}})

    gateway = HttpTelegramGateway("secret", httpx.Client(transport=httpx.MockTransport(handler)))
    gateway.send_message(202, "Created", [[("Open PEAK", "https://doc.peakaccount.com/example")]])
    assert captured["reply_markup"] == {"inline_keyboard": [[{
        "text": "Open PEAK", "url": "https://doc.peakaccount.com/example",
    }]]}


def test_http_gateway_sends_photo_preview_with_approval_buttons(tmp_path) -> None:
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["path"] = request.url.path
        captured["content_type"] = request.headers["content-type"]
        captured["body"] = request.read()
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 21}})

    gateway = HttpTelegramGateway(
        "secret", httpx.Client(transport=httpx.MockTransport(handler))
    )
    preview = tmp_path / "quote-preview.png"
    preview.write_bytes(b"\x89PNG\r\n\x1a\npreview")

    message_id = gateway.send_photo(
        202,
        preview,
        "Draft quotation preview",
        [[("Approve", "q:56:a"), ("Reject", "q:56:r")]],
    )

    assert message_id == "21"
    assert captured["path"].endswith("sendPhoto")
    assert "multipart/form-data" in captured["content_type"]
    assert b'filename="quote-preview.png"' in captured["body"]
    assert b"photo" in captured["body"]
    assert b'"callback_data": "q:56:a"' in captured["body"]


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(500, text="down"),
        httpx.Response(200, json={"ok": False, "description": "rejected"}),
        httpx.Response(200, text="not json"),
    ],
)
def test_gateway_normalizes_transport_and_api_errors(response) -> None:
    gateway = HttpTelegramGateway(
        "secret",
        httpx.Client(transport=httpx.MockTransport(lambda request: response)),
    )

    with pytest.raises(TelegramAPIError):
        gateway.get_updates(None, 1)
