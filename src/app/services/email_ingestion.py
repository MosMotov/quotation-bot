from __future__ import annotations

import hashlib
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.clock import Clock
from app.domain.enums import EmailStatus
from app.email.provider import ProviderEmail
from app.persistence.models import Email, EmailAttachment, WorkflowEvent
from app.services.jobs import DurableJobQueue


@dataclass(frozen=True)
class IngestionResult:
    email_id: int
    created: bool


class EmailIngestionService:
    def __init__(
        self,
        *,
        factory: sessionmaker[Session],
        clock: Clock,
        attachment_dir: Path,
        job_queue: DurableJobQueue,
    ) -> None:
        self.factory = factory
        self.clock = clock
        self.attachment_dir = attachment_dir
        self.job_queue = job_queue

    def existing_message_ids(self, message_ids):
        with self.factory() as session:
            return set(session.scalars(select(Email.provider_message_id).where(
                Email.provider == "GMAIL", Email.provider_message_id.in_(message_ids)
            )))

    def ingest(self, message: ProviderEmail) -> IngestionResult:
        with self.factory.begin() as session:
            existing = session.scalar(
                select(Email).where(
                    Email.provider == message.provider,
                    Email.provider_message_id == message.provider_message_id,
                )
            )
            if existing is not None:
                email_id = existing.id
                created = False
            else:
                row = Email(
                    provider=message.provider,
                    provider_message_id=message.provider_message_id,
                    provider_thread_id=message.provider_thread_id,
                    from_address=message.from_address,
                    to_addresses_json=list(message.to_addresses),
                    subject=message.subject,
                    body_text=message.body_text,
                    body_html=message.body_html,
                    received_at=message.received_at,
                    ingested_at=self.clock.now(),
                    status=EmailStatus.NEW,
                    raw_metadata_json=message.raw_metadata,
                )
                session.add(row)
                session.flush()
                email_id = row.id
                self._store_attachments(session, email_id, message)
                session.add(
                    WorkflowEvent(
                        entity_type="EMAIL",
                        entity_id=email_id,
                        event_type="EMAIL_INGESTED",
                        payload_json={"provider": message.provider},
                        actor_type="EMAIL_PROVIDER",
                        actor_id=message.provider,
                        created_at=self.clock.now(),
                    )
                )
                created = True
            self.job_queue.enqueue_in_session(
                session, "CLASSIFY_EMAIL", {"email_id": email_id},
                entity_type="EMAIL", entity_id=email_id,
                dedupe_key=f"EMAIL_CLASSIFY:{email_id}",
            )
        return IngestionResult(email_id=email_id, created=created)

    def _store_attachments(
        self, session: Session, email_id: int, message: ProviderEmail
    ) -> None:
        target_dir = self.attachment_dir / str(email_id)
        target_dir.mkdir(parents=True, exist_ok=True)
        for index, attachment in enumerate(message.attachments, start=1):
            safe_name = Path(attachment.filename).name or f"attachment-{index}"
            path = target_dir / f"{index:02d}-{safe_name}"
            path.write_bytes(attachment.content)
            session.add(
                EmailAttachment(
                    email_id=email_id,
                    filename=attachment.filename,
                    mime_type=attachment.mime_type,
                    stored_path=str(path.resolve()),
                    sha256=hashlib.sha256(attachment.content).hexdigest(),
                    size_bytes=len(attachment.content),
                    created_at=self.clock.now(),
                )
            )
