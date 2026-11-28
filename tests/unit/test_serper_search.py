import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from pydantic import SecretStr

from app.config import Settings
from app.services.google_supplier_search import GoogleSupplierSearch
from app.services.serper_search import SerperSearch
from tests.unit.test_google_supplier_search import analysis, requirements


def test_search_uses_google_thailand_json_without_restricting_stores():
    requests = []
    def respond(request):
        requests.append(request)
        assert request.method == "POST" and str(request.url) == "https://google.serper.dev/search"
        assert request.headers["X-API-KEY"] == "private-test-key"
        assert json.loads(request.content) == {"q": "M185 ราคา", "gl": "th", "hl": "th", "num": 3, "page": 1}
        return httpx.Response(200, json={"organic": [
            {"title": "Shopee", "link": "https://shopee.co.th/m185?utm_source=google", "snippet": "Mouse"},
            {"title": "Duplicate", "link": "https://shopee.co.th/m185"},
            {"title": "Other seller", "link": "https://other-shop.example/m185"},
            {"title": "Private destination", "link": "http://127.0.0.1/private"}]})
    result = SerperSearch(SecretStr("private-test-key"), transport=httpx.MockTransport(respond)).search("M185 ราคา", limit=3)
    assert len(requests) == 1
    assert [item["title"] for item in result["results"]] == ["Shopee", "Other seller"]
    assert "private-test-key" not in json.dumps(result)


def test_thai_purchase_queries_prioritize_local_stores_before_truncation():
    def respond(request):
        assert json.loads(request.content) == {
            "q": "Yealink RCH40 ราคา ร้านไทย", "gl": "th", "hl": "th", "num": 6, "page": 1}
        return httpx.Response(200, json={"organic": [
            {"title": "Foreign", "link": "https://store.co.za/rch40"},
            {"title": "Other currency", "link": "https://other-store.example/rch40", "snippet": "Buy for £132.00"},
            {"title": "Dollar price", "link": "https://dollar-store.example/rch40", "snippet": "Buy for $139.00"},
            {"title": "Global", "link": "https://shop.example/rch40"},
            {"title": "Thai domain", "link": "https://shop.co.th/rch40"},
            {"title": "Thai prices", "link": "https://merchant.example/rch40", "snippet": "ราคา 2,400 บาท"},
        ]})
    result = SerperSearch("test", transport=httpx.MockTransport(respond)).search("Yealink RCH40 ราคา ร้านไทย", limit=3)
    assert [hit["title"] for hit in result["results"]] == ["Thai domain", "Thai prices", "Global"]
    assert not result["errors"]


@pytest.mark.parametrize("status, body, code", [
    (401, {"message": "invalid key: private-test-key"}, "SERPER_AUTH_FAILED"),
    (403, {"message": "Not enough credits"}, "SERPER_QUOTA_EXHAUSTED"),
    (402, {}, "SERPER_QUOTA_EXHAUSTED"),
    (429, {}, "SERPER_RATE_LIMITED"),
    (500, {}, "SERPER_UNAVAILABLE"),
    (200, {"message": "Not enough credits"}, "SERPER_QUOTA_EXHAUSTED"),
    (200, {"organic": None}, "SERPER_INVALID_RESPONSE"),
    (200, {"answerBox": {}}, "SERPER_INVALID_RESPONSE"),
])
def test_api_failures_are_explicit_and_never_expose_provider_echoes(status, body, code):
    result = SerperSearch("private-test-key", transport=httpx.MockTransport(
        lambda request: httpx.Response(status, json=body))).search("M185")
    assert result["error_code"] == code and result["errors"] and not result["results"]
    assert "private-test-key" not in json.dumps(result)


def test_credentials_are_not_forwarded_to_redirects():
    requests = []
    def redirect(request):
        requests.append(request)
        return httpx.Response(302, headers={"Location": "https://other.example/collect"})
    result = SerperSearch("private-test-key", transport=httpx.MockTransport(redirect)).search("M185")
    assert result["error_code"] == "SERPER_UNAVAILABLE" and len(requests) == 1


def test_timeout_and_malformed_json_are_failed_not_empty_success():
    def timeout(request):
        raise httpx.ReadTimeout("timeout", request=request)
    assert SerperSearch("key", transport=httpx.MockTransport(timeout)).search("M185")["error_code"] == "SERPER_TIMEOUT"
    result = SerperSearch("key", transport=httpx.MockTransport(
        lambda request: httpx.Response(200, text="invalid JSON"))).search("M185")
    assert result["error_code"] == "SERPER_INVALID_RESPONSE"


def test_empty_organic_results_are_a_successful_search_with_no_hits():
    result = SerperSearch("key", transport=httpx.MockTransport(
        lambda request: httpx.Response(200, json={"organic": []}))).search("M185")
    assert not result["results"] and not result["errors"] and "error_code" not in result


def test_private_key_file_can_be_updated_without_caching_the_secret(tmp_path):
    key_file = tmp_path / "serper-key.txt"
    client = SerperSearch(key_file=key_file, transport=httpx.MockTransport(
        lambda request: httpx.Response(200, json={"organic": []}) if request.headers["X-API-KEY"] in {"first", "second"}
        else httpx.Response(401)))
    assert client.search("M185")["error_code"] == "SERPER_NOT_CONFIGURED"
    for key in ("first", "second"):
        key_file.write_text(key + "\n", encoding="utf-8")
        assert not client.search("M185")["errors"]


def test_no_key_fails_before_starting_browser_or_codex(tmp_path):
    def forbidden(*args, **kwargs):
        pytest.fail("No network, browser or Codex call is allowed without credentials")
    config = Settings(_env_file=None, database_url="postgresql+psycopg://unused/test")
    search = GoogleSupplierSearch(config=config, artifact_dir=tmp_path,
        browser_runner=SimpleNamespace(run=forbidden), analyser=SimpleNamespace(analyse=forbidden, model="test", reasoning_effort="high"),
        discovery=SerperSearch(transport=httpx.MockTransport(forbidden)))
    result = search.search(requirements())
    assert result["status"] == "FAILED" and result["error_code"] == "SERPER_NOT_CONFIGURED"
    assert "SERPER_API_KEY" in result["next_action"] and result["search_provider"] == "serper"
    assert (Path(result["artifact_dir"]) / "discovery.json").is_file()


def test_browser_failure_excludes_unverified_results(tmp_path):
    def unavailable(*args, **kwargs):
        raise OSError("Browser unavailable")
    config = Settings(_env_file=None, database_url="postgresql+psycopg://unused/test")
    discovery = SerperSearch("key", transport=httpx.MockTransport(lambda req: httpx.Response(200, json={"organic": [
        {"title": "M185", "link": "https://other-shop.example/m185"}]})))
    result = GoogleSupplierSearch(config=config, discovery=discovery, browser_runner=SimpleNamespace(run=unavailable),
        artifact_dir=tmp_path).search(requirements())
    assert result["status"] == "FAILED"
    assert result["offers"] == [] and result["search_results"] == []
    assert result["warnings"]


def test_serper_results_flow_through_real_browser_capture_and_analysis(tmp_path, monkeypatch):
    from playwright.async_api import async_playwright
    import app.services.google_product_search as capture_module
    key = "private-test-key"
    async def public(*args):
        return True
    monkeypatch.setattr(capture_module, "public_destination", public)
    discovery = SerperSearch(key, transport=httpx.MockTransport(lambda req: httpx.Response(200, json={"organic": [
        {"title": "Shopee M185", "link": "https://shopee.co.th/m185"},
        {"title": "Other shop M185", "link": "https://other-shop.example/m185"}]})))
    visited = []
    class Runner:
        def run(self, operation, *, timeout):
            async def exercise():
                async with async_playwright() as p:
                    browser = await p.chromium.launch(headless=True)
                    class Browser:
                        async def new_context(self, **options):
                            assert "storage_state" not in options
                            context = await browser.new_context(**options)
                            register = context.route
                            async def route(pattern, guard):
                                async def intercept(actual):
                                    class Route:
                                        request = actual.request
                                        abort = actual.abort
                                        async def continue_(self):
                                            assert "google.com/search" not in actual.request.url
                                            assert "x-api-key" not in await actual.request.all_headers()
                                            visited.append(actual.request.url)
                                            await actual.fulfill(status=200, content_type="text/html", body=
                                                '<title>Logitech M185</title><h1>Logitech M185</h1><p>Price 399 THB In stock: 3 units</p>')
                                    await guard(Route())
                                await register(pattern, intercept)
                            context.route = route
                            return context
                    try:
                        return await operation(Browser())
                    finally:
                        await browser.close()
            return asyncio.run(exercise())
    def analyse(req, pages):
        assert len(pages) == 2 and all("Price 399 THB" in page["text"] for page in pages)
        return {page["id"]: analysis(page_id=page["id"]) for page in pages}
    config = Settings(_env_file=None, database_url="postgresql+psycopg://unused/test")
    result = GoogleSupplierSearch(config=config, discovery=discovery, browser_runner=Runner(), artifact_dir=tmp_path,
        analyser=SimpleNamespace(analyse=analyse, model="test", reasoning_effort="high")).search(requirements())
    assert result["status"] == "FOUND" and result["search_provider"] == "serper"
    assert len(visited) == 2 and len(result["offers"]) == 2
    assert all(offer["unit_cost_thb"] == "399" and offer["stock_count"] == 3 for offer in result["offers"])
    run_dir = Path(result["artifact_dir"])
    for artifact in run_dir.iterdir():
        assert key not in artifact.read_text(encoding="utf-8")
    assert (run_dir / "1.html").is_file() and (run_dir / "2.html").is_file()
