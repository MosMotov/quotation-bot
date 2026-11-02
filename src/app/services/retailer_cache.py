"""Short-lived discovery only; price, stock and screenshots require a fresh visit."""
import hashlib
import json
import logging
import os
import time
from pathlib import Path
from uuid import uuid4

logger = logging.getLogger(__name__)
ADAPTER_VERSION = 2


class RetailerDiscoveryCache:
    def __init__(self, directory, *, ttl_seconds=300, max_entries=100, now=time.time):
        self.directory = Path(directory)
        self.ttl_seconds = ttl_seconds
        self.max_entries = max_entries
        self.now = now

    def _path(self, params):
        key = json.dumps({'version': ADAPTER_VERSION, 'params': params},
                         sort_keys=True, separators=(',', ':'), ensure_ascii=True)
        return self.directory / (hashlib.sha256(key.encode()).hexdigest() + '.json')

    def get(self, params):
        if self.ttl_seconds <= 0:
            return None
        try:
            entry = json.loads(self._path(params).read_text(encoding='utf-8'))
            age = self.now() - entry['created_at']
            if not 0 <= age < self.ttl_seconds:
                return None
            result = entry['result']
            if not isinstance(result.get('products'), list) or result.get('errors'):
                return None
            return result
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            return None

    def put(self, params, result):
        if self.ttl_seconds <= 0 or not result.get('products') or result.get('errors'):
            return
        temporary = None
        try:
            self.directory.mkdir(parents=True, exist_ok=True)
            products = [{**product, 'evidence': ''} for product in result['products']]
            entry = {'created_at': self.now(), 'result': {
                'products': products, 'coverage': result.get('coverage', []), 'errors': []}}
            target = self._path(params)
            temporary = target.with_suffix('.' + uuid4().hex + '.tmp')
            temporary.write_text(json.dumps(entry, ensure_ascii=False), encoding='utf-8')
            os.replace(temporary, target)
            entries = sorted(self.directory.glob('*.json'), key=lambda p: p.stat().st_mtime_ns,
                             reverse=True)
            for path in entries[self.max_entries:]:
                path.unlink(missing_ok=True)
        except (OSError, ValueError, TypeError):
            logger.warning('Retailer cache write unavailable; continuing without cache')
        finally:
            if temporary is not None:
                try:
                    temporary.unlink(missing_ok=True)
                except OSError:
                    pass
