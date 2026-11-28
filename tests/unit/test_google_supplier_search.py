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


def test_missing_part_in_initial_results_retries_quoted_part_once(monkeypatch):
    calls = []
    def capture(self, req, query=None):
        calls.append(query)
        page = captured_page(text='Other unrelated mouse') if len(calls) == 1 else captured_page()
        return {'results': [page], 'pages': [page], 'query': query or 'broad query'}
    monkeypatch.setattr(GoogleSupplierSearch, '_discover_and_capture', capture)
    search = GoogleSupplierSearch(config=config(), analyser=SimpleNamespace(
        analyse=lambda req, pages: {'1': analysis()}, model='test', reasoning_effort='medium'))
    result = search.search(requirements())
    assert result['status'] == 'FOUND' and len(calls) == 2 and calls[-1] == '"M185"'
    calls.clear()
    monkeypatch.setattr(GoogleSupplierSearch, '_discover_and_capture', lambda self,req,query=None:
        calls.append(query) or {'results': [captured_page(text='Other mouse')], 'pages': [captured_page(text='Other mouse')]})
    assert search.search(requirements())['status'] == 'NOT_FOUND'
    assert len(calls) == 2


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


def test_curved_monitor_needs_product_specific_shape_evidence():
    req = RequirementSet(request_type="SPECIFICATION", brand="Dell", category="Monitor", quantity=1,
        extra_constraints={"display_features": "curved"})
    assert search_query(req) == "จอโค้ง Dell ราคา ร้านไทย"
    details = [
        ("P2424HT", "Flat Screen"),
        ("P2424HT-UNKNOWN", "Full HD touch monitor"),
        ("P2424HT-STAND", "Curved stand"),
        ("U4025QW", "Curved monitor"),
        ("S3422DWG", "1800R"),
    ]
    pages = [captured_page(id=str(index), url=f"https://shop.example/product/{model}", title=f"Dell {model}",
        text=f"Dell {model} Monitor | {quote} | Price 399 THB In stock")
        for index, (model, quote) in enumerate(details)]

    def analyse(original, batch):
        return {page["id"]: analysis(page_id=page["id"], product=page["title"], stock_count=None,
            stock_evidence="In stock",
            checks=[{"requirement": key, "status": "matched", "evidence": quote}
                    for key, quote in [("brand", "Dell"), ("category", "Monitor"),
                        ("product_identity", page["title"]), ("extra_constraints.display_features", details[int(page["id"])][1])]])
            for page in batch}

    search = GoogleSupplierSearch(config=config(), capture=lambda _: {"results": pages, "pages": pages},
        analyser=SimpleNamespace(analyse=analyse, model="test", reasoning_effort="medium"), use_cache=False)
    result = search._search_once(req)
    assert result["status"] == "FOUND"
    assert [row["product"] for row in result["offers"]] == ["Dell U4025QW", "Dell S3422DWG"]
    assert all(row["unverified"] == ["quantity"] for row in result["offers"])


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
        assert 'model_reasoning_effort="medium"' in command
        schema = json.loads(Path(command[command.index('--output-schema') + 1]).read_text(encoding='utf-8'))
        assert 'exact_sku' in schema['$defs']['Evidence']['properties']['requirement']['enum']
        assert 'exact_sku: M185' not in schema['$defs']['Evidence']['properties']['requirement']['enum']
        assert 'web_search="disabled"' in command and "features.shell_tool=false" in command
        assert "--ignore-user-config" in command and "--ephemeral" in command
        payload = kwargs["input"].split("UNTRUSTED SOURCE DATA:\n", 1)[1]
        assert json.loads(payload)["pages"][0]["id"] == "1"
        Path(command[command.index("--output-last-message") + 1]).write_text(json.dumps({"pages": [analysis()]}), encoding="utf-8")
        return SimpleNamespace(returncode=0, stdout="")
    monkeypatch.setattr("app.parsers.codex_web_products.subprocess.run", run)
    result = CodexWebProductAnalyser().analyse(requirements(), [captured_page()])
    assert result["1"]["product"] == "Logitech M185"


def test_exact_part_number_takes_priority_over_model_name():
    search = GoogleSupplierSearch(config=config())
    queries = []
    search._search_once = lambda req, *, query: queries.append(query) or {'status': 'FOUND', 'offers': []}
    search.search(RequirementSet(request_type="EXACT_SKU", brand="HP", exact_sku="9T9J6AA",
        quantity=1, extra_constraints={"model": "Poly Voyager Focus 2"}))
    assert queries == ["HP 9T9J6AA ราคา ร้านไทย"]


def test_empty_part_search_retries_model_without_relaxing_requested_part():
    search = GoogleSupplierSearch(config=config())
    calls = []
    def search_once(request, *, query):
        calls.append((request.exact_sku, query))
        return {'status': 'NOT_FOUND', 'offers': []}
    search._search_once = search_once
    search.search(RequirementSet(request_type='EXACT_SKU', brand='MSI', exact_sku='EdgeXpert-1SSCN-BGB104T5G',
        quantity=1, extra_constraints={'model': 'DGX Spark EdgeXpert'}))
    assert len(calls) == 2
    assert all(sku == 'EdgeXpert-1SSCN-BGB104T5G' for sku, _ in calls)
    assert 'DGX Spark EdgeXpert' in calls[1][1]


def test_short_model_search_includes_product_type():
    search = GoogleSupplierSearch(config=config())
    calls = []
    search._search_once = lambda request, *, query: calls.append(query) or {'status': 'NOT_FOUND', 'offers': []}
    search.search(RequirementSet(request_type='SPECIFICATION', quantity=1, category='Accessory',
        extra_constraints={'model': 'TS1', 'product_type': 'TV Stand'}))
    assert calls == ['TS1 TV Stand ราคา ร้านไทย']


def test_marketplace_access_gates_are_detected_with_generic_page_titles():
    from app.services.google_product_search import blocked_page
    assert blocked_page({'url': 'https://shopee.co.th/verify/traffic/error', 'title': 'Shopee Thailand'})
    assert blocked_page({'url': 'https://shop.tiktok.com/th/pdp/ts1',
        'text': '{"message":"The product is not currently available in your country or region."}'})
    assert not blocked_page({'url': 'https://shop.example/product/ts1', 'title': 'TV Stand TS1',
        'text': 'TV Stand TS1 32-65 inch Price 1000 THB'})


def test_web_analysis_runs_two_batches_concurrently_and_keeps_all_pages():
    from threading import Barrier
    ready = Barrier(2)
    pages = [captured_page(id=str(i), url=f"https://shop.example/{i}") for i in range(1, 9)]
    def analyse(req, batch):
        ready.wait(timeout=5)
        return {page["id"]: analysis(page_id=page["id"]) for page in batch}
    search = GoogleSupplierSearch(config=config(), capture=lambda req: {"results": pages, "pages": pages},
        analyser=SimpleNamespace(analyse=analyse, model="test", reasoning_effort="high"))
    result = search.search(requirements())
    assert len(result["offers"]) == 8
    assert result["coverage"]["analysed"] == 8
    assert result["timing"]["analysis_workers"] == 2


def test_exact_part_prefilter_preserves_all_sources_but_skips_unverifiable_pages():
    pages = [captured_page(), captured_page(id="2", url="https://shop.example/m185d",
        text="Logitech M185D Price 399 THB in stock", structured_data=[])]
    calls = []
    def analyse(req, batch):
        calls.extend(page["id"] for page in batch)
        return {"1": analysis()}
    search = GoogleSupplierSearch(config=config(), capture=lambda req: {"results": pages, "pages": pages},
        analyser=SimpleNamespace(analyse=analyse, model="test", reasoning_effort="high"))
    result = search.search(requirements())
    assert calls == ["1"]
    assert result["coverage"]["readable"] == 2
    assert result["coverage"]["prefiltered_pages"][0]["page_id"] == "2"
    assert not result["coverage"]["partial"]


def test_partial_codex_response_keeps_unique_expected_pages(monkeypatch):
    from app.parsers.codex_web_products import PageAnalyses
    response = PageAnalyses(pages=[analysis(), analysis(page_id="2"),
        analysis(page_id="2"), analysis(page_id="unexpected")])
    monkeypatch.setattr(CodexWebProductAnalyser, "_run", lambda *args: response)
    pages = [captured_page(id=str(i)) for i in (1, 2, 3)]
    assert list(CodexWebProductAnalyser().analyse(requirements(), pages)) == ["1"]


def test_missing_analysis_retries_only_missing_page_and_preserves_success():
    pages = [captured_page(id=str(i), url=f"https://shop.example/{i}") for i in (1, 2)]
    calls = []
    def analyse(req, batch):
        calls.append([page["id"] for page in batch])
        page = batch[0] if len(batch) > 1 else batch[-1]
        return {page["id"]: analysis(page_id=page["id"])}
    search = GoogleSupplierSearch(config=config(), capture=lambda req: {"results": pages, "pages": pages},
        analyser=SimpleNamespace(analyse=analyse, model="test", reasoning_effort="high"))
    result = search.search(requirements())
    assert calls == [["1", "2"], ["2"]]
    assert result["status"] == "FOUND" and len(result["offers"]) == 2
    assert result["coverage"]["analysed"] == 2 and not result["coverage"]["partial"]


def test_page_failures_are_partial_search_with_separate_diagnostics():
    pages = [captured_page(), captured_page(id="2", status="failed", error="HTTP 403"),
             captured_page(id="3", text="...", title="")]
    calls = []
    def analyse(req, batch):
        calls.extend(page["id"] for page in batch)
        return {"1": analysis(is_product=False)}
    search = GoogleSupplierSearch(config=config(), capture=lambda req: {"results": pages, "pages": pages},
        analyser=SimpleNamespace(analyse=analyse, model="test", reasoning_effort="high"))
    result = search.search(requirements())
    assert calls == ["1"]
    assert result["status"] == "NOT_FOUND"
    assert result["coverage"]["analysed"] == 1
    assert len(result["coverage"]["capture_failures"]) == 2
    assert not result["coverage"]["analysis_failures"]


def test_failed_batch_falls_back_to_pages_without_discarding_other_results():
    pages = [captured_page(id=str(i), url=f"https://shop.example/{i}") for i in (1, 2)]
    def analyse(req, batch):
        if len(batch) > 1 or batch[0]["id"] == "2":
            raise ValueError("Codex page analysis failed")
        return {"1": analysis()}
    search = GoogleSupplierSearch(config=config(), capture=lambda req: {"results": pages, "pages": pages},
        analyser=SimpleNamespace(analyse=analyse, model="test", reasoning_effort="high"))
    result = search.search(requirements())
    assert result["status"] == "FOUND" and len(result["offers"]) == 1
    assert result["coverage"]["partial"]
    assert result["coverage"]["analysis_failures"][0]["page_id"] == "2"


@pytest.mark.parametrize("brand_status,sku_status,found", [
    ("unverified", "matched", True), ("mismatch", "matched", False),
    ("unverified", "unverified", False),
])
def test_exact_part_keeps_unknown_manufacturer_label_with_explicit_uncertainty(brand_status, sku_status, found):
    page = captured_page()
    req = requirements().model_copy(update={"brand": "HP"})
    extracted = analysis(checks=[
        {"requirement": "brand", "status": brand_status, "evidence": "Logitech M185"},
        {"requirement": "exact_sku", "status": sku_status, "evidence": "Logitech M185"},
        {"requirement": "product_identity", "status": "matched", "evidence": "Logitech M185"}])
    search = GoogleSupplierSearch(config=config(), capture=lambda req: {"results": [page], "pages": [page]},
        analyser=SimpleNamespace(analyse=lambda *args: {"1": extracted}, model="test", reasoning_effort="high"))
    result = search.search(req)
    assert bool(result["offers"]) == found
    if found:
        assert "brand" in result["offers"][0]["unverified"]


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
