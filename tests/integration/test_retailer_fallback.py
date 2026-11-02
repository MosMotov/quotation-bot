import json

from sqlalchemy import func, select

from app.persistence.models import (
    Comparison,
    ComparisonCandidate,
    Enquiry,
    EnquiryItem,
    EnquiryRequirement,
    Quotation,
    SupplierObservation,
)
from app.domain.schemas import RequirementSet
from app.services.jib_advice_product_finder import Product
from app.services.jib_advice_search import JibAdviceSupplierSearch
from app.services.supplier_search import CombinedSupplierSearch
from app.telegram.fake import FakeTelegramGateway
from tests.integration.test_enquiry_batch import BatchParser
from tests.integration.test_quotations import _selected_comparison
from tests.integration.test_telegram_workflow import _email, _service


def test_insufficient_database_stock_searches_both_retailers_and_reports_before_buttons(
    postgres_session_factory, tmp_path
):
    comparison_id = _selected_comparison(postgres_session_factory)
    with postgres_session_factory() as session:
        comparison = session.get(Comparison, comparison_id)
        sku = session.get(
            ComparisonCandidate, comparison.selected_candidate_id
        ).sku_normalized
        available = session.scalar(
            select(func.sum(SupplierObservation.stock_qty)).where(
                SupplierObservation.sku_normalized == sku
            )
        )
    requested = available + 1
    calls = []

    class PrimarySearch:
        def search(self, requirements):
            calls.append(("codex", requirements.quantity))
            return {"status": "NOT_FOUND", "offers": []}

    def retailer_runner(args):
        calls.append(("retailers", args.quantity))
        assert args.search_term == sku
        return {
            "products": [
                Product(
                    store=store,
                    name=f"Notebook {sku}",
                    url=url,
                    price_thb=25000,
                    ram_gb=32,
                    ssd_gb=512,
                    gpu=None,
                    cpu=None,
                    brand=None,
                    stock_status="in_stock",
                    stock_remaining=None,
                    stock_reason="Count not published",
                    checked_at="2026-10-01T00:00:00+00:00",
                )
                for store, url in (
                    ("jib", "https://www.jib.co.th/web/product/readProduct/123"),
                    ("advice", "https://www.advice.co.th/product/notebook/asus/example"),
                )
            ],
            "errors": [],
        }

    gateway = FakeTelegramGateway()
    workflow = _service(postgres_session_factory, gateway, tmp_path)
    workflow.supplier_search = CombinedSupplierSearch(
        PrimarySearch(), JibAdviceSupplierSearch(runner=retailer_runner)
    )
    workflow.enquiry_parser = BatchParser(
        [
            RequirementSet(request_type="EXACT_SKU", exact_sku=sku, quantity=1),
            RequirementSet(request_type="EXACT_SKU", exact_sku=sku, quantity=requested),
        ]
    )
    email_id = _email(
        postgres_session_factory,
        {"request_id": "RETAILER-STOCK-SHORTAGE", "body": "two stock requests"},
    )

    workflow.process_enquiry_email(email_id)

    assert calls == [("codex", requested), ("retailers", requested)]
    summaries = [message for message in gateway.messages if "พบแหล่งสินค้าจากเว็บ" in message[1]]
    assert summaries
    report = "\n".join(message[1] for message in gateway.messages)
    assert "พบใน database" in report
    assert "แหล่งสินค้า: JIB" in report and "แหล่งสินค้า: Advice" in report
    assert "ยังยืนยันไม่ได้" in report and "จำนวน" in report
    assert "/comparisons/" not in report
    assert "#web-offers" in report
    controls = [message for message in gateway.messages if message[2] and message[2][0][0][1].startswith("p:")]
    assert len(controls) == 1
    assert gateway.messages.index(controls[0]) > gateway.messages.index(summaries[-1])

    with postgres_session_factory() as session:
        records = session.scalars(
            select(EnquiryRequirement)
            .join(EnquiryItem)
            .join(Enquiry)
            .where(Enquiry.email_id == email_id)
            .order_by(EnquiryItem.line_no)
        ).all()
        assert "supplier_search" not in records[0].raw_extraction_json
        candidate_id = int(controls[0][2][0][0][1].split(":")[1])
        candidate = session.get(ComparisonCandidate, candidate_id)
        selected_comparison = session.get(Comparison, candidate.comparison_id)
        assert selected_comparison.enquiry_item_id == records[0].enquiry_item_id
        assert candidate.sku_normalized == sku
        stored = records[1].raw_extraction_json["supplier_search"]
        assert stored["status"] == "FOUND"
        assert {offer["supplier"] for offer in stored["offers"]} == {"JIB", "Advice"}
        assert all("quantity" in offer["unverified"] for offer in stored["offers"])
        assert "data:image" not in json.dumps(stored)
        assert session.scalar(select(func.count()).select_from(Quotation)) == 0

    count = len(gateway.messages)
    workflow.process_enquiry_email(email_id)
    assert len(gateway.messages) == count
    assert calls == [("codex", requested), ("retailers", requested)]
