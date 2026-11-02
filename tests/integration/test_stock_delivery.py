from app.domain.schemas import RequirementSet
from app.telegram.fake import FakeTelegramGateway
from tests.integration.test_enquiry_batch import BatchParser
from tests.integration.test_quotations import _selected_comparison
from tests.integration.test_telegram_workflow import _email, _service


def test_telegram_filters_waiting_stock_from_fresh_and_cached_search(postgres_session_factory, tmp_path):
    factory = postgres_session_factory
    _selected_comparison(factory)
    calls = []
    class Search:
        def search(self, requirements):
            calls.append(requirements.exact_sku)
            return {"status":"FOUND", "offers":[{"supplier":"Thai shop", "product":"NO-DB-SKU",
                "stock_status":"in_stock", "stock_count":None, "stock_text":"รอเติมสต็อก",
                "price_text":"25000 THB", "url":"https://supplier.co.th/waiting-stock", "unverified":["quantity"]}]}
    gateway = FakeTelegramGateway()
    service = _service(factory, gateway, tmp_path)
    service.supplier_search = Search()
    service.enquiry_parser = BatchParser([RequirementSet(request_type="EXACT_SKU", exact_sku="NO-DB-SKU", quantity=2)])
    email_id = _email(factory, {"request_id":"WAITING-STOCK", "body":"Please quote NO-DB-SKU"})
    service.process_enquiry_email(email_id)
    service.process_enquiry_email(email_id)
    text = "\n".join(message[1] for message in gateway.messages)
    assert calls == ["NO-DB-SKU"]
    assert "ไม่พบข้อเสนอที่ผ่านเงื่อนไข" in text
    assert "https://supplier.co.th/waiting-stock" not in text
    assert not any(message[2] for message in gateway.messages)
