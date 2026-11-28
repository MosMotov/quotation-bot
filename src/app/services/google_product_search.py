"""Scripted Google discovery and page capture, without a retailer allowlist."""
import asyncio
import json
import re
import threading
import shutil
from app.clock import utc_now
from decimal import Decimal, DecimalException
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlencode, urlsplit, urlunsplit
from uuid import uuid4

from bs4 import BeautifulSoup
from playwright.async_api import TimeoutError as PageTimeout

from app.domain.monitor_shape import monitor_shape_requirements, simple_screen_shape
from app.services.jib_advice_search import finder_arguments
from app.services.public_web import public_destination, public_url
from app.services.google_session import load_google_state, save_google_state

_document_lock = threading.Lock()


def blocked_page(page):
    title = page.get('title', '').casefold()
    body = page.get('text', '').casefold()
    path = urlsplit(page.get('url', '')).path.casefold()
    return (any(term in title for term in ('captcha', 'access denied', 'verify you are human',
        'ยืนยันว่าคุณไม่ใช่', 'security verification'))
        or path.startswith(('/verify/', '/captcha/', '/cdn-cgi/challenge'))
        or (len(body) < 1000 and 'not currently available in your country or region' in body))


def capture_datasheet(hit, run_dir):
    from app.services.datasheet_capture import fetch_document, extract_sections
    from app.services.document_ocr import TesseractOCR
    document = fetch_document(hit["url"], timeout=20, max_bytes=8_000_000)
    with _document_lock:
        sections = extract_sections(document["content"], document["media_type"], ocr=TesseractOCR())
    suffix = ".pdf" if document["media_type"] == "application/pdf" else ".html"
    (run_dir / (hit["id"] + suffix)).write_bytes(document["content"])
    return {"url": document["url"], "text": "\n\n".join(section["text"] for section in sections),
        "structured_data": [], "status": "captured", "media_type": document["media_type"]}


THAI_BUY_SUFFIX = "ราคา ร้านไทย"
THAI_RETAIL_CATEGORIES = {
    "notebook": "โน้ตบุ๊ก", "laptop": "โน้ตบุ๊ก", "desktop": "คอมตั้งโต๊ะ",
    "monitor": "จอคอม", "printer": "เครื่องพิมพ์", "mouse": "เมาส์", "keyboard": "คีย์บอร์ด",
    "tablet": "แท็บเล็ต", "headset": "หูฟัง", "projector": "โปรเจคเตอร์",
    "storage": "อุปกรณ์เก็บข้อมูล", "tv": "ทีวี", "server": "เซิร์ฟเวอร์", "accessory": "อุปกรณ์เสริม",
}


def search_query(requirements):
    if requirements.exact_sku:
        term = " ".join(value for value in (requirements.brand, finder_arguments(requirements).search_term) if value)
    else:
        term = specification_query(requirements, retail=True)
    return " ".join(value for value in (term, THAI_BUY_SUFFIX) if value)


DISCOVERY_LABELS = {
    "monthly_print_volume": "recommended monthly print volume",
    "recommended_monthly_volume": "recommended monthly print volume",
    "color": "",
    "connection": "",
    "connector_type": "",
    "cpu_model": "",
    "interface": "",
    "model": "",
    "accessory_type": "",
}


def storage_capacity_term(value):
    original = str(value)
    match = re.fullmatch(r"(\d+(?:\.\d+)?)\s*(GB|TB)?", original.strip(), re.I)
    if not match:
        return original
    try:
        number, unit = Decimal(match[1]), (match[2] or "GB").upper()
        if unit == "GB" and number >= 1024 and number % 1024 == 0:
            number, unit = number / 1024, "TB"
        return f"{number.normalize():f}{unit}"
    except DecimalException:
        return original


def specification_query(requirements, *, retail=False):
    extra = requirements.extra_constraints
    category = requirements.category
    shape_fields = set()
    if category:
        for name, shape in monitor_shape_requirements(requirements).items():
            key = name.removeprefix("extra_constraints.")
            if simple_screen_shape(key, extra[key]):
                category = "จอโค้ง" if shape == "curved" else "จอแบน"
                shape_fields.add(key)
    if (category or "").casefold() == "storage" and (extra.get("storage_type") or extra.get("product_type")):
        category = None
    if retail and category:
        from app.domain.catalogue_contract import category_key
        category = THAI_RETAIL_CATEGORIES.get(category_key(category), category)
    terms = [value for value in (category, requirements.brand, requirements.cpu_family,
        requirements.os_edition) if value]
    for name, label, unit in (("installed_ram_gb_min", "RAM", "GB"), ("ssd_gb_min", "SSD", "GB"),
            ("screen_size_inches", "screen", "inch"), ("included_warranty_years_min", "warranty", "years")):
        value = getattr(requirements, name)
        if value is not None:
            if retail:
                label, unit = {"screen": ("จอ", "นิ้ว"), "warranty": ("ประกัน", "ปี")}.get(label, (label, unit))
            terms.append(f"{label} {value} {unit}")
    # Put the product type and form together even if the parser emitted fields in another order.
    for key in ("form_factor", "storage_type", "product_type", "storage_capacity_gb"):
        value = extra.get(key)
        if value is not None:
            terms.append(storage_capacity_term(value) if key == "storage_capacity_gb" else str(value))
    for key, value in extra.items():
        if value is not None and key not in shape_fields and key not in {"form_factor", "storage_type", "product_type", "storage_capacity_gb"}:
            label = DISCOVERY_LABELS.get(key, key.replace("_", " "))
            if retail:
                label = {"monthly_print_volume": "ปริมาณพิมพ์แนะนำ", "recommended_monthly_volume": "ปริมาณพิมพ์แนะนำ",
                         "refresh_rate_hz": "", "refresh_rate_hz_min": "", "cable_length_m": "ยาว",
                         "keyboard_layout": "คีย์บอร์ด", "display_features": ""}.get(key, label)
                if key in {"monthly_print_volume", "recommended_monthly_volume"}:
                    volume = re.fullmatch(r"([\d,]+)(?:\s+pages?\s*/\s*month)?", str(value), re.I)
                    if volume:
                        value = f"{volume[1]} แผ่น/เดือน"
            terms.append(f"{label} {value}".strip() if isinstance(value, (str, int, float)) else label)
    return " ".join(filter(None, terms))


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
        and unquote(part.partition("=")[0]).lower() not in {"gclid", "fbclid", "srsltid"})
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
                        artifact_dir="data/web-search", session_file=None, discovery=None, page_cache=None):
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

    async def capture_one(hit, semaphore):
        async with semaphore:
            page = await context.new_page()
            captured = {**hit, "checked_at": utc_now().isoformat(),
                        "text": "", "structured_data": [], "status": "failed"}
            try:
                if re.search(r"\.pdf(?:$|[?#])|getpdf|/pdf/", hit["url"], re.I):
                    captured.update(await asyncio.to_thread(capture_datasheet, hit, run_dir))
                    captured["capture_file"] = str(run_dir / (hit["id"] + (".pdf" if captured.get("media_type") == "application/pdf" else ".html")))
                    return captured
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
                title = (await page.title())[:250]
                captured.update(title=title,
                    text=title + "\n" + await page.locator("body").inner_text(timeout=5000),
                    structured_data=structured, status="captured")
                if blocked_page(captured):
                    captured["status"] = "blocked"
                    captured['error'] = 'Product page requires access verification or is region-restricted'
                (run_dir / f"{hit['id']}.html").write_text(markup, encoding="utf-8")
                captured["capture_file"] = str(run_dir / f"{hit['id']}.html")
            except Exception as exc:
                captured["error"] = str(exc)[:300]
            finally:
                await page.close()
            return captured

    async def scrape(hit, semaphore):
        if page_cache is not None and discovery is not None:
            captured, cache_hit = await page_cache.get_or_compute_async(result_url(hit["url"]),
                lambda: capture_one(hit, semaphore), cacheable=lambda page: page["status"] == "captured"
                and (len(page["text"].strip()) >= 10 or page["structured_data"]))
            captured.update(id=hit["id"], snippet=hit.get("snippet", ""), cache_hit=cache_hit)
            source = Path(captured.get("capture_file", ""))
            if cache_hit and source.is_file():
                target = run_dir / (hit["id"] + source.suffix)
                if source != target:
                    shutil.copyfile(source, target)
                captured["capture_file"] = str(target)
        else:
            captured = await capture_one(hit, semaphore)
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
