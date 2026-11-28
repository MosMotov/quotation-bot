import json
import re
from math import isfinite
from pathlib import Path

import httpx

from app.telegram.gateway import ButtonRows


class TelegramAPIError(RuntimeError):
    def __init__(self, message, *, retry_after=0, status=None):
        super().__init__(message)
        self.retry_after = retry_after
        self.status = status


class HttpTelegramGateway:
    def __init__(self, token: str, client: httpx.Client | None = None) -> None:
        self._base_url = f"https://api.telegram.org/bot{token}"
        self._client = client or httpx.Client(timeout=45)

    def get_updates(self, offset: int | None, timeout: int) -> list[dict]:
        payload = {"timeout": timeout, "allowed_updates": ["callback_query", "message"]}
        if offset is not None:
            payload["offset"] = offset
        return self._call("getUpdates", payload)["result"]

    def answer_callback(self, callback_id: str, text: str) -> None:
        self._call(
            "answerCallbackQuery", {"callback_query_id": callback_id, "text": text}
        )

    def delete_message(self, chat_id: int, message_id: int) -> None:
        self._call("deleteMessage", {"chat_id": chat_id, "message_id": message_id})

    def download_file(self, file_id, *, max_bytes=20 * 1024 * 1024):
        try:
            data = self._call("getFile", {"file_id": file_id})["result"]
            path = data.get("file_path", "")
            if (not re.fullmatch(r"[A-Za-z0-9_./-]+", path) or path.startswith("/")
                    or any(part in {"", ".", ".."} for part in path.split("/"))):
                raise TelegramAPIError("Telegram returned an invalid file path")
            if data.get("file_size", 0) > max_bytes:
                raise ValueError("รองรับไฟล์ไม่เกิน 20 MB")
            url = self._base_url.replace("/bot", "/file/bot", 1) + "/" + path
            content = bytearray()
            with self._client.stream("GET", url, follow_redirects=False) as response:
                if response.status_code != 200:
                    raise TelegramAPIError("Telegram file download failed")
                for chunk in response.iter_bytes():
                    content.extend(chunk)
                    if len(content) > max_bytes:
                        raise ValueError("รองรับไฟล์ไม่เกิน 20 MB")
            return bytes(content)
        except httpx.HTTPError:
            # HTTP errors contain the bot-token URL.
            raise TelegramAPIError("Telegram file download interrupted") from None

    def send_message(
        self, chat_id: int, text: str, buttons: ButtonRows | None = None
    ) -> str:
        payload = {"chat_id": chat_id, "text": text, "link_preview_options": {"is_disabled": True}}
        if buttons:
            payload["reply_markup"] = self._markup(buttons)
        return str(self._call("sendMessage", payload)["result"]["message_id"])

    def send_document(
        self, chat_id: int, path: Path, caption: str, buttons: ButtonRows | None = None
    ) -> str:
        data: dict[str, object] = {"chat_id": chat_id, "caption": caption}
        if buttons:
            data["reply_markup"] = json.dumps(self._markup(buttons))
        with path.open("rb") as source:
            response = self._client.post(
                f"{self._base_url}/sendDocument",
                data=data,
                files={"document": (path.name, source, "application/pdf")},
            )
        return str(self._result(response)["result"]["message_id"])

    def send_photo(
        self, chat_id: int, path: Path, caption: str, buttons: ButtonRows | None = None
    ) -> str:
        data: dict[str, object] = {"chat_id": chat_id, "caption": caption}
        if buttons:
            data["reply_markup"] = json.dumps(self._markup(buttons))
        with path.open("rb") as source:
            response = self._client.post(
                f"{self._base_url}/sendPhoto",
                data=data,
                files={"photo": (path.name, source, "image/png")},
            )
        return str(self._result(response)["result"]["message_id"])

    def edit_message(
        self, chat_id: int, message_id: int, text: str, *, is_caption: bool = False
    ) -> None:
        method = "editMessageCaption" if is_caption else "editMessageText"
        field = "caption" if is_caption else "text"
        self._call(
            method,
            {
                "chat_id": chat_id,
                "message_id": message_id,
                field: text,
                "reply_markup": {"inline_keyboard": []},
            },
        )

    def _call(self, method: str, payload: dict) -> dict:
        try:
            response = self._client.post(f"{self._base_url}/{method}", json=payload)
        except httpx.HTTPError:
            raise TelegramAPIError("Telegram API connection interrupted") from None
        return self._result(response)

    @staticmethod
    def _result(response: httpx.Response) -> dict:
        try:
            payload = response.json()
        except ValueError as exc:
            raise TelegramAPIError("Telegram API request failed") from exc
        if not isinstance(payload, dict):
            raise TelegramAPIError("Telegram API returned an invalid response")
        if response.is_error or not payload.get("ok"):
            try:
                retry_after = float(payload.get("parameters", {}).get("retry_after", 0))
            except (TypeError, ValueError, AttributeError):
                retry_after = 0
            raise TelegramAPIError(
                str(payload.get("description", "Telegram API rejected request")),
                status=response.status_code,
                retry_after=retry_after if isfinite(retry_after) and retry_after > 0 else 0,
            )
        return payload

    @staticmethod
    def _markup(buttons: ButtonRows) -> dict:
        return {
            "inline_keyboard": [
                [{"text": label, "url" if data.startswith(("https://", "http://")) else "callback_data": data}
                 for label, data in row]
                for row in buttons
            ]
        }
