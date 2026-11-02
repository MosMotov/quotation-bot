import json

from app.services.retailer_cache import RetailerDiscoveryCache


def test_discovery_cache_expires_and_does_not_preserve_screenshots(tmp_path):
    now = [100.0]
    cache = RetailerDiscoveryCache(tmp_path, ttl_seconds=30, now=lambda: now[0])
    cache.put({'category': 'Mouse'}, {'products': [{'url': 'https://www.jib.co.th/p/1',
        'evidence': 'secret-old-image'}], 'errors': [], 'coverage': []})
    first = cache.get({'category': 'Mouse'})
    assert first['products'][0].get('evidence', '') == ''
    first['products'].clear()
    assert len(cache.get({'category': 'Mouse'})['products']) == 1
    now[0] = 130
    assert cache.get({'category': 'Mouse'}) is None


def test_cache_keys_preserve_requirements_and_recover_from_corruption(tmp_path):
    cache = RetailerDiscoveryCache(tmp_path)
    args = {'stores': ['jib'], 'quantity': 2, 'extra': {'dpi_min': 1000}}
    cache.put(args, {'products': [{'url': 'one'}], 'errors': []})
    assert cache.get({'extra': {'dpi_min': 1000}, 'quantity': 2, 'stores': ['jib']})
    assert cache.get({**args, 'quantity': 3}) is None
    assert cache.get({**args, 'stores': ['advice']}) is None
    next(tmp_path.glob('*.json')).write_text('{broken')
    assert cache.get(args) is None


def test_cache_does_not_hide_partial_failures_and_bounds_entries(tmp_path):
    cache = RetailerDiscoveryCache(tmp_path, max_entries=2)
    cache.put({'q': 'failed'}, {'products': [{'url': 'one'}], 'errors': ['timeout']})
    cache.put({'q': 'empty'}, {'products': [], 'errors': []})
    assert cache.get({'q': 'failed'}) is None
    assert cache.get({'q': 'empty'}) is None
    for i in range(4):
        cache.put({'q': i}, {'products': [{'url': str(i)}], 'errors': []})
    assert len(list(tmp_path.glob('*.json'))) == 2
    assert cache.get({'q': 3})['products'][0]['url'] == '3'


def test_cache_io_failure_is_a_miss(tmp_path):
    file = tmp_path / 'file'
    file.write_text('not a directory')
    cache = RetailerDiscoveryCache(file)
    cache.put({'q': 1}, {'products': [{'url': 'one'}], 'errors': []})
    assert cache.get({'q': 1}) is None
