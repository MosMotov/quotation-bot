"""Merchant search boxes produce candidates; captured product pages remain the evidence."""
import asyncio
import json
import re
from time import monotonic
from app.clock import utc_now
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4
from playwright.async_api import Error as BrowserError

from app.services.public_web import public_destination, public_url
from app.services.google_supplier_search import GoogleSupplierSearch


STORES = {
    'advice': ('https://www.advice.co.th', '#PreventChromeAutocomplete', '.btn-search-header'),
    'jib': ('https://www.jib.co.th', '#productTitle', '#serch_btn'),
    'banana': ('https://www.bnn.in.th/th', 'input[type=search]:not([readonly]):visible', None),
    'itcity': ('https://www.itcity.in.th', 'input[type=search]:not([readonly]):visible', None),
    'addin': ('https://addin.co.th', 'input[name=s]:visible', 'button.ux-search-submit:visible'),
}


def keyword(requirements):
    model = ' '.join(str(requirements.exact_sku or requirements.extra_constraints.get('model') or '').split())
    brand = ' '.join((requirements.brand or '').split())
    if not model or not brand or re.search(r'(?<!\w)' + re.escape(brand) + r'(?!\w)', model, re.I):
        return model[:100]
    term = f'{brand} {model}'
    return term if len(term) <= 100 else model[:100]


def product_url(store, url):
    from app.services.jib_advice_product_finder import product_href
    parsed = urlsplit(url)
    if parsed.scheme != 'https' or parsed.hostname != urlsplit(STORES[store][0]).hostname:
        return False
    if store == 'banana':
        return bool(re.fullmatch(r'/th/p/(?:[a-z0-9-]+/)*[a-z0-9-]+_[a-z0-9]+/?', parsed.path))
    if store in {'advice', 'jib'}:
        return product_href(store, url)
    if store == 'addin':
        return (parsed.path.startswith('/product/') and len(parsed.path.strip('/').split('/')) >= 2
            or parsed.path.startswith('/shop/') and len(parsed.path.strip('/').split('/')) >= 4)
    return bool(re.match(r'^/(?:en/|th/)?product/[^/]+', parsed.path))


def candidate_links(store, anchors, term):
    # Model boundaries keep M185 separate from M1850 while tolerating punctuation.
    tokens = re.findall(r'[a-z0-9]+', term.casefold())
    numbered = [token for token in tokens if any(c.isdigit() for c in token)]
    # A bare generation number (e.g. 7 in Pad 7 Pro) also occurs in unrelated products.
    model_tokens = numbered if any(not token.isdigit() for token in numbered) else tokens
    found = {}
    for row in anchors:
        if not product_url(store, row['url']):
            continue
        text = (row.get('title', '') + ' ' + row['url']).casefold()
        if model_tokens and not all(re.search(r'(?<![a-z0-9])' + re.escape(token) + r'(?![a-z0-9])', text)
                                    for token in model_tokens):
            continue
        found.setdefault(row['url'].split('#')[0], row)
    return list(found.values())


def listing_rank(hit, analyses):
    checks = [row for row in analyses.get(hit['id'], {}).get('checks', [])
        if row['requirement'] not in {'quantity', 'stock_status', 'budget'}]
    return (sum(row['status'] == 'mismatch' for row in checks),
        sum(row['status'] == 'unverified' for row in checks))


async def discover(browser, term, artifact_dir, *, model_term=None, stores=STORES, per_store=6):
    run_dir = Path(artifact_dir).resolve() / uuid4().hex
    run_dir.mkdir(parents=True, exist_ok=True)
    slots = asyncio.Semaphore(2)
    results, coverage, warnings = [], [], []
    destinations = {}

    async def search(store):
        async with slots:
            context = await browser.new_context(locale='th-TH', viewport={'width': 1440, 'height': 980})
            async def route(request):
                url = request.request.url
                origin = urlsplit(url).netloc
                if request.request.resource_type in {'image', 'media', 'font'} or not public_url(url):
                    await request.abort()
                else:
                    if origin not in destinations:
                        destinations[origin] = asyncio.create_task(public_destination(url))
                    if await asyncio.shield(destinations[origin]):
                        await request.continue_()
                    else:
                        await request.abort()
            await context.route('**/*', route)
            page = await context.new_page()
            status, count = 'FAILED', 0
            try:
                async with asyncio.timeout(70):
                    home, selector, submit = STORES[store]
                    response = await page.goto(home, wait_until='domcontentloaded', timeout=30000)
                    if response and response.status >= 400:
                        raise ValueError(f'HTTP {response.status}')
                    await page.wait_for_timeout(3000)
                    field = page.locator(selector).first
                    if store == 'itcity':
                        await page.wait_for_function('window.$nuxt && window.$nuxt._isMounted', timeout=20000)
                        await field.evaluate('(input) => input.click()', timeout=10000)
                        field = page.locator('#search:visible').first
                    await field.fill(term, timeout=15000)
                    if store == 'addin':
                        await field.evaluate('(input) => HTMLFormElement.prototype.submit.call(input.form)')
                    elif store == 'itcity':
                        await field.press('Enter', no_wait_after=True, timeout=8000)
                    elif submit:
                        await page.locator(submit).first.evaluate('(button) => button.click()', timeout=8000)
                    else:
                        await field.press('Enter', no_wait_after=True, timeout=8000)
                    try:
                        await page.wait_for_url(lambda url: str(url).rstrip('/') != home.rstrip('/'), timeout=15000)
                    except Exception:
                        pass  # Some merchant searches update the list without changing the URL.
                    await page.wait_for_load_state('domcontentloaded', timeout=15000)
                    await page.wait_for_timeout(2500)
                    rows = []
                    if store == 'addin' and product_url(store, page.url):
                        rows = candidate_links(store, [{'url': page.url, 'title': await page.locator('h1').first.inner_text(),
                            'snippet': (await page.locator('body').inner_text())[:2000]}], model_term or term)
                    for _ in range(6):
                        if rows:
                            break
                        try:
                            anchors = await page.locator('a[href]').evaluate_all('''els => els.map(e => ({
                                url:e.href, title:(e.innerText || e.getAttribute('title') || e.querySelector('img')?.alt || '').trim(),
                                snippet:(e.closest('article,li,.product,.product-item,.product-card')?.innerText || e.innerText || '').slice(0,2000)
                            }))''')
                        except BrowserError as exc:
                            if 'context was destroyed' not in str(exc):
                                raise
                            await page.wait_for_load_state('domcontentloaded', timeout=15000)
                            continue
                        rows = candidate_links(store, anchors, model_term or term)
                        if rows:
                            break
                        await page.wait_for_timeout(1500)
                    (run_dir / f'{store}.html').write_text(await page.content(), encoding='utf-8')
                    count = len(rows)
                    status = 'FOUND' if rows else 'EMPTY'
                    for row in rows[:per_store]:
                        results.append({**row, 'store': store, 'title': row['title'] or term})
            except Exception as exc:
                warnings.append(f'{store}: {type(exc).__name__}: {str(exc)[:600]}')
            finally:
                try:
                    (run_dir / f'{store}-final.html').write_text(await page.content(), encoding='utf-8')
                except Exception:
                    pass
                coverage.append({'store': store, 'keyword': term, 'status': status, 'candidates': count,
                    'search_url': page.url, 'partial': True, 'candidate_limit': per_store})
                await context.close()
    await asyncio.gather(*(search(store) for store in stores))
    results.sort(key=lambda row: list(STORES).index(row['store']))
    for index, row in enumerate(results, 1):
        row.update(id=str(index), checked_at=utc_now().isoformat())
    value = {'query': term, 'search_url': '', 'search_provider': 'merchant_search', 'results': results,
        'store_coverage': coverage, 'warnings': warnings, 'errors': [], 'artifact_dir': str(run_dir)}
    (run_dir / 'discovery.json').write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding='utf-8')
    return value


class RetailerKeywordSearch(GoogleSupplierSearch):
    def _discover_and_capture(self, requirements, query=None):
        term = keyword(requirements)
        if (not term or query and ('specifications datasheet' in query or '-site:' in query)
                or requirements.exact_sku and query and (f'"{requirements.exact_sku}"' in query
                    or requirements.exact_sku not in query)):
            return super()._discover_and_capture(requirements, query)
        from app.services.google_product_search import capture_pages
        from app.services.web_search_cache import PUBLIC_PAGE_CACHE
        started = monotonic()
        model_term = str(requirements.exact_sku or requirements.extra_constraints['model'])
        discovery = self.browser_runner.run(lambda browser: discover(browser, term, self.artifact_dir, model_term=model_term), timeout=225)
        discovery_seconds = monotonic() - started
        if not discovery['results']:
            fallback = super()._discover_and_capture(requirements, query)
            fallback['store_coverage'] = discovery['store_coverage']
            fallback.setdefault('warnings', []).extend(discovery['warnings'])
            return fallback
        # Analyse listing cards before opening shortlisted detail pages.
        cards = [{**hit, 'text': hit['title'] + '\n' + hit.get('snippet', ''),
            'structured_data': [], 'status': 'captured'} for hit in discovery['results']]
        selected, listing_analyses = [], {}
        for offset in range(0, len(cards), 4):
            batch = cards[offset:offset + 4]
            try:
                analyses = self.analyser.analyse(requirements, batch)
                listing_analyses.update(analyses)
                selected.extend(page['id'] for page in batch if page['id'] not in analyses
                    or analyses[page['id']].get('is_product'))
            except (ValueError, OSError) as exc:
                discovery['warnings'].append(f'Listing analysis incomplete: {str(exc)[:160]}')
                selected.extend(page['id'] for page in batch)
        shortlisted, counts = [], {}
        for hit in sorted(discovery['results'], key=lambda hit: listing_rank(hit, listing_analyses)):
            if hit['id'] in selected and counts.get(hit['store'], 0) < 2:
                shortlisted.append(hit)
                counts[hit['store']] = counts.get(hit['store'], 0) + 1
        discovery['results'] = shortlisted
        (Path(discovery['artifact_dir']) / 'listing-analysis.json').write_text(json.dumps(
            {'analyses': listing_analyses, 'selected': selected, 'shortlist': shortlisted},
            ensure_ascii=False, indent=2), encoding='utf-8')
        if not shortlisted:
            fallback = super()._discover_and_capture(requirements, query)
            fallback['store_coverage'] = discovery['store_coverage']
            fallback.setdefault('warnings', []).extend(discovery['warnings'])
            return fallback
        analysis_seconds = monotonic() - started - discovery_seconds
        capture_started = monotonic()
        captured = self.browser_runner.run(lambda browser: capture_pages(browser, requirements,
            discovery=discovery, max_results=len(shortlisted), timeout_seconds=self.timeout_seconds,
            artifact_dir=self.artifact_dir, page_cache=PUBLIC_PAGE_CACHE if self.use_cache else None),
            timeout=self.timeout_seconds + 5)
        captured['store_coverage'] = discovery['store_coverage']
        captured['phase_timing'] = {'discovery_seconds': round(discovery_seconds, 3),
            'listing_analysis_seconds': round(analysis_seconds, 3),
            'capture_seconds': round(monotonic() - capture_started, 3)}
        captured['warnings'].append('Merchant search covers bounded first-page candidates; other pages and variants may remain')
        return captured

    def _search_once(self, requirements, *, query=None, listing_pages=None):
        started = monotonic()
        result = super()._search_once(requirements, query=query, listing_pages=listing_pages)
        if result.get('search_provider') == 'merchant_search':
            if not result.get('offers'):
                fallback = GoogleSupplierSearch(capture=lambda _: GoogleSupplierSearch._discover_and_capture(
                    self, requirements, query), analyser=self.analyser, browser_runner=self.browser_runner,
                    artifact_dir=self.artifact_dir, use_cache=self.use_cache, metrics=self.metrics,
                    analysis_workers=self.analysis_workers)._search_once(requirements, query=query, listing_pages=listing_pages)
                fallback.setdefault('coverage', {})['stores'] = result.get('coverage', {}).get('stores', [])
                fallback['coverage']['partial'] = bool(fallback['coverage'].get('partial') or result.get('coverage', {}).get('partial'))
                fallback.setdefault('timing', {})['seconds'] = round(monotonic() - started, 3)
                fallback['warnings'] = list(dict.fromkeys([*result.get('warnings', []), *fallback.get('warnings', []),
                    'Merchant candidates did not pass verification; continued with Google discovery']))
                return fallback
            result['discovery_source'] = 'retailer'
            for offer in result.get('offers', []):
                offer['discovery_source'] = 'retailer'
            if result.get('artifact_dir'):
                (Path(result['artifact_dir']) / 'result.json').write_text(json.dumps(result,
                    ensure_ascii=False, indent=2), encoding='utf-8')
        return result
