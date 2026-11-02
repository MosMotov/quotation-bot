from sqlalchemy import select

from app.clock import FixedTrialClock
from app.persistence.models import Approval, AuditEvent, Email, Job, TelegramSupplierUpload, TelegramTextRequest, WorkflowEvent
from app.services.jobs import DurableJobQueue
from app.services.quotations import QuotationService
from app.telegram.fake import FakeTelegramGateway
from tests.integration.test_telegram_workflow import _callback, _email, _service
from tests.integration.test_quotations import _selected_comparison
from tests.integration.test_telegram_supplier_uploads import environment, message


def bind(workflow):
    workflow.handle_update({"update_id": 900, "message": {"message_id": 900,
        "from": {"id": 101}, "chat": {"id": -100, "type": "supergroup"}, "text": "/setgroup"}})
    workflow.handle_update({"update_id": 901, "message": {"message_id": 901,
        "from": {"id": 101}, "chat": {"id": -100, "type": "supergroup"}, "text": "/allow",
        "reply_to_message": {"from": {"id": 303}}}})


def test_coworker_requests_share_explicit_replies_and_isolate_implicit_context(postgres_session_factory, tmp_path):
    factory = postgres_session_factory
    workflow = _service(factory, FakeTelegramGateway(), tmp_path)
    bind(workflow)
    now = FixedTrialClock().now()
    with factory.begin() as session:
        parent = TelegramTextRequest(chat_id=-100, user_id=101, message_id=10, original_text="model?",
            status="WAITING_INPUT", created_at=now, updated_at=now)
        session.add(parent)
        session.flush()
        parent_id = parent.id
    workflow.handle_update(message(1010, text="2 units", user=303, chat=-100))
    workflow.handle_update(message(1011, text="3 units", reply=10, user=303, chat=-100))
    with factory() as session:
        rows = session.scalars(select(TelegramTextRequest).order_by(TelegramTextRequest.id)).all()
        assert rows[1].user_id == rows[2].user_id == 303
        assert rows[1].parent_request_id is None
        assert rows[2].parent_request_id == parent_id
        jobs = session.scalars(select(Job).order_by(Job.id)).all()
        assert all(job.payload_json["actor_user_id"] == 303 for job in jobs)


def test_coworker_approval_and_classification_keep_actual_actor(postgres_session_factory, tmp_path):
    factory = postgres_session_factory
    comparison_id = _selected_comparison(factory)
    quote = QuotationService(factory, FixedTrialClock()).confirm_offer(comparison_id)
    workflow = _service(factory, FakeTelegramGateway(), tmp_path)
    workflow.job_queue = DurableJobQueue(factory, FixedTrialClock())
    bind(workflow)
    workflow.handle_update(_callback(1010, f"q:{quote.version_id}:a", user=303, chat=-100))
    email_id = _email(factory, {"request_id": "TEAM-EMAIL", "body": "quote this"})
    workflow.handle_update(_callback(1011, f"e:{email_id}:y", user=303, chat=-100))
    with factory() as session:
        assert session.scalar(select(Approval)).actor_identifier == "telegram:303"
        provider_job = session.scalar(select(Job).where(Job.job_type == "CALL_QUOTE_PROVIDER"))
        assert provider_job.payload_json["actor"] == "telegram:303"
        event = session.scalar(select(WorkflowEvent).where(WorkflowEvent.event_type == "ENQUIRY_PROCESSING_STARTED"))
        assert event.actor_id == "303"
        job = session.scalar(select(Job).where(Job.job_type == "PROCESS_ENQUIRY"))
        assert job.payload_json["actor_user_id"] == 303


def test_supplier_upload_shared_review_retains_uploader_and_confirming_actor(postgres_session_factory, tmp_path):
    factory = postgres_session_factory
    gateway, workflow, worker, supplier_id, _ = environment(factory, tmp_path)
    bind(workflow)
    gateway.files["team-file"] = b"SKU,Cost,Qty\nM185,379,2\n"
    workflow.handle_update(message(1010, document={"file_id": "team-file", "file_name": "stock.csv"}, user=303, chat=-100))
    assert worker.run_once()
    with factory() as session:
        row = session.scalar(select(TelegramSupplierUpload))
        upload_id = row.id
        assert row.user_id == 303
    workflow.handle_update(_callback(1011, f"i:{upload_id}:s:{supplier_id}", user=303, chat=-100))
    assert worker.run_once()
    with factory() as session:
        row = session.get(TelegramSupplierUpload, upload_id)
        assert row.reviewed_by_user_id == 303 and row.user_id == 303
        revision = row.revision
    workflow.handle_update(_callback(1012, f"i:{upload_id}:c:{revision}", user=101, chat=-100))
    assert worker.run_once()
    with factory() as session:
        row = session.get(TelegramSupplierUpload, upload_id)
        assert row.status == "COMPLETED" and row.user_id == 303 and row.confirmed_by_user_id == 101
        assert row.reviewed_by_user_id == 303
        audit = session.scalar(select(AuditEvent).where(AuditEvent.action == "TELEGRAM_SUPPLIER_IMPORT"))
        assert audit.actor_identifier == "101"
        assert audit.metadata_json["uploader_user_id"] == 303
        job = session.scalar(select(Job).where(Job.payload_json["phase"].astext == "import"))
        assert job.payload_json["actor_user_id"] == 101


def test_background_email_processing_restores_persisted_coworker_actor(postgres_session_factory, tmp_path):
    import json
    from tests.integration.test_telegram_workflow import SAMPLES
    factory = postgres_session_factory
    _selected_comparison(factory)
    payload = json.loads((SAMPLES / "03_Customer_Enquiries" / "Customer_Enquiries.json").read_text("utf-8"))[0]
    email_id = _email(factory, payload)
    workflow = _service(factory, FakeTelegramGateway(), tmp_path)
    workflow.job_queue = DurableJobQueue(factory, FixedTrialClock())
    bind(workflow)
    workflow.handle_update(_callback(1010, f"e:{email_id}:y", user=303, chat=-100))
    restarted = _service(factory, FakeTelegramGateway(), tmp_path)
    restarted.process_enquiry_email(email_id)
    with factory() as session:
        event = session.scalar(select(WorkflowEvent).where(WorkflowEvent.event_type == "ENQUIRY_PROCESSED"))
        assert event.actor_id == "303" and event.actor_type == "TELEGRAM_USER"
    assert restarted.actor_user_id is None and restarted.allowed_user_id == 101


def test_coworker_creates_draft_with_attributed_workflow_event(postgres_session_factory, tmp_path):
    factory = postgres_session_factory
    comparison_id = _selected_comparison(factory)
    workflow = _service(factory, FakeTelegramGateway(), tmp_path)
    bind(workflow)
    workflow.handle_update(_callback(1010, f"c:{comparison_id}:u", user=303, chat=-100))
    with factory() as session:
        event = session.scalar(select(WorkflowEvent).where(WorkflowEvent.event_type == "TELEGRAM_QUOTE_DRAFT_CREATED"))
        assert event is not None and event.actor_id == "303"


def test_replayed_group_binding_cannot_restore_old_group(postgres_session_factory, tmp_path):
    factory = postgres_session_factory
    workflow = _service(factory, FakeTelegramGateway(), tmp_path)
    bind(workflow)
    workflow.handle_update({"update_id": 902, "message": {"message_id": 902,
        "from": {"id": 101}, "chat": {"id": -200, "type": "supergroup"}, "text": "/setgroup"}})
    workflow.handle_update({"update_id": 900, "message": {"message_id": 900,
        "from": {"id": 101}, "chat": {"id": -100, "type": "supergroup"}, "text": "/setgroup"}})
    assert workflow.allowed_chat_id == -200


def test_two_operators_cannot_decide_quote_twice(postgres_session_factory, tmp_path):
    factory = postgres_session_factory
    comparison_id = _selected_comparison(factory)
    quote = QuotationService(factory, FixedTrialClock()).confirm_offer(comparison_id)
    workflow = _service(factory, FakeTelegramGateway(), tmp_path)
    workflow.job_queue = DurableJobQueue(factory, FixedTrialClock())
    bind(workflow)
    workflow.handle_update(_callback(1010, f"q:{quote.version_id}:a", user=303, chat=-100))
    workflow.handle_update(_callback(1011, f"q:{quote.version_id}:r", user=101, chat=-100))
    with factory() as session:
        approvals = session.scalars(select(Approval)).all()
        jobs = session.scalars(select(Job).where(Job.job_type == "CALL_QUOTE_PROVIDER")).all()
        assert len(approvals) == len(jobs) == 1
        assert approvals[0].actor_identifier == jobs[0].payload_json["actor"] == "telegram:303"


def test_replayed_receipt_cannot_edit_another_operators_message(postgres_session_factory, tmp_path):
    factory = postgres_session_factory
    gateway = FakeTelegramGateway()
    workflow = _service(factory, gateway, tmp_path)
    bind(workflow)
    email_id = _email(factory, {"request_id": "TEAM-REPLAY", "body": "newsletter"})
    workflow.handle_update(_callback(1010, f"e:{email_id}:n", user=303, chat=-100))
    forged = _callback(1010, f"e:{email_id}:n", user=101, chat=-100)
    forged["callback_query"]["message"].update(message_id=55, text="other message")
    workflow.handle_update(forged)
    assert gateway.edits == []
