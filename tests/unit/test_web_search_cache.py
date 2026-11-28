from concurrent.futures import ThreadPoolExecutor
from threading import Event
import asyncio

import pytest

from app.services.web_search_cache import EvidenceCache


def test_cache_expires_and_returns_independent_values_with_bounded_entries():
    clock = [0]
    cache = EvidenceCache(ttl=120, limit=2, clock=lambda: clock[0])
    cache.store('a', {'checked_at': 'original', 'price': 100})
    cache.peek('a')['price'] = 999
    assert cache.peek('a')['price'] == 100
    cache.store('b', {})
    cache.store('c', {})
    assert cache.peek('a') is None
    clock[0] = 121
    assert cache.peek('c') is None


def test_identical_concurrent_requests_share_one_execution():
    cache, entered, release = EvidenceCache(), Event(), Event()
    calls = []
    def compute():
        calls.append(1)
        entered.set()
        assert release.wait(5)
        return {'pages': ['one']}
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(cache.get_or_compute, 'same', compute)
        assert entered.wait(5)
        second = pool.submit(cache.get_or_compute, 'same', compute)
        release.set()
        a, b = first.result(), second.result()
    assert calls == [1]
    assert a[0] == b[0] and not a[1] and b[1]


def test_failed_or_incomplete_results_do_not_poison_later_requests():
    cache = EvidenceCache()
    with pytest.raises(ValueError):
        cache.get_or_compute('page', lambda: (_ for _ in ()).throw(ValueError('failed')))
    assert cache.get_or_compute('page', lambda: {'ok': True}) == ({'ok': True}, False)
    cache.get_or_compute('partial', lambda: {}, cacheable=bool)
    assert cache.get_or_compute('partial', lambda: {'complete': True})[1] is False


def test_analysis_cache_key_changes_with_constraints_content_and_model():
    from app.parsers.codex_web_products import CodexWebProductAnalyser
    from tests.unit.test_google_supplier_search import captured_page, requirements
    analyser = CodexWebProductAnalyser()
    key = analyser.cache_key(requirements(), [captured_page()])
    assert analyser.cache_key(requirements().model_copy(update={'quantity': 3}), [captured_page()]) != key
    assert analyser.cache_key(requirements(), [captured_page(text='Changed stock')]) != key
    assert CodexWebProductAnalyser(model='different').cache_key(requirements(), [captured_page()]) != key


def test_page_keys_remove_tracking_but_keep_product_variants():
    from app.services.google_product_search import result_url
    assert result_url('https://shop.example/product?color=red&srsltid=random') == 'https://shop.example/product?color=red'
    assert result_url('https://shop.example/product?color=blue') != result_url('https://shop.example/product?color=red')


def test_cancelled_async_follower_preserves_shared_capture():
    async def exercise():
        cache, entered, release = EvidenceCache(), asyncio.Event(), asyncio.Event()
        calls = []
        async def capture():
            calls.append(1)
            entered.set()
            await release.wait()
            return {'checked_at': 'original'}
        owner = asyncio.create_task(cache.get_or_compute_async('page', capture))
        await entered.wait()
        follower = asyncio.create_task(cache.get_or_compute_async('page', capture))
        await asyncio.sleep(0)
        follower.cancel()
        with pytest.raises(asyncio.CancelledError):
            await follower
        release.set()
        assert await owner == ({'checked_at': 'original'}, False)
        assert await cache.get_or_compute_async('page', capture) == ({'checked_at': 'original'}, True)
        assert calls == [1]
    asyncio.run(exercise())


def test_parallel_page_capture_shares_html_and_preserves_evidence_timestamp(tmp_path, monkeypatch):
    from pathlib import Path
    from playwright.async_api import async_playwright
    import app.services.google_product_search as capture_module
    from tests.unit.test_google_supplier_search import requirements

    async def public(*args):
        return True
    monkeypatch.setattr(capture_module, 'public_destination', public)
    async def exercise():
        cache, visits = EvidenceCache(), []
        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=True)
            # Route only the controlled fixture URL, without external requests.
            original = browser.new_context
            async def new_context(**options):
                context = await original(**options)
                register = context.route
                async def route(pattern, guard):
                    async def intercept(actual):
                        visits.append(actual.request.url)
                        await actual.fulfill(status=200, content_type='text/html',
                            body='<title>Mouse M185</title><p>399 THB In stock</p>')
                    await register(pattern, intercept)
                context.route = route
                return context
            browser.new_context = new_context
            def discovery(page_id):
                return {'query': 'M185', 'search_url': 'https://google.com/search?q=M185',
                    'search_provider': 'fixture', 'results': [{'id': page_id,
                        'url': 'https://fixture.example/m185', 'title': 'M185', 'snippet': page_id}]}
            try:
                a, b = await asyncio.gather(*(capture_module.capture_pages(browser, requirements(),
                    artifact_dir=tmp_path, discovery=discovery(page_id), page_cache=cache) for page_id in ('1', '2')))
                first, second = a['pages'][0], b['pages'][0]
                assert len(visits) == 1
                assert first['id'] == '1' and second['id'] == '2'
                assert first['checked_at'] == second['checked_at']
                assert first['cache_hit'] != second['cache_hit']
                assert Path(first['capture_file']).read_text() == Path(second['capture_file']).read_text()
                assert Path(first['capture_file']).parent != Path(second['capture_file']).parent
            finally:
                await browser.close()
    asyncio.run(exercise())


def test_web_model_calls_are_bounded_across_concurrent_searches(monkeypatch):
    import json
    from pathlib import Path
    from threading import Lock
    from types import SimpleNamespace
    from app.parsers.codex_web_products import CodexWebProductAnalyser, PageAnalyses
    import app.parsers.model_usage as usage

    lock, entered, release = Lock(), Event(), Event()
    state = {'active': 0, 'peak': 0}
    def run(model, operation, command, **kwargs):
        with lock:
            state['active'] += 1
            state['peak'] = max(state['peak'], state['active'])
            if state['active'] == 2:
                entered.set()
        try:
            assert release.wait(5)
            Path(command[command.index('--output-last-message') + 1]).write_text(json.dumps({'pages': []}))
            return SimpleNamespace(returncode=0, stdout='')
        finally:
            with lock:
                state['active'] -= 1
    monkeypatch.setattr(usage, 'run_model_command', run)
    with ThreadPoolExecutor(max_workers=4) as pool:
        pending = [pool.submit(CodexWebProductAnalyser()._run, 'test', {}, PageAnalyses) for _ in range(4)]
        try:
            assert entered.wait(5)
        finally:
            release.set()
        for future in pending:
            assert future.result().pages == []
    assert state['peak'] == 2


def test_analysis_cache_remaps_page_ids_and_explicit_refresh_bypasses_it(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from app.parsers.codex_web_products import CodexWebProductAnalyser
    from app.services.google_supplier_search import GoogleSupplierSearch
    import app.services.web_search_cache as caches
    from tests.unit.test_google_supplier_search import requirements, captured_page, analysis, config

    monkeypatch.setattr(caches, 'PAGE_ANALYSIS_CACHE', EvidenceCache())
    calls = []
    def analyse(req, pages):
        calls.append([page['id'] for page in pages])
        return {page['id']: analysis(page_id=page['id']) for page in pages}
    analyser = SimpleNamespace(analyse=analyse, cache_key=CodexWebProductAnalyser().cache_key,
        model='test', reasoning_effort='high')
    def search(page_id, use_cache=True):
        page = captured_page(id=page_id)
        return GoogleSupplierSearch(config=config(), analyser=analyser, artifact_dir=tmp_path,
            capture=lambda req: {'results': [page], 'pages': [page]}, use_cache=use_cache).search(requirements())
    assert search('1')['status'] == 'FOUND'
    cached = search('8')
    assert cached['status'] == 'FOUND' and cached['timing']['batches'][0]['cache_hit']
    assert cached['search_results'][0]['id'] == '8' and calls == [['1']]
    assert search('8', False)['status'] == 'FOUND' and calls == [['1'], ['1']]
