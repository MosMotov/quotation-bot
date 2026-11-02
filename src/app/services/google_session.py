"""A dedicated Google session that a person can verify, then reuse in scripts."""
import argparse
import asyncio
import json
import os
import sys
from pathlib import Path
from urllib.parse import urlencode, urlsplit
from uuid import uuid4

DEFAULT_SESSION_FILE = "data/google-search-session.json"
GOOGLE_HOSTS = {"google.com", "www.google.com", "google.co.th", "www.google.co.th"}


def google_state(state):
    if not isinstance(state, dict) or not isinstance(state.get("cookies"), list):
        raise ValueError("Google session is invalid; run python -m app.services.google_session again")
    cookies = []
    for cookie in state["cookies"]:
        if not isinstance(cookie, dict):
            raise ValueError("Google session contains an invalid cookie")
        domain = cookie.get("domain")
        if not isinstance(domain, str):
            raise ValueError("Google session contains an invalid cookie domain")
        domain = domain.lstrip(".").lower()
        if domain in GOOGLE_HOSTS:
            cookies.append(cookie)
    # Seller cookies and origin storage do not belong in the Google session.
    return {"cookies": cookies, "origins": []}


def load_google_state(path):
    if not path or not Path(path).is_file():
        return None
    try:
        return google_state(json.loads(Path(path).read_text(encoding="utf-8")))
    except (OSError, ValueError, TypeError) as exc:
        raise ValueError("Google session could not be loaded; run python -m app.services.google_session again") from exc


def save_google_state(path, state):
    destination = Path(path).resolve()
    filtered = google_state(state)
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_suffix(f".{uuid4().hex}.tmp")
    try:
        temporary.write_text(json.dumps(filtered, ensure_ascii=False), encoding="utf-8")
        os.replace(temporary, destination)
    finally:
        temporary.unlink(missing_ok=True)


async def verify_session(context, path, *, query="Logitech M185 ราคา", timeout_seconds=240):
    from app.services.google_product_search import parse_results
    from playwright.async_api import Error as BrowserError
    search_url = "https://www.google.com/search?" + urlencode({"q": query, "hl": "th", "gl": "th"})
    page = await context.new_page()
    print("Google is open. Complete any CAPTCHA in that browser yourself; no Google sign-in is needed. "
          "This command saves the session only after Google returns search results.", file=sys.stderr, flush=True)
    try:
        async with asyncio.timeout(timeout_seconds):
            await page.goto(search_url, wait_until="domcontentloaded", timeout=30000)
            while True:
                if page.is_closed():
                    raise ValueError("Google verification browser was closed before the session was ready")
                url = urlsplit(page.url)
                if url.hostname in GOOGLE_HOSTS and url.path == "/search":
                    try:
                        hits = parse_results(await page.content())
                    except BrowserError:
                        # Finishing verification can navigate between the URL check and DOM read.
                        if page.is_closed():
                            raise ValueError("Google verification browser was closed before the session was ready") from None
                        hits = []
                    if hits:
                        save_google_state(path, await context.storage_state())
                        return {"status": "READY", "session_file": str(Path(path).resolve()),
                                "search_url": page.url, "result_count": len(hits)}
                await asyncio.sleep(1)
    except TimeoutError:
        raise ValueError("Google verification timed out; the previous session was kept unchanged") from None


async def open_verification(path, *, query, timeout_seconds):
    from playwright.async_api import async_playwright
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(headless=False)
        try:
            try:
                state = load_google_state(path)
            except ValueError:
                state = None
                print("Saved Google session is invalid; opening a fresh verification session.", file=sys.stderr)
            context = await browser.new_context(locale="th-TH", accept_downloads=False,
                storage_state=state)
            return await verify_session(context, path, query=query, timeout_seconds=timeout_seconds)
        finally:
            await browser.close()


def main():
    from app.config import get_settings
    from playwright.async_api import Error as BrowserError
    parser = argparse.ArgumentParser(description="Open a dedicated Google browser for manual CAPTCHA verification")
    parser.add_argument("--session-file", type=Path)
    parser.add_argument("--query", default="Logitech M185 ราคา")
    parser.add_argument("--timeout", type=int, default=240)
    args = parser.parse_args()
    if not 15 <= args.timeout <= 900:
        parser.error("Use --timeout 15..900 seconds")
    try:
        path = args.session_file or get_settings().google_search_session_file
        if not path:
            parser.error("Specify --session-file when GOOGLE_SEARCH_SESSION_FILE is disabled")
        result = asyncio.run(open_verification(path, query=args.query,
            timeout_seconds=args.timeout))
    except (OSError, ValueError, BrowserError) as exc:
        parser.exit(1, f"{exc}\n")
    print(json.dumps(result))


if __name__ == "__main__":
    main()
