import hashlib
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image
from sqlalchemy import func, select

from app.domain.schemas import RequirementSet
from app.persistence.models import Enquiry, Job, Quotation, TelegramSupplierUpload, TelegramTextRequest
from tests.integration.test_telegram_supplier_uploads import message
from tests.integration.test_telegram_text_requests import plan, setup


def png():
    stream = BytesIO()
    Image.new("RGB", (200, 100), "white").save(stream, "PNG")
    return stream.getvalue()


def photo(update_id=100, caption=None, user=101):
    update = message(update_id, user=user)
    update["message"]["photo"] = [
        {"file_id": "small", "width": 20, "height": 10, "file_size": 50},
        {"file_id": "large", "width": 200, "height": 100, "file_size": 500},
    ]
    if caption is not None:
        update["message"]["caption"] = caption
    return update


@pytest.mark.parametrize("caption", [None, "M185 quantity 2"])
def test_photo_is_persisted_before_worker_download_and_replay_is_idempotent(postgres_session_factory, tmp_path, caption):
    factory = postgres_session_factory
    gateway, workflow, worker, calls = setup(factory, tmp_path, [plan(intent="other")])
    gateway.files["large"] = png()
    update = photo(caption=caption)
    workflow.handle_update(update)
    workflow.handle_update(update)
    with factory() as session:
        row = session.scalar(select(TelegramTextRequest))
        assert row is not None
        assert row.original_text == (caption or "")
        assert row.attachments_json[0]["file_id"] == "large"
        assert "stored_path" not in row.attachments_json[0]
    assert worker.run_once()
    assert not worker.run_once()
    manifest = calls[0]["image_attachments"][0]
    assert manifest["sha256"] == hashlib.sha256(png()).hexdigest()
    assert Path(manifest["stored_path"]).read_bytes() == png()
    assert Path(manifest["stored_path"]).is_relative_to(tmp_path / "enquiry-images")
    with factory() as session:
        assert session.scalar(select(TelegramTextRequest)).status == "OTHER"
        assert session.scalar(select(func.count()).select_from(Enquiry)) == 1  # setup catalogue enquiry only
        assert session.scalar(select(func.count()).select_from(Quotation)) == 0


@pytest.mark.parametrize("filename,mime", [("../../evil.png", "image/png"), ("scan.jpg", "image/jpeg"), ("scan.webp", "image/webp"), ("scan.gif", "image/gif")])
def test_image_document_routes_to_enquiry_not_supplier_import(postgres_session_factory, tmp_path, filename, mime):
    gateway, workflow, worker, calls = setup(postgres_session_factory, tmp_path, [plan(intent="other")])
    gateway.files["image"] = png()
    workflow.handle_update(message(100, document={"file_id": "image", "file_name": filename, "mime_type": mime}))
    assert worker.run_once()
    assert calls[0]["image_attachments"]
    with postgres_session_factory() as session:
        assert session.scalar(select(func.count()).select_from(TelegramSupplierUpload)) == 0


def test_unreadable_image_asks_for_replacement_without_model_or_search(postgres_session_factory, tmp_path):
    gateway, workflow, worker, calls = setup(postgres_session_factory, tmp_path, [])
    gateway.files["large"] = b"not an image"
    workflow.handle_update(photo())
    assert worker.run_once()
    assert not calls
    with postgres_session_factory() as session:
        row = session.scalar(select(TelegramTextRequest))
        assert row.status == "WAITING_INPUT" and row.enquiry_id is None
    assert any("Reply" in text for _, text, _ in gateway.messages)


def test_unclear_photo_without_enquiry_keeps_image_and_questions_for_plain_followup(postgres_session_factory, tmp_path):
    req = RequirementSet(request_type="EXACT_SKU", exact_sku="M185", quantity=2)
    gateway, workflow, worker, calls = setup(postgres_session_factory, tmp_path,
        [{**plan(intent="unclear"), "clarification_questions": ["Which product in the picture?"]}, plan(req, reference=True)])
    searches = []
    workflow.supplier_search = SimpleNamespace(search=lambda req: searches.append(req) or {"status": "NOT_FOUND", "offers": []})
    gateway.files["large"] = png()
    workflow.handle_update(photo())
    assert worker.run_once()
    with postgres_session_factory() as session:
        first = session.scalar(select(TelegramTextRequest))
        assert first.status == "WAITING_INPUT" and first.enquiry_id is None
    workflow.handle_update(message(101, text="M185, 2 pieces"))
    assert worker.run_once()
    assert calls[1]["reference_image_attachments"][0]["sha256"] == hashlib.sha256(png()).hexdigest()
    assert calls[1]["reference_clarification_questions"] == ["Which product in the picture?"]
    assert len(searches) == 1


def test_unknown_sender_photo_is_never_downloaded(postgres_session_factory, tmp_path):
    gateway, workflow, worker, calls = setup(postgres_session_factory, tmp_path, [])
    workflow.handle_update(photo(user=999))
    assert not worker.run_once()
    assert not calls
    with postgres_session_factory() as session:
        assert session.scalar(select(func.count()).select_from(TelegramTextRequest)) == 0


def test_actual_question_blocks_all_lines_before_any_enquiry_or_search(postgres_session_factory, tmp_path):
    complete = RequirementSet(request_type="EXACT_SKU", exact_sku="M185", quantity=2)
    uncertain = complete.model_copy(update={"exact_sku": "DRIVE-1", "raw_extraction": {"clarification_questions": ["Confirm the exact model?"]}})
    gateway, workflow, worker, calls = setup(postgres_session_factory, tmp_path, [plan(complete, uncertain)])
    workflow.supplier_search = SimpleNamespace(search=lambda req: pytest.fail("Searched while a question remained"))
    workflow.handle_update(message(100, text="M185 and DRIVE-1, 2 each"))
    assert worker.run_once()
    with postgres_session_factory() as session:
        row = session.scalar(select(TelegramTextRequest))
        assert row.status == "WAITING_INPUT" and row.enquiry_id is None
    assert sum("Confirm the exact model?" in text for _, text, _ in gateway.messages) == 1


def test_multiple_pending_short_answer_asks_reply_and_preserves_pending_tasks(postgres_session_factory, tmp_path):
    missing = RequirementSet(request_type="EXACT_SKU", exact_sku="M185", quantity=None)
    gateway, workflow, worker, calls = setup(postgres_session_factory, tmp_path, [plan(missing), plan(missing), plan(intent="unclear")])
    for update_id in (100, 101):
        workflow.handle_update(message(update_id, text="M185"))
        assert worker.run_once()
    workflow.handle_update(message(102, text="2 pieces"))
    assert worker.run_once()
    with postgres_session_factory() as session:
        rows = session.scalars(select(TelegramTextRequest).order_by(TelegramTextRequest.id)).all()
        assert rows[0].status == rows[1].status == "WAITING_INPUT"
        assert rows[2].parent_request_id is None and rows[2].status == "WAITING_INPUT"
    assert "Reply" in gateway.messages[-1][1]


def test_multiturn_correction_supersedes_only_related_pending_and_keeps_other_lines(postgres_session_factory, tmp_path):
    mouse = RequirementSet(request_type="EXACT_SKU", exact_sku="M185", quantity=None)
    drive = RequirementSet(request_type="EXACT_SKU", exact_sku="DRIVE-1", quantity=3)
    updated_mouse = mouse.model_copy(update={"quantity": 2, "raw_extraction": {"clarification_questions": ["Confirm M185 model?"]}})
    final_mouse = mouse.model_copy(update={"quantity": 2})
    gateway, workflow, worker, calls = setup(postgres_session_factory, tmp_path,
        [plan(mouse, drive), plan(updated_mouse, drive, reference=True), plan(intent="other"), plan(final_mouse, drive, reference=True)])
    searches = []
    workflow.supplier_search = SimpleNamespace(search=lambda req: searches.append(req) or {"status": "NOT_FOUND", "offers": []})
    gateway.files["large"] = png()
    workflow.handle_update(photo(caption="M185 and DRIVE-1"))
    assert worker.run_once()
    workflow.handle_update(message(101, text="Mouse 2 pieces"))
    assert worker.run_once()
    with postgres_session_factory() as session:
        rows = session.scalars(select(TelegramTextRequest).order_by(TelegramTextRequest.id)).all()
        assert [r.status for r in rows] == ["SUPERSEDED", "WAITING_INPUT"]
    workflow.handle_update(message(102, text="hello"))
    assert worker.run_once()
    assert not searches
    workflow.handle_update(message(103, text="Confirm M185"))
    assert worker.run_once()
    assert calls[3]["reference_requirements"][0]["quantity"] == 2
    assert calls[3]["reference_requirements"][1]["quantity"] == 3
    assert len(calls[3]["reference_image_attachments"]) == 1
    assert [(r.exact_sku, r.quantity) for r in searches] == [("M185", 2), ("DRIVE-1", 3)]
    with postgres_session_factory() as session:
        assert session.scalar(select(func.count()).select_from(Quotation)) == 0


def test_validated_download_is_reused_after_interpreter_retry(postgres_session_factory, tmp_path):
    gateway, workflow, worker, calls = setup(postgres_session_factory, tmp_path, [])
    gateway.files["large"] = png()
    downloads = []
    original_download = gateway.download_file
    gateway.download_file = lambda file_id, **kwargs: downloads.append(file_id) or original_download(file_id, **kwargs)
    workflow.text_requests.interpreter = SimpleNamespace(interpret=lambda source: (_ for _ in ()).throw(RuntimeError("offline")))
    workflow.handle_update(photo())
    with postgres_session_factory() as session:
        request_id = session.scalar(select(TelegramTextRequest.id))
    with pytest.raises(RuntimeError, match="offline"):
        workflow.text_requests.process(request_id, lambda: None)
    workflow.text_requests.interpreter = SimpleNamespace(interpret=lambda source: plan(intent="other"))
    workflow.text_requests.process(request_id, lambda: None)
    assert downloads == ["large"]


def test_xlsx_document_keeps_supplier_import_route(postgres_session_factory, tmp_path):
    gateway, workflow, worker, calls = setup(postgres_session_factory, tmp_path, [])
    workflow.handle_update(message(100, document={"file_id": "xlsx", "file_name": "stock.xlsx",
        "mime_type": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"}))
    with postgres_session_factory() as session:
        assert session.scalar(select(func.count()).select_from(TelegramSupplierUpload)) == 1
        assert session.scalar(select(func.count()).select_from(TelegramTextRequest)) == 0
        assert session.scalar(select(Job)).job_type == "TELEGRAM_SUPPLIER_UPLOAD"
    assert not calls


def test_many_gif_frames_are_rejected_before_parser(tmp_path):
    from app.services.telegram_enquiry_images import store_images
    frames = [Image.new("RGB", (20, 20), (index * 20, 0, 0)) for index in range(11)]
    stream = BytesIO()
    frames[0].save(stream, "GIF", save_all=True, append_images=frames[1:], duration=100)
    gateway = SimpleNamespace(download_file=lambda *args, **kwargs: stream.getvalue())
    with pytest.raises(ValueError):
        store_images(gateway, tmp_path, 1, [{"file_id": "gif"}])


def test_overlimit_reference_context_requests_new_task_without_retries(postgres_session_factory, tmp_path):
    from app.clock import FixedTrialClock
    gateway, workflow, worker, calls = setup(postgres_session_factory, tmp_path, [])
    now = FixedTrialClock().now()
    with postgres_session_factory.begin() as session:
        parent = TelegramTextRequest(chat_id=202, user_id=101, message_id=50, original_text="images",
            status="WAITING_INPUT", plan_json=plan(intent="unclear"), created_at=now, updated_at=now,
            attachments_json=[{"stored_path": f"/server/{i}.png", "sha256": f"{i:064x}", "file_size": 100} for i in range(11)])
        session.add(parent)
    workflow.handle_update(message(100, text="2 pieces"))
    assert worker.run_once()
    assert not calls
    with postgres_session_factory() as session:
        child = session.scalar(select(TelegramTextRequest).where(TelegramTextRequest.message_id == 100))
        assert child.status == "WAITING_INPUT"


def test_coworker_explicit_reply_to_image_uses_shared_reference_and_actual_actor(postgres_session_factory, tmp_path):
    from tests.integration.test_telegram_team import bind
    req = RequirementSet(request_type="EXACT_SKU", exact_sku="M185", quantity=None)
    gateway, workflow, worker, calls = setup(postgres_session_factory, tmp_path,
        [plan(req), plan(req.model_copy(update={"quantity": 2}), reference=True)])
    bind(workflow)
    gateway.files["large"] = png()
    update = photo()
    update["message"]["chat"]["id"] = -100
    workflow.handle_update(update)
    assert worker.run_once()
    workflow.handle_update(message(101, text="2 pieces", reply=100, user=303, chat=-100))
    assert worker.run_once()
    assert calls[1]["reference_image_attachments"]
    with postgres_session_factory() as session:
        child = session.scalar(select(TelegramTextRequest).where(TelegramTextRequest.message_id == 101))
        assert child.status == "COMPLETED" and child.user_id == 303


@pytest.mark.parametrize("change", ["revoke", "group"])
def test_queued_image_rechecks_authorization_before_download(postgres_session_factory, tmp_path, change):
    from app.jobs.telegram_text import TelegramTextJobHandler
    from app.services.jobs import JobWorker
    from app.telegram.fake import FakeTelegramGateway
    from tests.integration.test_telegram_team import bind
    from tests.integration.test_telegram_workflow import _service
    gateway = FakeTelegramGateway()
    workflow = _service(postgres_session_factory, gateway, tmp_path)
    bind(workflow)
    update = photo(user=303)
    update["message"]["chat"]["id"] = -100
    workflow.handle_update(update)
    if change == "revoke":
        command = message(105, text="/revoke", user=101, chat=-100)
        command["message"]["reply_to_message"] = {"from": {"id": 303}}
    else:
        command = message(105, text="/setgroup", user=101, chat=-200)
        command["message"]["chat"]["type"] = "supergroup"
    workflow.handle_update(command)
    before = len(gateway.messages)
    worker = JobWorker(workflow.text_requests.queue, "revoked-test",
        {"PROCESS_TELEGRAM_TEXT": TelegramTextJobHandler(workflow.text_requests)})
    assert worker.run_once()
    assert len(gateway.messages) == before
    with postgres_session_factory() as session:
        assert session.scalar(select(TelegramTextRequest)).status == "REJECTED"


def test_group_changed_during_image_interpretation_cancels_without_delivery(postgres_session_factory, tmp_path):
    from app.jobs.telegram_text import TelegramTextJobHandler
    from app.services.jobs import JobWorker
    from app.telegram.fake import FakeTelegramGateway
    from tests.integration.test_telegram_team import bind
    from tests.integration.test_telegram_workflow import _service
    gateway = FakeTelegramGateway()
    workflow = _service(postgres_session_factory, gateway, tmp_path)
    bind(workflow)
    gateway.files["large"] = png()
    update = photo(user=303)
    update["message"]["chat"]["id"] = -100
    workflow.handle_update(update)
    def interpret(source):
        command = message(105, text="/setgroup", user=101, chat=-200)
        command["message"]["chat"]["type"] = "supergroup"
        workflow.handle_update(command)
        return plan(RequirementSet(request_type="EXACT_SKU", exact_sku="M185", quantity=2))
    workflow.text_requests.interpreter = SimpleNamespace(interpret=interpret)
    worker = JobWorker(workflow.text_requests.queue, "moved-group-test",
        {"PROCESS_TELEGRAM_TEXT": TelegramTextJobHandler(workflow.text_requests)})
    assert worker.run_once()
    with postgres_session_factory() as session:
        assert session.scalar(select(TelegramTextRequest)).status == "REJECTED"
        assert session.scalar(select(func.count()).select_from(Enquiry)) == 0
    assert not any("M185" in text for _, text, _ in gateway.messages)


def test_unclear_intermediate_reply_retains_previous_product_requirements(postgres_session_factory, tmp_path):
    from app.clock import FixedTrialClock
    from app.telegram.fake import FakeTelegramGateway
    from tests.integration.test_telegram_workflow import _service
    workflow = _service(postgres_session_factory, FakeTelegramGateway(), tmp_path)
    now = FixedTrialClock().now()
    req = RequirementSet(request_type="EXACT_SKU", exact_sku="M185", quantity=2)
    with postgres_session_factory.begin() as session:
        first = TelegramTextRequest(chat_id=202, user_id=101, message_id=50, original_text="M185 2 pieces",
            status="SUPERSEDED", plan_json=plan(req), created_at=now, updated_at=now)
        session.add(first)
        session.flush()
        second = TelegramTextRequest(chat_id=202, user_id=101, message_id=51, original_text="change the first one",
            parent_request_id=first.id, status="WAITING_INPUT", plan_json={**plan(intent="unclear", reference=True),
            "clarification_questions": ["Which model?"]}, created_at=now, updated_at=now)
        session.add(second)
        session.flush()
        third = TelegramTextRequest(chat_id=202, user_id=101, message_id=52, original_text="M186 instead",
            parent_request_id=second.id, status="QUEUED", created_at=now, updated_at=now)
        session.add(third)
        session.flush()
        context = workflow.text_requests._context(session, third)
    assert context["reference_requirements"][0]["exact_sku"] == "M185"
    assert context["reference_requirements"][0]["quantity"] == 2
    assert context["reference_clarification_questions"] == ["Which model?"]
