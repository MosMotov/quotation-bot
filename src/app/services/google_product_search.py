"""Scripted Google discovery and page capture, without a retailer allowlist."""
import asyncio
import json
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlencode, urlsplit, urlunsplit
from uuid import uuid4

from bs4 import BeautifulSoup
from playwright.async_api import TimeoutError as PageTimeout

from app.services.jib_advice_search import finder_arguments
from app.services.public_web import public_destination, public_url
from app.services.google_session import load_google_state, save_google_state


def search_query(requirements):
    args = finder_arguments(requirements)
    terms = [args.search_term]
    if not requirements.exact_sku:
        if args.min_ram:
            terms.append(f"RAM {args.min_ram}GB")
        if args.min_ssd:
            terms.append(f"SSD {args.min_ssd}GB")
    return " ".join(terms + ["ราคา ซื้อ ประเทศไทย"])


def result_url(value):
    try:
        url = urlsplit(value)
    except ValueError:
        return None
    google_host = (url.hostname or "").lower() in {"www.google.com", "google.com", "www.google.co.th", "google.co.th"}
    if value.startswith("/url?") or (google_host and url.path == "/url"):
        value = next(iter(parse_qs(url.query).get("q") or parse_qs(url.query).get("url") or []), "")
    if not public_url(value):
        return None
    url = urlsplit(value)
    host = url.hostname.lower()
    if host in {"google.com", "google.co.th"} or host.endswith((".google.com", ".google.co.th", ".googleusercontent.com")):
        return None
    query = "&".join(part for part in url.query.split("&")
        if not unquote(part.partition("=")[0]).lower().startswith("utm_")
        and unquote(part.partition("=")[0]).lower() not in {"gclid", "fbclid"})
    return urlunsplit((url.scheme, url.netloc, url.path or "/", query, ""))


def parse_results(markup, limit=8):
    soup = BeautifulSoup(markup, "html.parser")
    hits, seen = [], set()
    for heading in soup.select("a h3"):
        anchor = heading.find_parent("a")
        url = result_url(anchor.get("href", ""))
        if not url or url in seen:
            continue
        seen.add(url)
        container = anchor
        for _ in range(3):
            if container.parent:
                container = container.parent
        hits.append({"id": str(len(hits) + 1), "url": url,
                     "title": heading.get_text(" ", strip=True)[:250],
                     "snippet": container.get_text(" ", strip=True)[:1000]})
        if len(hits) >= limit:
            break
    return hits


async def capture_pages(browser, requirements, *, max_results=8, timeout_seconds=65,
                        artifact_dir="data/web-search", session_file=None, discovery=None):
    run_dir = Path(artifact_dir).resolve() / uuid4().hex
    run_dir.mkdir(parents=True, exist_ok=True)
    query = search_query(requirements)
    result = {"query": query, "search_url": "https://www.google.com/search?" + urlencode(
        {"q": query, "hl": "th", "gl": "th", "num": 10}), "results": [], "pages": [],
        "errors": [], "artifact_dir": str(run_dir)}
    if discovery is not None:
        result.update(query=discovery["query"], search_url=discovery["search_url"],
            results=discovery["results"][:max_results], search_provider=discovery["search_provider"])
        result["warnings"] = list(discovery.get("warnings", []))
        (run_dir / "discovery.json").write_text(json.dumps(discovery, ensure_ascii=False, indent=2), encoding="utf-8")
    try:
        state = load_google_state(session_file) if discovery is None else None
    except ValueError as exc:
        result.update(error_code="GOOGLE_SESSION_INVALID", google_session="invalid")
        result["errors"].append(str(exc))
        (run_dir / "capture.json").write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
        return result
    context_options = {"locale": "th-TH", "accept_downloads": False, "service_workers": "block"}
    if state is not None:
        context_options["storage_state"] = state
    context = await browser.new_context(**context_options)
    result["google_session"] = "not_used" if discovery is not None else "loaded" if state is not None else "new"

    async def route_request(route):
        request = route.request
        if request.resource_type in {"image", "media", "font"} or not await public_destination(request.url):
            await route.abort()
        else:
            await route.continue_()

    await context.route("**/*", route_request)

    async def scrape(hit, semaphore):
        async with semaphore:
            page = await context.new_page()
            captured = {**hit, "checked_at": datetime.now(timezone.utc).isoformat(),
                        "text": "", "structured_data": [], "status": "failed"}
            try:
                response = await page.goto(hit["url"], wait_until="domcontentloaded", timeout=18000)
                if not response or response.status >= 400:
                    raise ValueError(f"HTTP {response.status if response else 'no response'}")
                try:
                    await page.wait_for_load_state("networkidle", timeout=4000)
                except PageTimeout:
                    pass
                captured["url"] = page.url
                markup = await page.content()
                if len(markup.encode("utf-8")) > 8_000_000:
                    raise ValueError("Page exceeds 8 MB capture limit")
                soup = BeautifulSoup(markup, "html.parser")
                structured = []
                for node in soup.select('script[type="application/ld+json"]'):
                    try:
                        structured.append(json.loads(node.get_text()))
                    except (ValueError, TypeError):
                        pass
                captured.update(title=(await page.title())[:250] or hit["title"],
                    text=await page.locator("body").inner_text(timeout=5000),
                    structured_data=structured, status="captured")
                blocked = ("captcha", "access denied", "verify you are human", "ยืนยันว่าคุณไม่ใช่", "security verification")
                if any(term in captured["title"].casefold() for term in blocked):
                    captured["status"] = "blocked"
                (run_dir / f"{hit['id']}.html").write_text(markup, encoding="utf-8")
            except Exception as exc:
                captured["error"] = str(exc)[:300]
            finally:
                await page.close()
            result["pages"].append(captured)

    try:
        async with asyncio.timeout(timeout_seconds):
            if discovery is None:
                page = await context.new_page()
                response = await page.goto(result["search_url"], wait_until="domcontentloaded", timeout=25000)
                await page.wait_for_timeout(1000)
                markup = await page.content()
                (run_dir / "google.html").write_text(markup, encoding="utf-8")
                if "/sorry/" in page.url or response and response.status == 429:
                    result["error_code"] = "GOOGLE_CHALLENGE"
                    result["errors"].append("Google requires CAPTCHA or has rate limited this network; no search results were available")
                else:
                    result["results"] = parse_results(markup, max_results)
                    if not result["results"]:
                        body = await page.locator("body").inner_text()
                        if not any(term in body.casefold() for term in (
                                "did not match any documents", "ไม่ตรงกับเอกสารใด", "ไม่พบผลการค้นหา")):
                            result["errors"].append("Google returned no readable search results; check for consent, CAPTCHA or a changed page layout")
                    if result["results"] and session_file:
                        try:
                            save_google_state(session_file, await context.storage_state())
                        except OSError:
                            result.setdefault("warnings", []).append("Google session could not be saved; current discoveries remain available")
                await page.close()
            semaphore = asyncio.Semaphore(3)
            await asyncio.gather(*(scrape(hit, semaphore) for hit in result["results"]))
    except Exception as exc:
        result["errors"].append(f"Google discovery/page capture: {type(exc).__name__}: {str(exc)[:200]}")
    finally:
        await context.close()
        result["pages"].sort(key=lambda item: int(item["id"]))
        (run_dir / "capture.json").write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    return result
