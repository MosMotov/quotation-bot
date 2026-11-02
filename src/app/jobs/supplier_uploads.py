from sqlalchemy import text

from app.persistence.models import TelegramSupplierUpload
from app.services.jobs import DomainJobError, InfrastructureJobError


class SupplierUploadJobHandler:
    def __init__(self, service):
        self.service = service

    def __call__(self, payload):
        self.run_claimed(payload, lambda: None)

    def run_claimed(self, payload, check_active):
        upload_id = int(payload["upload_id"])
        engine = self.service.factory.kw["bind"]
        try:
            with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as connection:
                key = f"telegram-supply:{upload_id}"
                if not connection.scalar(text("SELECT pg_try_advisory_lock(hashtextextended(:key, 0))"), {"key": key}):
                    raise InfrastructureJobError("Supplier file is still being processed")
                try:
                    check_active()
                    with self.service.factory() as session:
                        row = session.get(TelegramSupplierUpload, upload_id)
                        failure = row.error_message if row and row.status == "FAILED" else None
                    if failure:
                        self._failed(upload_id, failure)
                        raise DomainJobError("Supplier upload validation failed")
                    if payload["phase"] == "prepare":
                        self.service.prepare(upload_id, check_active)
                    elif payload["phase"] == "preview":
                        self.service.preview(upload_id, int(payload["revision"]), check_active)
                    elif payload["phase"] == "import":
                        self.service.publish(upload_id, int(payload["revision"]), check_active)
                    else:
                        raise ValueError("คำสั่งนำเข้าไม่ถูกต้อง")
                finally:
                    connection.execute(text("SELECT pg_advisory_unlock(hashtextextended(:key, 0))"), {"key": key})
        except ValueError as exc:
            self._failed(upload_id, str(exc))
            raise DomainJobError("Supplier upload validation failed") from None
        except (InfrastructureJobError, DomainJobError):
            raise
        except Exception:
            raise InfrastructureJobError("Supplier file processing or Telegram delivery interrupted") from None

    def on_exhausted(self, payload, error):
        self._failed(int(payload["upload_id"]), "ประมวลผลไม่สำเร็จ กรุณาส่งไฟล์อีกครั้ง")

    def _failed(self, upload_id, reason):
        with self.service.factory.begin() as session:
            row = session.get(TelegramSupplierUpload, upload_id, with_for_update=True)
            if row is None or row.status in {"COMPLETED", "CANCELLED"}:
                return
            if row.status == "FAILED" and row.error_message:
                reason = row.error_message
            row.status, row.error_message = "FAILED", reason[:500]
            row.updated_at = self.service.clock.now()
        try:
            self.service._send_once("failed", upload_id, f"ยังนำเข้าไฟล์ #{upload_id} ไม่สำเร็จ\n{reason[:500]}\nข้อมูลเดิมยังใช้ได้ กรุณาตรวจไฟล์แล้วส่งใหม่")
        except Exception:
            raise InfrastructureJobError("Could not deliver supplier-file failure notification") from None
