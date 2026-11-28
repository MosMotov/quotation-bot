"""Capture Lenovo's public, configuration-specific specification sheet."""
import re
from contextlib import suppress
from html import escape
from urllib.parse import parse_qs, urljoin, urlsplit

HOST = "psref.lenovo.com"


def model_url(brand, part):
    if (brand or "").strip().casefold() == "lenovo" and re.fullmatch(r"[A-Z0-9]{10}", (part or "").strip().upper()):
        return f"https://{HOST}/Detail/?M={part.strip().upper()}"
    return None


def page_model(url):
    parsed = urlsplit(url)
    if parsed.scheme != "https" or parsed.netloc.lower() != HOST or parsed.path.rstrip("/").split("/")[:2] != ["", "Detail"]:
        return None
    values = parse_qs(parsed.query).get("M", [])
    if len(values) == 1 and re.fullmatch(r"[A-Z0-9]{10}", values[0], re.ASCII | re.I):
        return values[0].upper()
    return None


def sibling_configuration(url, brand, part):
    model = page_model(url)
    return bool(model and model_url(brand, part) and model != part.strip().upper())


def capture_model(url, code):
    from app.services.retailer_browser import shared_browser_runner
    from playwright.async_api import Error as BrowserError

    async def render(browser):
        context = await browser.new_context(service_workers="block", locale="en-US", accept_downloads=False)
        try:
            async def serve(route):
                request = route.request
                if (urlsplit(request.url).scheme != "https" or urlsplit(request.url).netloc.lower() != HOST
                        or request.resource_type in {"image", "font", "media"}):
                    return await route.abort()
                response = await route.fetch(max_redirects=0, timeout=15000)
                try:
                    location = response.headers.get("location")
                    if location:
                        target = urlsplit(urljoin(request.url, location))
                        if target.scheme != "https" or target.netloc.lower() != HOST:
                            return await route.abort()
                    await route.fulfill(response=response)
                finally:
                    await response.dispose()

            async def same_origin(route):
                try:
                    await serve(route)
                except BrowserError:
                    # A page can cancel an in-flight request; network errors may contain headers.
                    with suppress(BrowserError):
                        await route.abort()

            await context.route("**/*", same_origin)
            await context.route_web_socket("**/*", lambda socket: socket.close())
            page = await context.new_page()
            await page.goto(url, wait_until="domcontentloaded", timeout=20000)
            await page.wait_for_function(r"""code => {
                const body = document.body.innerText;
                const model = body.match(/(?:^|\n)Model:\s*([a-z0-9]{10})(?=\s|$)/i);
                return model && model[1].toUpperCase() === code
                    && /MODEL INFORMATION/i.test(body) && /Model Configurations/i.test(body);
            }""", arg=code, timeout=18000)
            if page_model(page.url) != code:
                raise ValueError("PSREF returned a different model")
            visible = await page.locator("body").inner_text()
            content = ("<!doctype html><html><head><meta charset=utf-8><title>Lenovo PSREF</title></head>"
                       "<body><pre>" + escape(visible) + "</pre></body></html>").encode()
            return {"url": url, "content": content, "media_type": "text/html"}
        finally:
            await context.unroute_all(behavior="ignoreErrors")
            await context.close()

    return shared_browser_runner().run(render, timeout=45)
