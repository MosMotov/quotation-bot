import json
from pathlib import Path

from sqlalchemy import func, select

from app.clock import FixedTrialClock
from app.persistence.models import Enquiry, Job, Quotation, TelegramNotification
from app.services.decisions import EnquiryDecisionService
from app.services.jobs import DurableJobQueue
from app.services.telegram_workflow import TelegramWorkflowService
from app.telegram.fake import FakeTelegramGateway
from tests.integration.test_quotations import _selected_comparison
from tests.integration.test_telegram_workflow import _callback, _test_pdf_exporter

SAMPLES = Path(__file__).parents[2] / "docs" / "Sample"


def test_same_request_id_returns_existing_decision_without_duplicate(
    postgres_session_factory,
) -> None:
    comparison_id = _selected_comparison(postgres_session_factory)
    source = json.loads(
        (SAMPLES / "03_Customer_Enquiries/Customer_Enquiries.json").read_text("utf-8")
    )[0]

    result = EnquiryDecisionService(
        postgres_session_factory, FixedTrialClock()
    ).process_fixture(source)

    assert result.comparison_id == comparison_id
    with postgres_session_factory() as session:
        assert session.scalar(select(func.count()).select_from(Enquiry)) == 1


def test_same_text_with_new_request_id_creates_separate_request(
    postgres_session_factory,
) -> None:
    _selected_comparison(postgres_session_factory)
    source = json.loads(
        (SAMPLES / "03_Customer_Enquiries/Customer_Enquiries.json").read_text("utf-8")
    )[0]
    source = {**source, "request_id": "ENQ-001-REPEAT"}

    result = EnquiryDecisionService(
        postgres_session_factory, FixedTrialClock()
    ).process_fixture(source)

    with postgres_session_factory() as session:
        assert session.get(Enquiry, result.enquiry_id).request_id == "ENQ-001-REPEAT"
        assert session.scalar(select(func.count()).select_from(Enquiry)) == 2


def test_restart_after_comparison_resumes_without_duplicate_side_effects(
    postgres_session_factory, tmp_path
) -> None:
    comparison_id = _selected_comparison(postgres_session_factory)
    gateway = FakeTelegramGateway()

    def restarted_service() -> TelegramWorkflowService:
        return TelegramWorkflowService(
            email_intake_enabled=True,
            factory=postgres_session_factory,
            clock=FixedTrialClock(),
            gateway=gateway,
            allowed_user_id=101,
            allowed_chat_id=202,
            template_path=SAMPLES
            / "04_Quotation_Template/Draft_Quotation_Template.xlsx",
            output_dir=tmp_path,
            app_base_url="http://localhost:8000",
            job_queue=DurableJobQueue(postgres_session_factory, FixedTrialClock()),
            pdf_exporter=_test_pdf_exporter,
        )

    restarted_service().handle_update(_callback(90, f"c:{comparison_id}:u"))
    restarted_service().handle_update(_callback(91, f"c:{comparison_id}:u"))

    with postgres_session_factory() as session:
        assert session.scalar(select(func.count()).select_from(Quotation)) == 1
        assert session.scalar(select(func.count()).select_from(Job)) == 0
        assert (
            session.scalar(select(func.count()).select_from(TelegramNotification)) == 2
        )
    assert len(gateway.documents) == 1
    assert len(gateway.photos) == 1
    with postgres_session_factory() as session:
        version_id = session.scalar(select(Quotation.current_version_id))
    restarted_service().handle_update(_callback(92, f"q:{version_id}:a"))
    restarted_service().handle_update(_callback(93, f"q:{version_id}:a"))
    with postgres_session_factory() as session:
        assert session.scalar(select(func.count()).select_from(Job)) == 1
