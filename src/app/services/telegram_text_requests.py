"""Translate operator text into the existing sourcing/quotation workflow."""
from datetime import timedelta

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert

from app.domain.matching import missing_requirement_fields
from app.domain.schemas import RequirementSet
from app.persistence.models import CatalogueVersion, Enquiry, EnquiryItem, EnquiryRequirement, TelegramNotification, TelegramTextRequest, WebSupplierOffer
from app.services.decisions import EnquiryDecisionService
from app.services.enquiry_report import compact, message_parts
from app.services.jobs import DurableJobQueue
from app.services.request_usage import request_model_usage
from app.services.telegram_enquiry_images import MAX_IMAGES, MAX_TOTAL_BYTES, image_references, store_images

HELP = ("ช่วยเรื่องขอใบเสนอราคาและหาราคาสินค้าได้ครับ\n"
        "ส่งภาพสินค้าหรือภาพเอกสาร PNG, JPEG, WebP หรือ GIF พร้อมคำบรรยายได้\n"
        "พิมพ์ชื่อรุ่นหรือสเปก พร้อมจำนวน หรือวางข้อความจากอีเมลได้เลย\n"
        "เช่น ขอใบเสนอราคาเมาส์ Logitech M185 จำนวน 2 ชิ้น\n"
        "เลือกร้าน สร้างและอนุมัติใบเสนอราคาใช้ปุ่มยืนยัน\n"
        "ไฟล์สต็อก/ราคาของ supplier ส่งเป็น .xlsx หรือ CSV ได้เช่นเดิม")


class _AuthorizationChanged(ValueError):
    pass


class _StoredPlanParser:
    parser_type = "CODEX_TELEGRAM"
    parser_version = "2"

    def __init__(self, plan):
        self.plan = plan

    def parse_many(self, source):
        return [RequirementSet.model_validate(item) for item in self.plan["requirements"]]


class TelegramTextRequests:
    def __init__(self, workflow):
        self.workflow = workflow
        self.factory, self.clock = workflow.factory, workflow.clock
        self.queue = workflow.job_queue or DurableJobQueue(self.factory, self.clock)
        self.interpreter = None

    def _send_once(self, row, key, text):
        if not self.workflow.team.is_allowed(row.user_id, row.chat_id):
            raise _AuthorizationChanged("Telegram request authorization changed")
        return self.workflow._send_once(f"telegram-text:{row.id}:{key}", "TELEGRAM_TEXT_REQUEST",
                                       "TELEGRAM_TEXT_REQUEST", row.id, text)

    def receive(self, message):
        text = (message.get("text") or message.get("caption") or "").strip()
        attachments = image_references(message)
        if (not text and not attachments) or len(text) > 16000 or "\x00" in text:
            raise ValueError("กรุณาส่งคำขอเป็นข้อความไม่เกิน 16,000 ตัวอักษร")
        reply = message.get("reply_to_message", {})
        reply_id = reply.get("message_id")
        now = self.clock.now()
        with self.factory.begin() as session:
            parent = None
            reference_id = None
            ambiguous_pending = False
            if reply_id:
                parent = session.scalar(select(TelegramTextRequest).where(
                    TelegramTextRequest.chat_id == self.workflow.allowed_chat_id,
                    TelegramTextRequest.message_id == reply_id))
                notification = session.scalar(select(TelegramNotification).where(
                    TelegramNotification.chat_id == self.workflow.allowed_chat_id,
                    TelegramNotification.telegram_message_id == str(reply_id)))
                if notification:
                    if notification.entity_type == "TELEGRAM_TEXT_REQUEST":
                        parent = session.get(TelegramTextRequest, notification.entity_id)
                    elif notification.entity_type == "ENQUIRY":
                        reference_id = notification.entity_id
                    elif notification.entity_type == "WEB_OFFER":
                        offer = session.get(WebSupplierOffer, notification.entity_id)
                        item = session.get(EnquiryItem, offer.enquiry_item_id) if offer else None
                        reference_id = item.enquiry_id if item else None
            else:
                pending = session.scalars(select(TelegramTextRequest).where(
                    TelegramTextRequest.chat_id == self.workflow.allowed_chat_id,
                    TelegramTextRequest.user_id == message["from"]["id"],
                    TelegramTextRequest.status == "WAITING_INPUT",
                    TelegramTextRequest.updated_at >= now - timedelta(hours=24))).all()
                if len(pending) == 1:
                    parent = pending[0]
                ambiguous_pending = len(pending) > 1
            if parent:
                reference_id = parent.enquiry_id
            quoted = reply.get("text") if not reply.get("from", {}).get("is_bot", True) and not parent else None
            row_id = session.scalar(insert(TelegramTextRequest).values(
                chat_id=self.workflow.allowed_chat_id, user_id=message["from"]["id"],
                message_id=message["message_id"], original_text=text, quoted_text=quoted[:16000] if quoted else None,
                attachments_json=attachments, error_message="MULTIPLE_PENDING" if ambiguous_pending else None,
                parent_request_id=parent.id if parent else None, reference_enquiry_id=reference_id,
                status="QUEUED", created_at=now, updated_at=now)
                .on_conflict_do_nothing(constraint="uq_telegram_text_message").returning(TelegramTextRequest.id))
            if row_id is None:
                return
            self.queue.enqueue_in_session(session, "PROCESS_TELEGRAM_TEXT", {"request_id": row_id, "actor_user_id": message["from"]["id"]},
                entity_type="TELEGRAM_TEXT_REQUEST", entity_id=row_id, dedupe_key=f"TELEGRAM_TEXT:{row_id}")
            row = session.get(TelegramTextRequest, row_id)
        self._send_once(row, "received", "รับคำขอแล้ว กำลังตรวจสินค้า")

    def _context(self, session, row):
        requirements = []
        original_text = None
        questions, messages, reference_images = [], [], []
        message_budget = 32000
        seen = {row.id}
        parent_id = row.parent_request_id
        for _ in range(20):
            if not parent_id or parent_id in seen:
                break
            parent = session.get(TelegramTextRequest, parent_id)
            if parent is None or parent.chat_id != row.chat_id:
                break
            seen.add(parent.id)
            if original_text is None:
                original_text = parent.original_text
                questions = self._questions(parent.plan_json or {})
            if not requirements:
                requirements = (parent.plan_json or {}).get("requirements", [])
            if message_budget:
                excerpt = parent.original_text[:min(message_budget, 16000)]
                messages.append({"message": excerpt})
                message_budget -= len(excerpt)
            reference_images.extend(parent.attachments_json or [])
            parent_id = parent.parent_request_id
        if row.reference_enquiry_id:
            enquiry = session.get(Enquiry, row.reference_enquiry_id)
            original_text = enquiry.original_text if enquiry else original_text
            records = session.scalars(select(EnquiryRequirement).join(EnquiryItem,
                EnquiryItem.id == EnquiryRequirement.enquiry_item_id).where(
                EnquiryItem.enquiry_id == row.reference_enquiry_id).order_by(EnquiryItem.line_no)).all()
            requirements = [{**record.raw_extraction_json.get("requirements", {}), "raw_extraction": {
                key: value for key, value in record.raw_extraction_json.items() if key not in {"requirements", "decision"}}}
                for record in records]
            questions = self._questions({"requirements": requirements})
        current_images = [a for a in (row.attachments_json or []) if a.get("stored_path") and a.get("sha256")]
        images, hashes = [], {a["sha256"] for a in current_images}
        total = sum(a.get("file_size", 0) for a in current_images)
        frame_total = sum(a.get("frame_count", 1) for a in current_images)
        for attachment in reference_images:
            if not attachment.get("sha256") or not attachment.get("stored_path") or attachment["sha256"] in hashes:
                continue
            if frame_total + attachment.get("frame_count", 1) > MAX_IMAGES or total + attachment.get("file_size", 0) > MAX_TOTAL_BYTES:
                raise ValueError("ภาพอ้างอิงเกินกำหนด กรุณาเริ่มคำขอใหม่ไม่เกิน 10 ภาพ รวม 40 MB")
            images.append(attachment)
            total += attachment.get("file_size", 0)
            frame_total += attachment.get("frame_count", 1)
            hashes.add(attachment["sha256"])
        version = session.scalar(select(CatalogueVersion).where(CatalogueVersion.is_current.is_(True),
                                                               CatalogueVersion.status == "COMPLETED"))
        catalogue = EnquiryDecisionService(self.factory, self.clock)._catalogue_context(session, version.id,
            query_text=" ".join(filter(None, [row.original_text, row.quoted_text, original_text]))) if version else {}
        return {"message": row.original_text, "quoted_customer_text": row.quoted_text,
                "reference_requirements": requirements, "reference_customer_text": original_text,
                "reference_messages": list(reversed(messages)), "reference_clarification_questions": questions,
                "image_attachments": current_images, "reference_image_attachments": images,
                "multiple_pending_requests": row.error_message == "MULTIPLE_PENDING", "catalogue_context": catalogue}

    @staticmethod
    def _questions(plan):
        questions = [q.strip() for q in plan.get("clarification_questions", []) if isinstance(q, str) and q.strip()]
        labels = {"quantity": "จำนวนกี่ชิ้น", "exact_sku": "รหัสสินค้าหรือรุ่นที่ต้องการ", "category": "ประเภทสินค้า"}
        for index, item in enumerate(plan.get("requirements", []), 1):
            req = RequirementSet.model_validate(item)
            missing = [key for key in missing_requirement_fields(req) if key != "clarification_questions"]
            if missing:
                questions.append(f"รายการ {index} ({compact(req.exact_sku or req.extra_constraints.get('model') or req.category or 'ยังไม่ระบุสินค้า', 100)}): "
                                 + ", ".join(labels.get(key, key) for key in missing))
            questions.extend(q.strip() for q in req.raw_extraction.get("clarification_questions", [])
                             if isinstance(q, str) and q.strip())
        return list(dict.fromkeys(questions))

    def _wait(self, row, questions, catalogue_hints=()):
        for index, part in enumerate(message_parts(["คำขอยังต้องการข้อมูลเพิ่ม", *catalogue_hints, *questions,
                "กด Reply ที่ข้อความนี้แล้วตอบได้เลยครับ"])):
            self._send_once(row, f"question:{index}", part)
        with self.factory.begin() as session:
            stored = session.get(TelegramTextRequest, row.id, with_for_update=True)
            stored.plan_json = {**(stored.plan_json or {}), "clarification_questions": questions}
            stored.status, stored.updated_at = "WAITING_INPUT", self.clock.now()
            if stored.parent_request_id and stored.plan_json.get("uses_reference"):
                parent = session.get(TelegramTextRequest, stored.parent_request_id, with_for_update=True)
                if parent and parent.status == "WAITING_INPUT":
                    parent.status, parent.updated_at = "SUPERSEDED", self.clock.now()

    def process(self, request_id, check_active):
        with self.factory() as session:
            row = session.get(TelegramTextRequest, request_id)
            actor_id = row.user_id
            chat_id = row.chat_id
        def active():
            check_active()
            if not self.workflow.team.is_allowed(actor_id, chat_id):
                raise _AuthorizationChanged("Telegram request authorization changed")
        token = self.workflow._actor.set(actor_id)
        delivery_token = self.workflow._delivery_scope.set((chat_id, active))
        try:
            active()
            self._process(request_id, active)
        except _AuthorizationChanged:
            with self.factory.begin() as session:
                stored = session.get(TelegramTextRequest, request_id, with_for_update=True)
                stored.status, stored.updated_at = "REJECTED", self.clock.now()
                stored.error_message = "Telegram request authorization changed"
        finally:
            self.workflow._delivery_scope.reset(delivery_token)
            self.workflow._actor.reset(token)

    def _process(self, request_id, check_active):
        with self.factory() as session:
            row = session.get(TelegramTextRequest, request_id)
            if row.status in {"COMPLETED", "WAITING_INPUT", "OTHER", "SUPERSEDED", "REJECTED"}:
                return
            plan = row.plan_json
        if not plan and row.attachments_json:
            try:
                attachments = store_images(self.workflow.gateway, self.workflow.output_dir, row.id, row.attachments_json)
            except ValueError as exc:
                self._wait(row, [str(exc)])
                return
            check_active()
            with self.factory.begin() as session:
                stored = session.get(TelegramTextRequest, request_id, with_for_update=True)
                stored.attachments_json = attachments
        try:
            with self.factory() as session:
                row = session.get(TelegramTextRequest, request_id)
                source = self._context(session, row)
        except ValueError as exc:
            self._wait(row, [str(exc)])
            return
        if not plan:
            if self.interpreter is None:
                from app.config import get_settings
                from app.parsers.codex_telegram import CodexTelegramParser
                config = get_settings()
                self.interpreter = CodexTelegramParser(config.codex_cli_path, config.codex_timeout_seconds,
                    model=config.codex_enquiry_model, reasoning_effort=config.codex_enquiry_reasoning_effort)
            with request_model_usage(self.factory, self.clock, f"TELEGRAM-{row.chat_id}-{row.message_id}"):
                plan = self.interpreter.interpret(source)
            check_active()
            with self.factory.begin() as session:
                stored = session.get(TelegramTextRequest, request_id, with_for_update=True)
                stored.plan_json = plan
                if not plan.get("uses_reference"):
                    stored.parent_request_id = stored.reference_enquiry_id = None
        if plan["intent"] == "unclear":
            questions = self._questions(plan) or ["กรุณาระบุสินค้ารุ่นหรือสเปกอะไร จำนวนกี่ชิ้นครับ"]
            if source["multiple_pending_requests"]:
                questions = ["มีหลายคำขอที่รอข้อมูล กรุณากด Reply ที่คำถามของคำขอที่ต้องการตอบ"]
            self._wait(row, questions)
            return
        if plan["intent"] != "request":
            text = HELP if plan["intent"] == "other" else (
                "กรุณาระบุว่าสินค้ารุ่นหรือสเปกอะไร จำนวนกี่ชิ้นครับ\n"
                "หากพูดถึงคำขอก่อนหน้า ให้กด Reply ที่ข้อความของคำขอนั้น\n"
                "หากมีหลายรายการ กรุณาแบ่งข้อความละไม่เกิน 20 รายการ\n"
                "การเลือกร้านและอนุมัติใบเสนอราคาใช้ปุ่มยืนยันด้านล่างผลค้นหา")
            self._send_once(row, "help", text)
            with self.factory.begin() as session:
                stored = session.get(TelegramTextRequest, request_id, with_for_update=True)
                stored.status, stored.updated_at = "OTHER", self.clock.now()
            return
        questions = self._questions(plan)
        if questions:
            hints = []
            references = source["catalogue_context"].get("product_references", [])
            for line, requirement in enumerate(plan.get("requirements", []), 1):
                code = requirement.get("exact_sku") or (requirement.get("extra_constraints") or {}).get("model")
                if not isinstance(code, str) or not code.strip() or requirement.get("quantity") is not None:
                    continue
                matches = [ref for ref in references if code.strip().casefold() in {
                    str(value).strip().casefold() for value in (ref.get("sku_normalized"), ref.get("manufacturer_part_number"),
                    ref.get("model"), *ref.get("matched_aliases", [])) if value}]
                brand = requirement.get("brand")
                if brand:
                    matches = [ref for ref in matches if str(ref.get("brand", "")).casefold() == brand.casefold()]
                if matches:
                    names = [compact(" ".join(filter(None, (ref.get("category"), ref.get("brand"),
                        ref.get("sku_normalized")))), 100) for ref in matches[:3]]
                    hints.append(f"รายการ {line} พบในแค็ตตาล็อก: " + ", ".join(names))
            self._wait(row, questions, hints)
            return
        parser = _StoredPlanParser(plan)
        results = EnquiryDecisionService(self.factory, self.clock, parser=parser, research_queue=self.queue).process_enquiries({
            "request_id": f"TELEGRAM-{row.chat_id}-{row.message_id}",
            "subject": "คำขอจาก Telegram", "body": row.original_text + (
                "\n\nข้อความลูกค้าที่อ้างอิง:\n" + row.quoted_text if row.quoted_text else ""), "language": "th"})
        check_active()
        enquiry_id = results[0].enquiry_id
        with self.factory.begin() as session:
            stored = session.get(TelegramTextRequest, request_id, with_for_update=True)
            stored.enquiry_id = enquiry_id
            self.workflow._event(session, "ENQUIRY", enquiry_id, "TELEGRAM_TEXT_PROCESSED")
            if stored.parent_request_id and plan.get("uses_reference"):
                parent = session.get(TelegramTextRequest, stored.parent_request_id, with_for_update=True)
                if parent.status == "WAITING_INPUT":
                    parent.status = "SUPERSEDED"
        self.workflow.deliver_enquiry_results(results, check_active=check_active)
        check_active()
        with self.factory.begin() as session:
            stored = session.get(TelegramTextRequest, request_id, with_for_update=True)
            stored.status, stored.updated_at = "COMPLETED", self.clock.now()

    def notify_failed(self, request_id):
        with self.factory.begin() as session:
            row = session.get(TelegramTextRequest, request_id, with_for_update=True)
            if row.status in {"COMPLETED", "WAITING_INPUT", "OTHER", "SUPERSEDED", "REJECTED"}:
                return
            if not self.workflow.team.is_allowed(row.user_id, row.chat_id):
                row.status, row.updated_at = "REJECTED", self.clock.now()
                return
            row.status, row.updated_at = "FAILED", self.clock.now()
            row.error_message = "Telegram request processing interrupted"
        self._send_once(row, "failed", "ยังอ่านคำขอหรือส่งผลค้นหาไม่สำเร็จครับ กรุณาลองส่งข้อความใหม่ ข้อมูลราคาและสต็อกจะไม่ถูกเติมขึ้นเอง")
