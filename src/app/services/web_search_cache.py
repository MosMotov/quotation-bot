"""Bounded caches of public evidence; concurrent identical analyses share one execution."""
from collections import OrderedDict
from concurrent.futures import Future
from copy import deepcopy
from threading import Lock
from time import monotonic
import asyncio


class EvidenceCache:
    def __init__(self, *, ttl=120, limit=64, clock=monotonic):
        self.ttl, self.limit, self.clock = ttl, limit, clock
        self._values, self._inflight, self._lock = OrderedDict(), {}, Lock()

    def _lookup(self, key):
        entry = self._values.get(key)
        if entry and entry[0] > self.clock():
            self._values.move_to_end(key)
            return deepcopy(entry[1])
        self._values.pop(key, None)
        return None

    def peek(self, key):
        with self._lock:
            return self._lookup(key)

    def store(self, key, value):
        with self._lock:
            self._values[key] = (self.clock() + self.ttl, deepcopy(value))
            self._values.move_to_end(key)
            while len(self._values) > self.limit:
                self._values.popitem(last=False)

    def get_or_compute(self, key, compute, *, cacheable=lambda value: True):
        with self._lock:
            cached = self._lookup(key)
            if cached is not None:
                return cached, True
            owner = key not in self._inflight
            future = self._inflight.setdefault(key, Future())
        if not owner:
            return deepcopy(future.result()), True
        try:
            value = compute()
            if cacheable(value):
                self.store(key, value)
            future.set_result(deepcopy(value))
            return value, False
        except BaseException as exc:
            future.set_exception(exc)
            raise
        finally:
            with self._lock:
                self._inflight.pop(key, None)

    async def get_or_compute_async(self, key, compute, *, cacheable=lambda value: True):
        with self._lock:
            cached = self._lookup(key)
            if cached is not None:
                return cached, True
            owner = key not in self._inflight
            future = self._inflight.setdefault(key, Future())
        if not owner:
            return deepcopy(await asyncio.shield(asyncio.wrap_future(future))), True
        try:
            value = await compute()
            if cacheable(value):
                self.store(key, value)
            future.set_result(deepcopy(value))
            return value, False
        except BaseException as exc:
            future.set_exception(exc)
            raise
        finally:
            with self._lock:
                self._inflight.pop(key, None)


PUBLIC_PAGE_CACHE = EvidenceCache()
PAGE_ANALYSIS_CACHE = EvidenceCache(limit=128)
