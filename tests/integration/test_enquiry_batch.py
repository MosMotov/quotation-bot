from sqlalchemy import func, select
import json
import pytest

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


def test_report_keeps_legacy_and_missing_requirement_rows_in_line_order(postgres_session_factory):
    from app.persistence.models import EnquiryRequirement
    from app.services.enquiry_report import EnquiryReportService

    factory, clock = postgres_session_factory, FixedTrialClock()
    _selected_comparison(factory)
    inputs = [RequirementSet(request_type="EXACT_SKU", exact_sku=f"PROD-{n}", quantity=n) for n in (1, 2, 3)]
    results = EnquiryDecisionService(factory, clock, parser=BatchParser(inputs)).process_enquiries(
        {"request_id": "REPORT-LEGACY", "body": "three lines"})
    with factory.begin() as session:
        records = session.scalars(select(EnquiryRequirement).join(EnquiryItem)
            .where(EnquiryItem.enquiry_id == results[0].enquiry_id).order_by(EnquiryItem.line_no)).all()
        records[0].raw_extraction_json = {"requirements": {"quantity": 1, "brand": "parsed", "preferences": {}}}
        records[1].raw_extraction_json = {}
        records[1].brand = "legacy"
        session.delete(records[2])
    assert EnquiryReportService(factory, clock)._persisted_requirements(results[0].enquiry_id) == [
        {"line_no": 1, "quantity": 1, "brand": "parsed"},
        {"line_no": 2, "request_type": "EXACT_SKU", "exact_sku": "PROD-2", "quantity": 2, "brand": "legacy"},
        {"line_no": 3, "request_type": "EXACT_SKU", "exact_sku": "PROD-3", "quantity": 3},
    ]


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
    message, = gateway.messages
    text = message[1]
    assert f"1. {sku} ×1" in text and f"2. {sku} ×1" in text
    assert text.count("✅") == 2 and "request_type" not in text
    assert "localhost" not in text and "/comparisons/" not in text
    assert sum(data.startswith("c:") for row in message[2] for _, data in row) == 2
    with postgres_session_factory() as session:
        notifications = session.scalars(select(TelegramNotification).where(
            TelegramNotification.message_kind == "ENQUIRY_RESULT")).all()
        assert len(notifications) == 1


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
    assert "ติดต่อร้านเพื่อยืนยันจำนวน" not in report
    assert "ราคาขายต่อหน่วย: ฿176.00 EX VAT" in report
    assert "- VAT:" in report and "- ยอดรวม:" in report
    assert "snapshot" in report and "วันที่" in report


@pytest.mark.parametrize("stock_a,stock_b,labels", [
    (2, 3, ("2 หน่วย", "3 หน่วย")),
    (0, None, ("0 หน่วย", "ไม่ระบุจำนวน")),
])
def test_matching_sku_with_incomplete_stock_is_visible(postgres_session_factory, tmp_path, stock_a, stock_b, labels):
    from fastapi.testclient import TestClient
    from app.main import create_app
    from app.services.enquiry_report import EnquiryReportService
    from app.services.supplier_options import comparison_options
    from tests.integration.test_quotations import _mixed_source_comparison

    factory, clock = postgres_session_factory, FixedTrialClock()
    result = _mixed_source_comparison(factory, tmp_path, quantity=6, stock_a=stock_a, stock_b=stock_b)
    messages, controls = EnquiryReportService(factory, clock).build([result])
    report = "\n".join(messages)
    assert "พบสินค้าตรงสเปกใน supplier · ติดต่อร้านเพื่อยืนยันจำนวน 6 หน่วย" in report
    for supplier, label in zip(("SUPPLIER_A", "SUPPLIER_B"), labels):
        line = next(line for line in report.splitlines() if line.startswith(f"- {supplier} ·"))
        assert "SKU TRIAL-AT14-U7-32-512-P3" in line and f"สต็อกที่แจ้ง {label}" in line
    assert result.status == EnquiryStatus.NO_VALID_OFFER and not result.allocations and not controls
    with factory() as session:
        assert comparison_options(session, result.comparison_id) == []
    page = TestClient(create_app(factory, clock)).get(f"/enquiries/{result.enquiry_id}")
    assert page.status_code == 200 and 'id="supplier-stock"' in page.text
    assert "SUPPLIER_A" in page.text and "SUPPLIER_B" in page.text


def test_model_column_is_enforced_as_a_specification_constraint(postgres_session_factory):
    from app.persistence.models import CatalogueProduct
    _selected_comparison(postgres_session_factory)
    with postgres_session_factory() as session:
        product = session.scalar(select(CatalogueProduct).where(CatalogueProduct.lifecycle == "Active"))
        model, category, brand = product.model, product.category, product.brand
        product.attributes_json = {key: value for key, value in product.attributes_json.items() if key != "model"}
        session.commit()
    assert model
    for suffix, requested_model, quantity, status in [
        ("MATCH", model, 1, EnquiryStatus.OFFER_SELECTED),
        ("MISMATCH", "Different model", 1, EnquiryStatus.NO_VALID_OFFER),
        ("MISMATCH-LOW-STOCK", "Different model", 10000, EnquiryStatus.NO_VALID_OFFER),
    ]:
        service = EnquiryDecisionService(postgres_session_factory, FixedTrialClock(), parser=BatchParser([
            RequirementSet(request_type="SPECIFICATION", quantity=quantity, category=category, brand=brand,
                           extra_constraints={"model": requested_model})]))
        result = service.process_enquiries({"request_id": f"MODEL-{suffix}", "body": requested_model})[0]
        assert result.status == status
        if suffix == "MISMATCH-LOW-STOCK":
            from app.services.enquiry_report import supplier_stock_leads
            with postgres_session_factory() as session:
                assert supplier_stock_leads(session, [result.comparison_id]) == []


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
    assert "1." in text and "2." in text and "ยังไม่พบข้อเสนอ" in text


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
    postgres_session_factory, tmp_path, monkeypatch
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

    from app.services.enquiry_report import message_parts
    monkeypatch.setattr("app.services.telegram_workflow.message_parts", lambda blocks: message_parts(blocks, limit=400))
    gateway = InterruptedGateway()
    service = _service(postgres_session_factory, gateway, tmp_path)
    service.enquiry_parser = BatchParser(
        [RequirementSet(request_type="EXACT_SKU", exact_sku=sku, quantity=1)] * 8
    )
    email_id = _email(postgres_session_factory, {"request_id": "LONG-REPORT", "body": "many items"})
    with pytest.raises(TelegramAPIError):
        service.process_enquiry_email(email_id)
    assert not any(message[2] for message in gateway.messages)
    service.process_enquiry_email(email_id)
    text = "\n".join(message[1] for message in gateway.messages)
    for i in range(1, 9):
        assert sum(line.startswith(f"{i}. ") for line in text.splitlines()) == 1
    assert [i for i, message in enumerate(gateway.messages) if message[2]] == [len(gateway.messages) - 1]
    assert gateway.messages[-1][1].startswith("คำขอ #")


def test_web_discoveries_and_errors_are_compact_and_store_choices_open_on_demand(
    postgres_session_factory, tmp_path
):
    from app.telegram.fake import FakeTelegramGateway
    from tests.integration.test_telegram_workflow import _callback, _email, _service

    _selected_comparison(postgres_session_factory)

    class Search:
        def search(self, requirements):
            if requirements.exact_sku == "UNKNOWN-FAIL":
                return {
                    "status": "FAILED",
                    "offers": [],
                    "error": "Web search timed out",
                }
            offer = {"supplier": "ร้านไทย", "product": "UNKNOWN-WEB", "price_text": "2,000 THB",
                     "unit_cost_thb": "2000", "stock_text": "พร้อมส่ง แต่ไม่ระบุจำนวนคงเหลือ",
                     "stock_status": "in_stock", "stock_count": None, "unverified": ["quantity"],
                     "url": "https://supplier.co.th/item"}
            return {"status": "FOUND", "discovery_source": "google", "offers": [
                offer,
                {**offer, "url": "https://shop.example/item"},
                {**offer, "url": "https://supplier.co.uk/item", "price_text": "£100"},
            ]}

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
    message, = gateway.messages
    assert "ร้านไทย" in message[1] and "เช็กว่าครบ 1 ชิ้น" in message[1]
    assert "ค้นเว็บไม่สำเร็จ" in message[1]
    buttons = [button for row in message[2] for button in row]
    assert not any(data.startswith("w:") for _, data in buttons)
    show_stores = next(data for label, data in buttons if label == "1. ดู 2 ร้าน")
    service.handle_update(_callback(8300, show_stores))
    service.handle_update(_callback(8301, show_stores))
    assert len(gateway.messages) == 2
    choices = [data for row in gateway.messages[-1][2] for _, data in row]
    assert choices[1::2] == ["https://supplier.co.th/item", "https://shop.example/item"]
    assert all(data.startswith("w:") for data in choices[::2])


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
    assert not gateway.messages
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
