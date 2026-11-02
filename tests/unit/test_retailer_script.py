import asyncio
import json
import pytest
from types import SimpleNamespace
from unittest.mock import AsyncMock

from app.domain.schemas import RequirementSet
from app.services import jib_advice_product_finder as finder
from app.services.jib_advice_search import RetailerSupplierSearch, finder_arguments
from app.services.jib_advice_search import constraint_evidence
from app.services.retailer_search import parser, requirements_from_args, write_report


def test_cached_discovery_recheck_uses_current_price_and_excludes_missing_stock(monkeypatch):
    cached = banana_product(price=299)
    cached.evidence = 'old screenshot'
    args = finder_arguments(RequirementSet(request_type='SPECIFICATION', category='Mouse', quantity=1))
    schema = {'@type': 'Product', 'name': 'Logitech Wireless Mouse M185',
              'offers': {'price': 399, 'priceCurrency': 'THB', 'availability': 'https://schema.org/InStock'}}
    markup = '<h1>Logitech Wireless Mouse M185</h1><script type="application/ld+json">' + json.dumps(schema) + '</script>'
    page = SimpleNamespace(screenshot=AsyncMock(return_value=b'new image'))
    context = SimpleNamespace(new_page=AsyncMock(return_value=page), close=AsyncMock())
    browser = SimpleNamespace(new_context=AsyncMock(return_value=context))
    monkeypatch.setattr(finder, 'goto', AsyncMock(return_value=(markup, cached.url)))
    monkeypatch.setattr(finder, 'visible_purchase_text', AsyncMock(return_value='Logitech Wireless Mouse M185 2.4GHz 1000 DPI'))
    monkeypatch.setattr(finder, 'eligible_buy_button', AsyncMock(return_value=True))
    current = asyncio.run(finder.recheck_products(browser, [cached], args))
    assert current['products'][0].price_thb == 399
    assert current['products'][0].evidence != 'old screenshot'
    schema['offers']['availability'] = 'https://schema.org/OutOfStock'
    markup = '<h1>Logitech Wireless Mouse M185</h1><script type="application/ld+json">' + json.dumps(schema) + '</script>'
    monkeypatch.setattr(finder, 'goto', AsyncMock(return_value=(markup, cached.url)))
    assert asyncio.run(finder.recheck_products(browser, [cached], args))['products'] == []
    schema['offers']['availability'] = 'https://schema.org/InStock'
    markup = '<script type="application/ld+json">' + json.dumps({'@type': 'Product', 'offers': schema['offers']}) + '</script>'
    monkeypatch.setattr(finder, 'goto', AsyncMock(return_value=(markup, cached.url)))
    assert asyncio.run(finder.recheck_products(browser, [cached], args))['products'] == []


def test_supplier_search_cache_hit_rechecks_instead_of_returning_old_offer(tmp_path, monkeypatch):
    from app.config import Settings
    monkeypatch.setattr('app.config.get_settings', lambda: Settings(_env_file=None, database_url='postgresql://unused'))
    from app.services.retailer_cache import RetailerDiscoveryCache
    from app.services.retailer_browser import ReusableBrowserRunner
    calls = []
    async def discover(args, browser=None):
        calls.append('discover')
        return {'products': [banana_product(price=299)], 'errors': []}
    async def recheck(browser, products, args):
        return {'products': [banana_product(price=399)], 'errors': []}
    async def launch():
        from tests.unit.test_reusable_browser import Browser
        return Browser()
    monkeypatch.setattr(finder, 'search_products', discover)
    monkeypatch.setattr(finder, 'recheck_products', recheck)
    browser = ReusableBrowserRunner(launch=launch)
    try:
        search = RetailerSupplierSearch(cache=RetailerDiscoveryCache(tmp_path), browser_runner=browser)
        req = RequirementSet(request_type='SPECIFICATION', category='Mouse', quantity=1)
        assert search.search(req)['offers'][0]['price_text'] == '299 THB (website price)'
        current = search.search(req)
        assert current['offers'][0]['price_text'] == '399 THB (website price)'
        assert current['cache']['status'] == 'hit'
        assert calls == ['discover']
        assert browser.launch_count == 1
    finally:
        browser.close()


def banana_product(stock="InStock", price=299):
    schema = {"@type": "Product", "name": "Logitech Wireless Mouse M185", "sku": "097855074836",
              "offers": {"price": price, "priceCurrency": "THB",
                         "availability": f"https://schema.org/{stock}"}}
    markup = '<h1>Logitech Wireless Mouse M185</h1><script type="application/ld+json">' + json.dumps(schema) + '</script>'
    return finder.parse_detail("banana", "https://www.bnn.in.th/th/p/logitech-m185-097855074836_ydlwer",
                               "", markup, "Logitech M185 ฿299 Wireless 2.4 GHz 1000 DPI", True)


def test_banana_product_links_and_observed_search_route():
    args = finder_arguments(RequirementSet(request_type="EXACT_SKU", exact_sku="M185", quantity=1))
    assert finder.retailer_search_url("banana", args) == "https://www.bnn.in.th/th/p?q=M185&ref=search-result"
    assert finder.product_href("banana", "https://www.bnn.in.th/th/p/logitech-m185-097855074836_ydlwer")
    assert not finder.product_href("banana", "https://www.bnn.in.th/th/p/notebook")
    assert not finder.product_href("banana", "https://evil.example/th/p/logitech-m185_ydlwer")
    assert finder.product_href('banana', 'https://www.bnn.in.th/th/p/gaming-gear/gaming-mouse/logitech-m185_ydlwer')
    assert not finder.product_href('banana', 'https://www.bnn.in.th/th/p/gaming-gear/gaming-mouse')


@pytest.mark.parametrize('operation', ['collect', 'capture'])
def test_page_creation_timeout_closes_persistent_browser_context(operation):
    class Context:
        closed = False
        async def new_page(self):
            await asyncio.sleep(30)
        async def close(self):
            self.closed = True
    context = Context()
    browser = SimpleNamespace(new_context=AsyncMock(return_value=context))
    args = finder_arguments(RequirementSet(request_type='SPECIFICATION', category='Mouse', quantity=1))
    async def probe():
        call = finder.collect_site(browser, 'banana', 'https://www.bnn.in.th/th/p', args, []) if operation == 'collect' else finder.capture_evidence(browser, [], 2, 1.5, [], args)
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(call, 0.03)
    asyncio.run(probe())
    assert context.closed


def test_low_price_and_unknown_quantity_are_reported_without_inventing_stock():
    product = banana_product()
    result = RetailerSupplierSearch(runner=lambda args: {"products": [product]}).search(
        RequirementSet(request_type="EXACT_SKU", exact_sku="M185", quantity=3))
    offer = result["offers"][0]
    assert offer["supplier"] == "BaNANA"
    assert offer["price_text"] == "299 THB (website price)"
    assert offer["stock_count"] is None
    assert "quantity" in offer["unverified"]
    assert offer["source_schema"]["offers"]["availability"] == "https://schema.org/InStock"
    assert product.category == "Mouse"


def test_recommendation_schema_cannot_supply_stock_or_price_for_primary_product():
    markup = '<h1>Logitech M185</h1><script type="application/ld+json">' + json.dumps(
        {"@type": "Product", "name": "Other mouse", "offers": {
            "price": 199, "availability": "https://schema.org/InStock"}}) + '</script>'
    product = finder.parse_detail("banana", "https://www.bnn.in.th/th/p/logitech-m185_ydlwer",
                                  "", markup, "Logitech M185", True)
    assert product.price_thb is None
    assert product.stock_status == "unknown"


def test_wrong_exact_model_and_explicit_out_of_stock_are_rejected():
    args = finder_arguments(RequirementSet(request_type="EXACT_SKU", exact_sku="M18", quantity=1))
    assert not finder._spec_matches_dict(banana_product(), vars(args))
    result = RetailerSupplierSearch(runner=lambda args: {"products": [banana_product("OutOfStock")]}).search(
        RequirementSet(request_type="EXACT_SKU", exact_sku="M185", quantity=1))
    assert result["offers"] == []


def test_mouse_pad_is_not_a_mouse_candidate():
    product = finder.parse_detail("banana", "https://www.bnn.in.th/th/p/gaming-mouse-mat_mm3",
                                  "", "<h1>Gaming Mouse Mat</h1>", "Gaming Mouse Mat ฿790", True)
    product.stock_status = "in_stock"
    assert product.category == "Accessories"
    requirements = RequirementSet(request_type="SPECIFICATION", category="Mouse", quantity=1)
    assert RetailerSupplierSearch._offer(product, requirements) is None
    bundle = finder.parse_detail("banana", "https://www.bnn.in.th/th/p/keyboard-mouse_mk345",
                                 "", "<h1>Wireless Mouse + Keyboard MK345</h1>",
                                 "Wireless Mouse + Keyboard MK345 ฿1050", True)
    bundle.stock_status = "in_stock"
    assert bundle.category == "Accessories"
    assert RetailerSupplierSearch._offer(bundle, requirements) is None


def test_cli_accepts_spec_arguments_and_total_budget():
    args = parser().parse_args(["--category", "Notebook", "--cpu", "Core Ultra 7", "--min-ram", "32",
                               "--min-ssd", "512", "--quantity", "2", "--budget", "80000",
                               "--constraints", '{"read_speed_mb_s_min":6000}'])
    requirements = requirements_from_args(args)
    assert requirements.exact_sku is None
    assert finder_arguments(requirements).max_price == 40000
    assert requirements.extra_constraints["read_speed_mb_s_min"] == 6000


def test_report_escapes_page_content_and_retains_screenshot(tmp_path):
    product = banana_product()
    product.evidence = "data:image/jpeg;base64,/9j/2Q=="
    path = tmp_path / "evidence.html"
    write_report(path, {"offers": [{"url": product.url, "source_excerpt": "<script>alert(1)</script>"}]}, [product])
    content = path.read_text(encoding="utf-8")
    assert '<script>alert(1)</script>' not in content
    assert product.evidence in content


def test_constraints_use_page_values_and_do_not_fill_missing_specifications():
    text = "Sequential Read Speed 6,000 MB/s; Write Speed 4,000 MB/s; M.2 2280; PCIe 4.0; 1,000 DPI"
    assert constraint_evidence("read_speed_mb_s_min", 6000, text)[0] == "matched"
    assert constraint_evidence("write_speed_mb_s_min", 5000, text)[0] == "mismatch"
    assert constraint_evidence("dpi_min", 1000, text)[0] == "matched"
    assert constraint_evidence("form_factor", "M.2 2280", text)[0] == "matched"
    assert constraint_evidence("interface", "PCIe 4.0", text)[0] == "matched"
    assert constraint_evidence("read_speed_mb_s_min", 6000, "NVMe SSD")[0] == "unverified"
    assert constraint_evidence("connection", "2.4GHz", "Ajazz Gaming Mouse WIRED")[0] == "mismatch"
    args = finder_arguments(RequirementSet(request_type="SPECIFICATION", category="Mouse",
                                         quantity=1, extra_constraints={"connection": "2.4GHz"}))
    assert args.search_term == "Mouse Wireless"


def test_shop_searches_are_parallel_and_failure_keeps_other_results(monkeypatch):
    from playwright import async_api
    product = banana_product()
    browser = SimpleNamespace(close=AsyncMock())
    playwright = SimpleNamespace(chromium=SimpleNamespace(launch=AsyncMock(return_value=browser)))

    class Context:
        async def __aenter__(self):
            return playwright

        async def __aexit__(self, *args):
            pass

    monkeypatch.setattr(async_api, "async_playwright", Context)
    monkeypatch.setattr(finder, "capture_evidence", AsyncMock())

    async def run():
        started = set()
        ready = asyncio.Event()

        async def collect(browser, store, url, args, errors):
            started.add(store)
            if len(started) == 3:
                ready.set()
            await asyncio.wait_for(ready.wait(), 1)
            if store == "jib":
                raise RuntimeError("HTTP 403")
            return ([product] if store == "banana" else []), {"store": store, "partial_coverage": True}

        monkeypatch.setattr(finder, "collect_site", collect)
        args = finder_arguments(RequirementSet(request_type="EXACT_SKU", exact_sku="M185", quantity=1))
        result = await finder.search_products(args)
        assert result["products"] == [product]
        assert any("HTTP 403" in error for error in result["errors"])
        assert {entry["store"] for entry in result["coverage"]} == {"jib", "advice", "banana"}

    asyncio.run(run())
