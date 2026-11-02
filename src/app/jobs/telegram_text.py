from sqlalchemy import text

from app.services.jobs import InfrastructureJobError


class TelegramTextJobHandler:
    def __init__(self, service):
        self.service = service

    def __call__(self, payload):
        self.run_claimed(payload, lambda: None)

    def run_claimed(self, payload, check_active):
        request_id = int(payload["request_id"])
        engine = self.service.factory.kw["bind"]
        try:
            with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as connection:
                key = f"telegram-text:{request_id}"
                if not connection.scalar(text("SELECT pg_try_advisory_lock(hashtextextended(:key, 0))"), {"key": key}):
                    raise InfrastructureJobError("Another worker is processing this text request")
                try:
                    check_active()
                    self.service.process(request_id, check_active)
                finally:
                    connection.execute(text("SELECT pg_advisory_unlock(hashtextextended(:key, 0))"), {"key": key})
        except InfrastructureJobError:
            raise
        except Exception:
            raise InfrastructureJobError("Telegram request interpretation or sourcing interrupted") from None

    def on_exhausted(self, payload, error):
        self.service.notify_failed(int(payload["request_id"]))
