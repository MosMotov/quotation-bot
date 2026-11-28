import json
from pathlib import Path

from reportlab.lib.pagesizes import A4
from reportlab.pdfgen.canvas import Canvas
from sqlalchemy import func, select

from app.clock import FixedTrialClock
from app.domain.enums import EmailStatus, EnquiryStatus
from app.persistence.models import (
    Approval,
    Email,
    Enquiry,
    Quotation,
    QuotationVersion,
    TelegramUpdateReceipt,
)
from app.services.quotations import QuotationService
from app.services.telegram_workflow import TelegramWorkflowService
from app.telegram.fake import FakeTelegramGateway
from tests.integration.test_quotations import _selected_comparison

SAMPLES = Path(__file__).parents[2] / "docs" / "Sample"


def _test_pdf_exporter(workbook_path: Path, pdf_path: Path) -> None:
    canvas = Canvas(str(pdf_path), pagesize=A4)
    canvas.drawString(40, 800, "DRAFT QUOTATION")
    canvas.save()


def _email(factory, payload: dict) -> int:
    with factory.begin() as session:
        row = Email(
            provider="FAKE",
            provider_message_id=payload["request_id"],
            from_address=payload.get("from"),
            to_addresses_json=[],
            subject=payload.get("subject"),
            body_text=payload.get("body", ""),
            ingested_at=FixedTrialClock().now(),
            status=EmailStatus.WAITING_ENQUIRY_CLASSIFICATION,
            raw_metadata_json=payload,
        )
        session.add(row)
        session.flush()
        return row.id


def _service(factory, gateway, tmp_path) -> TelegramWorkflowService:
    return TelegramWorkflowService(
        email_intake_enabled=True,
        factory=factory,
        clock=FixedTrialClock(),
        gateway=gateway,
        allowed_user_id=101,
        allowed_chat_id=202,
        template_path=SAMPLES
        / "04_Quotation_Template"
        / "Draft_Quotation_Template.xlsx",
        output_dir=tmp_path,
        app_base_url="https://quotation.example",
        pdf_exporter=_test_pdf_exporter,
    )


def _callback(update_id: int, data: str, user=101, chat=202) -> dict:
    return {
        "update_id": update_id,
        "callback_query": {
            "id": f"cb-{update_id}",
            "from": {"id": user},
            "message": {"chat": {"id": chat}},
            "data": data,
        },
    }


def test_only_allowed_operator_can_trigger_callbacks(
    postgres_session_factory, tmp_path
) -> None:
    gateway = FakeTelegramGateway()
    service = _service(postgres_session_factory, gateway, tmp_path)

    service.handle_update(_callback(1, "e:999:n", user=999))

    assert gateway.answers[-1][1] == "Not authorized"
    with postgres_session_factory() as session:
        receipt = session.scalar(select(TelegramUpdateReceipt))
        assert receipt.status == "UNAUTHORIZED"


def test_management_commands_reply_in_chat_without_creating_enquiries(postgres_session_factory, tmp_path):
    factory = postgres_session_factory
    comparison_id = _selected_comparison(factory)
    quote = QuotationService(factory, FixedTrialClock()).confirm_offer(comparison_id)
    gateway = FakeTelegramGateway()
    service = _service(factory, gateway, tmp_path)
    for i, command in enumerate(("/history", "/quotes", "/status"), 1):
        service.handle_update({"update_id": i, "message": {"message_id": i, "text": command,
            "from": {"id": 101}, "chat": {"id": 202}}})
    assert "คำขอล่าสุด" in gateway.messages[0][1]
    assert quote.quote_number in gateway.messages[1][1]
    assert gateway.messages[1][2][0][0][1] == f"https://quotation.example/quotations/{quote.quotation_id}"
    assert "บริการที่ต้องตรวจ" in gateway.messages[2][1]
    with factory() as session:
        assert session.scalar(select(func.count()).select_from(Enquiry)) == 1


def test_not_enquiry_is_idempotent_and_creates_no_enquiry(
    postgres_session_factory, tmp_path
) -> None:
    payload = {"request_id": "MAIL-NO", "subject": "Newsletter", "body": "hello"}
    email_id = _email(postgres_session_factory, payload)
    gateway = FakeTelegramGateway()
    service = _service(postgres_session_factory, gateway, tmp_path)

    update = _callback(2, f"e:{email_id}:n")
    service.handle_update(update)
    service.handle_update(update)

    with postgres_session_factory() as session:
        email = session.get(Email, email_id)
        assert email.status == EmailStatus.CLOSED_NOT_ENQUIRY
        assert session.scalar(select(func.count()).select_from(Enquiry)) == 0
        assert (
            session.scalar(select(func.count()).select_from(TelegramUpdateReceipt)) == 1
        )


def test_full_pitch_flow_creates_quote_once_sends_pdf_and_approves_exact_version(
    postgres_session_factory, tmp_path
) -> None:
    comparison_id = _selected_comparison(postgres_session_factory)
    gateway = FakeTelegramGateway()
    service = _service(postgres_session_factory, gateway, tmp_path)

    service.handle_update(_callback(10, f"c:{comparison_id}:u"))
    service.handle_update(_callback(10, f"c:{comparison_id}:u"))

    with postgres_session_factory() as session:
        quote = session.scalar(select(Quotation))
        version_id = quote.current_version_id
        assert session.scalar(select(func.count()).select_from(Quotation)) == 1
    assert len(gateway.documents) == 1
    assert gateway.documents[0][1].suffix == ".pdf"
    assert len(gateway.photos) == 1
    assert gateway.photos[0][1].suffix == ".png"
    assert gateway.photos[0][3][0] == [
        ("✅ อนุมัติ", f"q:{version_id}:a"), ("❌ ไม่อนุมัติ", f"q:{version_id}:r")
    ]
    assert gateway.documents[0][3] is None

    approval_update = _callback(11, f"q:{version_id}:a")
    approval_update["callback_query"]["message"].update(message_id=51, caption=gateway.photos[0][2])
    messages_before_approval = len(gateway.messages)
    service.handle_update(approval_update)
    service.handle_update(_callback(12, f"q:{version_id}:a"))
    assert len(gateway.messages) == messages_before_approval
    assert gateway.edits[-1][1] == 51 and gateway.edits[-1][3] is True
    assert "อนุมัติใบเสนอราคาแล้ว" in gateway.edits[-1][2]
    assert "ตรวจสอบรายละเอียดก่อนอนุมัติ" not in gateway.edits[-1][2]

    with postgres_session_factory() as session:
        assert session.scalar(select(func.count()).select_from(Approval)) == 1
        assert (
            session.get(QuotationVersion, version_id).status == EnquiryStatus.APPROVED
        )


def test_notification_and_enquiry_processing_are_deduplicated(
    postgres_session_factory, tmp_path
) -> None:
    _selected_comparison(postgres_session_factory)
    payloads = json.loads(
        (SAMPLES / "03_Customer_Enquiries" / "Customer_Enquiries.json").read_text(
            "utf-8"
        )
    )
    email_id = _email(postgres_session_factory, payloads[1])
    gateway = FakeTelegramGateway()
    service = _service(postgres_session_factory, gateway, tmp_path)

    service.notify_email(email_id)
    service.notify_email(email_id)
    update = _callback(20, f"e:{email_id}:y")
    service.handle_update(update)
    service.handle_update(update)

    assert (
        len([message for message in gateway.messages if "New email" in message[1]]) == 1
    )
    assert any(
        message[1].startswith("คำขอ #") and "สต็อก" in message[1]
        for message in gateway.messages
    )
    with postgres_session_factory() as session:
        enquiries = session.scalars(
            select(Enquiry).where(Enquiry.email_id == email_id)
        ).all()
        assert len(enquiries) == 1
        assert session.get(Email, email_id).status == EmailStatus.ENQUIRY_CONFIRMED


def test_mapped_customer_name_is_snapshotted_before_quotation_preview(
    postgres_session_factory, tmp_path
):
    _selected_comparison(postgres_session_factory)
    payloads = json.loads(
        (SAMPLES / "03_Customer_Enquiries" / "Customer_Enquiries.json").read_text("utf-8")
    )
    payload = {**payloads[1], "customer_name": None}
    email_id = _email(postgres_session_factory, payload)
    service = _service(postgres_session_factory, FakeTelegramGateway(), tmp_path)
    service.customer_lookup = lambda email: "Mapped PEAK customer"
    service.notify_email(email_id)
    service.handle_update(_callback(901, f"e:{email_id}:y"))

    with postgres_session_factory() as session:
        enquiry = session.scalar(select(Enquiry).where(Enquiry.email_id == email_id))
        assert enquiry.customer_name == "Mapped PEAK customer"
        from app.persistence.models import Comparison, EnquiryItem
        comparison = session.scalar(select(Comparison).join(EnquiryItem).where(
            EnquiryItem.enquiry_id == enquiry.id))
        comparison_id = comparison.id
    service.handle_update(_callback(902, f"c:{comparison_id}:u"))
    with postgres_session_factory() as session:
        version = session.scalar(select(QuotationVersion).join(Quotation,
            Quotation.id == QuotationVersion.quotation_id).where(Quotation.enquiry_id == enquiry.id))
        assert version.customer_name == "Mapped PEAK customer"


def test_stale_quote_callback_cannot_decide_newer_version(
    postgres_session_factory, tmp_path
) -> None:
    comparison_id = _selected_comparison(postgres_session_factory)
    quote_service = QuotationService(postgres_session_factory, FixedTrialClock())
    first = quote_service.confirm_offer(comparison_id)
    second = quote_service.revise(first.version_id, quantity=21)
    gateway = FakeTelegramGateway()
    service = _service(postgres_session_factory, gateway, tmp_path)

    service.handle_update(_callback(30, f"q:{first.version_id}:a"))

    assert "stale" in gateway.answers[-1][1]
    with postgres_session_factory() as session:
        assert session.scalar(select(func.count()).select_from(Approval)) == 0
        assert (
            session.get(QuotationVersion, second.version_id).status
            == EnquiryStatus.PENDING_APPROVAL
        )


def test_clarification_and_unavailable_supplier_stock_are_rendered(
    postgres_session_factory, tmp_path
) -> None:
    _selected_comparison(postgres_session_factory)
    payloads = json.loads(
        (SAMPLES / "03_Customer_Enquiries" / "Customer_Enquiries.json").read_text(
            "utf-8"
        )
    )
    gateway = FakeTelegramGateway()
    service = _service(postgres_session_factory, gateway, tmp_path)
    clarification_id = _email(postgres_session_factory, payloads[2])
    no_offer_id = _email(postgres_session_factory, payloads[3])

    service.handle_update(_callback(40, f"e:{clarification_id}:y"))
    service.handle_update(_callback(41, f"e:{no_offer_id}:y"))

    rendered = "\n".join(message[1] for message in gateway.messages)
    assert "ขอข้อมูลเพิ่ม · ระบุประเภทสินค้า" in rendered
    assert "ร้านแจ้ง 0 · เช็กว่าครบ 6 ชิ้น" in rendered


def test_reject_callback_updates_exact_pending_version(
    postgres_session_factory, tmp_path
) -> None:
    comparison_id = _selected_comparison(postgres_session_factory)
    created = QuotationService(
        postgres_session_factory, FixedTrialClock()
    ).confirm_offer(comparison_id)
    gateway = FakeTelegramGateway()
    service = _service(postgres_session_factory, gateway, tmp_path)

    service.handle_update(_callback(50, f"q:{created.version_id}:r"))

    with postgres_session_factory() as session:
        assert (
            session.get(QuotationVersion, created.version_id).status
            == EnquiryStatus.REJECTED
        )
        assert session.scalar(select(func.count()).select_from(Approval)) == 1


def test_failed_enquiry_processing_keeps_email_retryable(
    postgres_session_factory, tmp_path
) -> None:
    payloads = json.loads(
        (SAMPLES / "03_Customer_Enquiries" / "Customer_Enquiries.json").read_text(
            "utf-8"
        )
    )
    email_id = _email(postgres_session_factory, payloads[0])
    gateway = FakeTelegramGateway()

    _service(postgres_session_factory, gateway, tmp_path).handle_update(
        _callback(60, f"e:{email_id}:y")
    )

    with postgres_session_factory() as session:
        assert (
            session.get(Email, email_id).status
            == EmailStatus.WAITING_ENQUIRY_CLASSIFICATION
        )
        assert session.scalar(select(func.count()).select_from(Enquiry)) == 0
