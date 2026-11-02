import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.services.google_session import google_state, load_google_state, save_google_state, verify_session


def cookie(domain, value="fixture-only"):
    return {"name": "fixture_session", "value": value, "domain": domain, "path": "/",
            "expires": -1, "httpOnly": True, "secure": True, "sameSite": "Lax"}


def test_only_google_cookies_are_saved_and_never_seller_state(tmp_path):
    path = tmp_path / "session.json"
    save_google_state(path, {"cookies": [cookie(".google.com"), cookie(".shopee.co.th"), cookie("evilgoogle.com")],
                            "origins": [{"origin": "https://shopee.co.th", "localStorage": []}]})
    assert load_google_state(path) == {"cookies": [cookie(".google.com")], "origins": []}
    assert not list(tmp_path.glob("*.tmp"))
    assert load_google_state(tmp_path / "missing.json") is None


@pytest.mark.parametrize("data", [{}, {"cookies": "invalid"}, {"cookies": [None]}, {"cookies": [{"domain": 5}]}])
def test_invalid_session_has_an_actionable_error(data):
    with pytest.raises(ValueError, match="Google session"):
        google_state(data)


def test_challenge_timeout_does_not_overwrite_previously_verified_state(tmp_path):
    path = tmp_path / "session.json"
    save_google_state(path, {"cookies": [cookie(".google.com", "previous")], "origins": []})
    before = path.read_bytes()
    page = SimpleNamespace(url="https://www.google.com/sorry/index", is_closed=lambda: False, goto=AsyncMock())
    context = SimpleNamespace(new_page=AsyncMock(return_value=page), storage_state=AsyncMock())
    with pytest.raises(ValueError, match="timed out"):
        asyncio.run(verify_session(context, path, timeout_seconds=0.02))
    assert path.read_bytes() == before
    context.storage_state.assert_not_awaited()


def test_corrupt_saved_session_returns_recovery_action_without_navigation(tmp_path):
    from app.domain.schemas import RequirementSet
    from app.services.google_product_search import capture_pages
    from app.services.google_supplier_search import GoogleSupplierSearch
    from app.config import Settings
    session_file = tmp_path / "session.json"
    session_file.write_text("{invalid", encoding="utf-8")
    browser = SimpleNamespace(new_context=AsyncMock())
    requirements = RequirementSet(request_type="EXACT_SKU", exact_sku="M185", quantity=1)
    capture = asyncio.run(capture_pages(browser, requirements, session_file=session_file, artifact_dir=tmp_path / "capture"))
    browser.new_context.assert_not_awaited()
    search = GoogleSupplierSearch(config=Settings(_env_file=None, database_url="postgresql+psycopg://unused/test"),
        capture=lambda req: capture)
    result = search.search(requirements)
    assert result["status"] == "FAILED" and result["error_code"] == "GOOGLE_SESSION_INVALID"
    assert "app.services.google_session" in result["next_action"]
    assert result["google_session"] == "invalid"


def test_verified_browser_state_is_reusable_by_the_search_context(tmp_path, monkeypatch):
    from playwright.async_api import async_playwright
    from app.services.google_product_search import capture_pages
    from app.domain.schemas import RequirementSet
    import app.services.google_product_search as capture_module
    session_file = tmp_path / "session.json"
    requirements = RequirementSet(request_type="EXACT_SKU", exact_sku="M185", quantity=1)
    markup = '<a href="https://shop.example/m185"><h3>Logitech M185</h3></a>'
    async def public(*args):
        return True
    monkeypatch.setattr(capture_module, "public_destination", public)

    async def exercise():
        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=True)
            try:
                verified = await browser.new_context()
                await verified.add_cookies([cookie(".google.com"), cookie(".shop.example")])
                await verified.route("**/*", lambda route: route.fulfill(status=200, content_type="text/html", body=markup))
                result = await verify_session(verified, session_file, timeout_seconds=10)
                assert result["status"] == "READY"
                await verified.close()
                requests = []
                class Browser:
                    async def new_context(self, **options):
                        assert options["storage_state"]["cookies"] == [cookie(".google.com")]
                        context = await browser.new_context(**options)
                        real_route = context.route
                        async def route(pattern, guard):
                            async def intercept(actual):
                                class Route:
                                    request = actual.request
                                    abort = actual.abort
                                    async def continue_(self):
                                        requests.append((actual.request.url, await actual.request.all_headers()))
                                        await actual.fulfill(status=200, content_type="text/html", body=markup
                                            if "google.com/search" in actual.request.url else '<h1>Logitech M185</h1>')
                                await guard(Route())
                            await real_route(pattern, intercept)
                        context.route = route
                        return context
                capture = await capture_pages(Browser(), requirements, artifact_dir=tmp_path / "captures",
                                              session_file=session_file)
                assert capture["google_session"] == "loaded" and not capture["errors"]
                assert any("fixture_session=fixture-only" in headers.get("cookie", "") for url, headers in requests
                           if "google.com/search" in url)
                assert all("fixture_session" not in headers.get("cookie", "") for url, headers in requests
                           if "shop.example" in url)
                artifact = Path(capture["artifact_dir"]) / "capture.json"
                assert "fixture-only" not in artifact.read_text(encoding="utf-8")
            finally:
                await browser.close()
    asyncio.run(exercise())
