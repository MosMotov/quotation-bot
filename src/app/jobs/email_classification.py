from __future__ import annotations

from sqlalchemy.orm import Session, sessionmaker

from app.clock import Clock
from app.domain.enums import EmailClassification, EmailStatus
from app.domain.schemas import EmailClassificationResult
from app.services.jobs import DomainJobError, InfrastructureJobError
from app.parsers.protocol import EmailClassifier
from app.parsers.email_images import EmailImageError
from app.parsers.codex_email_classifier import CodexEmailClassificationError
from app.persistence.models import Email, WorkflowEvent
from app.services.email_images import email_image_attachments


class EmailClassificationJobHandler:
    def __init__(
        self,
        *,
        factory: sessionmaker[Session],
        clock: Clock,
        classifier: EmailClassifier,
        workflow,
    ) -> None:
        self.factory = factory
        self.clock = clock
        self.classifier = classifier
        self.workflow = workflow

    def __call__(self, payload: dict) -> None:
        self.run_claimed(payload, lambda: None)

    def run_claimed(self, payload: dict, check_active) -> None:
        try:
            email_id = int(payload["email_id"])
        except (KeyError, TypeError, ValueError) as exc:
            raise DomainJobError("email_id is required") from exc

        with self.factory() as session:
            email = session.get(Email, email_id)
            if email is None:
                raise DomainJobError("email not found")
            result = self._saved_result(email)
            email_data = self._email_data(email)
            images = email_image_attachments(session, email_id)
            if images:
                email_data["image_attachments"] = images
            model = email.classification_model or getattr(
                self.classifier, "model", "gpt-6-luna"
            )

        if result is None:
            try:
                result = self.classifier.classify(email_data)
            except EmailImageError as exc:
                raise DomainJobError(str(exc)) from exc
            except CodexEmailClassificationError as exc:
                raise InfrastructureJobError(str(exc)) from exc
            except Exception as exc:
                raise InfrastructureJobError(
                    "Codex email classification failed; the email remains pending."
                ) from exc
            if not email_data["body"] and not email_data.get("image_attachments"):
                result = EmailClassificationResult(
                    verdict=EmailClassification.UNCERTAIN,
                    reason="The email has no readable text and needs human review.",
                )
            check_active()
            with self.factory.begin() as session:
                email = session.get(Email, email_id, with_for_update=True)
                if email is None:
                    raise DomainJobError("email not found")
                saved = self._saved_result(email)
                if saved is None:
                    email.enquiry_classification = result.verdict
                    email.classification_reason = result.reason
                    email.classification_model = model
                    email.classified_at = self.clock.now()
                    email.status = (
                        EmailStatus.CLOSED_NOT_ENQUIRY
                        if result.verdict == EmailClassification.NOT_ENQUIRY
                        else EmailStatus.WAITING_ENQUIRY_CLASSIFICATION
                    )
                    session.add(
                        WorkflowEvent(
                            entity_type="EMAIL",
                            entity_id=email_id,
                            event_type="EMAIL_CLASSIFIED",
                            payload_json={
                                "verdict": result.verdict,
                                "model": model,
                                "reason": result.reason,
                            },
                            actor_type="CODEX_CLI",
                            actor_id=model,
                            created_at=self.clock.now(),
                        )
                    )
                else:
                    result = saved

        if result.verdict == EmailClassification.NOT_ENQUIRY:
            return
        check_active()
        try:
            self.workflow.notify_email(email_id)
        except Exception as exc:
            raise InfrastructureJobError(
                "Classification was saved, but Telegram delivery failed."
            ) from exc

    def on_exhausted(self, payload: dict, error: Exception) -> None:
        self.workflow.notify_classification_failed(int(payload["email_id"]), str(error))

    def _saved_result(self, email: Email) -> EmailClassificationResult | None:
        if not email.enquiry_classification:
            return None
        return EmailClassificationResult(
            verdict=EmailClassification(email.enquiry_classification),
            reason=email.classification_reason or "",
        )

    def _email_data(self, email: Email) -> dict[str, str | None]:
        body = " ".join((email.body_text or "").split())
        if not body:
            body = self.workflow._html_to_text(email.body_html)
        return {
            "from": email.from_address,
            "subject": email.subject,
            "body": body,
        }
