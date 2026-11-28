import pytest
from app.domain.schemas import RequirementSet
from app.services.retailer_keyword_search import keyword, product_url, candidate_links


def test_keyword_includes_brand_and_model_without_extra_specs():
    req = RequirementSet(request_type='SPECIFICATION', brand='HP', quantity=2, budget=20000,
        extra_constraints={'model': 'LaserJet 4003dw', 'monthly_print_volume': 3000})
    assert keyword(req) == 'HP LaserJet 4003dw'
    assert req.quantity == 2 and req.extra_constraints['monthly_print_volume'] == 3000


@pytest.mark.parametrize('brand,model,expected', [
    ('Xiaomi', 'Pad 7 Pro', 'Xiaomi Pad 7 Pro'),
    ('Xiaomi', 'xiaomi  Pad 7 Pro', 'xiaomi Pad 7 Pro'),
    (None, 'Pad 7 Pro', 'Pad 7 Pro'),
    ('Xiaomi', None, ''),
])
def test_store_search_term(brand, model, expected):
    req = RequirementSet(request_type='SPECIFICATION', brand=brand, extra_constraints={'model':model} if model else {})
    assert keyword(req) == expected


def test_generation_number_alone_does_not_match_a_tablet():
    rows = [{'url':f'https://addin.co.th/product/{slug}/', 'title':title} for slug, title in (
        ('thinkpad-e14', 'ThinkPad E14 Gen 7'), ('cpu-intel', 'CPU Intel Core Ultra 7'),
        ('tablet', 'Pad 7 Pro 8/256GB'), ('pad-7', 'Xiaomi Pad 7'))]
    assert candidate_links('addin', rows, 'Pad 7 Pro') == [rows[2]]


@pytest.mark.parametrize('store,url', [
    ('jib', 'https://www.jib.co.th/web/product/readProduct/1234/logitech-m185'),
    ('advice', 'https://www.advice.co.th/product/mouse/wireless/logitech-m185'),
    ('banana', 'https://www.bnn.in.th/th/p/logitech-m185-123_ydlwer'),
    ('itcity', 'https://www.itcity.in.th/en/product/logitech-m185_PRD123'),
    ('addin', 'https://addin.co.th/product/logitech-m185/'),
])
def test_each_merchant_product_path_and_model_boundaries(store, url):
    assert product_url(store, url)
    assert not product_url(store, url.replace('https://', 'http://'))
    assert candidate_links(store, [{'url': url, 'title': 'Logitech M185'}], 'M185')
    assert not candidate_links(store, [{'url': url.replace('m185', 'm1850'), 'title': 'M1850'}], 'M185')
    assert not product_url(store, 'https://attacker.example/product/m185')


def test_listing_rank_prioritizes_requested_variant_over_wrong_color():
    from app.services.retailer_keyword_search import listing_rank
    rows = {'red': {'checks': [{'requirement': 'extra_constraints.color', 'status': 'mismatch'}]},
        'blue': {'checks': [{'requirement': 'extra_constraints.color', 'status': 'matched'},
            {'requirement': 'quantity', 'status': 'unverified'}]}}
    assert listing_rank({'id': 'blue'}, rows) < listing_rank({'id': 'red'}, rows)


def test_keyword_pipeline_reads_listing_then_detail_and_retains_retailer_provenance(tmp_path, monkeypatch):
    import asyncio
    from types import SimpleNamespace
    import app.services.retailer_keyword_search as merchant
    import app.services.google_product_search as capture_module
    from tests.unit.test_google_supplier_search import requirements, captured_page, analysis, config
    page = captured_page()
    calls = []
    async def discovery(browser, term, directory, *, model_term):
        assert term == 'Logitech M185' and model_term == 'M185'
        return {'results': [{**page, 'store': 'advice'}], 'query': term, 'search_provider': 'merchant_search',
            'search_url': '', 'artifact_dir': str(tmp_path), 'store_coverage': [{'store': 'advice', 'status': 'FOUND'}],
            'warnings': [], 'errors': []}
    async def capture(browser, req, **kwargs):
        calls.append('detail')
        return {**kwargs['discovery'], 'pages': [page]}
    def analyse(req, pages):
        calls.append('analyse')
        return {'1': analysis()}
    monkeypatch.setattr(merchant, 'discover', discovery)
    monkeypatch.setattr(capture_module, 'capture_pages', capture)
    runner = SimpleNamespace(run=lambda operation, **kwargs: asyncio.run(operation(None)))
    result = merchant.RetailerKeywordSearch(config=config(), browser_runner=runner,
        analyser=SimpleNamespace(analyse=analyse, model='test', reasoning_effort='medium'), use_cache=False).search(
            requirements().model_copy(update={'brand':'Logitech'}))
    assert calls == ['analyse', 'detail', 'analyse']
    assert result['status'] == 'FOUND' and result['discovery_source'] == 'retailer'
    assert result['offers'][0]['discovery_source'] == 'retailer'
    assert result['coverage']['stores'][0]['status'] == 'FOUND'


def test_rejected_merchant_candidates_continue_to_google(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from app.services.google_supplier_search import GoogleSupplierSearch
    from app.services.retailer_keyword_search import RetailerKeywordSearch
    from tests.unit.test_google_supplier_search import captured_page, analysis, config, requirements
    page = captured_page()
    calls = []
    def merchant_capture(self, req, query=None):
        return {'results': [page], 'pages': [page], 'search_provider': 'merchant_search',
            'store_coverage': [{'store': 'advice', 'status': 'FOUND'}]}
    def google_capture(self, req, query=None):
        calls.append('google')
        return {'results': [page], 'pages': [page], 'search_provider': 'serper'}
    def analyse(req, pages):
        return {'1': analysis(is_product=bool(calls))}
    monkeypatch.setattr(RetailerKeywordSearch, '_discover_and_capture', merchant_capture)
    monkeypatch.setattr(GoogleSupplierSearch, '_discover_and_capture', google_capture)
    result = RetailerKeywordSearch(config=config(), artifact_dir=tmp_path,
        analyser=SimpleNamespace(analyse=analyse, model='test', reasoning_effort='medium')).search(requirements())
    assert result['status'] == 'FOUND' and calls == ['google']
    assert result['search_provider'] == 'serper' and result['coverage']['stores'][0]['store'] == 'advice'
