from datetime import UTC, datetime

import httpx

from app.email.gmail import GmailHttpProvider


def _response(request: httpx.Request) -> httpx.Response:
    if request.url.host == "oauth2.googleapis.com":
        return httpx.Response(
            200, json={"access_token": "access-1", "expires_in": 3600}
        )
    if request.url.path.endswith("/messages"):
        assert request.headers["Authorization"] == "Bearer access-1"
        return httpx.Response(
            200, json={"messages": [{"id": "m-1", "threadId": "t-1"}]}
        )
    if request.url.path.endswith("/messages/m-1"):
        return httpx.Response(
            200,
            json={
                "id": "m-1",
                "threadId": "t-1",
                "internalDate": "1760000000000",
                "labelIds": ["INBOX", "UNREAD"],
                "payload": {
                    "headers": [
                        {"name": "From", "value": "Buyer <buyer@example.com>"},
                        {"name": "To", "value": "sales@example.com, ops@example.com"},
                        {"name": "Subject", "value": "Laptop enquiry"},
                        {"name": "Message-ID", "value": "<mail@example.com>"},
                    ],
                    "mimeType": "multipart/mixed",
                    "parts": [
                        {"mimeType": "text/plain", "body": {"data": "SGVsbG8gdGV4dA"}},
                        {"mimeType": "text/html", "body": {"data": "PHA-SGVsbG88L3A-"}},
                        {
                            "filename": "spec.pdf",
                            "mimeType": "application/pdf",
                            "body": {"attachmentId": "a-1", "size": 4},
                        },
                    ],
                },
            },
        )
    if request.url.path.endswith("/attachments/a-1"):
        return httpx.Response(200, json={"data": "JVBERg"})
    raise AssertionError(str(request.url))


def test_gmail_provider_refreshes_oauth_and_decodes_mime_message() -> None:
    provider = GmailHttpProvider(
        client_id="client",
        client_secret="secret",
        refresh_token="refresh",
        user_id="me",
        query="is:unread",
        client=httpx.Client(transport=httpx.MockTransport(_response)),
    )

    messages = provider.fetch_messages()

    assert len(messages) == 1
    message = messages[0]
    assert message.provider_message_id == "m-1"
    assert message.provider_thread_id == "t-1"
    assert message.from_address == "buyer@example.com"
    assert message.to_addresses == ("sales@example.com", "ops@example.com")
    assert message.subject == "Laptop enquiry"
    assert message.body_text == "Hello text"
    assert message.body_html == "<p>Hello</p>"
    assert message.received_at == datetime.fromtimestamp(1760000000, UTC)
    assert message.attachments[0].filename == "spec.pdf"
    assert message.attachments[0].content == b"%PDF"
    assert message.raw_metadata["labelIds"] == ["INBOX", "UNREAD"]


def test_gmail_provider_creates_text_fallback_and_reads_inline_attachment() -> None:
    def response(request: httpx.Request) -> httpx.Response:
        if request.url.host == "oauth2.googleapis.com":
            return httpx.Response(200, json={"access_token": "access-2"})
        if request.url.path.endswith("/messages"):
            return httpx.Response(200, json={"messages": [{"id": "m-2"}]})
        return httpx.Response(
            200,
            json={
                "id": "m-2",
                "payload": {
                    "headers": [],
                    "mimeType": "multipart/mixed",
                    "parts": [
                        {
                            "mimeType": "text/html",
                            "body": {
                                "data": "PHA-TmVlZCA8Yj4xMDwvYj4gbGFwdG9wcyZuYnNwOzwvcD4"
                            },
                        },
                        {
                            "filename": "small.txt",
                            "mimeType": "text/plain",
                            "body": {"data": "U1BFQw"},
                        },
                    ],
                },
            },
        )

    provider = GmailHttpProvider(
        client_id="client",
        client_secret="secret",
        refresh_token="refresh",
        client=httpx.Client(transport=httpx.MockTransport(response)),
    )

    message = provider.fetch_messages()[0]

    assert message.body_text == "Need 10 laptops"
    assert message.attachments[0].filename == "small.txt"
    assert message.attachments[0].content == b"SPEC"


def test_gmail_skips_persisted_messages_and_follows_pagination():
    requests = []

    def response(request):
        requests.append(request)
        if request.url.host == "oauth2.googleapis.com":
            return httpx.Response(200, json={"access_token": "access-1"})
        if request.url.path.endswith("/messages"):
            if request.url.params.get("pageToken") == "page-2":
                return httpx.Response(200, json={"messages": [{"id": "m-1"}]})
            return httpx.Response(200, json={"messages": [{"id": "stored"}],
                                             "nextPageToken": "page-2"})
        return _response(request)

    provider = GmailHttpProvider(
        client_id="client", client_secret="secret", refresh_token="refresh",
        client=httpx.Client(transport=httpx.MockTransport(response)),
        existing_message_ids=lambda ids: {"stored"},
    )
    assert [m.provider_message_id for m in provider.fetch_messages()] == ["m-1"]
    assert not any(r.url.path.endswith("/messages/stored") for r in requests)
