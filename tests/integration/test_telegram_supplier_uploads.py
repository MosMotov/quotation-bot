from sqlalchemy import func, select

from app.clock import FixedTrialClock
from app.jobs.supplier_uploads import SupplierUploadJobHandler
from app.persistence.models import AuditEvent, Job, Supplier, SupplierImport, SupplierObservation, TelegramSupplierUpload
from app.services.jobs import JobWorker
from app.telegram.fake import FakeTelegramGateway
from tests.integration.test_telegram_workflow import _callback, _service


def environment(factory, tmp_path):
    gateway = FakeTelegramGateway()
    workflow = _service(factory, gateway, tmp_path)
    worker = JobWorker(workflow.supplier_uploads.queue, "upload-test",
                      {"TELEGRAM_SUPPLIER_UPLOAD": SupplierUploadJobHandler(workflow.supplier_uploads)})
    now = FixedTrialClock().now()
    with factory.begin() as session:
        supplier = Supplier(code="NEW_VENDOR", name="New vendor", importer_key="TELEGRAM_MAPPED",
                            is_active=True, created_at=now, updated_at=now)
        other = Supplier(code="OTHER", name="Other", importer_key="TELEGRAM_MAPPED",
                         is_active=True, created_at=now, updated_at=now)
        session.add_all([supplier, other])
        session.flush()
    return gateway, workflow, worker, supplier.id, other.id


def message(update_id, *, document=None, text=None, reply=None, user=101, chat=202):
    result = {"update_id": update_id, "message": {"message_id": update_id, "from": {"id": user}, "chat": {"id": chat}}}
    if document:
        result["message"]["document"] = document
    if text:
        result["message"]["text"] = text
    if reply:
        result["message"]["reply_to_message"] = {"message_id": reply}
    return result


def receive(factory, workflow, worker, gateway, *, update_id=100, content=b"SKU,Cost,Qty\nM185,379,2\n", filename="stock.csv"):
    file_id = f"file-{update_id}"
    gateway.files[file_id] = content
    update = message(update_id, document={"file_id": file_id, "file_name": filename, "file_size": len(content)})
    workflow.handle_update(update)
    workflow.handle_update(update)
    assert worker.run_once()
    with factory() as session:
        row = session.scalar(select(TelegramSupplierUpload).where(TelegramSupplierUpload.message_id == update_id))
        assert row.status == "SUPPLIER"
        assert row.file_sha256 and row.stored_path
        return row.id


def preview(factory, workflow, worker, upload_id, supplier_id, *, update_id=200):
    workflow.handle_update(_callback(update_id, f"i:{upload_id}:s:{supplier_id}"))
    assert worker.run_once()
    with factory() as session:
        return session.get(TelegramSupplierUpload, upload_id)


def confirm(workflow, worker, row, *, update_id=300):
    workflow.handle_update(_callback(update_id, f"i:{row.id}:c:{row.revision}"))
    workflow.handle_update(_callback(update_id, f"i:{row.id}:c:{row.revision}"))
    assert worker.run_once()


def test_file_preview_and_confirmation_import_once_and_preserve_other_suppliers(postgres_session_factory, tmp_path):
    factory = postgres_session_factory
    gateway, workflow, worker, supplier_id, other_id = environment(factory, tmp_path)
    upload_id = receive(factory, workflow, worker, gateway)
    row = preview(factory, workflow, worker, upload_id, supplier_id)
    assert row.status == "READY" and row.preview_json["rows_valid"] == 1
    with factory() as session:
        assert session.scalar(select(func.count()).select_from(SupplierObservation)) == 0
    confirm(workflow, worker, row)
    with factory() as session:
        stored = session.get(TelegramSupplierUpload, upload_id)
        assert stored.status == "COMPLETED"
        snapshot = session.get(SupplierImport, stored.supplier_import_id)
        assert snapshot.is_current and snapshot.mapping_sha256
        item = session.scalar(select(SupplierObservation))
        assert str(item.unit_cost_thb) == "379.00" and item.stock_qty == 2
        assert item.source_row == 2 and item.raw_values_json["SKU"] == "M185"
        assert session.get(Supplier, other_id).is_active
        audit = session.scalar(select(AuditEvent).where(AuditEvent.action == "TELEGRAM_SUPPLIER_IMPORT"))
        assert audit.actor_identifier == "101" and audit.metadata_json["file_sha256"] == stored.file_sha256
        assert session.scalar(select(func.count()).select_from(SupplierImport)) == 1
    assert any("เรียบร้อย" in m[1] for m in gateway.messages)


def test_no_price_upload_supports_explicit_test_cost_after_restart(postgres_session_factory, tmp_path):
    factory = postgres_session_factory
    gateway, workflow, worker, supplier_id, _ = environment(factory, tmp_path)
    upload_id = receive(factory, workflow, worker, gateway, content=b'SKU,Description,Qty\nM185,Mouse,5\n')
    row = preview(factory, workflow, worker, upload_id, supplier_id)
    assert row.status == 'EDITING' and row.preview_json['rows_valid'] == 0
    previous_revision = row.revision
    workflow.handle_update(_callback(220, f'i:{upload_id}:v:{row.revision}'))
    assert worker.run_once()
    with factory() as session:
        row = session.get(TelegramSupplierUpload, upload_id)
        assert row.status == 'READY' and row.preview_json['rows_valid'] == 1
        assert row.mapping_json['cost'] == {'fixed_thb': '1000'}
        assert row.preview_json['sample'][0]['cost'] == '1000.00'
    workflow.handle_update(_callback(221, f'i:{upload_id}:v:{previous_revision}'))
    assert 'ล่าสุด' in gateway.answers[-1][1]
    workflow = _service(factory, gateway, tmp_path)
    worker = JobWorker(workflow.supplier_uploads.queue, 'restarted-fixed-cost',
        {'TELEGRAM_SUPPLIER_UPLOAD': SupplierUploadJobHandler(workflow.supplier_uploads)})
    confirm(workflow, worker, row, update_id=300)
    with factory() as session:
        uploaded = session.get(TelegramSupplierUpload, upload_id)
        assert uploaded.status == 'COMPLETED'
        observation = session.scalar(select(SupplierObservation))
        assert observation.unit_cost_thb == 1000 and observation.stock_qty == 5
        audit = session.scalar(select(AuditEvent).where(AuditEvent.action == 'TELEGRAM_SUPPLIER_IMPORT'))
        assert audit.metadata_json['mapping']['cost'] == {'fixed_thb': '1000'}


def test_new_supplier_name_and_pending_upload_survive_workflow_restart(postgres_session_factory, tmp_path):
    factory = postgres_session_factory
    gateway, workflow, worker, supplier_id, other_id = environment(factory, tmp_path)
    upload_id = receive(factory, workflow, worker, gateway)
    workflow.handle_update(_callback(200, f"i:{upload_id}:n"))
    with factory() as session:
        reply = session.get(TelegramSupplierUpload, upload_id).reply_message_id
    workflow = _service(factory, gateway, tmp_path)
    worker = JobWorker(workflow.supplier_uploads.queue, "restarted",
                      {"TELEGRAM_SUPPLIER_UPLOAD": SupplierUploadJobHandler(workflow.supplier_uploads)})
    workflow.handle_update(message(201, text="ร้าน ตัวอย่าง", reply=reply))
    assert worker.run_once()
    with factory() as session:
        row = session.get(TelegramSupplierUpload, upload_id)
        supplier = session.get(Supplier, row.supplier_id)
        assert supplier.name == "ร้าน ตัวอย่าง" and not supplier.is_active
    confirm(workflow, worker, row)
    with factory() as session:
        assert session.get(Supplier, supplier.id).is_active
        assert session.get(TelegramSupplierUpload, upload_id).status == "COMPLETED"


def test_manual_columns_and_stale_confirmation_are_bound_to_preview(postgres_session_factory, tmp_path):
    factory = postgres_session_factory
    gateway, workflow, worker, supplier_id, other_id = environment(factory, tmp_path)
    upload_id = receive(factory, workflow, worker, gateway, content=b"Part,Net,OnHand\nM185,300,2\n")
    row = preview(factory, workflow, worker, upload_id, supplier_id)
    assert row.status == "EDITING"
    for index in range(3):
        workflow.handle_update(_callback(210 + index, f"i:{upload_id}:h:{index}:{index + 1}:{row.revision}"))
        assert worker.run_once()
        with factory() as session:
            row = session.get(TelegramSupplierUpload, upload_id)
    assert row.status == "READY"
    old_revision = row.revision
    workflow.handle_update(_callback(220, f"i:{upload_id}:h:1:2:{old_revision}"))
    workflow.handle_update(_callback(221, f"i:{upload_id}:c:{old_revision}"))
    assert "ล่าสุด" in gateway.answers[-1][1]
    assert worker.run_once()
    with factory() as session:
        row = session.get(TelegramSupplierUpload, upload_id)
    confirm(workflow, worker, row)
    with factory() as session:
        assert session.scalar(select(SupplierObservation)).unit_cost_thb == 300


def test_same_file_mapping_duplicates_and_mapping_changes_are_distinct_imports(postgres_session_factory, tmp_path):
    factory = postgres_session_factory
    gateway, workflow, worker, supplier_id, other_id = environment(factory, tmp_path)
    content = b"SKU,Cost,Qty,Special\nM185,300,2,275\n"
    for update_id in (100, 101, 102):
        upload_id = receive(factory, workflow, worker, gateway, update_id=update_id, content=content)
        row = preview(factory, workflow, worker, upload_id, supplier_id, update_id=update_id + 100)
        if update_id == 102:
            workflow.handle_update(_callback(250, f"i:{upload_id}:h:1:4:{row.revision}"))
            assert worker.run_once()
            with factory() as session:
                row = session.get(TelegramSupplierUpload, upload_id)
        confirm(workflow, worker, row, update_id=update_id + 200)
    with factory() as session:
        imports = session.scalars(select(SupplierImport).order_by(SupplierImport.id)).all()
        assert len(imports) == 2 and imports[0].file_sha256 == imports[1].file_sha256
        assert imports[0].mapping_sha256 != imports[1].mapping_sha256
        assert imports[1].is_current and not imports[0].is_current
        assert session.scalar(select(SupplierObservation).where(SupplierObservation.supplier_import_id == imports[1].id)).unit_cost_thb == 275


def test_unauthorized_invalid_and_oversized_documents_do_not_queue_downloads(postgres_session_factory, tmp_path):
    factory = postgres_session_factory
    gateway, workflow, worker, supplier_id, other_id = environment(factory, tmp_path)
    for i, data in enumerate([
        message(1, document={"file_id": "secret", "file_name": "stock.csv"}, user=999),
        message(2, document={"file_id": "file", "file_name": "stock.pdf"}),
        message(3, document={"file_id": "file", "file_name": "stock.xlsx", "file_size": 21 * 1024 * 1024}),
    ]):
        workflow.handle_update(data)
    with factory() as session:
        assert session.scalar(select(func.count()).select_from(Job)) == 0
        assert session.scalar(select(func.count()).select_from(TelegramSupplierUpload)) == 0


def test_zero_valid_rows_cancel_and_tampered_source_do_not_publish(postgres_session_factory, tmp_path):
    from pathlib import Path
    factory = postgres_session_factory
    gateway, workflow, worker, supplier_id, other_id = environment(factory, tmp_path)
    upload_id = receive(factory, workflow, worker, gateway, content=b"SKU,Cost,Qty\nM185,Call,unknown\n")
    row = preview(factory, workflow, worker, upload_id, supplier_id)
    assert row.status == "EDITING" and row.preview_json["rows_valid"] == 0
    workflow.handle_update(_callback(300, f"i:{upload_id}:c:{row.revision}"))
    assert "ก่อน" in gateway.answers[-1][1]
    workflow.handle_update(_callback(301, f"i:{upload_id}:x"))
    upload_id = receive(factory, workflow, worker, gateway, update_id=101)
    row = preview(factory, workflow, worker, upload_id, supplier_id, update_id=201)
    Path(row.stored_path).write_text("SKU,Cost,Qty\nM185,1,999\n")
    confirm(workflow, worker, row, update_id=302)
    with factory() as session:
        assert session.scalar(select(func.count()).select_from(SupplierImport)) == 0
        assert session.get(TelegramSupplierUpload, upload_id).status == "FAILED"


def test_retry_after_delivery_failure_keeps_the_already_published_snapshot(postgres_session_factory, tmp_path, monkeypatch):
    from datetime import timedelta
    from app.domain.enums import JobStatus
    factory = postgres_session_factory
    gateway, workflow, worker, supplier_id, other_id = environment(factory, tmp_path)
    upload_id = receive(factory, workflow, worker, gateway)
    row = preview(factory, workflow, worker, upload_id, supplier_id)
    original = gateway.send_message
    def fail_completion(chat, text, buttons=None):
        if "เรียบร้อย" in text:
            raise RuntimeError("Telegram unavailable")
        return original(chat, text, buttons)
    monkeypatch.setattr(gateway, "send_message", fail_completion)
    confirm(workflow, worker, row)
    with factory() as session:
        stored = session.get(TelegramSupplierUpload, upload_id)
        snapshot_id = stored.supplier_import_id
        assert stored.status == "COMPLETED"
        assert session.scalar(select(Job).where(Job.payload_json["phase"].astext == "import")).status == JobStatus.PENDING
    monkeypatch.setattr(gateway, "send_message", original)
    worker.queue.clock = FixedTrialClock(FixedTrialClock().now() + timedelta(seconds=2))
    assert worker.run_once()
    with factory() as session:
        assert session.scalar(select(func.count()).select_from(SupplierImport)) == 1
        assert session.get(TelegramSupplierUpload, upload_id).supplier_import_id == snapshot_id
        assert session.scalar(select(func.count()).select_from(AuditEvent).where(AuditEvent.action == "TELEGRAM_SUPPLIER_IMPORT")) == 1
    assert sum("เรียบร้อย" in m[1] for m in gateway.messages) == 1


def test_prepare_retry_after_prompt_delivery_failure_resumes_from_archived_file(postgres_session_factory, tmp_path, monkeypatch):
    from datetime import timedelta
    factory = postgres_session_factory
    gateway, workflow, worker, supplier_id, other_id = environment(factory, tmp_path)
    gateway.files["file"] = b"SKU,Cost,Qty\nM185,300,2\n"
    workflow.handle_update(message(100, document={"file_id": "file", "file_name": "stock.csv"}))
    original = gateway.send_message
    monkeypatch.setattr(gateway, "send_message", lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("offline")))
    assert worker.run_once()
    with factory() as session:
        row = session.scalar(select(TelegramSupplierUpload))
        assert row.status == "SUPPLIER" and row.file_sha256
    monkeypatch.setattr(gateway, "send_message", original)
    monkeypatch.setattr(gateway, "download_file", lambda *a, **kw: (_ for _ in ()).throw(AssertionError("redownloaded")))
    worker.queue.clock = FixedTrialClock(FixedTrialClock().now() + timedelta(seconds=2))
    assert worker.run_once()
    assert any("supplier ใด" in m[1] for m in gateway.messages)


def test_partial_invalid_rows_are_retained_and_failed_completion_rolls_back_publication(postgres_session_factory, tmp_path):
    import pytest
    from pathlib import Path
    from app.importers.registry import ImporterRegistry
    from app.services.imports import SupplierImportService
    factory = postgres_session_factory
    gateway, workflow, worker, supplier_id, other_id = environment(factory, tmp_path)
    upload_id = receive(factory, workflow, worker, gateway, content=b"SKU,Cost,Qty\nM185,300,2\nBAD,Call,unknown\n")
    row = preview(factory, workflow, worker, upload_id, supplier_id)
    assert row.preview_json["rows_valid"] == row.preview_json["rows_invalid"] == 1
    confirm(workflow, worker, row)
    with factory() as session:
        original_id = session.get(TelegramSupplierUpload, upload_id).supplier_import_id
        observations = session.scalars(select(SupplierObservation).order_by(SupplierObservation.id)).all()
        assert observations[0].is_valid and not observations[1].is_valid
        code = session.get(Supplier, supplier_id).code
    importer = workflow.supplier_uploads._importer(row, code)
    registry = ImporterRegistry()
    registry.register(importer)
    def rollback(session, result):
        raise ValueError("publication callback failed")
    with pytest.raises(ValueError, match="callback failed"):
        SupplierImportService(factory, FixedTrialClock(), registry).import_file(code, Path(row.stored_path),
            mapping_sha256="changed-mapping", on_completed=rollback)
    with factory() as session:
        assert session.get(SupplierImport, original_id).is_current
        assert session.scalar(select(func.count()).select_from(SupplierImport).where(SupplierImport.is_current.is_(True))) == 1
