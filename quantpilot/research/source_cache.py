"""Run-scoped source reuse with bounded freshness and shared in-flight requests."""
from collections import OrderedDict
from concurrent.futures import Future
from contextlib import contextmanager
from contextvars import ContextVar
from threading import Lock
from time import monotonic

from .context import atomic_json


_active = ContextVar('source_cache', default=None)


class SourceCache:
    def __init__(self, *, clock=monotonic, capacity=64):
        self.clock = clock
        self.capacity = capacity
        self.ready = OrderedDict()
        self.inflight = {}
        self.lock = Lock()
        self.stats = {}

    def get(self, category, key, ttl, fetch):
        key = (category,key)
        with self.lock:
            stats = self.stats.setdefault(category,dict(hits=0,attempts=0,joined=0,expired=0,failed=0))
            cached = self.ready.get(key)
            if cached and cached[0] > self.clock():
                stats['hits'] += 1
                self.ready.move_to_end(key)
                return cached[1]
            if cached:
                self.ready.pop(key)
                stats['expired'] += 1
            future = self.inflight.get(key)
            if future is None:
                future = self.inflight[key] = Future()
                stats['attempts'] += 1
                owner = True
            else:
                stats['joined'] += 1
                owner = False
        if not owner:
            return future.result()
        try:
            result = fetch()
            with self.lock:
                self.ready[key] = (self.clock()+ttl,result)
                self.ready.move_to_end(key)
                if len(self.ready)>self.capacity:
                    self.ready.popitem(last=False)
            future.set_result(result)
            return result
        except BaseException as exc:
            with self.lock:
                stats['failed'] += 1
            future.set_exception(exc)
            raise
        finally:
            with self.lock:
                self.inflight.pop(key,None)


@contextmanager
def source_cache_scope(directory=None):
    if directory is None and _active.get() is not None:
        yield
        return
    cache = SourceCache()
    token = _active.set(cache)
    try:
        yield
    finally:
        _active.reset(token)
        if directory is not None and cache.stats:
            atomic_json(directory/'source_cache.json',cache.stats)


def cached(category, key, ttl, fetch):
    cache = _active.get()
    return fetch() if cache is None else cache.get(category,key,ttl,fetch)
