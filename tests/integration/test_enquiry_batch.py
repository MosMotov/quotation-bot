from sqlalchemy import func, select
import json

from app.clock import FixedTrialClock
from app.domain.enums import EnquiryStatus
from app.domain.schemas import RequirementSet
from app.persistence.models import Enquiry, EnquiryItem
from app.services.decisions import EnquiryDecisionService
from tests.integration.test_quotations import _selected_comparison


class BatchParser:
    parser_type = "TEST_BATCH"
    parser_version = "1"

    def __init__(self, items):
        self.items = items

    def parse_many(self, source):
        return self.items


def test_enquiry_callback_queues_work_without_parsing(
    postgres_session_factory, tmp_path
):
    from app.persistence.models import Job
    from app.services.jobs import DurableJobQueue
    from app.telegram.fake import FakeTelegramGateway
    from tests.integration.test_telegram_workflow import _email, _service

    service = _service(postgres_session_factory, FakeTelegramGateway(), tmp_path)
    service.job_queue = DurableJobQueue(postgres_session_factory, FixedTrialClock())
    email_id = _email(
        postgres_session_factory, {"request_id": "QUEUED", "body": "process later"}
    )
    service._classify_email(email_id, "enquiry")
    service._classify_email(email_id, "enquiry")
    with postgres_session_factory() as session:
        jobs = session.scalars(select(Job)).all()
        assert len(jobs) == 1
        assert jobs[0].job_type == "PROCESS_ENQUIRY"
        assert jobs[0].payload_json == {"email_id": email_id, "actor_user_id": None}
        assert session.scalar(select(func.count()).select_from(Enquiry)) == 0


def test_batch_persists_all_items_and_reuses_results(postgres_session_factory):
    _selected_comparison(postgres_session_factory)
    parser = BatchParser(
        [
            RequirementSet(
                request_type="EXACT_SKU", exact_sku="UNKNOWN-ONE", quantity=2
            ),
            RequirementSet(
                request_type="EXACT_SKU", exact_sku="UNKNOWN-TWO", quantity=3
            ),
        ]
    )
    service = EnquiryDecisionService(
        postgres_session_factory, FixedTrialClock(), parser=parser
    )
    source = {"request_id": "BATCH-TEST", "body": "two items"}
    results = service.process_enquiries(source)
    assert len(results) == 2
    assert results[0].enquiry_id == results[1].enquiry_id
    assert all(r.status == EnquiryStatus.NO_VALID_OFFER for r in results)
    assert service.process_enquiries(source) == results
    with postgres_session_factory() as session:
        rows = session.scalars(
            select(EnquiryItem)
            .where(EnquiryItem.enquiry_id == results[0].enquiry_id)
            .order_by(EnquiryItem.line_no)
        ).all()
        assert [(r.line_no, r.exact_sku, r.quantity) for r in rows] == [
            (1, "UNKNOWN-ONE", 2),
            (2, "UNKNOWN-TWO", 3),
        ]


def test_enquiry_matches_exact_manufacturer_part_number(
    postgres_session_factory, tmp_path
):
    from app.importers.catalogue import CatalogueImporter
    from app.importers.registry import default_registry
    from app.persistence.models import CatalogueProduct
    from app.services.imports import CatalogueImportService, SupplierImportService
    from tests.fixtures.workbooks import catalogue_workbook, supplier_a_workbook

    clock = FixedTrialClock()
    CatalogueImportService(
        postgres_session_factory, clock, CatalogueImporter()
    ).import_file(
        catalogue_workbook(
            tmp_path / "catalogue.xlsx",
            extra_columns={"Manufacturer part number": "MPN-AT14-001"},
        )
    )
    SupplierImportService(
        postgres_session_factory, clock, default_registry()
    ).import_file("SUPPLIER_A", supplier_a_workbook(tmp_path / "supplier.xlsx"))
    with postgres_session_factory() as session:
        product = session.scalar(select(CatalogueProduct))
        assert product is not None
        expected_sku = product.sku_normalized

    service = EnquiryDecisionService(
        postgres_session_factory,
        clock,
        parser=BatchParser(
            [
                RequirementSet(
                    request_type="EXACT_SKU",
                    exact_sku="mpn-at14-001",
                    quantity=1,
                )
            ]
        ),
    )
    results = service.process_enquiries(
        {"request_id": "PART-NUMBER-QUERY", "body": "MPN-AT14-001 quantity 1"}
    )

    assert results[0].status == EnquiryStatus.OFFER_SELECTED
    assert results[0].sku_normalized == expected_sku


def test_telegram_all_database_summary_precedes_buttons(
    postgres_session_factory, tmp_path
):
    from app.persistence.models import CatalogueProduct, TelegramNotification
    from app.telegram.fake import FakeTelegramGateway
    from tests.integration.test_telegram_workflow import _email, _service

    _selected_comparison(postgres_session_factory)
    with postgres_session_factory() as session:
        sku = session.scalar(
            select(CatalogueProduct.sku_normalized).where(
                CatalogueProduct.lifecycle == "Active"
            )
        )
    gateway = FakeTelegramGateway()
    service = _service(postgres_session_factory, gateway, tmp_path)
    service.enquiry_parser = BatchParser(
        [RequirementSet(request_type="EXACT_SKU", exact_sku=sku, quantity=1)] * 2
    )
    email_id = _email(
        postgres_session_factory, {"request_id": "ALL-DB", "body": "two items"}
    )
    service._classify_email(email_id, "enquiry")
    query_messages = [m for m in gateway.messages if "สเปกที่ลูกค้าขอ" in m[1]]
    summaries = [m for m in gateway.messages if not m[2] and "สเปกที่ลูกค้าขอ" not in m[1]]
    controls = [m for m in gateway.messages if m[2]]
    assert query_messages and summaries and controls
    request_text = "\n".join(m[1] for m in query_messages)
    assert f"1. {sku} ×1" in request_text and f"2. {sku} ×1" in request_text
    assert "request_type" not in request_text and "exact_sku" not in request_text
    text = "\n".join(m[1] for m in summaries)
    assert "1." in text and "2." in text
    assert text.count("พบใน database") == 2
    assert "localhost" not in text and "/comparisons/" not in text
    query_index = gateway.messages.index(query_messages[0])
    assert query_index < gateway.messages.index(summaries[0])
    assert gateway.messages.index(controls[0]) > gateway.messages.index(summaries[-1])
    with postgres_session_factory() as session:
        notification = session.scalar(
            select(TelegramNotification).where(
                TelegramNotification.dedupe_key.like("enquiry:%:requirements:0")
            )
        )
        assert notification.message_kind == "ENQUIRY_REQUIREMENTS"


def test_mixed_database_summary_lists_each_supplier_allocation(
    postgres_session_factory, tmp_path
):
    from app.services.enquiry_report import EnquiryReportService
    from tests.integration.test_quotations import _mixed_source_comparison

    result = _mixed_source_comparison(postgres_session_factory, tmp_path)
    messages, controls = EnquiryReportService(
        postgres_session_factory, FixedTrialClock()
    ).build([result])

    assert controls == [(1, result.comparison_id)]
    report = "\n".join(messages)
    assert "SUPPLIER_A ×2" in report
    assert "SUPPLIER_B ×3" in report
    assert "ราคาขายต่อหน่วย: ฿176.00 EX VAT" in report
    assert "- VAT:" in report and "- ยอดรวม:" in report
    assert "snapshot" in report and "วันที่" in report


def test_model_column_is_enforced_as_a_specification_constraint(postgres_session_factory):
    from app.persistence.models import CatalogueProduct
    _selected_comparison(postgres_session_factory)
    with postgres_session_factory() as session:
        product = session.scalar(select(CatalogueProduct).where(CatalogueProduct.lifecycle == "Active"))
        model, category, brand = product.model, product.category, product.brand
        product.attributes_json = {key: value for key, value in product.attributes_json.items() if key != "model"}
        session.commit()
    assert model
    for suffix, requested_model, status in [
        ("MATCH", model, EnquiryStatus.OFFER_SELECTED),
        ("MISMATCH", "Different model", EnquiryStatus.NO_VALID_OFFER),
    ]:
        service = EnquiryDecisionService(postgres_session_factory, FixedTrialClock(), parser=BatchParser([
            RequirementSet(request_type="SPECIFICATION", quantity=1, category=category, brand=brand,
                           extra_constraints={"model": requested_model})]))
        result = service.process_enquiries({"request_id": f"MODEL-{suffix}", "body": requested_model})[0]
        assert result.status == status


def test_enquiry_persists_the_exact_ai_contract(postgres_session_factory, monkeypatch):
    import subprocess
    from app.parsers.codex_enquiries import CodexEnquiryParser
    from app.persistence.models import CatalogueProduct, EnquiryRequirement
    _selected_comparison(postgres_session_factory)
    with postgres_session_factory() as session:
        sku = session.scalar(select(CatalogueProduct.sku_normalized).where(CatalogueProduct.lifecycle == "Active"))
    query = RequirementSet(request_type="EXACT_SKU", exact_sku=sku, quantity=1).model_dump(mode="json", exclude={"raw_extraction", "preferences"})
    query["extra_constraints"] = []
    monkeypatch.setattr("app.parsers.codex_enquiries.subprocess.run", lambda args, **kwargs:
        subprocess.CompletedProcess(args, 0, json.dumps({"items": [{"query": query, "clarification_questions": []}]}), ""))
    parser = CodexEnquiryParser()
    result = EnquiryDecisionService(postgres_session_factory, FixedTrialClock(), parser=parser).process_enquiries(
        {"request_id": "AI-CONTRACT-PERSISTENCE", "body": f"Please quote {sku} x1"})[0]
    with postgres_session_factory() as session:
        record = session.scalar(select(EnquiryRequirement).where(EnquiryRequirement.enquiry_item_id == result.enquiry_item_id))
        assert record.raw_extraction_json["ai_contract"] == parser.contract()
        assert session.get(Enquiry, result.enquiry_id).parser_version == parser.parser_version


def test_mixed_summary_searches_only_missing_and_reuses_evidence(
    postgres_session_factory, tmp_path
):
    from app.persistence.models import CatalogueProduct
    from app.telegram.fake import FakeTelegramGateway
    from tests.integration.test_telegram_workflow import _email, _service

    _selected_comparison(postgres_session_factory)
    with postgres_session_factory() as session:
        sku = session.scalar(
            select(CatalogueProduct.sku_normalized).where(
                CatalogueProduct.lifecycle == "Active"
            )
        )
    calls = []

    class Search:
        def search(self, requirements):
            calls.append(requirements.exact_sku)
            return {"status": "NOT_FOUND", "offers": []}

    gateway = FakeTelegramGateway()
    service = _service(postgres_session_factory, gateway, tmp_path)
    service.supplier_search = Search()
    service.enquiry_parser = BatchParser(
        [
            RequirementSet(request_type="EXACT_SKU", exact_sku=sku, quantity=1),
            RequirementSet(request_type="EXACT_SKU", exact_sku="UNKNOWN-X", quantity=2),
        ]
    )
    email_id = _email(
        postgres_session_factory, {"request_id": "MIXED", "body": "two items"}
    )
    service.process_enquiry_email(email_id)
    count = len(gateway.messages)
    service.process_enquiry_email(email_id)
    assert calls == ["UNKNOWN-X"]
    assert len(gateway.messages) == count
    text = "\n".join(m[1] for m in gateway.messages)
    assert "1." in text and "2." in text and "ไม่พบข้อเสนอที่ผ่านเงื่อนไข" in text


def test_new_supplier_snapshot_removes_omitted_skus_from_enquiry(
    postgres_session_factory, tmp_path
):
    from app.importers.catalogue import CatalogueImporter
    from app.importers.registry import default_registry
    from app.services.imports import CatalogueImportService, SupplierImportService
    from tests.fixtures.workbooks import catalogue_workbook, supplier_a_workbook

    clock = FixedTrialClock()
    CatalogueImportService(
        postgres_session_factory, clock, CatalogueImporter()
    ).import_file(catalogue_workbook(tmp_path / "catalogue.xlsx"))
    imports = SupplierImportService(
        postgres_session_factory, clock, default_registry()
    )
    imports.import_file(
        "SUPPLIER_A", supplier_a_workbook(tmp_path / "old.xlsx")
    )
    imports.import_file(
        "SUPPLIER_A",
        supplier_a_workbook(tmp_path / "new.xlsx", sku="SKU-OTHER"),
    )
    result = EnquiryDecisionService(
        postgres_session_factory,
        clock,
        parser=BatchParser(
            [
                RequirementSet(
                    request_type="EXACT_SKU",
                    exact_sku="TRIAL-AT14-U7-32-512-P3",
                    quantity=1,
                )
            ]
        ),
    ).process_enquiries({"request_id": "OMITTED-SKU"})[0]

    assert result.status == EnquiryStatus.NO_VALID_OFFER


def test_only_current_snapshot_conflicts_reject_matching(
    postgres_session_factory, tmp_path
):
    from openpyxl import load_workbook

    from app.importers.catalogue import CatalogueImporter
    from app.importers.registry import default_registry
    from app.services.imports import CatalogueImportService, SupplierImportService
    from tests.fixtures.workbooks import catalogue_workbook, supplier_a_workbook

    clock = FixedTrialClock()
    CatalogueImportService(
        postgres_session_factory, clock, CatalogueImporter()
    ).import_file(catalogue_workbook(tmp_path / "catalogue.xlsx"))
    imports = SupplierImportService(
        postgres_session_factory, clock, default_registry()
    )
    conflicting_path = supplier_a_workbook(tmp_path / "conflicting.xlsx")
    workbook = load_workbook(conflicting_path)
    sheet = workbook["Stock Price"]
    row = [sheet.cell(7, column).value for column in range(1, 8)]
    row[2] = 28500
    sheet.append(row)
    workbook.save(conflicting_path)
    imports.import_file("SUPPLIER_A", conflicting_path)
    clean_path = supplier_a_workbook(
        tmp_path / "clean.xlsx", cost=29000, metadata="clean"
    )

    def decide(request_id):
        return EnquiryDecisionService(
            postgres_session_factory,
            clock,
            parser=BatchParser(
                [
                    RequirementSet(
                        request_type="EXACT_SKU",
                        exact_sku="TRIAL-AT14-U7-32-512-P3",
                        quantity=1,
                    )
                ]
            ),
        ).process_enquiries({"request_id": request_id})[0]

    current_conflict = decide("CURRENT-CONFLICT")
    imports.import_file("SUPPLIER_A", clean_path)
    archived_conflict = decide("ARCHIVED-CONFLICT")

    assert current_conflict.status == EnquiryStatus.NO_VALID_OFFER
    assert archived_conflict.status == EnquiryStatus.OFFER_SELECTED


def test_batch_confirmations_do_not_replace_other_item(postgres_session_factory):
    from app.persistence.models import CatalogueProduct, QuotationLine, QuotationVersion
    from app.services.quotations import QuotationService

    _selected_comparison(postgres_session_factory)
    with postgres_session_factory() as session:
        sku = session.scalar(
            select(CatalogueProduct.sku_normalized).where(
                CatalogueProduct.lifecycle == "Active"
            )
        )
    parser = BatchParser(
        [
            RequirementSet(request_type="EXACT_SKU", exact_sku=sku, quantity=q)
            for q in (1, 2)
        ]
    )
    results = EnquiryDecisionService(
        postgres_session_factory, FixedTrialClock(), parser=parser
    ).process_enquiries({"request_id": "QUOTE-BATCH"})
    quotes = QuotationService(postgres_session_factory, FixedTrialClock())
    first = quotes.confirm_offer(results[0].comparison_id)
    second = quotes.confirm_offer(results[1].comparison_id)
    assert first.quotation_id != second.quotation_id
    assert quotes.confirm_offer(results[0].comparison_id).version_id == first.version_id
    with postgres_session_factory() as session:
        assert session.get(QuotationVersion, first.version_id).superseded_at is None
        assert (
            session.scalar(
                select(QuotationLine.enquiry_item_id).where(
                    QuotationLine.quotation_version_id == second.version_id
                )
            )
            == results[1].enquiry_item_id
        )


def test_partial_summary_delivery_retries_before_any_confirmation(
    postgres_session_factory, tmp_path
):
    import pytest

    from app.persistence.models import CatalogueProduct
    from app.telegram.fake import FakeTelegramGateway
    from app.telegram.http_gateway import TelegramAPIError
    from tests.integration.test_telegram_workflow import _email, _service

    _selected_comparison(postgres_session_factory)
    with postgres_session_factory() as session:
        sku = session.scalar(
            select(CatalogueProduct.sku_normalized).where(
                CatalogueProduct.lifecycle == "Active"
            )
        )

    class InterruptedGateway(FakeTelegramGateway):
        interrupted = False

        def send_message(self, chat_id, text, buttons=None):
            if len(self.messages) == 1 and not self.interrupted:
                self.interrupted = True
                raise TelegramAPIError("connection interrupted")
            return super().send_message(chat_id, text, buttons)

    gateway = InterruptedGateway()
    service = _service(postgres_session_factory, gateway, tmp_path)
    service.enquiry_parser = BatchParser(
        [RequirementSet(request_type="EXACT_SKU", exact_sku=sku, quantity=1)] * 35
    )
    email_id = _email(
        postgres_session_factory, {"request_id": "LONG-REPORT", "body": "many items"}
    )
    with pytest.raises(TelegramAPIError):
        service.process_enquiry_email(email_id)
    assert not any(message[2] for message in gateway.messages)
    service.process_enquiry_email(email_id)
    query_messages = [m[1] for m in gateway.messages if "สเปกที่ลูกค้าขอ" in m[1]]
    summaries = [
        m[1] for m in gateway.messages if not m[2] and "สเปกที่ลูกค้าขอ" not in m[1]
    ]
    assert len(query_messages) > 1
    assert [message.split("\n", 1)[0].rsplit("(", 1)[1].rstrip(")")
            for message in query_messages] == [f"{i}/{len(query_messages)}" for i in range(1, len(query_messages) + 1)]
    restored_query = "\n".join(query_messages)
    for i in range(1, 36):
        assert sum(line.startswith(f"{i}. ") for line in restored_query.splitlines()) == 1
    assert "request_type" not in restored_query
    text = "\n".join(summaries)
    for i in range(1, 36):
        assert sum(line.startswith(f"{i}. ") for line in text.splitlines()) == 1
    first_control = next(i for i, m in enumerate(gateway.messages) if m[2])
    assert first_control == len(summaries) + len(query_messages)
    assert gateway.messages.index(next(m for m in gateway.messages if "สเปกที่ลูกค้าขอ" in m[1])) == 0


def test_web_discoveries_and_errors_are_reported_without_quote_buttons(
    postgres_session_factory, tmp_path
):
    from app.telegram.fake import FakeTelegramGateway
    from tests.integration.test_telegram_workflow import _email, _service

    _selected_comparison(postgres_session_factory)

    class Search:
        def search(self, requirements):
            if requirements.exact_sku == "UNKNOWN-FAIL":
                return {
                    "status": "FAILED",
                    "offers": [],
                    "error": "Web search timed out",
                }
            return {
                "status": "FOUND",
                "offers": [
                    {
                        "supplier": "ร้านไทย",
                        "product": "UNKNOWN-WEB",
                        "price_text": "2,000 THB",
                        "stock_text": "พร้อมส่ง แต่ไม่ระบุจำนวนคงเหลือ",
                        "stock_status": "in_stock",
                        "stock_count": None,
                        "unverified": ["quantity"],
                        "url": "https://supplier.co.th/item",
                    }
                ],
            }

    gateway = FakeTelegramGateway()
    service = _service(postgres_session_factory, gateway, tmp_path)
    service.supplier_search = Search()
    service.enquiry_parser = BatchParser(
        [
            RequirementSet(request_type="EXACT_SKU", exact_sku=sku, quantity=1)
            for sku in ("UNKNOWN-WEB", "UNKNOWN-FAIL")
        ]
    )
    email_id = _email(postgres_session_factory, {"request_id": "WEB-REPORT"})
    service.process_enquiry_email(email_id)
    text = "\n".join(m[1] for m in gateway.messages)
    assert "พบแหล่งสินค้าจากเว็บ" in text and "https://supplier.co.th/item" in text
    assert "ยังยืนยันไม่ได้: จำนวน" in text
    assert "ค้นเว็บไม่สำเร็จ" in text
    assert all(m[2] is None for m in gateway.messages)


def test_telegram_cannot_confirm_before_summary_is_delivered(
    postgres_session_factory, tmp_path
):
    import pytest

    from app.persistence.models import CatalogueProduct
    from app.telegram.fake import FakeTelegramGateway
    from tests.integration.test_telegram_workflow import _email, _service

    _selected_comparison(postgres_session_factory)
    with postgres_session_factory() as session:
        sku = session.scalar(
            select(CatalogueProduct.sku_normalized).where(
                CatalogueProduct.lifecycle == "Active"
            )
        )
    email_id = _email(postgres_session_factory, {"request_id": "NOT-DELIVERED"})
    result = EnquiryDecisionService(
        postgres_session_factory,
        FixedTrialClock(),
        parser=BatchParser(
            [RequirementSet(request_type="EXACT_SKU", exact_sku=sku, quantity=1)]
        ),
    ).process_enquiries({"request_id": "NOT-DELIVERED", "email_id": email_id})[0]
    service = _service(postgres_session_factory, FakeTelegramGateway(), tmp_path)
    with pytest.raises(ValueError, match="summary"):
        service._use_offer(result.comparison_id)


def test_old_supplier_timestamp_remains_eligible_at_confirmation(
    postgres_session_factory,
):
    from datetime import timedelta
    from app.clock import TRIAL_NOW
    from app.services.quotations import QuotationService

    comparison_id = _selected_comparison(postgres_session_factory)

    class LaterClock:
        def now(self):
            return TRIAL_NOW + timedelta(days=3)

    created = QuotationService(
        postgres_session_factory, LaterClock()
    ).confirm_offer(comparison_id)
    assert created.status == EnquiryStatus.PENDING_APPROVAL


def test_recovered_enquiry_worker_cannot_send_results(
    postgres_session_factory, tmp_path
):
    from app.jobs.enquiries import EnquiryJobHandler
    from app.persistence.models import Job
    from app.services.jobs import DurableJobQueue, JobWorker
    from app.telegram.fake import FakeTelegramGateway
    from tests.integration.test_job_queue import MutableClock
    from tests.integration.test_telegram_workflow import _service, _email

    _selected_comparison(postgres_session_factory)
    clock = MutableClock()
    queue = DurableJobQueue(postgres_session_factory, clock, lease_seconds=30)
    gateway = FakeTelegramGateway()
    workflow = _service(postgres_session_factory, gateway, tmp_path)
    workflow.enquiry_parser = BatchParser(
        [
            RequirementSet(
                request_type="EXACT_SKU", exact_sku="UNKNOWN-LEASE", quantity=1
            )
        ]
    )

    class Search:
        def search(self, requirements):
            clock.advance(seconds=31)
            assert queue.recover_stale() == 1
            assert queue.claim("replacement") is not None
            return {"status": "NOT_FOUND", "offers": []}

    workflow.supplier_search = Search()
    email_id = _email(postgres_session_factory, {"request_id": "LEASE-LOST"})
    job = queue.enqueue("PROCESS_ENQUIRY", {"email_id": email_id})
    worker = JobWorker(
        queue, "original", {"PROCESS_ENQUIRY": EnquiryJobHandler(workflow)}
    )
    assert worker.run_once()
    assert gateway.messages
    assert all("สเปกที่ลูกค้าขอ" in message[1] for message in gateway.messages)
    with postgres_session_factory() as session:
        stored = session.get(Job, job.id)
        assert stored.status == "RUNNING"
        assert stored.locked_by == "replacement"


def test_running_enquiry_cannot_be_closed_by_old_classification_button(postgres_session_factory, tmp_path):
    import pytest
    from app.services.jobs import DurableJobQueue
    from app.telegram.fake import FakeTelegramGateway
    from tests.integration.test_telegram_workflow import _service, _email
    workflow = _service(postgres_session_factory, FakeTelegramGateway(), tmp_path)
    workflow.job_queue = DurableJobQueue(postgres_session_factory, FixedTrialClock())
    email_id = _email(postgres_session_factory, {"request_id": "PENDING-JOB"})
    workflow._classify_email(email_id, "enquiry")
    with pytest.raises(ValueError, match="processing"):
        workflow._classify_email(email_id, "not_enquiry")
