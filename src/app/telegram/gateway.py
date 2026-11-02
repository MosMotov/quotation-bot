from pathlib import Path
from typing import Protocol

ButtonRows = list[list[tuple[str, str]]]


class TelegramGateway(Protocol):
    def delete_message(self, chat_id: int, message_id: int) -> None: ...

    def download_file(self, file_id: str, *, max_bytes: int = 20 * 1024 * 1024) -> bytes: ...

    def get_updates(self, offset: int | None, timeout: int) -> list[dict]: ...

    def answer_callback(self, callback_id: str, text: str) -> None: ...

    def send_message(
        self, chat_id: int, text: str, buttons: ButtonRows | None = None
    ) -> str: ...

    def send_document(
        self, chat_id: int, path: Path, caption: str, buttons: ButtonRows | None = None
    ) -> str: ...

    def send_photo(
        self, chat_id: int, path: Path, caption: str, buttons: ButtonRows | None = None
    ) -> str: ...

    def edit_message(
        self, chat_id: int, message_id: int, text: str, *, is_caption: bool = False
    ) -> None: ...
