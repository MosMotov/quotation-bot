from pathlib import Path

import pytest
from sqlalchemy import func, select

from app.clock import FixedTrialClock
from app.domain.enums import EmailClassification, EmailStatus, JobStatus
from app.domain.schemas import EmailClassificationResult
from app.jobs.email_classification import EmailClassificationJobHandler
from app.parsers.codex_email_classifier import CodexEmailClassificationError
from app.persistence.models import Email, Job, TelegramNotification, WorkflowEvent
from app.services.jobs import DurableJobQueue, JobWorker
from app.services.telegram_workflow import TelegramWorkflowService
from app.telegram.fake import FakeTelegramGateway


def _email(factory, *, body="Please quote 4 laptops", body_html=None):
    with factory.begin() as session:
        row = Email(
            provider="GMAIL",
            provider_message_id="classification-test",
            from_address="fixture-31722a45d3a3@example.invalid",
            to_addresses_json=["fixture-69ca665f3b27@example.invalid"],
            subject="Laptop enquiry",
            body_text=body,
            body_html=body_html,
            ingested_at=FixedTrialClock().now(),
            status=EmailStatus.NEW,
            raw_metadata_json={},
        )
        session.add(row)
        session.flush()
        return row.id


class _Classifier:
    def __init__(self, verdict, reason="Needs a human decision"):
        self.verdict = verdict
        self.reason = reason
        self.inputs = []

    def classify(self, email):
        self.inputs.append(email)
        return EmailClassificationResult(verdict=self.verdict, reason=self.reason)


class _FailingClassifier:
    def classify(self, email):
        raise CodexEmailClassificationError("Codex CLI unavailable")


def _handler(factory, gateway, classifier, tmp_path):
    workflow = TelegramWorkflowService(
        email_intake_enabled=True,
        factory=factory,
        clock=FixedTrialClock(),
        gateway=gateway,
        allowed_user_id=101,
        allowed_chat_id=202,
        template_path=Path(
            "docs/Sample/04_Quotation_Template/Draft_Quotation_Template.xlsx"
        ),
        output_dir=tmp_path,
        app_base_url="http://localhost:8000",
    )
    return EmailClassificationJobHandler(
        factory=factory,
        clock=FixedTrialClock(),
        classifier=classifier,
        workflow=workflow,
    )


@pytest.mark.parametrize(
    ("verdict", "expected_status", "should_notify"),
    [
        (EmailClassification.NOT_ENQUIRY, EmailStatus.CLOSED_NOT_ENQUIRY, False),
        (EmailClassification.ENQUIRY, EmailStatus.WAITING_ENQUIRY_CLASSIFICATION, True),
        (EmailClassification.UNCERTAIN, EmailStatus.WAITING_ENQUIRY_CLASSIFICATION, True),
    ],
)
def test_classifier_verdict_routes_email_and_persists_audit(
    postgres_session_factory, tmp_path, verdict, expected_status, should_notify
):
    email_id = _email(postgres_session_factory)
    gateway = FakeTelegramGateway()
    classifier = _Classifier(verdict)
    handler = _handler(postgres_session_factory, gateway, classifier, tmp_path)

    handler.run_claimed({"email_id": email_id}, lambda: None)

    with postgres_session_factory() as session:
        email = session.get(Email, email_id)
        events = session.scalars(
            select(WorkflowEvent).where(
                WorkflowEvent.entity_type == "EMAIL",
                WorkflowEvent.entity_id == email_id,
                WorkflowEvent.event_type == "EMAIL_CLASSIFIED",
            )
        ).all()
        assert email.status == expected_status
        assert email.enquiry_classification == verdict
        assert email.classification_reason == "Needs a human decision"
        assert email.classification_model == "gpt-6-luna"
        assert email.classified_at == FixedTrialClock().now()
        assert len(events) == 1
    assert classifier.inputs == [
        {
            "from": "fixture-31722a45d3a3@example.invalid",
            "subject": "Laptop enquiry",
            "body": "Please quote 4 laptops",
        }
    ]
    if should_notify:
        assert len(gateway.messages) == 1
        assert verdict.value in gateway.messages[0][1]
        assert "Needs a human decision" in gateway.messages[0][1]
        assert gateway.messages[0][2] == [
            [("Enquiry", f"e:{email_id}:y"), ("Not Enquiry", f"e:{email_id}:n")]
        ]
    else:
        assert gateway.messages == []


def test_empty_message_stays_reviewable_even_if_classifier_returns_not_enquiry(
    postgres_session_factory, tmp_path
):
    email_id = _email(postgres_session_factory, body="", body_html="<p> </p>")
    gateway = FakeTelegramGateway()
    handler = _handler(
        postgres_session_factory,
        gateway,
        _Classifier(EmailClassification.NOT_ENQUIRY, "No text"),
        tmp_path,
    )

    handler.run_claimed({"email_id": email_id}, lambda: None)

    with postgres_session_factory() as session:
        email = session.get(Email, email_id)
        assert email.status == EmailStatus.WAITING_ENQUIRY_CLASSIFICATION
        assert email.enquiry_classification == EmailClassification.UNCERTAIN
    assert len(gateway.messages) == 1


def test_classifier_retries_then_alerts_once_when_retries_are_exhausted(
    postgres_session_factory, tmp_path
):
    from tests.integration.test_job_queue import MutableClock

    email_id = _email(postgres_session_factory)
    gateway = FakeTelegramGateway()
    handler = _handler(postgres_session_factory, gateway, _FailingClassifier(), tmp_path)
    clock = MutableClock()
    queue = DurableJobQueue(postgres_session_factory, clock)
    job = queue.enqueue(
        "CLASSIFY_EMAIL",
        {"email_id": email_id},
        dedupe_key=f"EMAIL_CLASSIFY:{email_id}",
        max_attempts=2,
    )
    worker = JobWorker(queue, "classifier", {"CLASSIFY_EMAIL": handler})

    assert worker.run_once()
    with postgres_session_factory() as session:
        assert session.get(Job, job.id).status == JobStatus.PENDING
        assert session.get(Job, job.id).last_error == "Codex CLI unavailable"
        assert session.get(Email, email_id).status == EmailStatus.NEW
    clock.advance(seconds=1)
    assert worker.run_once()
    handler.on_exhausted({"email_id": email_id}, RuntimeError("duplicate callback"))

    with postgres_session_factory() as session:
        assert session.get(Job, job.id).status == JobStatus.FAILED
        assert session.get(Email, email_id).status == EmailStatus.NEW
        assert (
            session.scalar(
                select(func.count())
                .select_from(TelegramNotification)
                .where(
                    TelegramNotification.dedupe_key
                    == f"email:{email_id}:classification-failed"
                )
            )
            == 1
        )
    assert len(gateway.messages) == 1
    assert "remains pending" in gateway.messages[0][1]
