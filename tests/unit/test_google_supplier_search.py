import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.config import Settings
from app.domain.schemas import RequirementSet
from app.domain.web_stock import only_in_stock
from app.parsers.codex_web_products import CodexWebProductAnalyser
from app.services.google_product_search import parse_results, search_query
from app.services.google_supplier_search import GoogleSupplierSearch, build_offer
from app.services.public_web import public_destination, public_url


def requirements():
    return RequirementSet(request_type="EXACT_SKU", exact_sku="M185", quantity=2, budget=1000)


def captured_page(**changes):
    return {"id": "1", "url": "https://shopee.co.th/m185-i.123.456", "title": "Logitech M185",
            "snippet": "Google result", "text": "Logitech M185 Price 399 THB In stock: 3 units Wireless mouse",
            "structured_data": [], "status": "captured", "checked_at": "2026-10-21T07:00:00+00:00", **changes}


def analysis(**changes):
    return {"page_id": "1", "is_product": True, "product": "Logitech M185", "summary": "Wireless mouse",
            "price_amount": "399", "currency": "THB", "price_evidence": "Price 399 THB",
            "stock_status": "in_stock", "stock_count": 3, "stock_evidence": "In stock: 3 units",
            "checks": [{"requirement": "exact_sku", "status": "matched", "evidence": "Logitech M185"},
                       {"requirement": "product_identity", "status": "matched", "evidence": "Logitech M185"}], **changes}


def config():
    return Settings(_env_file=None, database_url="postgresql+psycopg://unused/test")


def test_google_results_include_any_store_and_deduplicate_redirects():
    markup = ''.join(f'<div><a href="{url}"><h3>{title}</h3></a><p>Product description</p></div>'
        for title, url in [("Shopee", "/url?q=https%3A%2F%2Fshopee.co.th%2Fm185-i.123.456"),
                           ("Duplicate", "https://shopee.co.th/m185-i.123.456?utm_source=google"),
                           ("Other shop", "https://new-shop.example/product/m185"),
                           ("Private", "http://127.0.0.1/product"),
                           ("Navigation", "https://accounts.google.com/signin")])
    results = parse_results(markup)
    assert [r["title"] for r in results] == ["Shopee", "Other shop"]
    assert "site:" not in search_query(requirements())
    assert "M185" in search_query(requirements())


@pytest.mark.parametrize("url", ["file:///secret", "http://127.0.0.1", "https://10.0.0.1/p",
    "https://user:pass@example.com", "http://localhost/p", "http://host.internal/p", "http://example.com:8000"])
def test_non_public_urls_are_rejected(url):
    assert not public_url(url)


def test_redirects_to_private_dns_destinations_are_rejected(monkeypatch):
    async def addresses(*args, **kwargs):
        return [(2, 1, 6, "", ("127.0.0.1", 443))]
    async def check():
        monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", addresses)
        assert not await public_destination("https://public-looking.example/product")
    asyncio.run(check())


def test_page_facts_and_total_budget_are_validated():
    page = captured_page()
    offer = build_offer(page, page, analysis(), requirements())
    assert offer["supplier"] == "shopee.co.th"
    assert offer["unit_cost_thb"] == "399"
    assert offer["stock_count"] == 3
    assert not offer["mismatched"] and not offer["unverified"]
    assert only_in_stock({"discovery_source": "google", "status": "FOUND", "offers": [offer]})["offers"] == [offer]


def test_optional_preferences_do_not_become_web_evidence_requirements():
    request = requirements().model_copy(update={"preferences": {"brand": "Razer preferred"}})
    page = captured_page()
    offer = build_offer(page, page, analysis(), request)
    assert not offer["mismatched"] and not offer["unverified"]
    assert search_query(request) == search_query(requirements())


@pytest.mark.parametrize("states,expected", [
    (["matched", "matched", "mismatch", "mismatch"], "matched"),
    (["mismatch", "mismatch", "matched", "matched"], "matched"),
    (["matched", "mismatch", "mismatch", "matched"], "mismatch"),
    (["matched", "unverified", "mismatch", "matched"], "unverified"),
])
def test_web_configuration_alternatives_are_evaluated_without_cross_pairing(states, expected):
    from datetime import datetime, timezone
    from decimal import Decimal
    from app.domain.web_offer_evidence import digest, validate_evidence
    from app.services.google_supplier_search import configuration_checks

    expression = "(installed_ram_gb = 16 GB AND ssd_gb = 1024 GB) OR (installed_ram_gb = 32 GB AND ssd_gb = 512 GB)"
    request = requirements().model_copy(update={"extra_constraints": {"memory_storage_configuration": expression}})
    group = "extra_constraints.memory_storage_configuration"
    page = captured_page()
    atoms = configuration_checks(request)
    assert [(row["field"], row["requested"]) for row in atoms.values()] == [
        ("installed_ram_gb", "16 GB"), ("ssd_gb", "1024 GB"),
        ("installed_ram_gb", "32 GB"), ("ssd_gb", "512 GB")]
    item = analysis()
    item["checks"] += [{"requirement": group, "status": "matched", "evidence": "Logitech M185"}]
    item["checks"] += [{"requirement": key, "status": state, "evidence": "Logitech M185"}
        for key, state in zip(atoms, states)]
    offer = build_offer(page, page, item, request)
    result = next(row for row in offer["checks"] if row["requirement"] == group)
    assert result["status"] == expected
    assert len(result["alternatives"]) == 2
    assert not set(atoms) & set(offer["mismatched"] + offer["unverified"])
    assert (group in offer["mismatched"]) == (expected == "mismatch")
    assert (group in offer["unverified"]) == (expected == "unverified")
    now = datetime.now(timezone.utc)
    row = SimpleNamespace(is_current=True, requirements_hash="current", checked_at=now,
        evidence_json=offer, evidence_hash=digest({"evidence": offer, "requirements": "current", "item_id": 1}),
        enquiry_item_id=1, unit_cost_thb=Decimal("399"), product=offer["product"])
    if expected == "mismatch":
        with pytest.raises(ValueError, match="requested specifications"):
            validate_evidence(row, 2, now, "current", confirmed=False)
    else:
        validate_evidence(row, 2, now, "current", confirmed=False)


@pytest.mark.parametrize("expression", [
    "(installed_ram_gb = 16 GB AND ssd_gb = 1024 GB)",
    "RAM sixteen with some SSD",
])
def test_web_configuration_cannot_pass_from_a_group_claim_without_atomic_evidence(expression):
    request = requirements().model_copy(update={"extra_constraints": {"memory_storage_configuration": expression}})
    group = "extra_constraints.memory_storage_configuration"
    item = analysis()
    item["checks"].append({"requirement": group, "status": "matched", "evidence": "Logitech M185"})
    page = captured_page()
    offer = build_offer(page, page, item, request)
    assert group in offer["unverified"]


def test_fabricated_evidence_and_inventory_cannot_qualify():
    page = captured_page()
    result = analysis(price_amount="299", price_evidence="Special price 299 THB", stock_count=200,
                      checks=[{"requirement": "exact_sku", "status": "matched", "evidence": "invented"}])
    offer = build_offer(page, page, result, requirements())
    assert offer["unit_cost_thb"] is None
    assert offer["stock_count"] is None
    assert {"exact_sku", "quantity", "budget"} <= set(offer["unverified"])


def test_conflicting_primary_variant_cannot_confirm_exact_sku():
    page = captured_page(text="Logitech M185D Model M185 Price 399 THB In stock: 3 units")
    item = analysis(product="Logitech M185D", checks=[
        {"requirement": "exact_sku", "status": "matched", "evidence": "Model M185"},
        {"requirement": "product_identity", "status": "matched", "evidence": "Logitech M185D"}])
    offer = build_offer(page, page, item, requirements())
    assert "exact_sku" in offer["unverified"]
    assert offer["unit_cost_thb"] == "399"
    assert "M185D" in next(c["evidence"] for c in offer["checks"] if c["requirement"] == "exact_sku")


@pytest.mark.parametrize("status", ["unknown", "out_of_stock"])
def test_unknown_and_out_of_stock_discoveries_remain_visible(status):
    page = captured_page(text="Logitech M185 Price 399 THB Out of stock")
    item = analysis(stock_status=status, stock_count=None, stock_evidence="Out of stock" if status == "out_of_stock" else "")
    offer = build_offer(page, page, item, requirements())
    result = {"discovery_source": "google", "status": "FOUND", "offers": [offer]}
    assert only_in_stock(result)["offers"] == [offer]
    assert "quantity" in offer["mismatched" if status == "out_of_stock" else "unverified"]


def test_analysis_failure_excludes_discoveries_and_reports_failure():
    page = captured_page()
    def fail(*args):
        raise ValueError("CLI unavailable")
    search = GoogleSupplierSearch(config=config(), capture=lambda req: {
        "results": [page], "pages": [page], "errors": []},
        analyser=SimpleNamespace(analyse=fail, model="gpt-6-luna", reasoning_effort="high"))
    result = search.search(requirements())
    assert result["status"] == "FAILED"
    assert "CLI unavailable" in result["warnings"]
    assert result["offers"] == [] and result["search_results"] == []


def test_search_excludes_wrong_product_and_unreadable_pages():
    req = RequirementSet(request_type="SPECIFICATION", category="Mouse", brand="Razer", quantity=1)
    mouse = captured_page(text="Razer gaming mouse", title="Razer mouse")
    razor = captured_page(id="2", url="https://shop.example/razor", text="Shaving razor", title="Razor")
    blocked = captured_page(id="3", url="https://shop.example/blocked", status="blocked")
    def analyse(req, pages):
        return {"1": analysis(checks=[
            {"requirement": "product_identity", "status": "matched", "evidence": "Razer gaming mouse"},
            {"requirement": "category", "status": "matched", "evidence": "Razer gaming mouse"},
            {"requirement": "brand", "status": "matched", "evidence": "Razer gaming mouse"}]),
            "2": analysis(page_id="2", checks=[
                {"requirement": "product_identity", "status": "matched", "evidence": "Shaving razor"},
                {"requirement": "category", "status": "mismatch", "evidence": "Shaving razor"},
                {"requirement": "brand", "status": "unverified", "evidence": ""}])}
    search = GoogleSupplierSearch(config=config(), capture=lambda req: {
        "results": [mouse, razor, blocked], "pages": [mouse, razor, blocked]},
        analyser=SimpleNamespace(analyse=analyse, model="gpt-6-luna", reasoning_effort="high"))
    result = search.search(req)
    assert result["status"] == "FOUND"
    assert [item["url"] for item in result["offers"]] == [mouse["url"]]
    assert [item["url"] for item in result["search_results"]] == [mouse["url"]]
    assert result["warnings"]


def test_captcha_is_a_failure_instead_of_no_products():
    search = GoogleSupplierSearch(config=config(), capture=lambda req: {
        "results": [], "pages": [], "errors": ["Google requires CAPTCHA"], "error_code": "GOOGLE_CHALLENGE"})
    result = search.search(requirements())
    assert result["status"] == "FAILED" and "CAPTCHA" in result["error"]
    assert result["error_code"] == "GOOGLE_CHALLENGE"
    assert "app.services.google_session" in result["next_action"]


def test_codex_only_receives_page_data_and_explicit_model(monkeypatch):
    def run(command, **kwargs):
        assert command[command.index("--model") + 1] == "gpt-6-luna"
        assert 'model_reasoning_effort="high"' in command
        assert 'web_search="disabled"' in command and "features.shell_tool=false" in command
        assert "--ignore-user-config" in command and "--ephemeral" in command
        payload = kwargs["input"].split("UNTRUSTED SOURCE DATA:\n", 1)[1]
        assert json.loads(payload)["pages"][0]["id"] == "1"
        Path(command[command.index("--output-last-message") + 1]).write_text(json.dumps({"pages": [analysis()]}), encoding="utf-8")
        return SimpleNamespace(returncode=0, stdout="")
    monkeypatch.setattr("app.parsers.codex_web_products.subprocess.run", run)
    result = CodexWebProductAnalyser().analyse(requirements(), [captured_page()])
    assert result["1"]["product"] == "Logitech M185"


def test_real_browser_script_captures_full_html_text_and_jsonld(tmp_path, monkeypatch):
    from playwright.async_api import async_playwright
    from app.services.google_product_search import capture_pages
    import app.services.google_product_search as capture_module
    google = '<a href="https://new-shop.example/m185"><h3>Logitech M185</h3></a>'
    product = '<title>Logitech M185</title><h1>Logitech M185</h1><p>Price 399 THB In stock: 3 units</p><script type="application/ld+json">{"@type":"Product","name":"M185"}</script>'
    async def public(*args):
        return True
    monkeypatch.setattr(capture_module, "public_destination", public)
    async def exercise():
        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=True)
            class Browser:
                async def new_context(self, **kwargs):
                    context = await browser.new_context(**kwargs)
                    real_route = context.route
                    async def route(pattern, guard):
                        async def intercept(actual):
                            class Route:
                                request = actual.request
                                abort = actual.abort
                                async def continue_(self):
                                    await actual.fulfill(status=200, content_type="text/html", body=
                                        google if "google.com/search" in actual.request.url else product)
                            await guard(Route())
                        await real_route(pattern, intercept)
                    context.route = route
                    return context
            try:
                return await capture_pages(Browser(), requirements(), artifact_dir=tmp_path)
            finally:
                await browser.close()
    result = asyncio.run(exercise())
    assert not result["errors"]
    assert result["pages"][0]["status"] == "captured"
    assert "Price 399 THB" in result["pages"][0]["text"]
    assert result["pages"][0]["structured_data"][0]["@type"] == "Product"
    saved = (Path(result["artifact_dir"]) / "1.html").read_text(encoding="utf-8")
    assert '<script type="application/ld+json">' in saved and "Price 399 THB" in saved
