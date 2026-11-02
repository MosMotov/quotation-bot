from io import BytesIO

import pytest
from fastapi.testclient import TestClient
from pypdf import PdfReader

from mock_quotation.documents import quotation_html, quotation_pdf
from mock_quotation.main import _demo_quotation, _peak_quote, app, store
from tests.unit.test_mock_quotation_api import PAYLOAD


def test_demo_pdf_is_readable_single_page_a4_with_thai_and_matching_totals():
    response = TestClient(app).get("/demo/quotation/document")
    assert response.status_code == 200
    assert response.headers["content-type"] == "application/pdf"
    reader = PdfReader(BytesIO(response.content))
    assert len(reader.pages) == 1
    page = reader.pages[0]
    assert float(page.mediabox.width) == pytest.approx(595.28, abs=1)
    assert float(page.mediabox.height) == pytest.approx(841.89, abs=1)
    text = page.extract_text()
    for expected in ("ใบเสนอราคา", "DEMO-QT-preview", "Business Notebook", "62,000.00",
                     "4,340.00", "66,340.00", "ผู้ออกเอกสาร"):
        assert expected in text


def test_stored_legacy_quotation_has_real_pdf_and_escaped_customer_data(tmp_path):
    store.configure(tmp_path / "mock.sqlite3")
    payload = {**PAYLOAD, "customer": {"name": '<script>alert("customer")</script>'}}
    client = TestClient(app)
    result = client.post("/v1/quotations", json=payload).json()
    path = f"/v1/quotations/{result['external_id']}"
    html = client.get(path + "/view").text
    assert "<script>alert" not in html
    assert "&lt;script&gt;alert" in html
    reader = PdfReader(BytesIO(client.get(path + "/document").content))
    assert "MQ-000001" in reader.pages[0].extract_text()
    assert "20.00" in reader.pages[0].extract_text()
    assert client.get("/v1/quotations/missing/document").status_code == 404
    assert client.get("/v1/quotations/missing/view").status_code == 404


@pytest.mark.parametrize("tax_status,vat_type,pretax,vat,total", [
    (0, 3, "100.00", "7.00", "107.00"),
    (1, 3, "93.46", "6.54", "100.00"),
    (2, 1, "100.00", "0.00", "100.00"),
])
def test_preview_uses_provider_amounts_for_each_tax_mode(tax_status,vat_type,pretax,vat,total):
    quote = _demo_quotation()
    quote.update(taxStatus=tax_status, products=[{"description": "สินค้า", "quantity": 1,
                 "price": 100, "discount": "0", "vatType": vat_type}])
    quote = _peak_quote({"external_id": "tax", "payload": {"peakQuotations": {"quotations": [quote]}}})
    html = quotation_html(quote)
    for value in (pretax,vat,total):
        assert value in html
    assert quote["documentLink"].endswith("/tax/document")
    assert quote["onlineViewLink"].endswith("/tax/view")


def test_long_quotation_keeps_all_lines_and_repeats_table_header():
    quote = _demo_quotation()
    quote["products"] = [{"description": f"ITEM-{i:02d} Notebook\nรายละเอียดสินค้าและบริการ",
                          "quantity": 1, "price": 100, "discount": "0", "vatType": 3}
                         for i in range(1, 36)]
    quote = _peak_quote({"external_id": "long", "payload": {"peakQuotations": {"quotations": [quote]}}})
    reader = PdfReader(BytesIO(quotation_pdf(quotation_html(quote))))
    assert len(reader.pages) > 1
    text = "\n".join(page.extract_text() for page in reader.pages)
    for i in range(1, 36):
        assert f"ITEM-{i:02d}" in text
    assert "ราคา/หน่วย" in reader.pages[1].extract_text()
    assert "รายละเอียดสินค้าและบริการ" in text
    assert "3,745.00" in text
    assert "3,745.00" in reader.pages[-1].extract_text()
    assert "ผู้ออกเอกสาร" in reader.pages[-1].extract_text()


def test_approval_preview_uses_real_parties_and_marks_draft_without_demo_identity():
    quote = _demo_quotation()
    quote.update(code="QT-LOCAL-V2", reference="ENQUIRY-ONE", status="PENDING_APPROVAL")
    quote["products"][0]["productCode"] = "NOTEBOOK-01"
    html = quotation_html(quote, preview=True,
                          seller={"name": "Real Seller <Company>", "address": "Bangkok", "tax_number": ""},
                          customer={"name": "Real Buyer <Team>", "email": "buyer@example.com"})
    assert "ร่างก่อนอนุมัติ" in html
    assert "Real Seller &lt;Company&gt;" in html
    assert "Real Buyer &lt;Team&gt;" in html
    assert "buyer@example.com" in html
    assert "NOTEBOOK-01" in html
    assert "QT-LOCAL-V2" in html
    assert "เอกสารจำลอง / DEMO" not in html
    assert "ลูกค้าตัวอย่าง" not in html
    assert "ข้อมูลผู้ขายสำหรับเดโม" not in html
