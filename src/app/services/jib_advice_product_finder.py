"""Bounded JIB, Advice and BaNANA browser adapters, without database or LLM.

Access failures remain explicit and coverage is always reported as partial.
"""
from __future__ import annotations

import argparse
import asyncio
import base64
import html as html_lib
import json
import logging
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from app.clock import SystemBangkokClock
from app.domain.web_stock import UNAVAILABLE_STOCK
from app.domain.specifications import constraint_evidence
from pathlib import Path
from urllib.parse import urlencode, urljoin, urlparse, urldefrag

from bs4 import BeautifulSoup

logger = logging.getLogger(__name__)

BASE = {
    "jib": "https://www.jib.co.th/web/product/product_search",
    "advice": "https://www.advice.co.th/product/notebook",
    "advice_gaming": "https://www.advice.co.th/product/notebook-gaming",
    "banana": "https://www.bnn.in.th/th/p",
}
DOMAINS = {"jib": {"jib.co.th", "www.jib.co.th"},
           "advice": {"advice.co.th", "www.advice.co.th"},
           "banana": {"bnn.in.th", "www.bnn.in.th"}}
OOS = UNAVAILABLE_STOCK
AVAILABLE = re.compile(r"พร้อมส่ง|(?<!เมื่อ)มีสินค้า|in\s*stock|available\s*now", re.I)
EXPLICIT_COUNT = [
    re.compile(r"(?:สินค้าคงเหลือ|คงเหลือ|เหลือในสต็อก|stock\s*(?:left|remaining|qty|quantity))\s*[:：]?\s*(\d{1,5})\s*(?:ชิ้น|เครื่อง|รายการ|units?|pcs?)?", re.I),
    re.compile(r"(?:เหลือ)\s*(\d{1,5})\s*(?:ชิ้น|เครื่อง|รายการ)", re.I),
]
PRICE = re.compile(r"(?:฿|ราคา(?:เฉพาะออนไลน์)?\s*[:：]?\s*)(\d{1,3}(?:,\d{3})+|\d{4,6})(?!\d)|(?<!\d)(\d{1,3}(?:,\d{3})+)\s*\.\-", re.I)
RAM = [re.compile(r"(?:RAM|Memory(?:\s+Size)?)\s*[:：]?\s*(\d{1,3})\s*GB\b",re.I),
       re.compile(r"(?<!\w)(\d{1,3})\s*GB\s*(?:LP)?DDR\s*[345X]",re.I),
       re.compile(r"(?:พร้อม|/)\s*(?:RAM)?\s*(?:DDR\d\s*)?(\d{1,3})\s*GB\b",re.I)]
SSD = [re.compile(r"(?:SSD|Storage)\s*(?:ความจุ|Capacity)?\s*[:：]?\s*(\d+(?:\.\d+)?)\s*(TB|GB)", re.I),
       re.compile(r"(\d+(?:\.\d+)?)\s*(TB|GB)\s*(?:\w+\s*){0,4}(?:SSD|NVMe|PCIe\s*(?:\d[.]\d)?)",re.I)]
GPU = re.compile(r"\b(?:GeForce\s*)?(RTX|GTX)\s*-?\s*(\d{3,4})(?:\s*(Ti|SUPER))?\b",re.I)
STOCK_SCHEMA = re.compile(r"https?://schema\.org/(InStock|OutOfStock|PreOrder|BackOrder|LimitedAvailability)",re.I)
USER_AGENT = None  # Use Playwright's normal browser identity, no anti-bot tricks.


def compact(s: str) -> str:
    return re.sub(r"\s+", " ", s).strip()


def first_regex(patterns, text: str):
    for regex in patterns:
        m = regex.search(text)
        if m: return m
    return None


def price_of(text: str) -> int | None:
    prices = []
    for match in PRICE.finditer(text):
        v = int((match.group(1) or match.group(2)).replace(",", ""))
        before = text[max(0, match.start()-22):match.start()]
        # Discount amounts are not item prices (e.g. ประหยัด ฿4,000).
        if re.search(r'(?:ประหยัด|ลดทันที|ส่วนลด|ลดเพิ่ม|โค้ด)\s*(?:฿\s*)?$', before, re.I):
            continue
        if 0 < v <= 1000000: prices.append(v)
    return min(prices) if prices else None


def ram_of(text: str) -> int | None:
    match = first_regex(RAM, text)
    return int(match.group(1)) if match else None


def ssd_of(text: str) -> int | None:
    # Prefer an SSD-prefixed capacity, e.g. "SSD 512GB".
    m = SSD[0].search(text)
    if m:
        return round(float(m.group(1)) * (1024 if m.group(2).upper() == 'TB' else 1))
    # Otherwise inspect every capacity, choose one followed by SSD/NVMe,
    # and reject RAM "16GB DDR5 512GB SSD" (the next capacity is 512GB).
    for m in re.finditer(r'(?<![\w.])(\d+(?:\.\d+)?)\s*(TB|GB)\b',text,re.I):
        tail=text[m.end():m.end()+58]
        storage=re.search(r'\b(SSD|NVMe)\b',tail,re.I)
        if not storage: continue
        between=tail[:storage.start()]
        if re.search(r'\d+(?:\.\d+)?\s*(?:GB|TB)\b',between,re.I): continue
        return round(float(m.group(1)) * (1024 if m.group(2).upper()=='TB' else 1))
    return None


def gpu_of(text: str) -> str | None:
    match = GPU.search(text)
    return compact(f"{match.group(1).upper()} {match.group(2)} {match.group(3).upper() if match.group(3) else ''}") if match else None


def explicit_quantity(text: str) -> int | None:
    # Deliberately excludes "จำนวน: 1" -- that's often the quantity-to-buy widget!
    vals = [int(m.group(1)) for regex in EXPLICIT_COUNT for m in regex.finditer(text)]
    return min(vals) if vals else None  # conflicting counts -> conservative


def stock_check(visible_top: str, detail_html: str, *, buy_button_enabled: bool,
                availability_hint: str | None = None) -> tuple[str, int | None, str]:
    """Never infer stock from presence of a product, shipping/free shipping or order qty."""
    # Visible text from top/main purchase region ONLY, not all product recommendations.
    visible_top = visible_top[:4000]
    qty = explicit_quantity(visible_top)
    if OOS.search(visible_top) or qty == 0:
        return "out_of_stock", qty, "Visible out-of-stock message or explicit zero inventory"
    if availability_hint in {'OutOfStock', 'PreOrder', 'BackOrder'}:
        return "out_of_stock", qty, f"Product availability structured data: {availability_hint}"
    if qty is not None and qty > 0:
        # Keep wording precise: this is a *parsed claim*, not a checkout reservation.
        return "in_stock", qty, "Number explicitly shown as remaining inventory in visible product area"
    if availability_hint in {'InStock', 'LimitedAvailability'}:
        return "in_stock", None, "Product-level structured availability (count not published)"
    # A buy button may coexist with an out-of-stock UI; NEVER use it alone.
    if AVAILABLE.search(visible_top):
        return "in_stock", None, "Visible product-level stock status (count not published)"
    return "unknown", None, "No reliable stock evidence (buy button alone is insufficient)"


def primary_product_schema(soup):
    """Ignore recommendation schemas when the page identifies a different product."""
    products = []
    for node in soup.select('script[type="application/ld+json"]'):
        try: payload = json.loads(node.string or node.get_text())
        except (ValueError, TypeError): continue
        stack = [payload]
        while stack:
            obj = stack.pop()
            if isinstance(obj, list): stack.extend(obj); continue
            if not isinstance(obj, dict): continue
            typeval = obj.get('@type', '')
            types = typeval if isinstance(typeval, list) else [typeval]
            if 'Product' in types:
                products.append(obj)
            for k in ('@graph', 'mainEntity'):
                if k in obj: stack.append(obj[k])
    heading = soup.find('h1')
    canonical = soup.select_one('link[rel="canonical"]')
    for product in products:
        if canonical and product.get('url') == canonical.get('href'):
            return product
        if heading and compact(str(product.get('name', ''))).casefold() == compact(heading.get_text(' ', strip=True)).casefold():
            return product
    return products[0] if len(products) == 1 and not heading and not canonical else None


def product_schema_availability(soup: BeautifulSoup) -> str | None:
    product = primary_product_schema(soup)
    offers = product.get('offers') if product else None
    for offer in (offers if isinstance(offers, list) else [offers]):
        if not isinstance(offer, dict): continue
        match = STOCK_SCHEMA.search(str(offer.get('availability', '')))
        if match: return match.group(1)
    return None


def product_href(store: str, absolute: str) -> bool:
    parsed = urlparse(absolute)
    if parsed.scheme != 'https' or parsed.hostname not in DOMAINS[store]: return False
    p = parsed.path.lower().rstrip('/')
    if store == 'jib':
        return '/web/product/readproduct/' in p
    if store == 'banana':
        return bool(re.fullmatch(r'/th/p/(?:[a-z0-9-]+/)*[a-z0-9-]+_[a-z0-9]+', p))
    if re.fullmatch(r'/product/a\d{7,9}', p): return True
    return len(p.strip('/').split('/')) >= 3 and p.startswith('/product/')


def advice_api_product_rows(payload) -> list[tuple[str, dict]]:
    """Map Advice's public search response to allowlisted detail URLs and listing facts."""
    results = {}
    stack = [payload.get('data', {})] if isinstance(payload, dict) else []
    while stack:
        value = stack.pop()
        if isinstance(value, list):
            stack.extend(value)
        elif isinstance(value, dict):
            code = str(value.get('code') or '').strip()
            title = compact(str(value.get('product') or ''))
            path = str(value.get('product_url') or '').strip()
            if re.fullmatch(r'A\d{7,9}', code) and title:
                if path.startswith('https://'):
                    candidate = path
                elif path.startswith('/'):
                    candidate = urljoin('https://www.advice.co.th', path)
                elif path.startswith('product/'):
                    candidate = urljoin('https://www.advice.co.th/', path)
                elif path:
                    candidate = urljoin('https://www.advice.co.th/product/', path)
                else:
                    candidate = ''
                if candidate and product_href('advice', candidate):
                    results[candidate] = {**value, 'product': title[:200]}
                continue
            else:
                stack.extend(value.values())
    return list(results.items())


def advice_api_product_links(payload) -> list[tuple[str, str]]:
    return [(url, row['product']) for url, row in advice_api_product_rows(payload)]


def enrich_advice_product(product: Product, row: dict) -> Product:
    """Use the retailer's visible search-result data for missing detail-page fields."""
    spec = compact(str(row.get('spec') or ''))
    if product.price_thb is None:
        for field in ('price_sale_true', 'price_sale', 'price'):
            try:
                price = int(float(row.get(field)))
            except (TypeError, ValueError):
                continue
            if 0 < price <= 1_000_000:
                product.price_thb = price
                break
    product.ram_gb = product.ram_gb or ram_of(spec)
    product.ssd_gb = product.ssd_gb or ssd_of(spec)
    product.gpu = product.gpu or gpu_of(spec)
    if not product.cpu:
        cpu_match = re.search(
            r'(?:Intel\s+(?:Core|Pentium|Celeron|Processor|Xeon|N)[\w\s-]{1,25}|'
            r'AMD\s+(?:Ryzen|Athlon)\s*(?:AI\s*)?[\w-]{1,18})',
            spec,
            re.I,
        )
        product.cpu = compact(cpu_match.group(0)) if cpu_match else None
    if not product.os_edition:
        os_match = re.search(
            r'\b(?:Windows|Win)\s+(?:10|11)(?:\s+(?:Home|Pro|Education|Enterprise))?\b',
            spec,
            re.I,
        )
        if os_match:
            product.os_edition = re.sub(r'^Win\b', 'Windows', os_match.group(0), flags=re.I)
    if product.screen_size_inches is None:
        screen_match = re.search(
            r'(?<![\d.])(\d{2}(?:\.\d)?)\s*(?:"|″|inch(?:es)?\b|นิ้ว)',
            spec,
            re.I,
        )
        product.screen_size_inches = float(screen_match.group(1)) if screen_match else None
    if product.warranty_years is None:
        warranty_match = re.search(
            r'(?:warranty|รับประกัน)[^\d]{0,20}(\d{1,2})\s*(?:years?|ปี)|'
            r'(\d{1,2})\s*(?:years?|ปี)[^\n]{0,20}(?:warranty|รับประกัน)',
            spec,
            re.I,
        )
        if warranty_match:
            product.warranty_years = int(next(v for v in warranty_match.groups() if v))
    taxonomy = ' '.join(
        str(row.get(field) or '')
        for field in ('cate_1', 'menu_list_name', 'group_name')
    ).casefold()
    if 'accessor' in taxonomy:
        product.category = 'Accessories'
    elif 'notebook' in taxonomy or 'laptop' in taxonomy:
        product.category = 'Notebook'
    elif 'monitor' in taxonomy or 'display' in taxonomy:
        product.category = 'Monitor'
    elif 'desktop' in taxonomy or 'mini pc' in taxonomy or 'server' in taxonomy:
        product.category = 'Desktop'
    elif not product.category:
        path = urlparse(product.url).path.casefold()
        if 'notebook' in path or 'laptop' in path:
            product.category = 'Notebook'
    return product


def advice_api_row_matches(row: dict, args) -> bool:
    category = getattr(args, 'category', '')
    if category:
        taxonomy = ' '.join(
            str(row.get(field) or '')
            for field in ('cate_1', 'group_name', 'menu_group_slugs')
        ).casefold()
        if 'accessor' in taxonomy and 'accessor' not in category.casefold():
            return False
        category_text = ' '.join(
            str(row.get(field) or '')
            for field in ('product_url', 'product', 'spec', 'cate_1', 'menu_list_name', 'group_name')
        ).casefold()
        aliases = {
            'notebook': ('notebook', 'laptop', 'โน้ตบุ๊ก', 'โน๊ตบุ๊ค'),
            'laptop': ('notebook', 'laptop', 'โน้ตบุ๊ก', 'โน๊ตบุ๊ค'),
            'desktop': ('desktop', 'mini pc', 'all-in-one', 'คอมพิวเตอร์ตั้งโต๊ะ'),
            'monitor': ('monitor', 'display', 'จอคอมพิวเตอร์'),
        }
        if not any(term in category_text for term in aliases.get(category.casefold(), (category.casefold(),))):
            return False
    brand = getattr(args, 'brand', '')
    observed_brand = str(row.get('brand') or '').strip()
    if brand and observed_brand and brand.casefold() not in observed_brand.casefold():
        return False
    return True


def extract_links(store: str, markup: str, page_url: str, term: str = '') -> list[tuple[str, str]]:
    soup = BeautifulSoup(markup, 'html.parser')
    results = {}
    for a in soup.select('a[href]'):
        url = urldefrag(urljoin(page_url, a.get('href') or '')).url
        if not product_href(store, url): continue
        txt = compact(a.get('title', '') or a.get_text(' ', strip=True))
        if not txt:
            for img in a.select('img[alt]'):
                if img.get('alt'): txt = compact(img['alt']); break
        if term and txt and term.casefold() not in txt.casefold():
            # Keyword is also verified on detail pages; do NOT exclude unknown titles.
            continue
        results[url] = txt[:200]
    return list(results.items())


def next_page_link(store: str, markup: str, current_url: str) -> str | None:
    soup = BeautifulSoup(markup, 'html.parser')
    for a in soup.select('a[href]'):
        label = compact(' '.join([a.get_text(' ', strip=True),str(a.get('aria-label', '')),str(a.get('title', ''))])).lower()
        rel = [x.lower() for x in a.get('rel', [])]
        if 'next' not in rel and not re.search(r'^\s*(?:(?:next|ถัดไป|ต่อไป)\s*[›»>]?|[›»>])\s*$',label): continue
        url = urljoin(current_url, a['href'])
        parsed = urlparse(url)
        if parsed.scheme == 'https' and parsed.hostname in DOMAINS[store] and url != current_url:
            return url
    return None


def detail_purchase_section(markup: str) -> str:
    """Get top-of-page visible text from Playwright instead when available."""
    soup = BeautifulSoup(markup, 'html.parser')
    for tag in soup.select('script,style,nav,footer'):
        tag.decompose()
    return compact(soup.get_text(' ', strip=True))[:4000]


@dataclass
class Product:
    store: str
    name: str
    url: str
    price_thb: int | None
    ram_gb: int | None
    ssd_gb: int | None
    gpu: str | None
    cpu: str | None
    brand: str | None
    stock_status: str
    stock_remaining: int | None
    stock_reason: str
    checked_at: str
    evidence: str | None = None  # Inline screenshot data URI (no separate image file).
    note: str = ''
    os_edition: str | None = None
    warranty_years: int | None = None
    screen_size_inches: float | None = None
    category: str | None = None
    source_excerpt: str = ''
    source_schema: dict | None = None


def requested_quantity(args) -> int:
    """One task requests N units of the SAME product (not combined across stores)."""
    if isinstance(args, dict):
        return int(args.get('quantity', args.get('min_stock', 1)))
    return int(getattr(args, 'quantity', getattr(args, 'min_stock', 1)))


def os_edition_status(requested: str, observed: str | None) -> str:
    if not observed:
        return 'unverified'
    requested = requested.casefold().strip()
    observed = observed.casefold().strip()
    edition_names = ('home', 'pro', 'education', 'enterprise')
    requested_edition = next((item for item in edition_names if item in requested), None)
    observed_edition = next((item for item in edition_names if item in observed), None)
    requested_version = re.search(r'windows\s+(10|11)', requested)
    observed_version = re.search(r'windows\s+(10|11)', observed)
    if requested_version and observed_version and requested_version.group(1) != observed_version.group(1):
        return 'mismatch'
    if requested_edition:
        if not observed_edition:
            return 'unverified'
        return 'matched' if requested_edition == observed_edition else 'mismatch'
    if observed_edition and requested_version:
        return 'matched'
    if requested == observed:
        return 'matched'
    return 'mismatch'


def spec_matches(p: Product, args) -> bool:
    """Price and requested specifications only, before inventory validation."""
    if p.price_thb is None or p.price_thb <= 0: return False
    if args.max_price and p.price_thb > args.max_price: return False
    if args.min_ram and (p.ram_gb is None or p.ram_gb < args.min_ram): return False
    if args.min_ssd and (p.ssd_gb is None or p.ssd_gb < args.min_ssd): return False
    combined = (p.name + ' ' + (p.cpu or '') + ' ' + (p.gpu or '') + ' ' +
                (getattr(p, 'category', None) or '')).lower()
    if args.gpu and compact(args.gpu).lower().replace(' ', '') not in (p.gpu or '').lower().replace(' ', ''): return False
    if args.cpu and compact(args.cpu).lower() not in combined: return False
    if args.brand and args.brand.lower() not in p.name.lower(): return False
    if args.keyword and args.keyword.casefold() not in combined.casefold(): return False
    if getattr(args, 'category', ''):
        category = args.category.casefold()
        category_aliases = {
            'notebook': ('notebook', 'laptop', 'โน้ตบุ๊ก', 'โน๊ตบุ๊ค'),
            'laptop': ('notebook', 'laptop', 'โน้ตบุ๊ก', 'โน๊ตบุ๊ค'),
            'desktop': ('desktop', 'all-in-one', 'mini pc', 'คอมพิวเตอร์ตั้งโต๊ะ'),
            'monitor': ('monitor', 'display', 'จอคอมพิวเตอร์'),
        }
        terms = category_aliases.get(category, (category,))
        if not any(term in combined for term in terms): return False
    if getattr(args, 'os_edition', ''):
        if os_edition_status(args.os_edition, p.os_edition) != 'matched': return False
    if getattr(args, 'min_warranty', 0):
        if p.warranty_years is None or p.warranty_years < args.min_warranty: return False
    if getattr(args, 'screen_size_inches', 0):
        if p.screen_size_inches is None or abs(p.screen_size_inches - args.screen_size_inches) > 0.1: return False
    return True


def matches(p: Product, args) -> bool:
    # Even for quantity=1, an 'InStock' label without a published count is NOT enough.
    # Do not treat quantity-to-buy fields, stock from other branches, or carts as inventory.
    return (spec_matches(p, args) and
            p.stock_status == 'in_stock' and
            p.stock_remaining is not None and
            p.stock_remaining >= requested_quantity(args))


def safe_name(s: str) -> str:
    return re.sub(r'[^a-zA-Z0-9_-]+', '_', s)[:60].strip('_') or 'product'


def safe_out_path(raw: str) -> Path:
    """Return one report file (never a directory of JSON/CSV/PNG artifacts)."""
    path = Path(raw).expanduser()
    if not path.suffix:
        path = path.with_suffix('.html')
    if path.suffix.lower() != '.html':
        raise ValueError('--out must be an .html file name or a bare name')
    if path.exists():
        raise ValueError(f'Refusing to overwrite an existing report: {path}')
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def make_parser():
    p = argparse.ArgumentParser(description='One-shot JIB/Advice/BaNANA price+stock finder with screenshot evidence; NO AI; NO DB')
    p.add_argument('--max-price', '--budget', dest='max_price', type=int, default=0, help='Maximum THB (0 = no budget)')
    p.add_argument('--min-ram', '--ram', dest='min_ram', type=int, default=0, help='RAM minimum GB')
    p.add_argument('--min-ssd', '--ssd', dest='min_ssd', type=int, default=0, help='SSD minimum GB')
    p.add_argument('--gpu', default='', help='Exact GPU model substring: RTX 4050')
    p.add_argument('--cpu', default='', help='CPU keyword: Ryzen 7 or i5-13420H')
    p.add_argument('--brand', default='', help='Brand substring: Lenovo')
    p.add_argument('--keyword', default='', help='Product name/CPU/GPU substring')
    p.add_argument('--search-term', default='', help='Retailer website search phrase')
    p.add_argument('--exact-sku', default='', help='Exact model or manufacturer part number')
    p.add_argument('--stores', nargs='+', choices=tuple(DOMAINS), default=list(DOMAINS))
    p.add_argument('--category', default='', help='Product category substring or known category alias')
    p.add_argument('--os-edition', default='', help='Exact OS edition')
    p.add_argument('--min-warranty', type=int, default=0, help='Minimum included warranty years')
    p.add_argument('--screen-size-inches', type=float, default=0, help='Exact screen size inches')
    p.add_argument('--quantity', '--min-stock', dest='quantity', type=int, default=1,
                   help='REQUIRED number of units of one product; always requires explicit stock count >= quantity')
    p.add_argument('--require-count', action='store_true',
                   help='Backward compatibility: numeric inventory is now ALWAYS required')
    p.add_argument('--pages', type=int, default=2, help='Max listing pages per website (bounded)')
    p.add_argument('--max-details', type=int, default=50, help='Max product details per website (bounded)')
    p.add_argument('--evidence', type=int, default=3, help='Embed screenshots for up to N cheapest verified matches (minimum 1)')
    p.add_argument('--delay', type=float, default=1.5, help='Seconds between page visits')
    p.add_argument('--headful', action='store_true', help='Show browser during run')
    p.add_argument('--out', default='', help='Single output HTML report file, e.g. report.html')
    p.add_argument('--jib-url', default=BASE['jib'], help='Custom authorized JIB listing URL')
    p.add_argument('--advice-url', default='', help='Override Advice notebook + gaming seed pages with one permitted listing URL')
    p.add_argument('--demo', action='store_true', help='Run illustrative local demo (no real products/screenshots)')
    return p


def retailer_search_url(store: str, args) -> str:
    term = getattr(args, 'search_term', '') or ''
    if not term:
        return args.jib_url if store == 'jib' else BASE[store]
    if store == 'jib':
        query = urlencode({'str_search': term, 'cate_lv': ''})
        return f"https://www.jib.co.th/web/product/product_search/0?{query}"
    if store == 'advice':
        return f"https://www.advice.co.th/product/search?{urlencode({'keyword': term})}"
    return f"https://www.bnn.in.th/th/p?{urlencode({'q': term, 'ref': 'search-result'})}"


async def goto(page, url: str, delay: float) -> tuple[str, str]:
    response = await page.goto(url, wait_until='domcontentloaded', timeout=35000)
    if response and response.status in (401, 403, 429):
        raise RuntimeError(f'HTTP {response.status}, no bypass; stop this website')
    if response and response.status >= 400: raise RuntimeError(f'HTTP {response.status}')
    await page.wait_for_timeout(round(delay * 1000))
    return await page.content(), page.url


async def visible_purchase_text(page) -> str:
    # Filter invisible nodes: innerText is rendered text, not hidden template DOM.
    return await page.evaluate('''() => {
        const root = document.querySelector('main') || document.querySelector('[role=main]') || document.body;
        const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
        const parts = [];
        while (walker.nextNode()) {
            const node = walker.currentNode;
            const el = node.parentElement;
            if (!el || !node.textContent.trim()) continue;
            if (el.closest('script,style,nav,footer,header,[class*="recommend"],[class*="related"],[class*="must-have"],[class*="cross-sell"]')) continue;
            if (el.checkVisibility && !el.checkVisibility({checkVisibilityCSS: true})) continue;
            parts.push(node.textContent.trim());
        }
        const text = parts.join(' ');
        const heading = root.querySelector('h1');
        const title = heading ? heading.innerText.trim() : '';
        const start = title ? text.indexOf(title) : -1;
        return (start >= 0 ? text.slice(start) : text).substring(0, 8000);
    }''')


async def eligible_buy_button(page) -> bool:
    # Purely diagnostic, NEVER decisive without explicit stock signal.
    return await page.evaluate('''() => [...document.querySelectorAll('button, a')].some(el => {
      const r=el.getBoundingClientRect(); const s=getComputedStyle(el);
      return r.width>0 && r.height>0 && s.visibility!=='hidden' &&
      s.display!=='none' && !el.disabled &&
      /(ซื้อเลย|เพิ่มลงตะกร้า|add to cart|buy now)/i.test(el.innerText || '');
    })''')


def get_price_from_product(markup: str, visible_text: str) -> int | None:
    product = primary_product_schema(BeautifulSoup(markup, 'html.parser'))
    offers = product.get('offers') if product else None
    prices = []
    for offer in (offers if isinstance(offers, list) else [offers]):
        if not isinstance(offer, dict) or offer.get('priceCurrency', 'THB') != 'THB':
            continue
        try:
            value = float(str(offer.get('price')).replace(',', ''))
            if 0 < value <= 1_000_000 and value.is_integer():
                prices.append(int(value))
        except (ValueError, TypeError):
            pass
    if prices:
        return min(prices)
    # JIB displays "ราคา บาท 290" separately from its specification numbers.
    match = re.search(r'ราคา\s*(?:บาท\s*)?(\d[\d,]*(?:\.\d{1,2})?)', visible_text[:2800])
    if match:
        value = float(match.group(1).replace(',', ''))
        return int(value) if 0 < value <= 1_000_000 and value.is_integer() else None
    return price_of(visible_text[:2800])


def parse_detail(store: str, url: str, title: str, markup: str, visible_text: str,
                 buy_button_enabled: bool) -> Product:
    soup=BeautifulSoup(markup,'html.parser')
    schema=primary_product_schema(soup)
    h1=soup.find('h1')
    name=compact(h1.get_text(' ',strip=True)) if h1 else title
    if not name: name=compact(soup.title.get_text(' ',strip=True)) if soup.title else url
    # Primary specifications tend to be in first screen and product specs table.
    # IMPORTANT: revalidate per site; other product suggestions must not contaminate spec parsing.
    attrs=compact(visible_text[:9000])
    # Reorder storage and RAM clauses to prioritize likely near-top text.
    price=get_price_from_product(markup,visible_text)
    status,count,reason=stock_check(visible_text,markup,buy_button_enabled=buy_button_enabled,
                                    availability_hint=product_schema_availability(soup))
    cpu_match=re.search(r'(?:Intel\s+(?:Core|Pentium|Celeron|Processor|Xeon|N)[\w\s-]{1,25}|AMD\s+Ryzen\s*(?:AI\s*)?\d[\w\s-]{0,17})',attrs,re.I)
    cpu=compact(cpu_match.group(0)) if cpu_match else None
    brand=next((b for b in ['ASUS','ACER','LENOVO','DELL','HP','MSI','APPLE','GIGABYTE','HUAWEI','IPASON','LOGITECH','KINGSTON','SAMSUNG','SANDISK','WD'] if b.lower() in name.lower()),None)
    os_match=re.search(r'\bWindows\s+(?:10|11)\s+(?:Home|Pro|Education|Enterprise)\b',attrs,re.I)
    warranty_match=re.search(r'(?:warranty|รับประกัน)[^\d]{0,20}(\d{1,2})\s*(?:years?|ปี)|(\d{1,2})\s*(?:years?|ปี)[^\n]{0,20}(?:warranty|รับประกัน)',attrs,re.I)
    screen_match=re.search(r'(?<![\d.])(\d{2}(?:\.\d)?)\s*(?:"|″|inch(?:es)?\b|นิ้ว)',attrs,re.I)
    category_text=(urlparse(url).path+' '+name+' '+attrs[:1200]).casefold()
    product_identity=(urlparse(url).path+' '+name).casefold()
    screen_size=float(screen_match.group(1)) if screen_match else None
    if any(term in product_identity for term in ('mouse pad', 'mousepad', 'mouse mat', 'mousemat', 'แผ่นรองเมาส์')):
        category='Accessories'
    elif ('keyboard' in product_identity or 'คีย์บอร์ด' in product_identity) and ('mouse' in product_identity or 'เมาส์' in product_identity):
        category='Accessories'
    elif any(term in product_identity for term in ('mouse', 'เมาส์', 'เม้าส์')):
        category='Mouse'
    elif any(term in product_identity for term in ('ssd', 'solid state')):
        category='SSD'
    elif any(term in product_identity for term in ('sleeve','backpack','battery','adapter','charger','keyboard','mouse','กระเป๋า','แบตเตอรี่','อะแดปเตอร์')):
        category='Accessories'
    elif any(term in category_text for term in ('notebook','laptop','โน้ตบุ๊ก','โน๊ตบุ๊ค')) or (screen_size is not None and screen_size <= 18):
        category='Notebook'
    elif any(term in category_text for term in ('monitor','display','จอคอมพิวเตอร์')) or (screen_size is not None and screen_size > 19):
        category='Monitor'
    elif any(term in category_text for term in ('desktop','all-in-one','mini pc','คอมพิวเตอร์ตั้งโต๊ะ')):
        category='Desktop'
    else:
        category=None
    return Product(store,name[:260],url,price,ram_of(attrs),ssd_of(attrs),gpu_of(attrs),
                   cpu,brand,status,count,reason,SystemBangkokClock().now().astimezone(timezone.utc).isoformat(timespec='seconds'),
                   os_edition=compact(os_match.group(0)) if os_match else None,
                   warranty_years=int(next((v for v in warranty_match.groups() if v), 0)) if warranty_match else None,
                   screen_size_inches=screen_size,category=category,source_excerpt=attrs[:9000],
                   source_schema={key: schema[key] for key in ('name', 'sku', 'brand', 'offers') if key in schema} if schema else None)


async def collect_site(browser, store: str, base_url: str, args, errors: list[str]):
    # Independent context per site; no saved browser profile/cookies database.
    context=await browser.new_context(locale='th-TH',viewport={'width':1440,'height':980})
    links={}; api_rows={}; crawled_pages=0; page_url=base_url; seen_pages=set(); has_more=False
    try:
        page=await context.new_page()
        while page_url and crawled_pages<args.pages:
            if page_url in seen_pages: break
            seen_pages.add(page_url)
            try:
                api_payload_tasks=[]
                api_response_seen=asyncio.Event()
                if store == 'advice':
                    def capture_advice_search(response):
                        parsed=urlparse(response.url)
                        if (parsed.hostname in DOMAINS['advice'] and
                                parsed.path == '/_advice-api/api/v1.0.0/product/get'):
                            api_payload_tasks.append(asyncio.create_task(response.json()))
                            api_response_seen.set()
                    page.on('response',capture_advice_search)
                markup, resolved=await goto(page,page_url,args.delay)
            except Exception as exc:
                errors.append(f'{store}: listing {page_url}: {type(exc).__name__}: {exc}')
                break
            # Validate landing pages are still on intended domain (no captcha redirects etc.)
            if urlparse(resolved).hostname not in DOMAINS[store]:
                errors.append(f'{store}: redirect outside merchant; stopping')
                break
            crawled_pages+=1
            for u,t in extract_links(store,markup,resolved): links.setdefault(u,t)
            if store == 'advice':
                if not api_payload_tasks:
                    try:
                        await asyncio.wait_for(api_response_seen.wait(),timeout=4)
                    except TimeoutError:
                        pass
                payloads=await asyncio.gather(*api_payload_tasks,return_exceptions=True)
                for payload in payloads:
                    if isinstance(payload,dict):
                        for u,row in advice_api_product_rows(payload):
                            if not advice_api_row_matches(row,args):
                                continue
                            links.setdefault(u,row['product'])
                            api_rows[u]=row
                page.remove_listener('response',capture_advice_search)
            successor=next_page_link(store,markup,resolved)
            page_url=successor if successor not in seen_pages else None
            has_more=bool(page_url)
        # We only know completed listing when page end observed; AJAX lists may add products.
        if not links: errors.append(f'{store}: no product links found; selectors/site layout require inspection')
        # Search pages can include recommendations. Inspect the query's candidates first.
        tokens=re.findall(r'[a-z0-9]+', getattr(args, 'search_term', '').casefold())
        exact=getattr(args, 'exact_sku', '').casefold()
        all_links=sorted(links.items(), key=lambda item: (
            not (exact and exact in item[1].casefold()),
            -sum(token in item[1].casefold() for token in tokens)))
        truncated=len(all_links)>args.max_details or has_more
        products=[]
        for idx,(url,label) in enumerate(all_links[:args.max_details],start=1):
            try:
                markup,resolved=await goto(page,url,args.delay)
                if urlparse(resolved).hostname not in DOMAINS[store]:
                    errors.append(f'{store}: product redirected outside store: {url}')
                    continue
                visible=await visible_purchase_text(page)
                buy=await eligible_buy_button(page)
                p=parse_detail(store,resolved,label,markup,visible,buy)
                if store == 'advice' and url in api_rows:
                    p=enrich_advice_product(p,api_rows[url])
                products.append(p)
                logger.info(f'  [{store} {idx}/{min(len(all_links),args.max_details)}] '
                      f'{p.price_thb or "?"}฿ stock={p.stock_status} count={p.stock_remaining} '
                      f'RAM={p.ram_gb} SSD={p.ssd_gb} {p.name[:55]}')
            except Exception as exc:
                errors.append(f'{store}: detail {url}: {type(exc).__name__}: {exc}')
                # 401,403,429 stops the store on API site denial, no attempts to bypass.
                if any(x in str(exc) for x in ['HTTP 401','HTTP 403','HTTP 429']): break
        return products, {'store':store,'listing_pages':crawled_pages,
                          'discovered_product_links':len(all_links),
                          'opened_product_pages':len(products),
                          'partial_coverage':True,  # AJAX and search/category filtering not exhaustively verified
                          'bounded_by_limits':truncated}
    finally:
        await context.close()


def search_seeds(args):
    stores = getattr(args, 'stores', tuple(DOMAINS))
    seeds = []
    for store in stores:
        if store not in DOMAINS:
            raise ValueError(f'Unsupported retailer: {store}')
        if store == 'advice' and not args.search_term:
            seeds.extend([('advice', BASE['advice']), ('advice', BASE['advice_gaming'])])
        else:
            seeds.append((store, retailer_search_url(store, args)))
    return seeds


async def search_products(args, browser=None) -> dict:
    """Borrow a process browser or own a short-lived browser for standalone use."""
    if args.pages<1 or args.max_details<1 or args.evidence<1 or args.delay<0.6 or args.quantity<1:
        raise ValueError('Use pages>=1, max-details>=1, evidence>=1, delay>=0.6, quantity>=1')
    if browser is not None:
        return await _search_with_browser(args, browser)
    from playwright.async_api import async_playwright
    async with async_playwright() as pl:
        browser = await pl.chromium.launch(headless=not args.headful)
        try:
            return await _search_with_browser(args, browser)
        finally:
            await browser.close()


async def _search_with_browser(args, browser):
    errors=[]; coverage=[]; all_products=[]
    async def collect(store, url):
        try:
            return await asyncio.wait_for(collect_site(browser, store, url, args, errors),
                                          timeout=getattr(args, 'store_timeout', 60))
        except TimeoutError:
            errors.append(f'{store}: search timed out')
            return [], {'store': store, 'partial_coverage': True, 'timed_out': True}
        except Exception as exc:
            errors.append(f'{store}: {type(exc).__name__}: {exc}')
            return [], {'store': store, 'partial_coverage': True, 'failed': True}
    results=await asyncio.gather(*(collect(store, url) for store, url in search_seeds(args)))
    for products, cov in results:
        coverage.append(cov)
        all_products.extend(products)
    all_products=list({(p.store,p.url):p for p in all_products}.values())
    candidates=sorted((p for p in all_products if _spec_matches_dict(p,vars(args))),
                      key=lambda p:p.price_thb or float('inf'))
    in_stock=[p for p in candidates if p.stock_status == 'in_stock']
    try:
        await asyncio.wait_for(capture_evidence(browser,in_stock,args.evidence,args.delay,errors,args),
                               timeout=getattr(args, 'evidence_timeout', 40))
    except TimeoutError:
        errors.append('Screenshot recheck timed out; incomplete evidence remains unverified')
    return {'products': candidates, 'spec_candidates': candidates, 'coverage': coverage, 'errors': errors}


async def recheck_products(browser, products, args):
    """Revisit discovery URLs; historical stock, price and pixels are never evidence."""
    errors, current_products = [], []
    context = await browser.new_context(locale='th-TH', viewport={'width':1440,'height':980})
    try:
        page = await context.new_page()
        for cached in products:
            if len(current_products) >= args.evidence:
                break
            if not product_href(cached.store, cached.url):
                continue
            try:
                markup, resolved = await goto(page, cached.url, args.delay)
                if not product_href(cached.store, resolved):
                    continue
                soup = BeautifulSoup(markup, 'html.parser')
                heading = soup.find('h1')
                title = compact(heading.get_text(' ', strip=True)) if heading else primary_product_schema(soup).get('name', '')
                if not title:
                    continue
                visible = await visible_purchase_text(page)
                current = parse_detail(cached.store, resolved, title, markup, visible,
                                       await eligible_buy_button(page))
                if not _spec_matches_dict(current, vars(args)) or current.stock_status != 'in_stock':
                    continue
                picture = await page.screenshot(type='jpeg', quality=75, full_page=True,
                                                animations='disabled')
                current.evidence = 'data:image/jpeg;base64,' + base64.b64encode(picture).decode('ascii')
                current_products.append(current)
            except Exception as exc:
                errors.append(f'{cached.store}: cache recheck failed ({type(exc).__name__})')
    finally:
        await context.close()
    return {'products': current_products, 'errors': errors, 'coverage': [
        {'store': store, 'partial_coverage': True, 'discovery_cached': True, 'fresh_recheck': True}
        for store in sorted({p.store for p in products})]}


async def capture_evidence(browser, products: list[Product], count:int,
                           delay:float, errors:list[str], args):
    """Capture in memory; embed actual page pixels into the final report later."""
    context=await browser.new_context(locale='th-TH',viewport={'width':1440,'height':980},device_scale_factor=1)
    try:
        page=await context.new_page()
        captured=0
        for p in products:
            if captured>=count: break
            try:
                markup,resolved=await goto(page,p.url,delay)
                visible=await visible_purchase_text(page)
                current=parse_detail(p.store,resolved,p.name,markup,visible,await eligible_buy_button(page))
                # Recheck the observed facts; a screenshot never supplies a missing stock count.
                if not _spec_matches_dict(current,vars(args)) or current.stock_status != 'in_stock' or current.price_thb != p.price_thb or (
                    current.stock_remaining != p.stock_remaining
                ):
                    p.note='Price, specifications or inventory changed on recheck: not a verified match.'
                    p.stock_remaining=current.stock_remaining
                    p.stock_reason='Changed on screenshot recheck: '+current.stock_reason
                    p.stock_status='unknown'  # excluded from recommendations
                    errors.append(f'{p.store}: criteria/price/stock changed between scan and screenshot: {p.url}')
                    continue
                picture=await page.screenshot(type='jpeg',quality=75,full_page=True,animations='disabled')
                p.checked_at=current.checked_at
                p.stock_reason=current.stock_reason
                p.evidence='data:image/jpeg;base64,'+base64.b64encode(picture).decode('ascii')
                captured+=1
            except Exception as exc:
                p.stock_status='unknown'
                p.note=f'Screenshot failed: {type(exc).__name__}'
                errors.append(f'{p.store}: screenshot: {type(exc).__name__}: {exc}')
    finally:
        await context.close()


def demo_products() -> list[Product]:
    now=SystemBangkokClock().now().astimezone(timezone.utc).isoformat(timespec='seconds')
    return [Product('jib','DEMO Notebook A RTX 4050 16GB DDR5 512GB SSD','https://www.jib.co.th/',32990,16,512,'RTX 4050','Intel Core i5',None,'in_stock',2,'Illustrative fixture',now),
            Product('advice','DEMO Notebook B RTX 4050 16GB DDR5 512GB SSD','https://www.advice.co.th/',30990,16,512,'RTX 4050','Intel Core i5',None,'out_of_stock',0,'Illustrative fixture',now)]


def _spec_matches_dict(product: Product, params:dict) -> bool:
    """Keep possible web candidates when data is missing; reject only known conflicts."""
    from types import SimpleNamespace
    args=SimpleNamespace(**{
        'max_price':0, 'min_ram':0, 'min_ssd':0, 'gpu':'',
        'cpu':'', 'brand':'', 'keyword':'', **params})
    exact = getattr(args, 'exact_sku', '')
    if exact and not re.search(r'(?<![A-Z0-9])' + re.escape(exact.upper()) + r'(?![A-Z0-9])', product.name.upper()):
        return False
    if args.min_ram and product.ram_gb is not None and product.ram_gb < args.min_ram: return False
    if args.min_ssd and product.ssd_gb is not None and product.ssd_gb < args.min_ssd: return False
    combined=(product.name+' '+(product.cpu or '')+' '+(product.gpu or '')+' '+
              (getattr(product,'category',None) or '')).casefold()
    if args.gpu and product.gpu and compact(args.gpu).casefold().replace(' ','') not in product.gpu.casefold().replace(' ',''): return False
    if args.cpu and product.cpu and compact(args.cpu).casefold() not in combined: return False
    if args.brand and product.brand and args.brand.casefold() not in product.brand.casefold(): return False
    if args.keyword and not getattr(args,'exact_sku','') and args.keyword.casefold() not in combined: return False
    if getattr(args,'category','') and getattr(product,'category',None):
        category=args.category.casefold()
        aliases={
            'notebook':('notebook','laptop','โน้ตบุ๊ก','โน๊ตบุ๊ค'),
            'laptop':('notebook','laptop','โน้ตบุ๊ก','โน๊ตบุ๊ค'),
            'desktop':('desktop','all-in-one','mini pc','คอมพิวเตอร์ตั้งโต๊ะ'),
            'monitor':('monitor','display','จอคอมพิวเตอร์'),
        }
        if not any(term in combined for term in aliases.get(category,(category,))): return False
    if getattr(args,'os_edition','') and os_edition_status(args.os_edition,product.os_edition)=='mismatch': return False
    if getattr(args,'min_warranty',0) and product.warranty_years is not None and product.warranty_years<args.min_warranty: return False
    if getattr(args,'screen_size_inches',0) and product.screen_size_inches is not None and abs(product.screen_size_inches-args.screen_size_inches)>0.1: return False
    for key, value in getattr(args, 'extra_constraints', {}).items():
        if constraint_evidence(key, value, product.source_excerpt)[0] == 'mismatch': return False
    return True


def inventory_label(p:Product, quantity:int) -> str:
    if p.stock_status == 'out_of_stock': return 'หมดสินค้า'
    if p.stock_remaining is None: return 'ไม่ยืนยันจำนวนสต็อก'
    if p.stock_remaining < quantity: return f'ไม่พอ (ขาด {quantity-p.stock_remaining} เครื่อง)'
    if p.stock_status == 'in_stock': return f'เพียงพอ (+{p.stock_remaining-quantity} เครื่อง)'
    return 'ยังไม่ผ่านการยืนยัน'


def write_results(output:Path, params:dict, all_products:list[Product], matched:list[Product],
                  coverage:list[dict], errors:list[str], demo=False):
    """Generate exactly one portable HTML file with inlined screenshot evidence."""
    quantity=requested_quantity(params)
    verified=sorted((p for p in matched if p.evidence),key=lambda x:x.price_thb)
    winner=verified[0] if verified else None
    spec_candidates=[p for p in all_products if _spec_matches_dict(p,params)]
    inadequate=[p for p in spec_candidates if p.stock_remaining is not None and p.stock_remaining < quantity]
    unconfirmed=[p for p in spec_candidates if p.stock_remaining is None or p.stock_status != 'in_stock']
    created=SystemBangkokClock().now().astimezone(timezone.utc).isoformat(timespec='seconds')
    status='DEMO_NOT_REAL' if demo else 'PARTIAL_SCAN_NOT_GUARANTEED_GLOBAL_MINIMUM'
    esc=lambda x:html_lib.escape(str(x),quote=True)
    labels={'max_price':'ราคาไม่เกิน','min_ram':'RAM อย่างน้อย','min_ssd':'SSD อย่างน้อย',
            'gpu':'GPU','cpu':'CPU','brand':'ยี่ห้อ','keyword':'คีย์เวิร์ด',
            'quantity':'จำนวนที่ต้องการ (เครื่อง)','require_count':'บังคับตรวจจำนวนสต็อก (ค่าเริ่มต้นของระบบ)'}
    conditions=[]
    for key,label in labels.items():
        value=params.get(key)
        if not value: continue
        if key=='max_price': value=f'{value:,} บาท'
        elif key in ('min_ram','min_ssd'): value=f'{value} GB'
        elif key=='require_count': continue  # stock quantity is required even without this legacy flag
        conditions.append(f'<span class="chip">{esc(label)}: <strong>{esc(value)}</strong></span>')

    rows=[]
    for rank,p in enumerate(matched,start=1):
        href=esc(p.url)
        is_verified=bool(p.evidence)
        badge='<span class="pill good">มีภาพยืนยัน</span>' if is_verified else '<span class="pill muted">ไม่มีภาพยืนยัน</span>'
        proof=(f'<details><summary>เปิดภาพหน้าสินค้า</summary>'
               f'<img loading="lazy" class="proof" src="{p.evidence}" '
               f'alt="Screenshot ของหน้าสินค้า {esc(p.name)}"></details>' if is_verified else
               'ไม่ได้ถ่ายภาพ / ตรวจซ้ำไม่ผ่าน')
        stock=f'{p.stock_remaining} เครื่อง' if p.stock_remaining is not None else 'ไม่แสดงจำนวน'
        spec=f'RAM {p.ram_gb or "?"} GB · SSD {p.ssd_gb or "?"} GB · {esc(p.gpu or "GPU ไม่ระบุ")}'
        rows.append(f'''<tr><td class="rank">{rank}</td><td><strong>{esc(p.name)}</strong><br>
           <span class="sub">{spec}</span><br><a rel="noopener noreferrer" target="_blank" href="{href}">เปิดหน้าสินค้า ↗</a></td>
           <td>{esc(p.store.upper())}</td><td class="price">฿{p.price_thb:,}<br>
             <span class="sub">{quantity} เครื่อง: ฿{p.price_thb*quantity:,}</span></td>
           <td>ต้องการ {quantity} เครื่อง<br>หน้าเว็บแสดง {esc(stock)}<br>
             <span class="pill good">{esc(inventory_label(p,quantity))}</span><br>
             <span class="sub">{esc(p.stock_reason)}</span></td>
           <td>{badge}<div class="proof-cell">{proof}</div></td></tr>''')
    winner_box=(f'''<section class="winner"><p class="eyebrow">ราคาต่ำสุดในกลุ่มที่ตรวจสอบพร้อมภาพแล้ว</p>
        <div class="winner-price">฿{winner.price_thb:,} <small class="sub">ต่อเครื่อง</small></div><h2>{esc(winner.name)}</h2>
        <p><strong>ต้องการ {quantity} เครื่อง · ตรวจพบคงเหลือ {winner.stock_remaining} เครื่อง · จำนวนเพียงพอ</strong></p>
        <p>ราคารวม {quantity} เครื่อง: <strong>฿{winner.price_thb*quantity:,}</strong> (ยังไม่รวมค่าส่ง/ค่าบริการที่อาจมี)</p>
        <p>ร้าน: {esc(winner.store.upper())} · ตรวจสต็อกเวลา: {esc(winner.checked_at)}</p>
        <a rel="noopener noreferrer" target="_blank" href="{esc(winner.url)}">ดูหน้าสินค้า ↗</a></section>'''
        if winner else '<section class="empty"><strong>ยังไม่มีสินค้าที่ตรวจซ้ำและมีภาพยืนยันสำเร็จ</strong><p>ดูข้อจำกัดและรายการที่พบด้านล่าง</p></section>')
    table=''.join(rows) if rows else '<tr><td colspan="6">ไม่พบรุ่นที่ตรงสเปกและยืนยันจำนวนคงเหลือเพียงพอในขอบเขตการค้นหานี้ (ไม่ได้แปลว่าสินค้าหมดทุกเว็บ)</td></tr>'
    error_notes='<br>'.join(esc(x) for x in errors) if errors else 'ไม่พบข้อผิดพลาดที่บันทึกไว้'
    excluded=[]
    for p in sorted((p for p in spec_candidates if p not in matched),
                    key=lambda p:p.price_thb or float('inf'))[:30]:
        reason=inventory_label(p,quantity)
        if p.note: reason+=' · '+p.note
        excluded.append(f'<tr><td>{esc(p.store.upper())}</td><td><a href="{esc(p.url)}" target="_blank" rel="noopener noreferrer">{esc(p.name)}</a></td><td>{esc(p.stock_remaining) if p.stock_remaining is not None else "ไม่ระบุ"}</td><td>{esc(reason)}</td></tr>')
    excluded_table=''.join(excluded) if excluded else '<tr><td colspan="4">ไม่มีรายการถูกตัดออกจากเงื่อนไขสต็อกในข้อมูลที่ตรวจพบ</td></tr>' 
    html=f'''<!doctype html><html lang="th"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>JIB + Advice | Product Finder Report</title>
<style>
*{{box-sizing:border-box}} body{{margin:0;background:#f5f7fb;color:#172033;font:15px/1.65 system-ui,-apple-system,"Noto Sans Thai",Tahoma,sans-serif}}
main{{max-width:1280px;margin:0 auto;padding:36px 22px 70px}} h1{{font-size:32px;letter-spacing:-.6px;margin:6px 0 0}} h2{{margin:0 0 6px;font-size:20px}}
.muted,.sub{{color:#64748b;font-size:13px}} .top{{display:flex;justify-content:space-between;gap:16px;align-items:start;flex-wrap:wrap}}
.tag{{background:#dceafe;color:#1d4ed8;padding:6px 12px;border-radius:99px;font-size:12px;font-weight:700}} .eyebrow{{text-transform:uppercase;color:#64748b;font-size:12px;font-weight:700;letter-spacing:1px;margin:0}}
.card,.winner,.empty{{background:white;border:1px solid #e1e7f0;border-radius:16px;padding:23px;margin-top:20px;box-shadow:0 5px 18px #182c4b08}}
.warning{{background:#fffbeb;border-color:#fde68a;color:#854d0e}} .chip{{display:inline-block;background:#eff4fb;padding:6px 12px;margin:4px;border-radius:8px;font-size:13px}}
.winner{{background:linear-gradient(135deg,#ecfdf5,#fff);border-color:#86efac}} .winner-price{{font-size:39px;font-weight:800;color:#087f55;letter-spacing:-1.2px}}
.stats{{display:flex;gap:16px;flex-wrap:wrap;margin-top:20px}} .stat{{flex:1;min-width:180px;background:white;border:1px solid #e1e7f0;border-radius:12px;padding:14px 18px}}
.stat strong{{font-size:25px;display:block}} .scroll{{overflow-x:auto}}table{{width:100%;border-collapse:collapse;min-width:850px}}th,td{{padding:13px 10px;border-bottom:1px solid #e7edf6;vertical-align:top;text-align:left}}
th{{background:#f8fafc;color:#334155;font-size:13px}}.rank{{font-weight:800}}.price{{white-space:nowrap;font-weight:800;color:#166534;font-size:17px}}
.pill{{padding:4px 8px;border-radius:99px;font-size:11px;white-space:nowrap}}.pill.good{{background:#dcfce7;color:#166534}}.pill.muted{{background:#e2e8f0;color:#475569}}
.proof-cell{{margin-top:12px}}details summary{{cursor:pointer;color:#2563eb;text-decoration:underline}} .proof{{margin-top:12px;max-width:100%;border:1px solid #cbd5e1;border-radius:8px;display:block}}
a{{color:#2563eb}} pre{{font-size:12px;white-space:pre-wrap;overflow-wrap:anywhere;background:#f8fafc;border-radius:9px;padding:14px}}
@media print{{main{{padding:12px}}.card,.winner{{break-inside:avoid}} details{{display:block}}}} </style></head>
<body><main><header class="top"><div><p class="eyebrow">One-task / One-file report</p><h1>ค้นหาสินค้า JIB + Advice</h1>
<p class="muted">ตรวจเวลา UTC: {esc(created)} · สถานะ: {esc(status)}</p></div><span class="tag">HTML ไฟล์เดียว · ไม่ใช้ฐานข้อมูล</span></header>
<section class="card warning"><strong>ขอบเขตผลลัพธ์:</strong> คัดอันดับราคาเฉพาะสินค้าที่เปิดตรวจในรอบนี้และมีภาพยืนยันเท่านั้น
 ไม่รับรองว่าเป็นราคาต่ำสุดของทั้งสองเว็บไซต์ทั้งหมด ราคาและสต็อกอาจเปลี่ยนได้หลังตรวจ;
 จำนวนสินค้าในช่องกรอกซื้อไม่ใช่จำนวนสต็อกจริง; ต้องเห็นจำนวนสต็อกจริงอย่างน้อย {quantity} เครื่อง จึงจัดเป็นผ่าน
   หากหน้าเว็บแสดงเพียง "มีสินค้า" แต่ไม่มีจำนวน จะไม่นำมาจัดอันดับ ภาพหน้าสินค้าเป็นเพียงหลักฐานสิ่งที่เว็บแสดงตอนถ่าย และไม่ได้จองสต็อก</section>
<section class="card"><h2>เงื่อนไขการค้นหา</h2>{''.join(conditions) if conditions else 'ไม่ได้ระบุเงื่อนไขสเปก'}
</section><div class="stats"><div class="stat"><span class="sub">เปิดตรวจรายละเอียดสินค้า</span><strong>{len(all_products)}</strong></div>
<div class="stat"><span class="sub">ตรงสเปก + ยืนยันจำนวนเพียงพอ</span><strong>{len(matched)}</strong></div>
<div class="stat"><span class="sub">ต้องการต่อรุ่น</span><strong>{quantity} เครื่อง</strong></div>
<div class="stat"><span class="sub">มี Screenshot ตรวจซ้ำแล้ว</span><strong>{len(verified)}</strong></div></div>
{winner_box}
<section class="card"><h2>ผลที่ตรงสเปกและมีจำนวนเพียงพอ (เรียงราคาจากต่ำไปสูง)</h2>
    <p class="muted">ทุกรายการในตารางผ่านเงื่อนไขสต็อกที่แสดงตัวเลข ≥ {quantity} เครื่อง แต่รายการที่ไม่มีภาพยังไม่ได้รับการตรวจซ้ำพร้อมภาพ</p>
<div class="scroll"><table><thead><tr><th>#</th><th>รุ่น/สเปก</th><th>ร้าน</th><th>ราคา</th><th>สต็อก</th><th>หลักฐานจากหน้าเว็บ</th></tr></thead><tbody>{table}</tbody></table></div></section>
<section class="card"><h2>ไม่เข้าเกณฑ์สต็อก (ไม่เสนอให้ซื้อ)</h2>
<p class="muted">ตรงตามสเปก แต่จำนวนต่ำกว่า {quantity} เครื่อง หรือไม่พบข้อมูลยืนยันจำนวน · แสดงสูงสุด 30 รายการ</p>
<div class="scroll"><table><thead><tr><th>ร้าน</th><th>สินค้า</th><th>คงเหลือที่พบ</th><th>เหตุผลที่ไม่ผ่าน</th></tr></thead><tbody>{excluded_table}</tbody></table></div>
<p class="muted">รุ่นที่ตรงสเปกทั้งหมด: {len(spec_candidates)} · จำนวนไม่พอ: {len(inadequate)} · ไม่ยืนยันจำนวน/สถานะ: {len(unconfirmed)} (อาจซ้ำกัน)</p></section>
<section class="card"><h2>ขอบเขตการสแกน</h2><pre>{esc(json.dumps(coverage,ensure_ascii=False,indent=2))}</pre></section>
<section class="card"><h2>ข้อผิดพลาด / สิ่งที่ต้องตรวจเพิ่ม</h2><p>{error_notes}</p></section>
<p class="muted">รายงานนี้มีภาพ Screenshot ฝังภายในไฟล์ ไม่มีการโหลดภาพจากโฟลเดอร์ภายนอก · DEMO ไม่ใช่สินค้าหรือภาพถ่ายจริง</p>
</main></body></html>'''
    output.write_text(html,encoding='utf-8')
    return winner


async def run(args):
    if args.pages<1 or args.max_details<1 or args.evidence<1 or args.delay<0.6 or args.quantity<1:
        raise ValueError('Use pages>=1, max-details>=1, evidence>=1, delay>=0.6, quantity>=1')
    output=safe_out_path(args.out or 'report_'+SystemBangkokClock().now().strftime('%Y%m%d_%H%M%S')+'.html')
    print('Output:',output.resolve(),flush=True)
    errors=[]; coverage=[]
    if args.demo:
        all_products=demo_products()
    else:
        if args.exact_sku and not args.search_term:
            args.search_term = args.exact_sku
        result = await search_products(args)
        all_products = result['products']
        coverage = result['coverage']
        errors = result['errors']
    all_products=list({(p.store,p.url):p for p in all_products}.values())
    matched=sorted((p for p in all_products if matches(p,args)),key=lambda x:x.price_thb)
    # Winner MUST have an embedded screenshot; DEMO intentionally has no evidence.
    winner=write_results(output,vars(args),all_products,matched,coverage,errors,demo=args.demo)
    print(f'Scanned={len(all_products)} matched={len(matched)} screenshots={sum(bool(p.evidence) for p in matched)}')
    if winner: print(f'LOWEST VERIFIED IN SCANNED SUBSET: {winner.store} {winner.price_thb:,} THB | {winner.url}')
    else: print('NO SCREENSHOT-VERIFIED WINNER. Open the HTML report for details.')
    print(f'Only report: {output.resolve()} (screenshots embedded, NO extra files or database)')


if __name__=='__main__':
    asyncio.run(run(make_parser().parse_args()))
