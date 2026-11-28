"""Durable supplier-file review and explicit publication from Telegram."""
from hashlib import sha256
from pathlib import Path, PureWindowsPath

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert

from app.importers.mapped_supplier import FIELDS, LABELS, MappedSupplierImporter, inspect_tables
from app.importers.normalization import json_safe, observation_hash
from app.importers.registry import ImporterRegistry
from app.persistence.models import AuditEvent, Supplier, TelegramSupplierUpload
from app.services.enquiry_report import compact, message_parts
from app.services.imports import SupplierImportService
from app.services.jobs import DurableJobQueue

MAX_BYTES = 20 * 1024 * 1024
EDITABLE = {"SUPPLIER", "NAMING", "EDITING", "READY"}


class TelegramSupplierImports:
    def __init__(self, workflow):
        self.workflow = workflow
        self.factory, self.clock, self.gateway = workflow.factory, workflow.clock, workflow.gateway
        self.queue = workflow.job_queue or DurableJobQueue(self.factory, self.clock)
        self.directory = (workflow.output_dir / "supplier-uploads").resolve()

    def _send_once(self, key, upload_id, text, buttons=None):
        return self.workflow._send_once(f"supply:{upload_id}:{key}", "SUPPLIER_UPLOAD",
                                       "TELEGRAM_SUPPLIER_UPLOAD", upload_id, text, buttons)

    def _get(self, session, upload_id, *, revision=None, editable=False):
        row = session.get(TelegramSupplierUpload, upload_id, with_for_update=True)
        if row is None or row.chat_id != self.workflow.allowed_chat_id:
            raise ValueError("ไม่พบไฟล์ที่ส่งไว้")
        if revision is not None and row.revision != revision:
            raise ValueError("ปุ่มนี้เป็นข้อมูลก่อนแก้คอลัมน์ กรุณาใช้ข้อความตัวอย่างล่าสุด")
        if editable and row.status not in EDITABLE:
            raise ValueError("ไฟล์นี้นำเข้า ยกเลิก หรือกำลังประมวลผลแล้ว กรุณาส่งไฟล์ใหม่หากต้องการแก้")
        return row

    def _enqueue(self, session, row, phase):
        self.queue.enqueue_in_session(session, "TELEGRAM_SUPPLIER_UPLOAD",
            {"upload_id": row.id, "phase": phase, "revision": row.revision,
             "actor_user_id": self.workflow.actor_user_id},
            entity_type="TELEGRAM_SUPPLIER_UPLOAD", entity_id=row.id,
            dedupe_key=f"TELEGRAM_SUPPLY:{row.id}:{phase}:{row.revision}")

    @staticmethod
    def mapping_hash(row):
        return observation_hash({"table": row.tables_json[row.table_index], "mapping": row.mapping_json})

    def receive(self, message):
        document = message["document"]
        filename = PureWindowsPath(str(document.get("file_name", ""))).name
        filename = Path(filename).name
        if (Path(filename).suffix.lower() not in {".xlsx", ".csv"} or not filename
                or any(ord(c) < 32 or c in '<>:"|?*' for c in filename) or len(filename) > 180
                or filename.split(".", 1)[0].upper() in {"CON", "PRN", "AUX", "NUL", *[f"COM{i}" for i in range(1, 10)], *[f"LPT{i}" for i in range(1, 10)]}):
            raise ValueError("ส่งเป็นไฟล์ Excel .xlsx หรือ CSV โดยใช้ชื่อไฟล์ไม่เกิน 180 ตัวอักษร")
        if not document.get("file_id") or document.get("file_size", 0) > MAX_BYTES:
            raise ValueError("รองรับไฟล์ไม่เกิน 20 MB")
        now = self.clock.now()
        with self.factory.begin() as session:
            upload_id = session.scalar(insert(TelegramSupplierUpload).values(
                chat_id=self.workflow.allowed_chat_id, user_id=message["from"]["id"],
                message_id=message["message_id"], file_id=document["file_id"], filename=filename,
                status="RECEIVED", created_at=now, updated_at=now)
                .on_conflict_do_nothing(constraint="uq_telegram_supplier_message").returning(TelegramSupplierUpload.id))
            if upload_id is None:
                return
            row = session.get(TelegramSupplierUpload, upload_id)
            self._enqueue(session, row, "prepare")
        self._send_once("received", upload_id, f"รับไฟล์ {filename} แล้ว กำลังอ่านตารางเพื่อให้เลือก supplier และตรวจตัวอย่างก่อนนำเข้า")

    def handle_text(self, message):
        reply_id = message.get("reply_to_message", {}).get("message_id")
        if not reply_id:
            return False
        with self.factory.begin() as session:
            candidates = session.scalars(select(TelegramSupplierUpload).where(
                TelegramSupplierUpload.chat_id == self.workflow.allowed_chat_id,
                TelegramSupplierUpload.status == "NAMING").with_for_update()).all()
            matching = [r for r in candidates if r.reply_message_id == reply_id]
            if len(matching) != 1:
                return False
            row = matching[0]
            row.reviewed_by_user_id = self.workflow.actor_user_id
            name = " ".join(message.get("text", "").split())
            if not 1 <= len(name) <= 120 or name.startswith("/"):
                raise ValueError("กรุณาระบุชื่อ supplier ความยาว 1–120 ตัวอักษร")
            supplier = session.scalar(select(Supplier).where(func.lower(Supplier.name) == name.lower()).order_by(Supplier.id))
            if supplier is None:
                code = "TG-" + sha256(name.casefold().encode()).hexdigest()[:20].upper()
                session.execute(insert(Supplier).values(code=code, name=name, importer_key="TELEGRAM_MAPPED",
                    is_active=False, created_at=self.clock.now(), updated_at=self.clock.now())
                    .on_conflict_do_nothing(index_elements=[Supplier.code]))
                supplier = session.scalar(select(Supplier).where(Supplier.code == code))
            row.supplier_id, row.status = supplier.id, "EDITING"
            row.revision += 1
            row.updated_at = self.clock.now()
            self._enqueue(session, row, "preview")
            return True

    def action(self, action):
        upload_id, args = action.entity_id, action.arguments
        if action.action == "mapping":
            field, revision = args
            with self.factory.begin() as session:
                row = self._get(session, upload_id, revision=revision, editable=True)
                row.reviewed_by_user_id = self.workflow.actor_user_id
                if not 0 <= field < len(FIELDS):
                    raise ValueError("ไม่พบฟิลด์ที่เลือก")
                headers = row.tables_json[row.table_index]["headers"]
            buttons = [[(compact(header or f"คอลัมน์ {i + 1}", 60), f"i:{upload_id}:h:{field}:{i + 1}:{revision}")]
                       for i, header in enumerate(headers)]
            if FIELDS[field] == 'cost':
                buttons.insert(0, [('ใช้ต้นทุนทดสอบ 1,000 บาททุกรายการ', f'i:{upload_id}:v:{revision}')])
            buttons.append([("ไม่ใช้คอลัมน์นี้", f"i:{upload_id}:h:{field}:0:{revision}")])
            # Keep each keyboard comfortably below Telegram's button limits.
            for start in range(0, len(buttons), 40):
                self.gateway.send_message(self.workflow.allowed_chat_id, f"เลือกคอลัมน์สำหรับ {LABELS[field]}", buttons[start:start + 40])
            return
        if action.action == "new_supplier":
            with self.factory.begin() as session:
                row = self._get(session, upload_id, editable=True)
                row.reviewed_by_user_id = self.workflow.actor_user_id
                row.status = "NAMING"
                row.revision += 1
                message_id = self.gateway.send_message(self.workflow.allowed_chat_id,
                    f"ไฟล์ #{upload_id}: กด Reply ข้อความนี้แล้วพิมพ์ชื่อ supplier ใหม่")
                row.reply_message_id = int(message_id)
            return
        with self.factory.begin() as session:
            revision = args[-1] if action.action in {"table", "column", "confirm", "test_cost"} else None
            row = self._get(session, upload_id, revision=revision, editable=True)
            if action.action != "confirm":
                row.reviewed_by_user_id = self.workflow.actor_user_id
            if action.action == "cancel":
                row.status = "CANCELLED"
            elif action.action == "confirm":
                if (row.status != "READY" or row.preview_json.get("revision") != row.revision
                        or not row.preview_json.get("rows_valid")
                        or row.preview_json.get("mapping_sha256") != self.mapping_hash(row)):
                    raise ValueError("กรุณาตรวจตัวอย่างล่าสุดและเลือกคอลัมน์ที่จำเป็นให้ครบก่อน")
                if not self.workflow._notification_exists(f"supply:{upload_id}:preview:{row.revision}:complete"):
                    raise ValueError("ต้องได้รับตัวอย่างครบก่อนยืนยันนำเข้า")
                row.status = "IMPORTING"
                row.confirmed_by_user_id = self.workflow.actor_user_id
                self._enqueue(session, row, "import")
            else:
                if action.action == "supplier":
                    supplier = session.get(Supplier, args[0])
                    if supplier is None:
                        raise ValueError("ไม่พบ supplier")
                    row.supplier_id = supplier.id
                elif action.action == "table":
                    index = args[0]
                    if not 0 <= index < len(row.tables_json):
                        raise ValueError("ไม่พบตารางที่เลือก")
                    row.table_index = index
                    row.mapping_json = row.tables_json[index]["mapping"]
                elif action.action == "column":
                    field, column, revision = args
                    if not 0 <= field < len(FIELDS) or not 0 <= column <= len(row.tables_json[row.table_index]["headers"]):
                        raise ValueError("ไม่พบคอลัมน์ที่เลือก")
                    mapping = dict(row.mapping_json)
                    if column:
                        mapping = {key: None if value == column - 1 else value for key, value in mapping.items()}
                    mapping[FIELDS[field]] = column - 1 if column else None
                    row.mapping_json = mapping
                elif action.action == 'test_cost':
                    row.mapping_json = {**row.mapping_json, 'cost': {'fixed_thb': '1000'}}
                else:
                    raise ValueError("คำสั่งนำเข้าไม่ถูกต้อง")
                row.status = "EDITING"
                row.revision += 1
                row.preview_json = {}
                self._enqueue(session, row, "preview")
            row.updated_at = self.clock.now()

    def prepare(self, upload_id, check_active):
        with self.factory() as session:
            row = session.get(TelegramSupplierUpload, upload_id)
            if row.status == "SUPPLIER":
                self.send_suppliers(upload_id)
                return
            if row.status != "RECEIVED":
                return
            filename, file_id = row.filename, row.file_id
        content = self.gateway.download_file(file_id, max_bytes=MAX_BYTES)
        if not content:
            raise ValueError("ไฟล์ว่าง กรุณาส่งไฟล์ที่มีตารางสินค้า")
        folder = self.directory / str(upload_id)
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / filename
        temporary = folder / "download.part"
        temporary.write_bytes(content)
        temporary.replace(path)
        with self.factory.begin() as session:
            row = session.get(TelegramSupplierUpload, upload_id, with_for_update=True)
            row.stored_path, row.file_sha256 = str(path), sha256(content).hexdigest()
        tables = inspect_tables(path)
        check_active()
        with self.factory.begin() as session:
            row = session.get(TelegramSupplierUpload, upload_id, with_for_update=True)
            if row.status != "RECEIVED":
                return
            row.stored_path, row.file_sha256 = str(path), sha256(content).hexdigest()
            row.tables_json, row.mapping_json = tables, tables[0]["mapping"]
            row.status, row.updated_at = "SUPPLIER", self.clock.now()
        self.send_suppliers(upload_id)

    def send_suppliers(self, upload_id):
        with self.factory() as session:
            row = session.get(TelegramSupplierUpload, upload_id)
            suppliers = session.scalars(select(Supplier).where(Supplier.is_active.is_(True)).order_by(Supplier.name)).all()
            buttons = [[(compact(s.name, 60), f"i:{upload_id}:s:{s.id}")] for s in suppliers]
            buttons += [[("เพิ่ม supplier ใหม่", f"i:{upload_id}:n")], [("ยกเลิก", f"i:{upload_id}:x")]]
            for start in range(0, len(buttons), 40):
                self._send_once(f"suppliers:{start}", upload_id,
                    f"ไฟล์ #{upload_id}: {row.filename}\nไฟล์นี้เป็นของ supplier ใด?", buttons[start:start + 40])

    def _importer(self, row, code):
        path = Path(row.stored_path)
        if not path.is_file() or sha256(path.read_bytes()).hexdigest() != row.file_sha256:
            raise ValueError("ไฟล์ต้นฉบับเปลี่ยนไป กรุณาส่งไฟล์ใหม่")
        return MappedSupplierImporter(code, row.tables_json[row.table_index], row.mapping_json, row.created_at)

    def preview(self, upload_id, revision, check_active):
        with self.factory() as session:
            row = session.get(TelegramSupplierUpload, upload_id)
            if row.revision != revision or row.status not in EDITABLE:
                return
            if not row.supplier_id:
                self.send_suppliers(upload_id)
                return
            supplier = session.get(Supplier, row.supplier_id)
            table, mapping = row.tables_json[row.table_index], row.mapping_json
            summary = {"revision": revision, "mapping_sha256": self.mapping_hash(row),
                       "rows_valid": 0, "rows_invalid": 0, "rows_seen": 0, "sample": [], "errors": []}
            try:
                importer = self._importer(row, supplier.code)
                for raw in importer.parse(Path(row.stored_path)):
                    item = importer.normalize(raw)
                    summary["rows_seen"] += 1
                    summary["rows_valid" if item.is_valid else "rows_invalid"] += 1
                    if len(summary["sample"]) < 5:
                        summary["sample"].append({"sheet": item.source_sheet, "row": item.source_row,
                            "sku": item.sku_normalized, "cost": str(item.unit_cost_thb), "stock": item.stock_qty})
                    if not item.is_valid and len(summary["errors"]) < 5:
                        summary["errors"].append(f"{item.source_sheet}:{item.source_row} " + ", ".join(item.validation_codes))
                if not summary["rows_valid"]:
                    summary["error"] = "ยังไม่มีแถวที่ใช้เสนอราคาได้ กรุณาตรวจคอลัมน์ ราคา และสต็อก"
            except ValueError as exc:
                summary["error"] = str(exc)
            text = [f"ตรวจไฟล์ #{upload_id} · {row.filename}", f"Supplier: {supplier.name}",
                    "ชีตที่จะนำเข้า: " + ", ".join(s["name"] for s in table["sheets"])]
            for field, label in zip(FIELDS, LABELS):
                column = mapping.get(field)
                source = (f"ต้นทุนทดสอบคงที่ {column.get('fixed_thb', 'ไม่ถูกต้อง')} บาทต่อหน่วย" if isinstance(column, dict)
                    else table['headers'][column] if column is not None else 'ยังไม่เลือก')
                text.append(f'{label} ← {source}')
            if isinstance(mapping.get('cost'), dict):
                summary['cost_override'] = mapping['cost']
            text += [f"ทั้งหมด {summary['rows_seen']} แถว · ผ่าน {summary['rows_valid']} · ไม่ผ่าน {summary['rows_invalid']}",
                     *[f"{s['sheet']}:{s['row']} | {compact(s['sku'], 80)} | ทุน {s['cost']} | สต็อก {s['stock']}" for s in summary["sample"]],
                     *summary["errors"]]
            if summary.get("error"):
                text.append(summary["error"])
            text += ["ยืนยันว่าราคาเป็นบาท (THB) และเป็นต้นทุนต่อหน่วย",
                     "ถ้าไม่มีวันที่ในไฟล์ จะใช้เวลารับไฟล์ พร้อมระบุว่าไม่ใช่วันที่ supplier เผยแพร่",
                     "นำเข้าแล้วจะแทนที่ชุดสต็อกปัจจุบันเฉพาะ supplier นี้ด้วยชีตที่เลือก แถวที่ไม่ผ่านจะเก็บไว้แต่ไม่ใช้เสนอราคา"]
            if not supplier.is_active:
                text.append("Supplier นี้จะเปิดใช้งานเมื่อยืนยันนำเข้า")
            buttons = [[(f"แก้ {label}", f"i:{upload_id}:m:{i}:{revision}")] for i, label in enumerate(LABELS)]
            if mapping.get('cost') is None:
                buttons.insert(0, [('ใช้ต้นทุนทดสอบ 1,000 บาททุกรายการ', f'i:{upload_id}:v:{revision}')])
            if len(row.tables_json) > 1:
                buttons += [[("ใช้ชีต: " + compact(", ".join(s["name"] for s in group["sheets"]), 40),
                              f"i:{upload_id}:t:{i}:{revision}")] for i, group in enumerate(row.tables_json)]
            if summary["rows_valid"] and not summary.get("error"):
                buttons.insert(0, [("ยืนยันต้นทุน THB และนำเข้า", f"i:{upload_id}:c:{revision}")])
            buttons += [[("เปลี่ยน supplier / เพิ่มใหม่", f"i:{upload_id}:n")], [("ยกเลิก", f"i:{upload_id}:x")]]
        check_active()
        with self.factory.begin() as session:
            row = session.get(TelegramSupplierUpload, upload_id, with_for_update=True)
            if row.revision != revision or row.status not in EDITABLE:
                return
            row.preview_json, row.status = summary, "READY" if summary["rows_valid"] and not summary.get("error") else "EDITING"
        for index, part in enumerate(message_parts(text)):
            self._send_once(f"preview:{revision}:{index}", upload_id, part)
        self._send_once(f"preview:{revision}:complete", upload_id, "ตรวจตัวอย่างด้านบนแล้วเลือกคำสั่ง", buttons)

    def publish(self, upload_id, revision, check_active):
        with self.factory() as session:
            row = session.get(TelegramSupplierUpload, upload_id)
            if row.status == "COMPLETED":
                self._send_completed(row)
                return
            if row.status != "IMPORTING" or row.revision != revision:
                return
            supplier = session.get(Supplier, row.supplier_id)
            importer = self._importer(row, supplier.code)
            mapping_hash = self.mapping_hash(row)
            if row.preview_json.get("mapping_sha256") != mapping_hash:
                raise ValueError("การจับคู่คอลัมน์เปลี่ยนไป กรุณาตรวจตัวอย่างใหม่")
            registry = ImporterRegistry()
            registry.register(importer)
            path = Path(row.stored_path)
        check_active()
        def completed(session, result):
            check_active()
            row = session.get(TelegramSupplierUpload, upload_id, with_for_update=True)
            if row.status != "IMPORTING" or row.revision != revision:
                raise ValueError("สถานะการตรวจไฟล์เปลี่ยนไป กรุณาส่งไฟล์ใหม่")
            row.supplier_import_id, row.status = result.import_id, "COMPLETED"
            row.updated_at = self.clock.now()
            session.add(AuditEvent(entity_type="SUPPLIER_IMPORT", entity_id=result.import_id,
                action="TELEGRAM_SUPPLIER_IMPORT", actor_type="TELEGRAM_USER",
                actor_identifier=str(row.confirmed_by_user_id if row.confirmed_by_user_id is not None else row.user_id),
                after_json=result.model_dump(mode="json"), metadata_json={"upload_id": row.id,
                    "uploader_user_id": row.user_id, "reviewed_by_user_id": row.reviewed_by_user_id,
                    "file_sha256": row.file_sha256, "mapping_sha256": mapping_hash,
                    "mapping": row.mapping_json, "preview": json_safe(row.preview_json)}, created_at=self.clock.now()))
        from app.services.jobs import DurableJobQueue
        SupplierImportService(self.factory, self.clock, registry,
            research_queue=DurableJobQueue(self.factory, self.clock)).import_file(supplier.code, path,
            mapping_sha256=mapping_hash, activate_supplier=True, on_completed=completed)
        with self.factory() as session:
            self._send_completed(session.get(TelegramSupplierUpload, upload_id))

    def _send_completed(self, row):
        from app.persistence.models import SupplierImport
        with self.factory() as session:
            result = session.get(SupplierImport, row.supplier_import_id)
            supplier = session.get(Supplier, row.supplier_id)
            text = (f"นำเข้า {row.filename} → {supplier.name} เรียบร้อย\n"
                    f"ทั้งหมด {result.rows_seen} · ผ่าน {result.rows_valid} · ไม่ผ่าน {result.rows_invalid}\n"
                    f"แถวซ้ำ {result.rows_duplicate} · ข้อมูลขัดกัน {result.rows_conflict}\n"
                    "เก็บไฟล์ต้นฉบับและรายละเอียดการนำเข้าไว้แล้ว")
        from app.services.mobile_links import mobile_origin
        origin = mobile_origin(self.workflow.app_base_url)
        self._send_once("completed", row.id, text,
            [[("ดูผลนำเข้า", origin + f"/imports/{row.supplier_import_id}")]] if origin else None)
