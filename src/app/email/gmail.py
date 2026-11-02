from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import re
import tempfile
import time
from datetime import UTC, datetime
from email.utils import getaddresses, parseaddr
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

import httpx

from app.email.provider import ProviderAttachment, ProviderEmail

logger = logging.getLogger(__name__)


class _ExpiredHistory(RuntimeError):
    pass


def _decode(value: str | None) -> bytes:
    if not value:
        return b""
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


class _TextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.parts: list[str] = []

    def handle_data(self, data: str) -> None:
        self.parts.append(data)

    def text(self) -> str:
        return " ".join("".join(self.parts).split())


class GmailHttpProvider:
    """Small Gmail REST adapter using an OAuth refresh token."""

    def __init__(
        self,
        *,
        client_id: str,
        client_secret: str,
        refresh_token: str,
        user_id: str = "me",
        query: str = "in:inbox",
        max_results: int = 25,
        client: httpx.Client | None = None,
        existing_message_ids=None,
        sync_state_path: Path | str | None = None,
        managed_token_file: Path | str | None = None,
    ) -> None:
        self.client_id = client_id
        self.client_secret = client_secret
        self.refresh_token = refresh_token
        self.user_id = user_id
        self.query = query
        self.max_results = max_results
        self.client = client or httpx.Client(timeout=30)
        self._access_token: str | None = None
        self._token_expires_at = 0.0
        self.managed_token_file = Path(managed_token_file) if managed_token_file else None
        self._managed_email = None
        self._reload_managed_token()
        self.existing_message_ids = existing_message_ids or (lambda ids: set())
        self.sync_state_path = Path(sync_state_path) if sync_state_path else None
        self._scope = hashlib.sha256(json.dumps(
            [client_id, refresh_token or self._managed_email, user_id, query]).encode()).hexdigest()
        self._history_id = self._load_cursor()
        if self.sync_state_path:
            logger.info("Gmail sync starts in %s mode", "incremental" if self._history_id else "bootstrap")

    def fetch_messages(self) -> list[ProviderEmail]:
        return list(self.iter_messages())

    def iter_messages(self):
        if self.sync_state_path is None:
            yield from self._iter_full_sync()
            return
        if self._history_id:
            try:
                yield from self._iter_history()
                return
            except _ExpiredHistory:
                logger.info("Gmail history expired; rebuilding sync with the configured query")
        # Capture the baseline before listing so concurrent arrivals appear in next history poll.
        baseline = str(self._request("GET", f"/gmail/v1/users/{self.user_id}/profile")
                       .json()["historyId"])
        yield from self._iter_full_sync()
        self._save_cursor(baseline)

    def _iter_full_sync(self):
        params = {"q": self.query, "maxResults": self.max_results}
        seen = set()
        while True:
            page = self._request(
                "GET", f"/gmail/v1/users/{self.user_id}/messages", params=params
            ).json()
            ids = list(dict.fromkeys(str(row["id"]) for row in page.get("messages", [])))
            known = self.existing_message_ids(ids)
            for message_id in ids:
                if message_id not in known and message_id not in seen:
                    message = self._fetch_if_present(message_id)
                    if message is not None:
                        yield message
                seen.add(message_id)
            token = page.get("nextPageToken")
            if not token:
                return
            params["pageToken"] = token

    def _iter_history(self):
        params = {"startHistoryId": self._history_id, "maxResults": 500}
        seen = set()
        while True:
            try:
                page = self._request("GET", f"/gmail/v1/users/{self.user_id}/history",
                                     params=params).json()
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code == 404:
                    raise _ExpiredHistory from None
                raise
            ids = list(dict.fromkeys(str(change["message"]["id"])
                for record in page.get("history", [])
                for field in ("messagesAdded", "labelsAdded", "labelsRemoved")
                for change in record.get(field, [])))
            known = self.existing_message_ids(ids)
            for message_id in ids:
                if message_id in known or message_id in seen:
                    continue
                seen.add(message_id)
                try:
                    metadata = self._request("GET",
                        f"/gmail/v1/users/{self.user_id}/messages/{message_id}",
                        params={"format": "metadata", "metadataHeaders": "Message-ID"}).json()
                except httpx.HTTPStatusError as exc:
                    if exc.response.status_code == 404:
                        continue
                    raise
                if self._matches_query(metadata):
                    message = self._fetch_if_present(message_id)
                    if message is not None:
                        yield message
            token = page.get("nextPageToken")
            if not token:
                # Resuming after each yield means ingestion succeeded before this checkpoint.
                self._save_cursor(str(page["historyId"]))
                return
            params["pageToken"] = token

    def _matches_query(self, metadata):
        simple = re.fullmatch(r"\s*in:inbox(?:\s+after:(\d+))?\s*", self.query)
        if simple:
            return ("INBOX" in metadata.get("labelIds", []) and
                    (not simple[1] or int(metadata.get("internalDate", "0")) > int(simple[1]) * 1000))
        headers = {str(h["name"]).lower(): str(h["value"])
                   for h in metadata.get("payload", {}).get("headers", [])}
        message_id = headers.get("message-id", "").strip("<>")
        # Let Gmail evaluate arbitrary query syntax rather than reproducing its semantics.
        query = f"({self.query}) rfc822msgid:{message_id}" if message_id else self.query
        params = {"q": query, "maxResults": 500}
        while True:
            page = self._request("GET", f"/gmail/v1/users/{self.user_id}/messages",
                                 params=params).json()
            if any(str(row["id"]) == str(metadata["id"]) for row in page.get("messages", [])):
                return True
            token = page.get("nextPageToken")
            if not token:
                return False
            params["pageToken"] = token

    def _fetch_if_present(self, message_id):
        try:
            return self._fetch_message(message_id)
        except httpx.HTTPStatusError as exc:
            if (exc.response.status_code == 404 and exc.request.url.path ==
                    f"/gmail/v1/users/{self.user_id}/messages/{message_id}"):
                return None
            raise

    def _load_cursor(self):
        if self.sync_state_path is None or not self.sync_state_path.exists():
            return None
        try:
            state = json.loads(self.sync_state_path.read_text(encoding="utf-8"))
            cursor = state.get("history_id")
            if state.get("scope") == self._scope and isinstance(cursor, str) and cursor.isdigit():
                return cursor
        except (ValueError, AttributeError):
            logger.warning("Invalid Gmail sync state; rebuilding from the configured query")
        return None

    def _save_cursor(self, history_id):
        if not history_id.isdigit():
            raise ValueError("Gmail returned an invalid history ID")
        if history_id == self._history_id:
            return
        path = self.sync_state_path
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, temporary = tempfile.mkstemp(prefix=path.name + ".", dir=path.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as target:
                json.dump({"scope": self._scope, "history_id": history_id}, target)
                target.flush()
                os.fsync(target.fileno())
            os.replace(temporary, path)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)
        self._history_id = history_id
        logger.info("Gmail sync checkpoint saved")

    def _fetch_message(self, message_id: str) -> ProviderEmail:
        payload = self._request(
            "GET",
            f"/gmail/v1/users/{self.user_id}/messages/{message_id}",
            params={"format": "full"},
        ).json()
        headers = {
            str(row.get("name", "")).lower(): str(row.get("value", ""))
            for row in payload.get("payload", {}).get("headers", [])
        }
        texts: dict[str, list[str]] = {"text/plain": [], "text/html": []}
        attachments: list[ProviderAttachment] = []
        self._walk_parts(message_id, payload.get("payload", {}), texts, attachments)
        body_html = "\n".join(texts["text/html"]) or None
        body_text = "\n".join(texts["text/plain"]) or None
        if body_text is None and body_html:
            extractor = _TextExtractor()
            extractor.feed(body_html)
            body_text = extractor.text() or None
        timestamp = payload.get("internalDate")
        received_at = (
            datetime.fromtimestamp(int(timestamp) / 1000, UTC) if timestamp else None
        )
        return ProviderEmail(
            provider="GMAIL",
            provider_message_id=str(payload["id"]),
            provider_thread_id=payload.get("threadId"),
            from_address=parseaddr(headers.get("from", ""))[1] or None,
            to_addresses=tuple(
                address
                for _, address in getaddresses([headers.get("to", "")])
                if address
            ),
            subject=headers.get("subject") or None,
            body_text=body_text,
            body_html=body_html,
            received_at=received_at,
            raw_metadata={
                "historyId": payload.get("historyId"),
                "labelIds": payload.get("labelIds", []),
                "sizeEstimate": payload.get("sizeEstimate"),
                "headers": headers,
            },
            attachments=tuple(attachments),
        )

    def _walk_parts(
        self,
        message_id: str,
        part: dict[str, Any],
        texts: dict[str, list[str]],
        attachments: list[ProviderAttachment],
    ) -> None:
        body = part.get("body", {})
        filename = str(part.get("filename") or "")
        mime_type = str(part.get("mimeType") or "application/octet-stream")
        attachment_id = body.get("attachmentId")
        if filename or mime_type.startswith("image/"):
            filename = filename or f"inline-image-{len(attachments) + 1}"
            content = _decode(body.get("data"))
            if attachment_id:
                content = _decode(
                    self._request(
                        "GET",
                        f"/gmail/v1/users/{self.user_id}/messages/{message_id}/attachments/{attachment_id}",
                    )
                    .json()
                    .get("data")
                )
            attachments.append(ProviderAttachment(filename, mime_type, content))
        elif mime_type in texts and body.get("data"):
            texts[mime_type].append(
                _decode(body["data"]).decode("utf-8", errors="replace")
            )
        for child in part.get("parts", []):
            self._walk_parts(message_id, child, texts, attachments)

    def _request(self, method: str, path: str, **kwargs) -> httpx.Response:
        token = self._token()
        response = self.client.request(
            method,
            f"https://gmail.googleapis.com{path}",
            headers={"Authorization": f"Bearer {token}"},
            **kwargs,
        )
        response.raise_for_status()
        return response

    def _reload_managed_token(self):
        if not self.managed_token_file or not self.managed_token_file.exists():
            return
        try:
            data = json.loads(self.managed_token_file.read_text(encoding="utf-8"))
            token, email = data["refresh_token"], data["email_address"]
            if not isinstance(token, str) or not token.strip() or not isinstance(email, str) or "@" not in email:
                raise ValueError()
            if self._managed_email and self._managed_email.casefold() != email.casefold():
                raise ValueError()
        except (OSError, ValueError, KeyError, TypeError):
            raise RuntimeError("Unable to load managed Gmail credential") from None
        if token != self.refresh_token:
            self.refresh_token = token
            self._access_token = None
            self._token_expires_at = 0.0
        self._managed_email = email

    def _token(self) -> str:
        self._reload_managed_token()
        if self._access_token and time.monotonic() < self._token_expires_at:
            return self._access_token
        response = self.client.post(
            "https://oauth2.googleapis.com/token",
            data={
                "client_id": self.client_id,
                "client_secret": self.client_secret,
                "refresh_token": self.refresh_token,
                "grant_type": "refresh_token",
            },
        )
        response.raise_for_status()
        body = response.json()
        self._access_token = str(body["access_token"])
        self._token_expires_at = time.monotonic() + max(
            int(body.get("expires_in", 3600)) - 60, 1
        )
        return self._access_token
