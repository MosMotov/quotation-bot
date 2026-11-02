from __future__ import annotations

import logging
from contextvars import ContextVar
from html.parser import HTMLParser
from pathlib import Path
from typing import TYPE_CHECKING

from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from app.clock import Clock
from app.domain.enums import EmailStatus, EnquiryStatus
from app.parsers.fixture_enquiries import FixtureEnquiryParser
from app.parsers.protocol import EnquiryParser
from app.persistence.models import (
    Comparison,
    Email,
    Enquiry,
    EnquiryItem,
    Quotation,
    QuotationVersion,
    TelegramNotification,
    TelegramUpdateReceipt,
    WorkflowEvent,
)
from app.services.decisions import EnquiryDecisionService
from app.services.documents import PdfExporter, QuotationDocumentService
from app.services.enquiry_report import EnquiryReportService, compact, message_parts, offer_certainty, offer_evidence_lines, price_lines
from app.services.email_images import email_image_attachments
from app.services.quotations import QuotationService
from app.telegram.callbacks import CallbackAction, parse_callback
from app.telegram.gateway import TelegramGateway


class _EmailTextExtractor(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts = []
        self.ignored_depth = 0

    def handle_starttag(self, tag, attrs):
        if tag in {"script", "style"}:
            self.ignored_depth += 1

    def handle_endtag(self, tag):
        if tag in {"script", "style"} and self.ignored_depth:
            self.ignored_depth -= 1

    def handle_data(self, data):
        if not self.ignored_depth:
            self.parts.append(data)


logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    from app.services.jobs import DurableJobQueue


class TelegramWorkflowService:
    def __init__(
        self,
        *,
        factory: sessionmaker[Session],
        clock: Clock,
        gateway: TelegramGateway,
        allowed_user_id: int,
        allowed_chat_id: int,
        template_path: Path,
        output_dir: Path,
        app_base_url: str,
        job_queue: DurableJobQueue | None = None,
        enquiry_parser: EnquiryParser | None = None,
        pdf_exporter: PdfExporter | None = None,
        supplier_search=None,
        customer_lookup=None,
        team=None,
        gmail_reconnect=None,
    ) -> None:
        self.factory = factory
        self.clock = clock
        self.gateway = gateway
        self.allowed_user_id = allowed_user_id
        from app.services.telegram_team import TelegramTeam
        self.team = team or TelegramTeam(factory, clock, allowed_user_id, allowed_chat_id)
        self._actor = ContextVar(f"telegram_actor_{id(self)}", default=None)
        self._delivery_scope = ContextVar(f"telegram_delivery_{id(self)}", default=None)
        self.gmail_reconnect = gmail_reconnect
        self.template_path = template_path
        self.output_dir = output_dir
        self.app_base_url = app_base_url.rstrip("/")
        self.job_queue = job_queue
        self.enquiry_parser = enquiry_parser or FixtureEnquiryParser()
        self.pdf_exporter = pdf_exporter
        self.supplier_search = supplier_search
        self.customer_lookup = customer_lookup
        from app.services.telegram_supplier_imports import TelegramSupplierImports
        self.supplier_uploads = TelegramSupplierImports(self)
        from app.services.telegram_text_requests import TelegramTextRequests
        self.text_requests = TelegramTextRequests(self)

    def notify_email(self, email_id: int) -> str | None:
        with self.factory.begin() as session:
            email = session.get(Email, email_id)
            if email is None:
                raise ValueError("email not found")
            if email.status == EmailStatus.NEW:
                email.status = EmailStatus.WAITING_ENQUIRY_CLASSIFICATION
            body = " ".join((email.body_text or "").split())
            if not body and email.body_html:
                parser = _EmailTextExtractor()
                parser.feed(email.body_html)
                body = " ".join(" ".join(parser.parts).split())
            if len(body) > 700:
                body = body[:697].rstrip() + "…"
            text = (
                f"📩 New email #{email.id}\nFrom: {email.from_address or 'Unknown'}\n"
                f"Subject: {email.subject or '(no subject)'}\n"
                f"Codex classification: {email.enquiry_classification or 'Pending'}\n"
                f"Reason: {email.classification_reason or 'Needs human review'}\n\n"
                f"Message:\n{body or '(No text content)'}"
            )
        return self._send_once(
            f"email:{email_id}:classification",
            "EMAIL_CLASSIFICATION",
            "EMAIL",
            email_id,
            text,
            [[("Enquiry", f"e:{email_id}:y"), ("Not Enquiry", f"e:{email_id}:n")]],
        )

    def notify_classification_failed(self, email_id: int, reason=None) -> str | None:
        return self._send_once(
            f"email:{email_id}:classification-failed",
            "EMAIL_CLASSIFICATION_FAILED",
            "EMAIL",
            email_id,
            f"Email #{email_id} could not be classified after retries. It remains pending. "
            + (f"Reason: {reason[:500]} " if reason else "")
            + "Resolve the error, then retry classification.",
        )

    def notify_enquiry_failed(self, email_id: int) -> str | None:
        with self.factory.begin() as session:
            email = session.get(Email, email_id)
            if email and email.status == EmailStatus.ENQUIRY_PROCESSING:
                email.status = EmailStatus.WAITING_ENQUIRY_CLASSIFICATION
        return self._send_once(
            f"email:{email_id}:enquiry-failed",
            "ENQUIRY_PROCESSING_FAILED",
            "EMAIL",
            email_id,
            f"Email #{email_id} could not be analyzed. It remains pending; check Codex CLI and retry.",
            [[("Retry enquiry", f"e:{email_id}:y")]],
        )

    @property
    def allowed_chat_id(self):
        scope = self._delivery_scope.get()
        return scope[0] if scope else self.team.active_chat_id

    @property
    def actor_user_id(self):
        return self._actor.get()

    @property
    def actor(self):
        return f"telegram:{self.actor_user_id}" if self.actor_user_id is not None else "system"

    def handle_update(self, update: dict) -> None:
        source = update.get("message") or update.get("callback_query") or {}
        token = self._actor.set(source.get("from", {}).get("id"))
        try:
            self._handle_update(update)
        finally:
            self._actor.reset(token)

    def _handle_update(self, update: dict) -> None:
        if "message" in update:
            self._handle_message(update)
            return
        query = update.get("callback_query")
        if not query:
            return
        callback_id = str(query.get("id", ""))
        user_id = query.get("from", {}).get("id")
        chat_id = query.get("message", {}).get("chat", {}).get("id")
        data = query.get("data")
        update_id = update.get("update_id")
        if not isinstance(update_id, int):
            self.gateway.answer_callback(callback_id, "Invalid update")
            return
        if not self.team.is_allowed(user_id, chat_id):
            if self._receipt_status(update_id) is None:
                self._record_receipt(update_id, callback_id, user_id, chat_id, data, "UNAUTHORIZED")
            self.gateway.answer_callback(callback_id, "Not authorized")
            return
        receipt_status = self._receipt_status(update_id)
        if receipt_status is not None:
            if receipt_status == "COMPLETED" and self._receipt_matches(update_id, callback_id, user_id, chat_id, data):
                try:
                    action = parse_callback(data or "")
                    self._edit_completed_message(
                        query.get("message") or {}, self._completion_status(action), replace=action.entity == "comparison"
                    )
                except (KeyError, ValueError):
                    pass
                except Exception as exc:
                    logger.warning(
                        "Telegram message update failed: %s", type(exc).__name__
                    )
            self.gateway.answer_callback(callback_id, "Already processed")
            return
        long_running = False
        action: CallbackAction | None = None
        try:
            action = parse_callback(data or "")
            long_running = action.entity == "email" and action.action == "enquiry"
            if long_running:
                self.gateway.answer_callback(callback_id, "Analyzing email…")
            self._dispatch(action)
        except (KeyError, ValueError) as exc:
            self._record_receipt(
                update_id, callback_id, user_id, chat_id, data, "REJECTED", str(exc)
            )
            if long_running and action is not None:
                self.gateway.send_message(
                    self.allowed_chat_id,
                    f"Email #{action.entity_id} could not be analyzed. "
                    "It remains pending; check Codex CLI sign-in and retry.",
                )
            else:
                self.gateway.answer_callback(callback_id, str(exc)[:200])
                self.gateway.send_message(chat_id, f"⚠️ ดำเนินการไม่สำเร็จ: {exc}")
            return
        self._record_receipt(
            update_id, callback_id, user_id, chat_id, data, "COMPLETED"
        )
        try:
            self._edit_completed_message(
                query.get("message") or {}, self._completion_status(action), replace=action.entity == "comparison"
            )
        except Exception as exc:
            logger.warning("Telegram message update failed: %s", type(exc).__name__)
        if not long_running:
            self.gateway.answer_callback(callback_id, "Done")

    def _handle_message(self, update):
        message = update["message"]
        if self.gmail_reconnect is not None and self.gmail_reconnect.handle_message(message):
            return
        update_id = update.get("update_id")
        user_id, chat_id = message.get("from", {}).get("id"), message.get("chat", {}).get("id")
        command = self.team.command_name(message)
        if command is not None:
            managed = command != "/whoami" and self.team.can_manage(message)
            if managed and isinstance(update_id, int) and self._receipt_status(update_id) is not None:
                return
            result = self.team.handle_command(message)
            if managed and isinstance(update_id, int):
                self._record_receipt(update_id, "", user_id, chat_id, command, "COMPLETED")
            self.gateway.send_message(chat_id, result)
            return
        if not self.team.is_allowed(user_id, chat_id) or message.get("sender_chat"):
            if isinstance(update_id, int) and self._receipt_status(update_id) is None:
                self._record_receipt(update_id, "", user_id, chat_id, "message", "UNAUTHORIZED")
            return
        if not isinstance(update_id, int) or self._receipt_status(update_id) is not None:
            return
        try:
            from app.services.telegram_enquiry_images import image_references
            if image_references(message):
                self.text_requests.receive(message)
            elif message.get("document"):
                self.supplier_uploads.receive(message)
            elif message.get("text"):
                if not self.supplier_uploads.handle_text(message):
                    self.text_requests.receive(message)
            else:
                raise ValueError("ส่งตาราง supplier เป็นไฟล์ Excel .xlsx หรือ CSV ได้เลย")
        except ValueError as exc:
            self.gateway.send_message(chat_id, str(exc))
            self._record_receipt(update_id, "", user_id, chat_id, "message", "REJECTED", str(exc))
        else:
            self._record_receipt(update_id, "", user_id, chat_id, "message", "COMPLETED")

    @staticmethod
    def _completion_status(action: CallbackAction) -> str:
        if action.entity == "supplier_upload":
            return {"confirm": "รับคำสั่งนำเข้าแล้ว จะแจ้งผลเมื่อเสร็จ", "cancel": "ยกเลิกการนำเข้าแล้ว"}.get(action.action, "รับคำสั่งตรวจไฟล์แล้ว")
        if action.entity == "email":
            return (
                "Classified as enquiry"
                if action.action == "enquiry"
                else "Closed as not an enquiry"
            )
        if action.entity in {"comparison", "product_option"}:
            return "บันทึกการเลือกรายการแล้ว"
        if action.entity == "product_options":
            return "แสดงตัวเลือกชุดถัดไปแล้ว"
        if action.entity == "web_offer":
            return "เปิดรายละเอียดให้ตรวจแล้ว" if action.action == "review" else "บันทึกการเลือกรายการเว็บแล้ว"
        if action.entity in {"combined_quote", "enquiry_quote"}:
            return "ส่งใบเสนอราคารวมฉบับร่างแล้ว"
        return (
            "อนุมัติใบเสนอราคาแล้ว" if action.action == "approve" else "ไม่อนุมัติใบเสนอราคา"
        )

    def _edit_completed_message(self, message: dict, status: str, *, replace=False) -> None:
        message_id = message.get("message_id")
        is_caption = "caption" in message
        original = message.get("caption" if is_caption else "text")
        if not isinstance(message_id, int) or not isinstance(original, str):
            return
        marker = f"✅ {status}"
        if self.actor_user_id is not None:
            marker += f" · Telegram {self.actor_user_id}"
        if is_caption:
            text = f"{original.splitlines()[0]}\n{marker}"
        elif replace:
            text = marker
        else:
            text = original if marker in original else f"{original.rstrip()}\n\n{marker}"
        self.gateway.edit_message(
            int(message["chat"]["id"]), message_id, text, is_caption=is_caption
        )

    def _dispatch(self, action: CallbackAction) -> None:
        if action.entity == "supplier_upload":
            self.supplier_uploads.action(action)
        elif action.entity == "email":
            self._classify_email(action.entity_id, action.action)
        elif action.entity == "comparison":
            if action.action == "unselect":
                self._select_for_combined_quote(action.entity_id, selected=False)
            else:
                self._use_offer(action.entity_id)
        elif action.entity == "product_options":
            offset = action.arguments[0]
            if not self._notification_exists(f"product-options-next:{action.entity_id}:{offset}"):
                raise ValueError("Product page was not offered")
            self._send_product_options(action.entity_id, offset=offset)
        elif action.entity == "product_option":
            if not self._notification_exists(f"product-option:{action.entity_id}"):
                raise ValueError("Product details must be delivered before selection")
            from app.services.supplier_options import choose_product
            comparison_id = choose_product(self.factory, self.clock, action.entity_id, actor=self.actor)
            self._use_offer(comparison_id, expected_candidate_id=action.entity_id)
        elif action.entity == "combined_quote":
            self._use_combined_offer(action.entity_id)
        elif action.entity == "enquiry_quote":
            self._use_enquiry_quote(action.entity_id)
        elif action.entity == "web_offer":
            if action.action == "review":
                self._review_web_offer(action.entity_id)
            else:
                self._select_web_offer(action.entity_id, selected=action.action == "use")
        else:
            self._decide_quote(action.entity_id, action.action)

    def _classify_email(self, email_id: int, action: str) -> None:
        with self.factory.begin() as session:
            email = session.get(Email, email_id)
            if email is None:
                raise ValueError("email not found")
            if email.status != EmailStatus.WAITING_ENQUIRY_CLASSIFICATION:
                if email.status == EmailStatus.ENQUIRY_PROCESSING:
                    if action == "enquiry":
                        return
                    raise ValueError("email is already processing")
                raise ValueError("email is already classified")
            if action == "not_enquiry":
                email.status = EmailStatus.CLOSED_NOT_ENQUIRY
                self._event(session, "EMAIL", email.id, "CLOSED_NOT_ENQUIRY")
                return
            email.status = EmailStatus.ENQUIRY_PROCESSING
            self._event(session, "EMAIL", email.id, "ENQUIRY_PROCESSING_STARTED")
        if self.job_queue is not None:
            try:
                self.job_queue.enqueue(
                    "PROCESS_ENQUIRY",
                    {"email_id": email_id, "actor_user_id": self.actor_user_id},
                    entity_type="EMAIL",
                    entity_id=email_id,
                    dedupe_key=f"ENQUIRY:{email_id}",
                )
                self.job_queue.retry_failed(f"ENQUIRY:{email_id}")
            except Exception:
                self._restore_waiting_email(email_id)
                raise
        else:
            try:
                self.process_enquiry_email(email_id)
            except Exception:
                self._restore_waiting_email(email_id)
                raise

    def _restore_waiting_email(self, email_id: int) -> None:
        with self.factory.begin() as session:
            email = session.get(Email, email_id)
            if email and email.status == EmailStatus.ENQUIRY_PROCESSING:
                email.status = EmailStatus.WAITING_ENQUIRY_CLASSIFICATION

    def process_enquiry_email(self, email_id, *, check_active=lambda: None):
        with self.factory() as session:
            actor_id = session.scalar(select(WorkflowEvent.actor_id).where(
                WorkflowEvent.entity_type == "EMAIL", WorkflowEvent.entity_id == email_id,
                WorkflowEvent.event_type == "ENQUIRY_PROCESSING_STARTED",
                WorkflowEvent.actor_type == "TELEGRAM_USER").order_by(WorkflowEvent.id.desc()).limit(1))
        token = self._actor.set(int(actor_id) if actor_id is not None else None)
        try:
            self._process_enquiry_email(email_id, check_active=check_active)
        finally:
            self._actor.reset(token)

    def _process_enquiry_email(self, email_id, *, check_active):
        with self.factory() as session:
            email = session.get(Email, email_id)
            if email is None or email.status == EmailStatus.CLOSED_NOT_ENQUIRY:
                raise ValueError("email is unavailable or closed")
            body = email.body_text
            if not body or not body.strip():
                body = self._html_to_text(email.body_html)
            source = {
                **email.raw_metadata_json,
                "request_id": email.raw_metadata_json.get("request_id")
                or f"EMAIL-{email.id}",
                "email_id": email.id,
                "from": email.from_address,
                "subject": email.subject,
                "body": body,
                "image_attachments": email_image_attachments(session, email_id),
            }
        if self.customer_lookup is not None:
            source["customer_name"] = self.customer_lookup(source["from"])
        results = EnquiryDecisionService(
            self.factory, self.clock, parser=self.enquiry_parser, research_queue=self.job_queue
        ).process_enquiries(source)
        enquiry_id = results[0].enquiry_id
        self.deliver_enquiry_results(results, check_active=check_active)
        check_active()
        with self.factory.begin() as session:
            email = session.get(Email, email_id)
            if email.status != EmailStatus.ENQUIRY_CONFIRMED:
                email.status = EmailStatus.ENQUIRY_CONFIRMED
                self._event(session, "ENQUIRY", enquiry_id, "ENQUIRY_PROCESSED")

    def deliver_enquiry_results(self, results, *, check_active=lambda: None, revision=None):
        enquiry_id = results[0].enquiry_id
        report = EnquiryReportService(self.factory, self.clock, self.supplier_search)
        for index, text in enumerate(report.requirements_messages(enquiry_id)):
            check_active()
            self._send_once(
                f"enquiry:{enquiry_id}:requirements:{index}",
                "ENQUIRY_REQUIREMENTS",
                "ENQUIRY",
                enquiry_id,
                text,
            )
        parts, controls = report.build(results, check_active=check_active)
        for index, text in enumerate(parts):
            check_active()
            self._send_once(
                f"enquiry:{enquiry_id}:summary:{index}" + (f":{revision}" if revision else ""),
                "ENQUIRY_RESULT",
                "ENQUIRY",
                enquiry_id,
                text,
            )
        option_comparisons = []
        for line_no, comparison_id in controls:
            check_active()
            from app.services.supplier_options import comparison_options
            with self.factory() as session:
                options = comparison_options(session, comparison_id)
            self._send_once(
                f"enquiry:{enquiry_id}:confirm:{line_no}" + (f":comparison:{comparison_id}" if revision else ""),
                "OFFER_CONFIRMATION",
                "ENQUIRY",
                enquiry_id,
                f"รายการ {line_no} • ตรวจสอบสเปกและยอดรวมด้านบน เลือกรายการที่ต้องการก่อนสร้างใบเสนอราคารวม",
                [] if options else [[(f"เลือกรายการ {line_no}", f"c:{comparison_id}:u")]],
            )
            if options:
                option_comparisons.append(comparison_id)
        for comparison_id in option_comparisons:
            self._send_product_options(comparison_id, check_active=check_active)
        self.send_web_offer_choices(enquiry_id, check_active=check_active)
        check_active()
        from app.services.response_timing import record_delivery
        record_delivery(self.factory, self.clock, enquiry_id, [r.comparison_id for r in results])

    def _send_product_options(self, comparison_id, *, offset=0, check_active=lambda: None):
        from app.config import get_settings
        from app.domain.peak import tax_totals
        from app.services.enquiry_report import money
        from app.services.supplier_options import comparison_options

        with self.factory() as session:
            comparison = session.get(Comparison, comparison_id)
            if comparison is None:
                raise ValueError("Comparison not found")
            item = session.get(EnquiryItem, comparison.enquiry_item_id)
            latest = session.scalar(select(func.max(Comparison.id)).where(Comparison.enquiry_item_id == item.id))
            if latest != comparison_id:
                raise ValueError("comparison callback is stale")
            options = comparison_options(session, comparison_id)
            enquiry_id, line_no = item.enquiry_id, item.line_no
        if offset >= len(options):
            raise ValueError("Product page no longer exists")
        settings = get_settings()
        for option in options[offset:offset + 5]:
            check_active()
            candidate_id = option["allocations"][0]["candidate_id"]
            _, total = tax_totals(option["line_total"], settings.peak_tax_status, settings.peak_vat_type)
            suppliers = ", ".join(f"{row['supplier_code']} ×{row['quantity']}" for row in option["allocations"])
            self._send_once(f"product-option:{candidate_id}", "PRODUCT_OPTION", "ENQUIRY", enquiry_id,
                f"รายการ {line_no}: {compact(option['title'], 250)}\nSKU: {compact(option['sku'], 100)}\nจำนวน {option['quantity']}\n"
                f"ยอดรวม (รวมภาษี): ฿{money(total)}\nSupplier: {compact(suppliers, 1000)}",
                [[("เลือกรุ่นนี้", f"p:{candidate_id}:u")]])
        next_offset = offset + 5
        if next_offset < len(options):
            check_active()
            self._send_once(f"product-options-next:{comparison_id}:{next_offset}", "PRODUCT_OPTION_PAGE", "ENQUIRY", enquiry_id,
                f"รายการ {line_no}: แสดง {next_offset} จาก {len(options)} รุ่นที่ผ่านเงื่อนไข ยังมีตัวเลือกเพิ่มเติม",
                [[("ดูรุ่นถัดไป", f"o:{comparison_id}:{next_offset}")]])

    def _use_offer(self, comparison_id: int, *, expected_candidate_id=None) -> None:
        with self.factory() as session:
            comparison = session.get(Comparison, comparison_id)
            if comparison is None or comparison.selected_candidate_id is None:
                raise ValueError("comparison has no selected offer")
            item = session.get(EnquiryItem, comparison.enquiry_item_id)
            enquiry = session.get(Enquiry, item.enquiry_id)
            if self._requires_summary(session, enquiry) and not self._notification_exists(
                f"enquiry:{enquiry.id}:confirm:{item.line_no}"
            ) and not self._notification_exists(f"enquiry:{enquiry.id}:confirm:{item.line_no}:comparison:{comparison_id}"):
                raise ValueError(
                    "enquiry summary must be delivered before confirmation"
                )
            item_count = session.scalar(select(func.count()).select_from(EnquiryItem).where(EnquiryItem.enquiry_id == enquiry.id))
        if item_count > 1:
            self._select_for_combined_quote(comparison_id, expected_candidate_id=expected_candidate_id)
            return
        quote = QuotationService(self.factory, self.clock).confirm_offer(comparison_id,
            expected_candidate_id=expected_candidate_id)
        self._send_quote(quote)

    @staticmethod
    def _requires_summary(session, enquiry):
        from app.persistence.models import TelegramTextRequest
        return enquiry.email_id is not None or session.scalar(select(TelegramTextRequest.id).where(
            TelegramTextRequest.enquiry_id == enquiry.id).limit(1)) is not None

    def _selected_comparisons(self, session, enquiry_id):
        events = session.scalars(select(WorkflowEvent).join(Comparison,
            Comparison.id == WorkflowEvent.entity_id).join(EnquiryItem,
            EnquiryItem.id == Comparison.enquiry_item_id).where(
            WorkflowEvent.entity_type == "COMPARISON", EnquiryItem.enquiry_id == enquiry_id,
            WorkflowEvent.event_type.in_(["QUOTE_ITEM_SELECTED", "QUOTE_ITEM_UNSELECTED"])
        ).order_by(WorkflowEvent.id.desc())).all()
        states = {}
        for event in events:
            states.setdefault(event.entity_id, event.event_type)
        latest = set(session.scalars(select(func.max(Comparison.id)).join(EnquiryItem,
            EnquiryItem.id == Comparison.enquiry_item_id).where(EnquiryItem.enquiry_id == enquiry_id)
            .group_by(Comparison.enquiry_item_id)).all())
        return [key for key, state in states.items() if state == "QUOTE_ITEM_SELECTED" and key in latest]

    def _select_for_combined_quote(self, comparison_id, *, selected=True, expected_candidate_id=None):
        with self.factory.begin() as session:
            comparison = session.get(Comparison, comparison_id)
            item = session.get(EnquiryItem, comparison.enquiry_item_id) if comparison else None
            if item is None or comparison.selected_candidate_id is None:
                raise ValueError("comparison has no selected offer")
            enquiry = session.scalar(select(Enquiry).where(Enquiry.id == item.enquiry_id).with_for_update())
            session.refresh(comparison)
            if expected_candidate_id is not None and comparison.selected_candidate_id != expected_candidate_id:
                raise ValueError("Product selection changed; choose the product again")
            latest = session.scalar(select(func.max(Comparison.id)).where(Comparison.enquiry_item_id == item.id))
            if latest != comparison.id:
                raise ValueError("comparison callback is stale")
            if self._requires_summary(session, enquiry) and not self._notification_exists(f"enquiry:{enquiry.id}:confirm:{item.line_no}") and not self._notification_exists(f"enquiry:{enquiry.id}:confirm:{item.line_no}:comparison:{comparison_id}"):
                raise ValueError("enquiry summary must be delivered before confirmation")
            if selected:
                from app.persistence.models import WebSupplierOffer
                for row in session.scalars(select(WebSupplierOffer).where(WebSupplierOffer.enquiry_item_id == item.id)):
                    row.is_selected = False
            self._event(session, "COMPARISON", comparison_id,
                        "QUOTE_ITEM_SELECTED" if selected else "QUOTE_ITEM_UNSELECTED")
            session.flush()
            ids = self._selected_comparisons(session, enquiry.id)
            chosen = session.scalars(select(EnquiryItem).join(Comparison,
                Comparison.enquiry_item_id == EnquiryItem.id).where(Comparison.id.in_(ids))
                .order_by(EnquiryItem.line_no)).all()
            all_lines = session.scalars(select(EnquiryItem.line_no).where(EnquiryItem.enquiry_id == enquiry.id)
                                       .order_by(EnquiryItem.line_no)).all()
            chosen_lines = {row.line_no for row in chosen}
            from app.services.web_offers import selected_web_ids
            from app.persistence.models import WebSupplierOffer
            web_ids = selected_web_ids(session, enquiry.id)
            chosen_lines.update(session.scalars(select(EnquiryItem.line_no).join(WebSupplierOffer,
                WebSupplierOffer.enquiry_item_id == EnquiryItem.id).where(WebSupplierOffer.id.in_(web_ids))))
            excluded = [str(number) for number in all_lines if number not in chosen_lines]
        text = "รายการที่เลือกเข้าใบรวม: " + (", ".join(str(number) for number in sorted(chosen_lines)) or "ยังไม่มี")
        text += "\nรายการที่ยังไม่รวม: " + (", ".join(excluded) or "ไม่มี")
        text += "\nสร้างใบรวมเฉพาะรายการที่เลือก แล้วตรวจ PDF ก่อนอนุมัติ"
        buttons = [[("สร้างใบเสนอราคารวม", f"b:{comparison_id}:u")]] if ids else []
        if selected:
            buttons.append([("นำรายการนี้ออก", f"c:{comparison_id}:x")])
        else:
            buttons.append([("เลือกรายการนี้อีกครั้ง", f"c:{comparison_id}:u")])
        self.gateway.send_message(self.allowed_chat_id, text, buttons)

    def send_web_offer_choices(self, enquiry_id, *, check_active=lambda: None):
        from app.persistence.models import WebSupplierOffer
        from app.services.web_offers import WebOfferService
        with self.factory() as session:
            rows = session.execute(select(WebSupplierOffer, EnquiryItem).join(EnquiryItem,
                EnquiryItem.id == WebSupplierOffer.enquiry_item_id).where(
                EnquiryItem.enquiry_id == enquiry_id, WebSupplierOffer.is_current.is_(True))
                .order_by(EnquiryItem.line_no, WebSupplierOffer.id)).all()
            for row, item in rows:
                check_active()
                data = row.evidence_json
                text = (f"รายการ {item.line_no} · {compact(row.supplier, 100)}\n"
                        f"{compact(row.product, 250)}\n"
                        f"ต้นทุนต่อหน่วย: {row.unit_cost_thb if row.unit_cost_thb is not None else 'ยังยืนยันไม่ได้'} THB · จำนวน {item.quantity}\n"
                        f"{compact(data.get('summary', ''), 700)}\n"
                        f"สต็อก: {compact(data.get('stock_text', 'ยังยืนยันไม่ได้'), 250)}\n"
                        f"{offer_certainty(data)}")
                buttons = [[("เปิดหน้าสินค้า", row.url)]]
                try:
                    WebOfferService.validate(session, row, item, self.clock.now(), confirmed=False)
                except ValueError as exc:
                    text += "\nยังเลือกเข้ารวมไม่ได้: " + str(exc)
                else:
                    buttons.insert(0, [("ตรวจและเลือกร้านนี้", f"w:{row.id}:r")])
                self._send_once(f"enquiry:{enquiry_id}:web-offer:{row.id}", "WEB_OFFER_CHOICE",
                                "WEB_OFFER", row.id, text, buttons)
        if rows:
            self._send_once(f"enquiry:{enquiry_id}:web-review", "WEB_OFFER_REVIEW", "ENQUIRY", enquiry_id,
                "กดตรวจและเลือกร้านที่ต้องการ แล้วยืนยันราคา สเปก และจำนวนใน Telegram\n"
                "เลือกได้หนึ่งร้านต่อรายการ และรวมกับรายการจากฐานข้อมูลได้\n"
                + self.app_base_url + f"/enquiries/{enquiry_id}#web-offers",
                [[("สร้างใบเสนอราคารวมรายการที่เลือก", f"n:{enquiry_id}:u")]])

    def _review_web_offer(self, offer_id):
        from app.config import get_settings
        from app.domain.pricing import configured_pricing
        from app.persistence.models import WebSupplierOffer
        from app.services.web_offers import WebOfferService
        with self.factory() as session:
            row = session.get(WebSupplierOffer, offer_id)
            item = session.get(EnquiryItem, row.enquiry_item_id) if row else None
            if item is None:
                raise ValueError("Web offer not found")
            WebOfferService.validate(session, row, item, self.clock.now(), confirmed=False)
            data = row.evidence_json
            price = configured_pricing().calculate(row.unit_cost_thb, item.quantity)
            text = "\n".join([
                f"ตรวจข้อเสนอ · รายการ {item.line_no} ×{item.quantity}",
                compact(row.product, 250), compact(row.supplier, 100),
                f"ต้นทุนต่อหน่วย: ฿{row.unit_cost_thb:,.2f}",
                *price_lines(price, get_settings()), offer_certainty(data),
                *offer_evidence_lines(data),
                "กดยืนยันเมื่อได้ตรวจราคา สเปก เงื่อนไขที่ยังยืนยันไม่ได้ และจำนวนพร้อมขายครบตามคำขอแล้ว",
                row.url,
            ])
            # The confirmation callback is available only after this evidence review was delivered.
            parts = message_parts(text.splitlines())
            for index, part in enumerate(parts):
                last = index == len(parts) - 1
                message_id = self.gateway.send_message(self.allowed_chat_id, part,
                    [[(f"ยืนยันตรวจครบ ×{item.quantity} และเลือกเข้ารวม", f"w:{row.id}:u")],
                     [("เปิดหน้าสินค้า", row.url)]] if last else None)
                key = f"web:{row.id}:review:{row.evidence_hash}"
                if last and not self._notification_exists(key):
                    self._save_notification(key, "WEB_OFFER_CONFIRMATION", "WEB_OFFER", row.id, message_id)

    def _select_web_offer(self, offer_id, *, selected):
        from app.persistence.models import WebSupplierOffer
        from app.services.web_offers import WebOfferService
        service = WebOfferService(self.factory, self.clock)
        with self.factory() as session:
            row = session.get(WebSupplierOffer, offer_id)
            item = session.get(EnquiryItem, row.enquiry_item_id) if row else None
            if item is None:
                raise ValueError("Web offer not found")
            if selected and not self._notification_exists(f"web:{row.id}:review:{row.evidence_hash}"):
                raise ValueError("Review the web offer in Telegram before confirming")
            enquiry_id, line_no, quantity, fingerprint = item.enquiry_id, item.line_no, item.quantity, row.evidence_hash
            confirmed = row.confirmed_at is not None
        if selected:
            actor = self.actor
            if confirmed:
                service.select_confirmed(offer_id, actor=actor)
            else:
                service.confirm(offer_id, fingerprint, quantity, acknowledged=True,
                    note=f"Telegram: operator confirmed price, specifications, unresolved evidence and availability for {quantity} units",
                    actor=actor)
        else:
            service.unselect(offer_id, actor=self.actor)
        text = (f"{'เลือก' if selected else 'นำออก'}รายการ {line_no} แล้ว\n"
                "สร้างใบรวมจากรายการที่เลือกทั้งหมด แล้วตรวจ PDF ก่อนอนุมัติ")
        buttons = [[("สร้างใบเสนอราคารวมรายการที่เลือก", f"n:{enquiry_id}:u")],
                   [("นำรายการนี้ออก", f"w:{offer_id}:x")]] if selected else [
                   [("ตรวจและเลือกอีกครั้ง", f"w:{offer_id}:r")]]
        self.gateway.send_message(self.allowed_chat_id, text, buttons)

    def _use_combined_offer(self, comparison_id):
        with self.factory() as session:
            comparison = session.get(Comparison, comparison_id)
            item = session.get(EnquiryItem, comparison.enquiry_item_id) if comparison else None
            if item is None:
                raise ValueError("comparison not found")
            enquiry_id = item.enquiry_id
        self._use_enquiry_quote(enquiry_id)

    def _use_enquiry_quote(self, enquiry_id):
        from app.services.web_offers import selected_web_ids
        with self.factory() as session:
            if session.get(Enquiry, enquiry_id) is None:
                raise ValueError("Enquiry not found")
            ids = self._selected_comparisons(session, enquiry_id)
            web_ids = selected_web_ids(session, enquiry_id)
        quote = QuotationService(self.factory, self.clock).confirm_offers(ids, web_offer_ids=web_ids, enquiry_id=enquiry_id)
        self._send_quote(quote)

    def _send_quote(self, quote):
        if self.actor_user_id is not None:
            with self.factory.begin() as session:
                exists = session.scalar(select(WorkflowEvent.id).where(
                    WorkflowEvent.entity_type == "QUOTATION_VERSION", WorkflowEvent.entity_id == quote.version_id,
                    WorkflowEvent.event_type == "TELEGRAM_QUOTE_DRAFT_CREATED").limit(1))
                if exists is None:
                    self._event(session, "QUOTATION_VERSION", quote.version_id, "TELEGRAM_QUOTE_DRAFT_CREATED")
        preview_key = f"quote:{quote.version_id}:preview"
        pdf_key = f"quote:{quote.version_id}:pdf"
        preview_sent = self._notification_exists(preview_key)
        pdf_sent = self._notification_exists(pdf_key)
        if preview_sent and pdf_sent:
            return
        paths = QuotationDocumentService(self.factory, self.pdf_exporter).generate(
            quote.version_id, self.template_path, self.output_dir
        )
        buttons = [
            [
                ("✅ อนุมัติ", f"q:{quote.version_id}:a"),
                ("❌ ไม่อนุมัติ", f"q:{quote.version_id}:r"),
            ]
        ]
        if not preview_sent:
            message_id = self.gateway.send_photo(
                self.allowed_chat_id,
                paths.preview,
                f"ใบเสนอราคา {quote.quote_number} • ฉบับ {quote.version_no}\nตรวจสอบรายละเอียดก่อนอนุมัติ",
                buttons,
            )
            self._save_notification(
                preview_key,
                "QUOTE_PREVIEW",
                "QUOTATION_VERSION",
                quote.version_id,
                message_id,
            )
        if not pdf_sent:
            message_id = self.gateway.send_document(
                self.allowed_chat_id,
                paths.pdf,
                f"📄 PDF {quote.quote_number} • ฉบับ {quote.version_no}",
            )
            self._save_notification(
                pdf_key,
                "QUOTE_PDF",
                "QUOTATION_VERSION",
                quote.version_id,
                message_id,
            )

    def _decide_quote(self, version_id: int, action: str) -> None:
        with self.factory() as session:
            version = session.get(QuotationVersion, version_id)
            quote = session.get(Quotation, version.quotation_id) if version else None
            if version is None or quote is None:
                raise ValueError("quotation version not found")
            if quote.current_version_id != version.id:
                raise ValueError("quotation callback is stale")
            if version.status != EnquiryStatus.PENDING_APPROVAL:
                expected = EnquiryStatus.APPROVED if action == "approve" else EnquiryStatus.REJECTED
                if version.status != expected:
                    raise ValueError("quotation version has already been decided")
                return
            digest = version.content_hash
        service = QuotationService(self.factory, self.clock, job_queue=self.job_queue)
        actor = self.actor
        if action == "approve":
            service.approve(version_id, digest, actor)
        else:
            service.reject(version_id, digest, actor, "Rejected in Telegram")

    def _receipt_status(self, update_id: int) -> str | None:
        with self.factory() as session:
            return session.scalar(
                select(TelegramUpdateReceipt.status).where(
                    TelegramUpdateReceipt.update_id == update_id
                )
            )

    def _receipt_matches(self, update_id, callback_id, user_id, chat_id, data):
        with self.factory() as session:
            return session.scalar(select(TelegramUpdateReceipt.id).where(
                TelegramUpdateReceipt.update_id == update_id,
                TelegramUpdateReceipt.callback_query_id == callback_id,
                TelegramUpdateReceipt.user_id == user_id,
                TelegramUpdateReceipt.chat_id == chat_id,
                TelegramUpdateReceipt.callback_data == data)) is not None

    def _record_receipt(
        self, update_id, callback_id, user_id, chat_id, data, status, error=None
    ) -> None:
        now = self.clock.now()
        with self.factory.begin() as session:
            session.add(
                TelegramUpdateReceipt(
                    update_id=update_id,
                    callback_query_id=callback_id or None,
                    user_id=user_id,
                    chat_id=chat_id,
                    callback_data=data,
                    status=status,
                    error_message=error,
                    created_at=now,
                    completed_at=now,
                )
            )

    def _notification_exists(self, key: str) -> bool:
        with self.factory() as session:
            return (
                session.scalar(
                    select(func.count())
                    .select_from(TelegramNotification)
                    .where(
                        TelegramNotification.dedupe_key == key,
                        TelegramNotification.status == "SENT",
                    )
                )
                > 0
            )

    def _send_once(self, key, kind, entity_type, entity_id, text, buttons=None):
        scope = self._delivery_scope.get()
        if scope:
            scope[1]()
        if self._notification_exists(key):
            return None
        message_id = self.gateway.send_message(self.allowed_chat_id, text, buttons)
        self._save_notification(key, kind, entity_type, entity_id, message_id)
        return message_id

    def _save_notification(self, key, kind, entity_type, entity_id, message_id) -> None:
        now = self.clock.now()
        with self.factory.begin() as session:
            session.add(
                TelegramNotification(
                    dedupe_key=key,
                    chat_id=self.allowed_chat_id,
                    message_kind=kind,
                    entity_type=entity_type,
                    entity_id=entity_id,
                    telegram_message_id=message_id,
                    status="SENT",
                    created_at=now,
                    sent_at=now,
                )
            )

    def _event(
        self, session: Session, entity_type: str, entity_id: int, event: str
    ) -> None:
        session.add(
            WorkflowEvent(
                entity_type=entity_type,
                entity_id=entity_id,
                event_type=event,
                payload_json={},
                actor_type="TELEGRAM_USER" if self.actor_user_id is not None else "SYSTEM",
                actor_id=str(self.actor_user_id) if self.actor_user_id is not None else None,
                created_at=self.clock.now(),
            )
        )

    @staticmethod
    def _html_to_text(content: str | None) -> str:
        if not content:
            return ""
        parser = _EmailTextExtractor()
        parser.feed(content)
        return " ".join(" ".join(parser.parts).split())
