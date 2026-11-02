from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Protocol


@dataclass(frozen=True)
class ProviderAttachment:
    filename: str
    mime_type: str | None
    content: bytes


@dataclass(frozen=True)
class ProviderEmail:
    provider: str
    provider_message_id: str
    provider_thread_id: str | None
    from_address: str | None
    to_addresses: tuple[str, ...]
    subject: str | None
    body_text: str | None
    body_html: str | None
    received_at: datetime | None
    raw_metadata: dict
    attachments: tuple[ProviderAttachment, ...] = field(default_factory=tuple)


class EmailProvider(Protocol):
    def fetch_messages(self) -> list[ProviderEmail]: ...
