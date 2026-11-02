import pytest
from sqlalchemy import func, select

from app.clock import FixedTrialClock
from app.domain.enums import JobStatus
from app.persistence.models import ExternalDocument, Job, TelegramNotification
from app.services.external_quotations import ExternalQuotationService
from app.services.jobs import DomainJobError, DurableJobQueue, ExternalQuotationJobHandlers, JobWorker
from app.services.quotations import QuotationService
from app.telegram.fake import FakeTelegramGateway
from app.telegram.http_gateway import TelegramAPIError
from tests.integration.test_quotations import _selected_comparison


class Provider:
    name = "PEAK:test-business"

    def __init__(self):
        self.calls = 0

    def find_by_key(self, key):
        return None

    def create(self, payload):
        self.calls += 1
        return {"external_id": "peak-quote-id", "external_code": "QT-PEAK-TEST", "status": "Draft",
                "document_link": "https://doc.peakaccount.com/example"}


def setup(factory):
    clock = FixedTrialClock()
    quotes = QuotationService(factory, clock)
    quote = quotes.confirm_offer(_selected_comparison(factory))
    quotes.approve(quote.version_id, quote.content_hash, "test")
    provider = Provider()
    queue = DurableJobQueue(factory, clock)
    service = ExternalQuotationService(factory, clock, provider)
    return quote, provider, queue, service


def test_success_creates_one_durable_notification_job(postgres_session_factory):
    factory = postgres_session_factory
    quote, provider, queue, service = setup(factory)
    handlers = ExternalQuotationJobHandlers(service, notification_queue=queue)
    payload = {"quotation_version_id": quote.version_id}
    handlers.call_provider(payload)
    handlers.reconcile(payload)
    assert provider.calls == 1
    with factory() as session:
        jobs = session.scalars(select(Job).where(Job.job_type == "NOTIFY_QUOTE_CREATED")).all()
        assert len(jobs) == 1
        assert jobs[0].status == JobStatus.PENDING
        assert jobs[0].payload_json["document_id"] == session.scalar(select(ExternalDocument.id))


def test_notification_uses_current_work_group_at_delivery_time(postgres_session_factory):
    from app.jobs.quotation_notifications import QuotationCreatedNotification
    factory = postgres_session_factory
    quote, _, queue, service = setup(factory)
    ExternalQuotationJobHandlers(service, notification_queue=queue).call_provider(
        {"quotation_version_id": quote.version_id})
    gateway = FakeTelegramGateway()
    current_chat = [202]
    handler = QuotationCreatedNotification(factory, FixedTrialClock(), gateway, chat_id=lambda: current_chat[0])
    current_chat[0] = -303
    with factory() as session:
        document_id = session.scalar(select(ExternalDocument.id))
    handler({"document_id": document_id})
    assert gateway.messages[0][0] == -303
    with factory() as session:
        assert session.scalar(select(TelegramNotification.chat_id)) == -303


def test_notification_retry_never_creates_another_peak_quotation(postgres_session_factory):
    from app.jobs.quotation_notifications import QuotationCreatedNotification

    factory = postgres_session_factory
    quote, provider, queue, service = setup(factory)
    gateway = FakeTelegramGateway()
    original_send = gateway.send_message
    failed = []

    def send(*args, **kwargs):
        if not failed:
            failed.append(True)
            raise TelegramAPIError("temporary delivery error")
        return original_send(*args, **kwargs)

    gateway.send_message = send
    handler = QuotationCreatedNotification(factory, FixedTrialClock(), gateway, chat_id=202)
    external = ExternalQuotationJobHandlers(service, notification_queue=queue)
    worker = JobWorker(queue, "notify-worker", {"CALL_QUOTE_PROVIDER": external.call_provider,
        "NOTIFY_QUOTE_CREATED": handler})
    queue.enqueue("CALL_QUOTE_PROVIDER", {"quotation_version_id": quote.version_id})
    assert worker.run_once()
    assert worker.run_once()
    assert provider.calls == 1
    with factory.begin() as session:
        job = session.scalar(select(Job).where(Job.job_type == "NOTIFY_QUOTE_CREATED"))
        assert job.status == JobStatus.PENDING
        job.available_at = FixedTrialClock().now()
        notification_payload = job.payload_json
    assert worker.run_once()
    handler(notification_payload)
    assert provider.calls == 1 and len(gateway.messages) == 1
    message = gateway.messages[0]
    assert "QT-PEAK-TEST" in message[1] and "Draft" in message[1]
    assert "ENQ-2026-" in message[1]
    assert message[2] == [[("เปิดใบเสนอราคาใน PEAK", "https://doc.peakaccount.com/example")]]
    with factory() as session:
        assert session.scalar(select(func.count()).select_from(TelegramNotification)) == 1


def test_rejected_creation_does_not_queue_success_message(postgres_session_factory):
    from app.services.peak import PeakError

    _, provider, queue, service = setup(postgres_session_factory)

    def reject(payload):
        raise PeakError("Rejected by PEAK")

    provider.create = reject
    handlers = ExternalQuotationJobHandlers(service, notification_queue=queue)
    with pytest.raises(DomainJobError):
        with postgres_session_factory() as session:
            from app.persistence.models import QuotationVersion
            version_id = session.scalar(select(QuotationVersion.id))
        handlers.call_provider({"quotation_version_id": version_id})
    with postgres_session_factory() as session:
        assert session.scalar(select(func.count()).select_from(Job)) == 0
        assert session.scalar(select(func.count()).select_from(ExternalDocument)) == 0


def test_notification_uses_returned_total_and_omits_unsafe_link(postgres_session_factory):
    from app.jobs.quotation_notifications import QuotationCreatedNotification

    factory = postgres_session_factory
    quote, _, _, service = setup(factory)
    document = service.create_or_reconcile(quote.version_id)
    with factory.begin() as session:
        saved = session.get(ExternalDocument, document.id)
        saved.document_link = "javascript:alert('unsafe')"
        saved.provider_response_json = {"netAmount": "123.45"}
    gateway = FakeTelegramGateway()
    QuotationCreatedNotification(factory, FixedTrialClock(), gateway, chat_id=202)({"document_id": document.id})
    assert "123.45" in gateway.messages[0][1]
    assert gateway.messages[0][2] is None
    assert "javascript:" not in gateway.messages[0][1]


def test_invalid_optional_peak_total_does_not_stop_notification(postgres_session_factory):
    from app.jobs.quotation_notifications import QuotationCreatedNotification
    from app.persistence.models import QuotationVersion

    factory = postgres_session_factory
    quote, _, _, service = setup(factory)
    document = service.create_or_reconcile(quote.version_id)
    with factory.begin() as session:
        session.get(ExternalDocument, document.id).provider_response_json = {"netAmount": ""}
        expected = session.get(QuotationVersion, quote.version_id).grand_total
    gateway = FakeTelegramGateway()
    QuotationCreatedNotification(factory, FixedTrialClock(), gateway, chat_id=202)({"document_id": document.id})
    assert f"{expected:,.2f}" in gateway.messages[0][1]
    assert gateway.messages[0][2]
