import copy
import os
import threading
import time


_CACHE = {}
_LOCK = threading.Lock()
MAX_CACHE_ENTRIES = max(1, int(os.environ.get("STOCK_CACHE_MAX_ENTRIES", "512")))


def _prune_expired_locked(now):
    expired_keys = [key for key, (expires_at, _) in _CACHE.items() if expires_at <= now]
    for key in expired_keys:
        _CACHE.pop(key, None)


def cache_get(key):
    now = time.time()
    with _LOCK:
        item = _CACHE.get(key)
        if not item:
            return None
        expires_at, value = item
        if expires_at <= now:
            _CACHE.pop(key, None)
            return None
        return copy.deepcopy(value)


def cache_set(key, value, ttl_seconds, max_entries=None):
    if ttl_seconds <= 0:
        return
    limit = MAX_CACHE_ENTRIES if max_entries is None else max(1, int(max_entries))
    now = time.time()
    with _LOCK:
        _prune_expired_locked(now)
        if key not in _CACHE and len(_CACHE) >= limit:
            oldest_key = min(_CACHE, key=lambda k: _CACHE[k][0])
            _CACHE.pop(oldest_key, None)
        _CACHE[key] = (now + ttl_seconds, copy.deepcopy(value))


def cache_clear_expired():
    now = time.time()
    with _LOCK:
        _prune_expired_locked(now)
