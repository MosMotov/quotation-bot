from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

from jinja2 import Environment, FileSystemLoader, select_autoescape


def test_web_review_renders_proof_and_source_selection_without_html_injection():
    templates = Environment(loader=FileSystemLoader(Path("src/app/web_assets/templates")), autoescape=select_autoescape())
    item = SimpleNamespace(id=1, line_no=3, quantity=2, request_type="SPECIFICATION", exact_sku=None, status="NO_VALID_OFFER")
    offer = SimpleNamespace(id=9, enquiry_item_id=1, product="<script>alert(1)</script>",
        supplier="BaNANA", unit_cost_thb=Decimal("379"), url="https://www.bnn.in.th/th/p/m185_1",
        checked_at=datetime.now(timezone.utc), evidence_hash="hash", confirmed_at=None,
        evidence_json={"unverified": ["quantity"], "stock_count": None, "source_excerpt": "1000 DPI"})
    record = SimpleNamespace(id=1, request_id="DEMO", status="NEW", subject="Demo", original_text="", customer_name="Demo", customer_email="", parser_type="", parser_version="")
    html = templates.get_template("enquiry.html").render(title="Demo", record=record, items=[item],
        request=SimpleNamespace(url=SimpleNamespace(path="/enquiries/1")), url_for=lambda name, path: '/static' + path,
        offers=[offer], comparisons=[], selected_ids=[], offer_errors={})
    assert "1000 DPI" in html and '/web-offers/9/confirm' in html
    assert '<script>alert(1)</script>' not in html
    assert 'name="acknowledged"' in html and '/enquiries/1/quotation' in html
