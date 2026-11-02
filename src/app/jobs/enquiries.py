import logging

from sqlalchemy import text

from app.services.jobs import DomainJobError, InfrastructureJobError

logger = logging.getLogger(__name__)


class EnquiryJobHandler:
    def __init__(self, workflow):
        self.workflow = workflow

    def __call__(self, payload):
        self.run_claimed(payload, lambda: None)

    def on_exhausted(self, payload, error):
        self.workflow.notify_enquiry_failed(int(payload["email_id"]))

    def run_claimed(self, payload, check_active):
        email_id = int(payload["email_id"])
        try:
            engine = self.workflow.factory.kw["bind"]
            # Session-level lock serializes a recovered job without a long transaction.
            with engine.connect().execution_options(
                isolation_level="AUTOCOMMIT"
            ) as connection:
                key = f"quotation-enquiry:{email_id}"
                acquired = connection.scalar(
                    text("SELECT pg_try_advisory_lock(hashtextextended(:key, 0))"),
                    {"key": key},
                )
                if not acquired:
                    raise InfrastructureJobError(
                        "Another worker is still finishing this enquiry"
                    )
                try:
                    check_active()
                    self.workflow.process_enquiry_email(
                        email_id, check_active=check_active
                    )
                finally:
                    connection.execute(
                        text("SELECT pg_advisory_unlock(hashtextextended(:key, 0))"),
                        {"key": key},
                    )
        except ValueError as exc:
            raise DomainJobError(str(exc)) from exc
        except InfrastructureJobError:
            raise
        except Exception as exc:
            logger.warning("Enquiry job failed: %s", type(exc).__name__)
            raise InfrastructureJobError(
                "Enquiry processing or Telegram delivery interrupted"
            ) from exc
