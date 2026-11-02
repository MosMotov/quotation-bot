from decimal import Decimal, InvalidOperation
from urllib.parse import urlsplit

import httpx
from sqlalchemy import func, select
from sqlalchemy.exc import SQLAlchemyError

from app.persistence.models import (
    Enquiry, ExternalDocument, Quotation, QuotationVersion, TelegramNotification, WorkflowEvent,
)
from app.services.jobs import DomainJobError, InfrastructureJobError
from app.telegram.http_gateway import TelegramAPIError


class QuotationCreatedNotification:
    def __init__(self, factory, clock, gateway, *, chat_id):
        self.factory, self.clock, self.gateway, self.chat_id = factory, clock, gateway, chat_id

    def __call__(self, payload):
        self.run_claimed(payload, lambda: None)

    def run_claimed(self, payload, check_active):
        chat_id = self.chat_id() if callable(self.chat_id) else self.chat_id
        try:
            document_id = int(payload["document_id"])
        except (KeyError, TypeError, ValueError) as exc:
            raise DomainJobError("document_id is required") from exc
        key = f"external-document:{document_id}:created"
        try:
            with self.factory.begin() as session:
                session.execute(select(func.pg_advisory_xact_lock(func.hashtextextended(key, 0))))
                if session.scalar(select(TelegramNotification.id).where(
                    TelegramNotification.dedupe_key == key, TelegramNotification.status == "SENT")):
                    return
                document = session.get(ExternalDocument, document_id)
                version = session.get(QuotationVersion, document.quotation_version_id) if document else None
                quote = session.get(Quotation, version.quotation_id) if version else None
                enquiry = session.get(Enquiry, quote.enquiry_id) if quote else None
                if not document or not version or not quote or not enquiry or not document.external_id:
                    raise DomainJobError("Saved external quotation is incomplete")
                returned = document.provider_response_json or {}
                saved_total = version.grand_total if version.grand_total is not None else version.line_total
                try:
                    total = Decimal(str(returned.get("netAmount")))
                except InvalidOperation:
                    total = saved_total
                if not total.is_finite():
                    total = saved_total
                if not total.is_finite():
                    raise DomainJobError("Saved quotation has an invalid total")
                label = "PEAK Mock" if document.provider == "PEAK_MOCK" else "PEAK"
                message = (f"✅ {label} สร้างใบเสนอราคาสำเร็จ\n"
                    f"Enquiry: {enquiry.history_id}\n"
                    f"ใบในระบบ: {quote.quote_number}:V{version.version_no}\n"
                    f"เลขใบ PEAK: {document.external_code or document.external_id}\n"
                    f"สถานะ: {document.external_status or 'Unknown'}\n"
                    f"ลูกค้า: {version.customer_name or enquiry.customer_name or enquiry.customer_email or '—'}\n"
                    f"ยอดรวม: {total:,.2f} {version.currency}")
                buttons = None
                link = document.document_link or ""
                try:
                    parsed = urlsplit(link)
                    valid_link = (parsed.scheme == "https" and parsed.hostname and not parsed.username
                                  and not parsed.password and not any(c.isspace() for c in link))
                except ValueError:
                    valid_link = False
                if valid_link:
                    buttons = [[("เปิดใบเสนอราคาใน PEAK", link)]]
                    message += "\nกดปุ่มด้านล่างเพื่อเปิดเอกสาร PEAK"
                else:
                    message += "\nPEAK ยังไม่มีลิงก์เอกสารที่เปิดได้ ตรวจเลขใบจากหน้า History ได้"
                check_active()
                message_id = self.gateway.send_message(chat_id, message, buttons)
                now = self.clock.now()
                session.add(TelegramNotification(dedupe_key=key, chat_id=chat_id,
                    message_kind="EXTERNAL_QUOTE_CREATED", entity_type="EXTERNAL_DOCUMENT",
                    entity_id=document.id, telegram_message_id=message_id, status="SENT",
                    created_at=now, sent_at=now))
                session.add(WorkflowEvent(entity_type="QUOTATION_VERSION", entity_id=version.id,
                    event_type="PEAK_CREATION_NOTIFIED", payload_json={"document_id": document.id},
                    actor_type="SYSTEM", created_at=now))
        except (httpx.HTTPError, TelegramAPIError, SQLAlchemyError) as exc:
            raise InfrastructureJobError("PEAK quotation is saved; Telegram delivery needs retry") from exc
