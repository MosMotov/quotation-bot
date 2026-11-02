from pathlib import Path

from app.telegram.gateway import ButtonRows


class FakeTelegramGateway:
    def __init__(self) -> None:
        self.updates: list[dict] = []
        self.messages: list[tuple[int, str, ButtonRows | None]] = []
        self.documents: list[tuple[int, Path, str, ButtonRows | None]] = []
        self.photos: list[tuple[int, Path, str, ButtonRows | None]] = []
        self.edits: list[tuple[int, int, str, bool]] = []
        self.answers: list[tuple[str, str]] = []
        self.files = {}
        self.deleted_messages = []

    def delete_message(self, chat_id, message_id):
        self.deleted_messages.append((chat_id, message_id))

    def download_file(self, file_id, *, max_bytes=20 * 1024 * 1024):
        content = self.files[file_id]
        if len(content) > max_bytes:
            raise ValueError("รองรับไฟล์ไม่เกิน 20 MB")
        return content

    def get_updates(self, offset: int | None, timeout: int) -> list[dict]:
        return [
            row for row in self.updates if offset is None or row["update_id"] >= offset
        ]

    def answer_callback(self, callback_id: str, text: str) -> None:
        self.answers.append((callback_id, text))

    def send_message(
        self, chat_id: int, text: str, buttons: ButtonRows | None = None
    ) -> str:
        self.messages.append((chat_id, text, buttons))
        return str(len(self.messages))

    def send_document(
        self, chat_id: int, path: Path, caption: str, buttons: ButtonRows | None = None
    ) -> str:
        self.documents.append((chat_id, path, caption, buttons))
        return str(len(self.documents))

    def send_photo(
        self, chat_id: int, path: Path, caption: str, buttons: ButtonRows | None = None
    ) -> str:
        self.photos.append((chat_id, path, caption, buttons))
        return str(len(self.photos))

    def edit_message(
        self, chat_id: int, message_id: int, text: str, *, is_caption: bool = False
    ) -> None:
        self.edits.append((chat_id, message_id, text, is_caption))
