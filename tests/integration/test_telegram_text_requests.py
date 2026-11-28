from datetime import timedelta
from types import SimpleNamespace

from sqlalchemy import func, select

from app.clock import FixedTrialClock
from app.domain.schemas import RequirementSet
from app.jobs.telegram_text import TelegramTextJobHandler
from app.persistence.models import CatalogueProduct, Enquiry, EnquiryItem, Job, Quotation, Supplier, TelegramSupplierUpload, TelegramTextRequest
from app.services.jobs import JobWorker
from app.telegram.fake import FakeTelegramGateway
from tests.integration.test_quotations import _selected_comparison
from tests.integration.test_telegram_supplier_uploads import message
from tests.integration.test_telegram_workflow import _callback, _service
from tests.integration.test_web_quotations import offer


def plan(*requirements, intent="request", reference=False):
    return {"intent": intent, "uses_reference": reference,
            "requirements": [r.model_dump(mode="json") for r in requirements]}


def setup(factory, tmp_path, plans):
    _selected_comparison(factory)
    gateway = FakeTelegramGateway()
    workflow = _service(factory, gateway, tmp_path)
    workflow.email_intake_enabled = False
    calls = []
    def interpret(source):
        calls.append(source)
        return plans[len(calls) - 1]
    workflow.text_requests.interpreter = SimpleNamespace(interpret=interpret)
    worker = JobWorker(workflow.text_requests.queue, "telegram-text-test",
        {"PROCESS_TELEGRAM_TEXT": TelegramTextJobHandler(workflow.text_requests)})
    workflow.supplier_search = SimpleNamespace(search=lambda req: {
        "status": "FOUND", "discovery_source": "google", "offers": [{**offer(), "discovery_source": "google"}]})
    return gateway, workflow, worker, calls


def test_pasted_email_becomes_enquiry_and_keeps_existing_quote_buttons(postgres_session_factory, tmp_path):
    factory = postgres_session_factory
    gateway, workflow, worker, calls = setup(factory, tmp_path, [])
    with factory() as session:
        sku = session.scalar(select(CatalogueProduct.sku_normalized).where(CatalogueProduct.lifecycle == "Active"))
    workflow.text_requests.interpreter = SimpleNamespace(interpret=lambda source: plan(
        RequirementSet(request_type="EXACT_SKU", exact_sku=sku, quantity=1)))
    body = f"From: Buyer\nSubject: ขอใบเสนอราคา\nPlease quote {sku}, quantity 1."
    update = message(100, text=body)
    workflow.handle_update(update)
    workflow.handle_update(update)
    assert worker.run_once()
    controls = [m for m in gateway.messages if m[2] and m[2][0][0][1].startswith("c:")]
    assert len(controls) == 1
    with factory() as session:
        stored = session.scalar(select(TelegramTextRequest))
        enquiry = session.get(Enquiry, stored.enquiry_id)
        assert stored.status == "COMPLETED" and enquiry.email_id is None and enquiry.original_text == body
        assert session.scalar(select(func.count()).select_from(Quotation)) == 0
    workflow.handle_update(_callback(200, controls[0][2][0][0][1]))
    assert len(gateway.photos) == len(gateway.documents) == 1


def test_missing_quantity_is_asked_before_search_then_reply_uses_database_context(postgres_session_factory, tmp_path):
    factory = postgres_session_factory
    req = RequirementSet(request_type="EXACT_SKU", exact_sku="M185", quantity=None)
    gateway, workflow, worker, calls = setup(factory, tmp_path, [plan(req), plan(req.model_copy(update={"quantity": 2}), reference=True)])
    search_calls = []
    workflow.supplier_search = SimpleNamespace(search=lambda req: search_calls.append(req) or {"status": "NOT_FOUND", "offers": []})
    workflow.handle_update(message(100, text="ช่วยหาราคา M185"))
    assert worker.run_once()
    assert not search_calls
    question = next(m for m in gateway.messages if "จำนวนกี่ชิ้น" in m[1])
    reply_id = gateway.messages.index(question) + 1
    workflow.handle_update(message(101, text="2 ชิ้น", reply=reply_id))
    assert worker.run_once()
    assert calls[1]["reference_requirements"][0]["exact_sku"] == "M185"
    assert calls[1]["reference_customer_text"] == "ช่วยหาราคา M185"
    assert len(search_calls) == 1 and search_calls[0].quantity == 2
    with factory() as session:
        requests = session.scalars(select(TelegramTextRequest).order_by(TelegramTextRequest.id)).all()
        assert requests[0].status == "SUPERSEDED" and requests[1].status == "COMPLETED"
        assert requests[0].enquiry_id != requests[1].enquiry_id


def test_random_text_cannot_become_supplier_name_without_exact_reply(postgres_session_factory, tmp_path):
    factory = postgres_session_factory
    gateway, workflow, worker, calls = setup(factory, tmp_path, [plan(intent="other")])
    now = FixedTrialClock().now()
    with factory.begin() as session:
        session.add(TelegramSupplierUpload(chat_id=202, user_id=101, message_id=99, file_id="file", filename="stock.csv",
            status="NAMING", reply_message_id=55, created_at=now, updated_at=now))
        before = session.scalar(select(func.count()).select_from(Supplier))
    workflow.handle_update(message(100, text="asdf"))
    assert worker.run_once()
    assert any("ช่วยเรื่องขอใบเสนอราคา" in m[1] for m in gateway.messages)
    with factory() as session:
        assert session.scalar(select(func.count()).select_from(Supplier)) == before
        assert session.scalar(select(TelegramSupplierUpload)).status == "NAMING"
        assert session.scalar(select(TelegramTextRequest)).status == "OTHER"


def test_multiple_product_lines_and_new_request_do_not_silently_merge_pending_context(postgres_session_factory, tmp_path):
    factory = postgres_session_factory
    mouse = RequirementSet(request_type="EXACT_SKU", exact_sku="M185", quantity=None)
    drive = RequirementSet(request_type="EXACT_SKU", exact_sku="DRIVE-1", quantity=3)
    gateway, workflow, worker, calls = setup(factory, tmp_path, [plan(mouse), plan(drive, drive.model_copy(update={"exact_sku": "DRIVE-2"}))])
    workflow.handle_update(message(100, text="M185"))
    assert worker.run_once()
    workflow.handle_update(message(101, text="ขอ DRIVE-1 และ DRIVE-2 อย่างละ 3"))
    assert worker.run_once()
    with factory() as session:
        rows = session.scalars(select(TelegramTextRequest).order_by(TelegramTextRequest.id)).all()
        assert rows[0].status == "WAITING_INPUT" and rows[1].status == "COMPLETED"
        items = session.scalars(select(EnquiryItem).where(EnquiryItem.enquiry_id == rows[1].enquiry_id).order_by(EnquiryItem.line_no)).all()
        assert [(i.exact_sku, i.quantity) for i in items] == [("DRIVE-1", 3), ("DRIVE-2", 3)]


def test_authorization_and_unrelated_messages_never_run_product_search(postgres_session_factory, tmp_path):
    factory = postgres_session_factory
    gateway, workflow, worker, calls = setup(factory, tmp_path, [plan(intent="other")])
    workflow.supplier_search = SimpleNamespace(search=lambda req: (_ for _ in ()).throw(AssertionError("searched unrelated text")))
    workflow.handle_update(message(100, text="ขอราคา M185 2", user=999))
    assert not worker.run_once()
    workflow.handle_update(message(101, text="hello"))
    assert worker.run_once() and len(calls) == 1
    with factory() as session:
        row = session.scalar(select(TelegramTextRequest))
        assert row.status == "OTHER" and row.enquiry_id is None


def test_delivery_retry_does_not_reinterpret_or_repeat_supplier_search(postgres_session_factory, tmp_path, monkeypatch):
    factory = postgres_session_factory
    req = RequirementSet(request_type="EXACT_SKU", exact_sku="M185", quantity=2)
    gateway, workflow, worker, calls = setup(factory, tmp_path, [plan(req)])
    search_calls = []
    workflow.supplier_search = SimpleNamespace(search=lambda req: search_calls.append(req) or {"status": "NOT_FOUND", "offers": []})
    workflow.handle_update(message(100, text="ขอราคา M185 2"))
    original = gateway.send_message
    def fail_result(chat, text, buttons=None):
        if "ไม่พบข้อเสนอ" in text:
            raise RuntimeError("offline")
        return original(chat, text, buttons)
    monkeypatch.setattr(gateway, "send_message", fail_result)
    assert worker.run_once()
    monkeypatch.setattr(gateway, "send_message", original)
    worker.queue.clock = FixedTrialClock(FixedTrialClock().now() + timedelta(seconds=2))
    assert worker.run_once()
    assert len(calls) == len(search_calls) == 1
    with factory() as session:
        assert session.scalar(select(TelegramTextRequest)).status == "COMPLETED"
