from base64 import b64encode
from decimal import Decimal
from functools import lru_cache
from importlib.resources import files
import json
from pathlib import Path
from threading import BoundedSemaphore

from jinja2 import Environment, select_autoescape
from playwright.sync_api import sync_playwright

from app.domain.peak import tax_totals

_render_slots = BoundedSemaphore(2)


def money(value):
    return f"{Decimal(str(value)):,.2f}"


def date_label(value):
    return f"{value[6:8]}/{value[4:6]}/{value[:4]}" if value else "-"


@lru_cache(maxsize=1)
def template():
    root = files("app").joinpath("quotation_assets")
    env = Environment(autoescape=select_autoescape(default=True))
    env.filters["money"] = money
    env.filters["date_label"] = date_label
    return env.from_string(root.joinpath("templates", "quotation.html").read_text(encoding="utf-8"))


@lru_cache(maxsize=1)
def fonts():
    root = files("app").joinpath("quotation_assets", "fonts")
    return {weight: b64encode(root.joinpath(f"Sarabun-{weight}.ttf").read_bytes()).decode()
            for weight in ("Regular", "Bold")}


def load_seller_profile(path=None):
    values = {"name": "MOS Quotation", "address": "", "tax_number": "", "branch": "", "phone": "", "email": ""}
    if path:
        data = json.loads(Path(path).read_text(encoding="utf-8-sig"))
        if (not isinstance(data, dict) or not isinstance(data.get("name"), str) or not data["name"].strip()
                or any(key not in values or not isinstance(value, str) for key, value in data.items())):
            raise ValueError("Invalid quotation seller profile")
        values.update(data)
    return values


def quotation_html(quote, *, legacy=False, preview=False, seller=None, customer=None):
    rows = []
    if legacy:
        for item in quote["items"]:
            rows.append({"description": item["description"], "code": item["sku"],
                         "quantity": item["quantity"], "price": item["unit_price"],
                         "discount": "0", "vat_label": "-", "amount": item["line_total"]})
        subtotal = sum((Decimal(str(row["amount"])) for row in rows), Decimal("0"))
        values = {"code": quote["external_id"], "reference": quote["request_id"],
                  "customer": quote["customer"]["name"], "contact_id": "",
                  "issuedDate": "", "dueDate": "", "remark": "",
                  "status": "Draft",
                  "preTaxAmount": subtotal, "vatAmount": 0, "netAmount": subtotal,
                  "discount_amount": 0, "tax_label": "ไม่มีภาษีมูลค่าเพิ่ม"}
    else:
        for item in quote["products"]:
            amount = Decimal(str(item["price"])) * Decimal(str(item["quantity"]))
            discount = item.get("discount", "0")
            reduction = (amount * Decimal(discount[:-1]) / 100
                         if discount.endswith("%") else Decimal(discount))
            amount -= reduction
            vat, _ = tax_totals(amount, quote["taxStatus"], item["vatType"])
            rows.append({**item, "code": item.get("productCode") or item.get("sku", ""), "discount": discount,
                         "vat_label": {1: "-", 2: "0%", 3: "7%"}[item["vatType"]],
                         "amount": amount - vat if quote["taxStatus"] == 1 else amount})
        subtotal = sum((row["amount"] for row in rows), Decimal("0"))
        values = {**quote, "customer": "ลูกค้าตัวอย่าง", "contact_id": quote.get("contactId", ""),
                  "discount_amount": subtotal - Decimal(str(quote["preTaxAmount"])),
                  "tax_label": {0: "ราคาไม่รวมภาษีมูลค่าเพิ่ม", 1: "ราคารวมภาษีมูลค่าเพิ่ม",
                                2: "ไม่มีภาษีมูลค่าเพิ่ม"}[quote["taxStatus"]]}
    buyer = {"name": values["customer"], "address": "", "tax_number": "", "email": "", "code": values["contact_id"]}
    buyer.update(customer or {})
    merchant = load_seller_profile()
    merchant.update(seller or {})
    values.update(preview=preview, seller=merchant, buyer=buyer)
    return template().render(quote=values, rows=rows, subtotal=subtotal, fonts=fonts())


@lru_cache(maxsize=32)
def quotation_pdf(html, *, preview=False):
    with _render_slots, sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        try:
            page = browser.new_page()
            page.route("**/*", lambda route: route.abort())
            page.set_content(html, wait_until="load")
            page.evaluate("document.fonts.ready")
            return page.pdf(format="A4", print_background=True, prefer_css_page_size=True,
                            display_header_footer=True, header_template="<span></span>",
                            footer_template='<div style="font-size:8px;width:100%;text-align:center;color:#777">'
                                            + ('Approval draft' if preview else 'MOS DEMO') + ' · <span class="pageNumber"></span> / '
                                            '<span class="totalPages"></span></div>')
        finally:
            browser.close()
