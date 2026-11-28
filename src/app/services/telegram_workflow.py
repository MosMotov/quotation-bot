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
from app.services.mobile_links import management_link, mobile_origin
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
        email_intake_enabled=False,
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
        self.email_intake_enabled = email_intake_enabled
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
        if not self.email_intake_enabled:
            raise ValueError("รับคำขอผ่าน Telegram เท่านั้น ช่องทางอีเมลปิดแล้ว")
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
            if action.entity == "email" and not self.email_intake_enabled:
                raise ValueError("รับคำขอผ่าน Telegram เท่านั้น ช่องทางอีเมลปิดแล้ว")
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
            message_text = str(message.get("text") or "").strip()
            first_line, _, fields = message_text.partition("\n")
            words = first_line.split(maxsplit=1)
            command = words[0].split("@", 1)[0].lower() if words else ""
            if command in {"/start", "/help", "/menu"}:
                self._send_menu(chat_id)
            elif command in {"/history", "/quotes", "/status"}:
                self._send_management_summary(chat_id, command)
            elif command == "/manual":
                if len(words) != 2 or not words[1].isascii() or not words[1].isdigit():
                    raise ValueError("ส่ง /manual ตามด้วยหมายเลขคำขอ เช่น /manual 68")
                enquiry_id = int(words[1])
                if fields:
                    self._save_manual_quote_message(enquiry_id, fields, message, chat_id)
                else:
                    self._open_manual_quote(enquiry_id)
            elif image_references(message):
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

    def _send_menu(self, chat_id):
        origin = mobile_origin(self.app_base_url)
        text = ("พิมพ์ชื่อสินค้าและจำนวนเพื่อขอราคา หรือส่งไฟล์ Excel/CSV เพื่อนำเข้า supplier\n"
                "/history คำขอล่าสุด · /quotes ใบเสนอราคาล่าสุด · /status สถานะระบบ\n"
                "เพิ่มรายการเองด้วย /manual ตามด้วยเลขคำขอ")
        pages = [
            [("คำขอ", "/enquiries"), ("ใบเสนอราคา", "/quotations"), ("ประวัติ", "/history")],
            [("Supplier", "/suppliers"), ("ผลนำเข้า", "/imports")],
            [("แค็ตตาล็อก", "/catalogue"), ("จับคู่สินค้า", "/supplier-mappings"), ("Datasheet", "/knowledge")],
            [("ภาพรวม", "/dashboard"), ("คิวงาน", "/jobs"), ("บันทึกกิจกรรม", "/audit")],
        ]
        buttons = [[(label, origin + path) for label, path in row] for row in pages] if origin else None
        if not origin:
            text += "\nลิงก์มือถือยังไม่พร้อม พิมพ์ /menu อีกครั้งเพื่อรับลิงก์ล่าสุด"
        self.gateway.send_message(chat_id, text, buttons)

    def _send_management_summary(self, chat_id, command):
        if command == "/status":
            from app.services.worker_monitoring import worker_health
            health = worker_health(self.factory, self.clock.now())
            problems = [f"{name} · {state['status']}" for name, state in health["workers"].items()
                        if state["status"] != "healthy"]
            self.gateway.send_message(chat_id, "ระบบพร้อมรับคำขอ" if not problems else
                                      "บริการที่ต้องตรวจ\n" + "\n".join(problems))
            return
        quotes = command == "/quotes"
        lines = ["ใบเสนอราคาล่าสุด" if quotes else "คำขอล่าสุด"]
        origin, buttons = mobile_origin(self.app_base_url), []
        with self.factory() as session:
            query = (select(Quotation.id, Quotation.quote_number, QuotationVersion.status)
                     .join(QuotationVersion, QuotationVersion.id == Quotation.current_version_id)
                     .order_by(Quotation.id.desc()) if quotes else
                     select(Enquiry.id, func.left(func.coalesce(func.nullif(Enquiry.subject, ""), Enquiry.original_text), 80),
                            Enquiry.status).order_by(Enquiry.id.desc()))
            for row_id, title, status in session.execute(query.limit(5)):
                label = {"NEW": "รับคำขอแล้ว", "READY_FOR_COMPARISON": "รอเทียบสินค้า", "COMPARING": "กำลังเทียบสินค้า",
                         "OFFER_CONFIRMED": "เลือกสินค้าแล้ว", "QUOTE_GENERATING": "กำลังสร้างใบเสนอราคา",
                         "NO_VALID_OFFER": "ยังไม่มีข้อเสนอยืนยัน", "NEEDS_CLARIFICATION": "รอข้อมูลเพิ่ม",
                         "OFFER_SELECTED": "พบข้อเสนอ", "WAITING_OFFER_CONFIRMATION": "รอเลือกสินค้า",
                         "PENDING_APPROVAL": "รออนุมัติ", "APPROVED": "อนุมัติแล้ว",
                         "REJECTED": "ปฏิเสธแล้ว", "CANCELLED": "ยกเลิกแล้ว"}.get(status, status)
                lines.append(f"#{row_id} {compact(title, 50)} · {label}")
                if origin:
                    path = "quotations" if quotes else "enquiries"
                    buttons.append((f"#{row_id}", f"{origin}/{path}/{row_id}"))
        if len(lines) == 1:
            lines.append("ยังไม่มีรายการ")
        self.gateway.send_message(chat_id, "\n".join(lines), [buttons] if buttons else None)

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
        if action.entity in {"product_options", "web_options"}:
            return "แสดงตัวเลือกชุดถัดไปแล้ว"
        if action.entity == "enquiry_requirements":
            return "แสดงสเปกตามคำขอแล้ว"
        if action.entity == "web_offer":
            if action.action == "add":
                return "รับคำสั่งเพิ่มรายการแล้ว"
            return "เปิดรายละเอียดให้ตรวจแล้ว" if action.action == "review" else "บันทึกการเลือกรายการเว็บแล้ว"
        if action.entity in {"combined_quote", "enquiry_quote"}:
            return "ส่งใบเสนอราคารวมฉบับร่างแล้ว"
        if action.entity == "manual_quote":
            return "เปิดฟอร์มเพิ่มรายการแล้ว"
        return (
            "อนุมัติใบเสนอราคาแล้ว" if action.action == "approve" else "ไม่อนุมัติใบเสนอราคา"
        )

    def _edit_completed_message(self, message: dict, status: str, *, replace=False) -> None:
        message_id = message.get("message_id")
        is_caption = "caption" in message
        original = message.get("caption" if is_caption else "text")
        if not isinstance(message_id, int) or not isinstance(original, str):
            return
        if not is_caption and original.startswith("คำขอ #"):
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
            if offset and not self._notification_exists(f"product-options-next:{action.entity_id}:{offset}"):
                raise ValueError("Product page was not offered")
            self._send_product_options(action.entity_id, offset=offset)
        elif action.entity == "web_options":
            self._send_web_options(action.entity_id, offset=action.arguments[0])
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
        elif action.entity == "manual_quote":
            self._open_manual_quote(action.entity_id)
        elif action.entity == "enquiry_requirements":
            report = EnquiryReportService(self.factory, self.clock)
            for part in report.requirements_messages(action.entity_id):
                self.gateway.send_message(self.allowed_chat_id, part)
        elif action.entity == "web_offer":
            if action.action == "review":
                self._review_web_offer(action.entity_id)
            elif action.action == "add":
                self._add_web_offer(action.entity_id)
            else:
                self._select_web_offer(action.entity_id, selected=action.action == "use")
        else:
            self._decide_quote(action.entity_id, action.action)

    def _classify_email(self, email_id: int, action: str) -> None:
        if not self.email_intake_enabled:
            raise ValueError("รับคำขอผ่าน Telegram เท่านั้น ช่องทางอีเมลปิดแล้ว")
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
        if not self.email_intake_enabled:
            raise ValueError("รับคำขอผ่าน Telegram เท่านั้น ช่องทางอีเมลปิดแล้ว")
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
        check_lease = check_active
        def check_active():
            check_lease()
            with self.factory() as session:
                enquiry = session.get(Enquiry, enquiry_id)
                if enquiry is None or enquiry.status in {"CANCELLED", "REJECTED"}:
                    raise ValueError("Enquiry is closed; result delivery stopped")
        check_active()
        report = EnquiryReportService(self.factory, self.clock, self.supplier_search)
        from app.domain.web_offer_evidence import digest
        from app.services.response_timing import record_delivery

        timings = [(result, timing) for result, _, _, timing in report.iter_ready(results, check_active=check_active)]
        blocks, buttons, exposed = report.compact_summary(results)
        parts = [f"{blocks[0]} · ต่อ\n{part}" if index else part
                 for index, part in enumerate(message_parts(blocks))]
        # A rotated tunnel is the same result when a delivery is retried.
        signature = digest({"parts": parts, "buttons": buttons})
        origin = mobile_origin(self.app_base_url)
        details = [("ดูสเปก", f"n:{enquiry_id}:s")]
        if origin:
            details.append(("เปิดหลักฐาน", origin + f"/enquiries/{enquiry_id}"))
        buttons.extend([[("＋ เพิ่มรายการเอง", f"n:{enquiry_id}:m"), ("สร้าง Preview", f"n:{enquiry_id}:u")], details])
        for index, part in enumerate(parts):
            check_active()
            key = f"enquiry:{enquiry_id}:compact:{signature}:{index}"
            if index == len(parts) - 1:
                self._send_action_message(key, "ENQUIRY_RESULT", enquiry_id, part, buttons, exposed)
            else:
                self._send_once(key, "ENQUIRY_RESULT", "ENQUIRY", enquiry_id, part)
        with self.factory.begin() as session:
            for result, timing in timings:
                exists = session.scalar(select(WorkflowEvent.id).where(
                    WorkflowEvent.entity_type == "ENQUIRY_ITEM", WorkflowEvent.entity_id == result.enquiry_item_id,
                    WorkflowEvent.event_type == "ENQUIRY_ITEM_RESULTS_DELIVERED",
                    WorkflowEvent.payload_json["fingerprint"].astext == signature).limit(1))
                if not exists:
                    session.add(WorkflowEvent(entity_type="ENQUIRY_ITEM", entity_id=result.enquiry_item_id,
                        event_type="ENQUIRY_ITEM_RESULTS_DELIVERED", payload_json={"enquiry_id": enquiry_id,
                            "fingerprint": signature, "comparison_id": result.comparison_id, **timing},
                        actor_type="SYSTEM", created_at=self.clock.now()))
        record_delivery(self.factory, self.clock, enquiry_id, [row.comparison_id for row in results], results=results)

    def _send_action_message(self, key, kind, enquiry_id, text, buttons, exposed):
        self._send_once(key, kind, "ENQUIRY", enquiry_id, text, buttons, exposed=exposed)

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
        if not options and offset == 0 and comparison.selected_candidate_id:
            self._use_offer(comparison_id)
            return
        if offset >= len(options):
            raise ValueError("Product page no longer exists")
        settings = get_settings()
        blocks, buttons, exposed = [f"คำขอ #{enquiry_id} · รายการ {line_no}"], [], []
        for index, option in enumerate(options[offset:offset + 5], 1 + offset):
            candidate_id = option["allocations"][0]["candidate_id"]
            _, total = tax_totals(option["line_total"], settings.peak_tax_status, settings.peak_vat_type)
            suppliers = ", ".join(f"{row['supplier_code']} ×{row['quantity']}" for row in option["allocations"])
            blocks.append(f"{index}. {compact(option['title'], 85)} · {option['sku']}\n"
                          f"{compact(suppliers, 70)} · ฿{money(total)} รวม")
            buttons.append([(f"เลือก {index}. {compact(option['sku'], 32)}", f"p:{candidate_id}:u")])
            exposed.append((f"product-option:{candidate_id}", "ENQUIRY", enquiry_id))
        next_offset = offset + 5
        if next_offset < len(options):
            buttons.append([("ดูรุ่นถัดไป", f"o:{comparison_id}:{next_offset}")])
            exposed.append((f"product-options-next:{comparison_id}:{next_offset}", "ENQUIRY", enquiry_id))
        check_active()
        self._send_action_message(f"product-options:{comparison_id}:{offset}", "PRODUCT_OPTION_PAGE", enquiry_id,
                                  "\n".join(blocks), buttons, exposed)

    def _send_web_options(self, item_id, *, offset):
        from app.domain.web_offer_evidence import digest
        from app.persistence.models import WebSupplierOffer
        from app.services.enquiry_report import compact_web_offer
        from app.services.thai_market import thai_web_offers

        with self.factory() as session:
            item = session.get(EnquiryItem, item_id)
            if not item:
                raise ValueError("ไม่พบรายการ")
            offers = session.scalars(select(WebSupplierOffer).where(WebSupplierOffer.enquiry_item_id == item_id,
                WebSupplierOffer.is_current.is_(True)).order_by(WebSupplierOffer.id)).all()
        offers = thai_web_offers(offers)
        if offset >= len(offers):
            raise ValueError("ยังไม่มีร้านสำหรับรายการนี้")
        blocks, buttons, exposed = [f"คำขอ #{item.enquiry_id} · ร้านสำหรับรายการ {item.line_no}"], [], []
        for index, offer in enumerate(offers[offset:offset + 5], 1 + offset):
            blocks.append(f"{index}. {compact(offer.product, 75)}\n{compact_web_offer(offer, item.quantity)}")
            buttons.append([(f"เพิ่ม {index}", f"w:{offer.id}:a"), (f"เปิดร้าน {index}", offer.url)])
            exposed.append((f"enquiry:{item.enquiry_id}:web-offer:{offer.id}", "WEB_OFFER", offer.id))
        if offset + 5 < len(offers):
            buttons.append([("ดูร้านถัดไป", f"v:{item_id}:{offset + 5}")])
        signature = digest({"blocks": blocks, "buttons": buttons})
        self._send_action_message(f"web-options:{item_id}:{offset}:{signature}", "WEB_OPTION_PAGE", item.enquiry_id,
                                  "\n".join(blocks), buttons, exposed)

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

    def _requires_summary(self, session, enquiry):
        from app.persistence.models import TelegramTextRequest
        return (self.email_intake_enabled and enquiry.email_id is not None) or session.scalar(select(TelegramTextRequest.id).where(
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

    def send_web_offer_choices(self, enquiry_id, *, check_active=lambda: None, item_ids=None, include_summary=True):
        from app.persistence.models import WebSupplierOffer
        from app.services.web_offers import WebOfferService
        with self.factory() as session:
            rows = session.execute(select(WebSupplierOffer, EnquiryItem).join(EnquiryItem,
                EnquiryItem.id == WebSupplierOffer.enquiry_item_id).where(
                EnquiryItem.enquiry_id == enquiry_id, WebSupplierOffer.is_current.is_(True),
                *([EnquiryItem.id.in_(item_ids)] if item_ids is not None else []))
                .order_by(EnquiryItem.line_no, WebSupplierOffer.id)).all()
            for row, item in rows:
                check_active()
                data = row.evidence_json
                text = (f"คำขอ #{enquiry_id} · รายการ {item.line_no} · {compact(row.supplier, 100)}\n"
                        f"{compact(row.product, 250)}\n"
                        f"ต้นทุนต่อหน่วย: {row.unit_cost_thb if row.unit_cost_thb is not None else 'ยังยืนยันไม่ได้'} THB · จำนวน {item.quantity}\n"
                        f"{compact(data.get('summary', ''), 700)}\n"
                        f"สต็อก: {compact(data.get('stock_text', 'ยังยืนยันไม่ได้'), 250)}\n"
                        f"{offer_certainty(data)}")
                text += "\nกดเพิ่มเมื่อคุณยืนยันข้อมูลแล้ว"
                buttons = [[("เพิ่มเข้าใบเสนอราคา", f"w:{row.id}:a")], [("เปิดหน้าสินค้า", row.url)]]
                self._send_once(f"enquiry:{enquiry_id}:web-offer:{row.id}", "WEB_OFFER_CHOICE",
                                "WEB_OFFER", row.id, text, buttons)
        if rows and include_summary:
            self._send_once(f"enquiry:{enquiry_id}:web-review", "WEB_OFFER_REVIEW", "ENQUIRY", enquiry_id,
                "กดตรวจและเลือกร้านที่ต้องการ แล้วยืนยันราคา สเปก และจำนวนใน Telegram\n"
                "เลือกได้หนึ่งร้านต่อรายการ และรวมกับรายการจากฐานข้อมูลได้\n"
                + management_link(self.app_base_url, f"/enquiries/{enquiry_id}#web-offers"),
                [[("สร้างใบเสนอราคารวมรายการที่เลือก", f"n:{enquiry_id}:u")]])

    def _add_web_offer(self, offer_id):
        from app.persistence.models import WebSupplierOffer
        from app.services.web_offers import WebOfferService
        with self.factory() as session:
            row = session.get(WebSupplierOffer, offer_id)
            item = session.get(EnquiryItem, row.enquiry_item_id) if row else None
            if item is None:
                raise ValueError("ไม่พบรายการสินค้า")
            enquiry_id = item.enquiry_id
            if not self._notification_exists(f"enquiry:{enquiry_id}:web-offer:{offer_id}"):
                raise ValueError("เปิดรายการสินค้าก่อนเพิ่มเข้าใบเสนอราคา")
            if row.unit_cost_thb is None:
                origin = mobile_origin(self.app_base_url)
                text = "รายการนี้ยังไม่มีราคา ระบุต้นทุนต่อหน่วยเพื่อเพิ่มเข้าใบเสนอราคา"
                buttons = [[("ระบุราคาและเพิ่ม", origin + f"/web-offers/{offer_id}/add")]] if origin else None
                self.gateway.send_message(self.allowed_chat_id, text if origin else text + " · เปิดจาก /menu เมื่อลิงก์พร้อม", buttons)
                return
        selected_id = WebOfferService(self.factory, self.clock).add_to_quote(offer_id, actor=self.actor)
        self.gateway.send_message(self.allowed_chat_id, "เพิ่มเข้าใบเสนอราคาแล้ว",
            [[("สร้างใบเสนอราคารวมรายการที่เลือก", f"n:{enquiry_id}:u")],
             [("นำรายการนี้ออก", f"w:{selected_id}:x")]])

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
            try:
                WebOfferService.validate(session, row, item, self.clock.now(), confirmed=False)
            except ValueError as exc:
                enquiry = session.get(Enquiry, item.enquiry_id)
                if not row.is_current or enquiry is None or enquiry.status in {"CANCELLED", "REJECTED"}:
                    raise
                self.gateway.send_message(self.allowed_chat_id,
                    f"คำขอ #{item.enquiry_id} · รายการ {item.line_no}\n{compact(row.product, 250)}\n"
                    f"ต้องยืนยันกับร้านก่อน · {exc}\n"
                    "เมื่อคุณยืนยันข้อมูลแล้ว กดเพิ่มเข้าใบเสนอราคาได้เลย",
                    [[("เพิ่มเข้าใบเสนอราคา", f"w:{row.id}:a")],
                     [("เปิดหน้าสินค้า", row.url)]])
                return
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
            if not ids and not web_ids:
                items = session.scalars(select(EnquiryItem).where(EnquiryItem.enquiry_id == enquiry_id).limit(2)).all()
                if len(items) == 1:
                    latest = session.scalar(select(Comparison).where(Comparison.enquiry_item_id == items[0].id)
                        .order_by(Comparison.id.desc()).limit(1))
                    if latest and latest.selected_candidate_id:
                        ids = [latest.id]
        quote = QuotationService(self.factory, self.clock).confirm_offers(ids, web_offer_ids=web_ids, enquiry_id=enquiry_id)
        self._send_quote(quote)

    def _open_manual_quote(self, enquiry_id):
        from app.config import get_settings
        from app.services.manual_quotation import manual_form_url

        if self.actor_user_id is None:
            raise ValueError("เปิดฟอร์มจาก Telegram")
        with self.factory() as session:
            enquiry = session.get(Enquiry, enquiry_id)
            if enquiry is None or enquiry.status in {"APPROVED", "REJECTED", "CANCELLED"}:
                raise ValueError("คำขอนี้ไม่พร้อมแก้ไข")
        origin = mobile_origin(self.app_base_url)
        buttons = [[("สร้าง Preview", f"n:{enquiry_id}:u")]]
        if origin:
            url = manual_form_url(get_settings(), origin, enquiry_id, self.actor_user_id, self.clock.now())
            buttons.insert(0, [("เปิดฟอร์มเพิ่มรายการเอง", url)])
        self.gateway.send_message(self.allowed_chat_id, f"คำขอ #{enquiry_id} · บันทึกแล้วกดสร้าง Preview\n"
            f"เพิ่มบรรทัดนอกคำขอในแชตได้โดยส่ง 4 บรรทัดตามตัวอย่าง\n/manual {enquiry_id}\nค่าติดตั้ง\n1\n500",
            buttons)

    def _save_manual_quote_message(self, enquiry_id, fields, message, chat_id):
        from hashlib import sha256
        from app.services.manual_quotation import ManualItemInput, change_manual_item

        parts = fields.splitlines()
        if len(parts) != 3:
            raise ValueError("หลัง /manual ให้ส่งชื่อสินค้า จำนวน และราคาขายต่อหน่วย แยกเป็น 3 บรรทัด")
        try:
            description, quantity, price = parts
            values = ManualItemInput(description=description, quantity=quantity, unit_selling_price=price)
        except ValueError as exc:
            raise ValueError("ตรวจชื่อสินค้า จำนวนเต็ม และราคาขายต่อหน่วยเป็นบาทอีกครั้ง") from exc
        key = sha256(f"telegram:{chat_id}:{message['message_id']}".encode()).hexdigest()[:32]
        change_manual_item(self.factory, self.clock, enquiry_id, self.actor, values, submission_key=key)
        self.gateway.send_message(chat_id, "เพิ่มบรรทัดนอกคำขอในฉบับร่างแล้ว",
            [[("สร้าง Preview", f"n:{enquiry_id}:u")], [("＋ เพิ่มรายการเอง", f"n:{enquiry_id}:m")]])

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
        from app.services.manual_quotation import draft_readiness
        with self.factory() as session:
            enquiry_id = session.get(Quotation, quote.quotation_id).enquiry_id
            readiness = draft_readiness(session, enquiry_id, quote.version_id)
        missing = readiness["missing"]
        covered = readiness["original_count"] - len(missing)
        summary = f"ครบตามคำขอเดิม {covered}/{readiness['original_count']} รายการ · เพิ่มนอกคำขอ {readiness['extra_count']} รายการ"
        buttons = []
        if not missing and not readiness["manual_changed"]:
            buttons.append([("✅ อนุมัติ", f"q:{quote.version_id}:a"), ("❌ ไม่อนุมัติ", f"q:{quote.version_id}:r")])
        elif missing:
            summary += "\nยังขาดรายการ " + ", ".join(map(str, missing))
        else:
            summary += "\nรายการเปลี่ยนแล้ว กรุณาสร้าง Preview ใหม่"
        buttons.append([("＋ เพิ่มรายการเอง", f"n:{enquiry_id}:m")])
        if not preview_sent:
            message_id = self.gateway.send_photo(
                self.allowed_chat_id,
                paths.preview,
                f"ใบเสนอราคา {quote.quote_number} • ฉบับ {quote.version_no}\n{summary}",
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

    def _send_once(self, key, kind, entity_type, entity_id, text, buttons=None, *, exposed=()):
        scope = self._delivery_scope.get()
        if scope:
            scope[1]()
        if self._notification_exists(key):
            return None
        message_id = self.gateway.send_message(self.allowed_chat_id, text, buttons)
        self._save_notification(key, kind, entity_type, entity_id, message_id, exposed=exposed)
        return message_id

    def _save_notification(self, key, kind, entity_type, entity_id, message_id, *, exposed=()) -> None:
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
            if exposed:
                from sqlalchemy.dialects.postgresql import insert
                session.execute(insert(TelegramNotification).values([
                    {"dedupe_key": alias, "chat_id": self.allowed_chat_id, "message_kind": "SUMMARY_ACTION",
                     "entity_type": entity, "entity_id": target_id, "telegram_message_id": message_id,
                     "status": "SENT", "created_at": now, "sent_at": now}
                    for alias, entity, target_id in exposed]).on_conflict_do_nothing(index_elements=["dedupe_key"]))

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
