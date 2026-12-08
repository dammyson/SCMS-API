"""Redis access for short locks, rate-limit counters and caching.

When ``REDIS_URL`` is empty (dev/test) a small in-process substitute is used. It is NOT safe
across processes, which is why staging/prod must configure Redis.
"""

from __future__ import annotations

import threading
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from functools import lru_cache

from app.config import settings


class _MemoryRedis:
    def __init__(self):
        self._data: dict[str, tuple[str, float | None]] = {}
        self._lock = threading.Lock()

    def _alive(self, key):
        v = self._data.get(key)
        if v and v[1] is not None and v[1] < time.time():
            self._data.pop(key, None)
            return None
        return v

    def set(self, key, value, nx=False, ex=None):
        with self._lock:
            if nx and self._alive(key):
                return None
            self._data[key] = (str(value), time.time() + ex if ex else None)
            return True

    def get(self, key):
        with self._lock:
            v = self._alive(key)
            return v[0] if v else None

    def delete(self, key):
        with self._lock:
            self._data.pop(key, None)

    def incr(self, key):
        with self._lock:
            v = self._alive(key)
            n = int(v[0]) + 1 if v else 1
            self._data[key] = (str(n), v[1] if v else None)
            return n

    def expire(self, key, seconds):
        with self._lock:
            v = self._alive(key)
            if v:
                self._data[key] = (v[0], time.time() + seconds)

    def ping(self):
        return True

    def eval(self, script, numkeys, key, token):  # only used for safe unlock
        with self._lock:
            v = self._alive(key)
            if v and v[0] == token:
                self._data.pop(key, None)
                return 1
            return 0


@lru_cache
def get_redis():
    if not settings.redis_url:
        return _MemoryRedis()
    import redis

    return redis.Redis.from_url(settings.redis_url, decode_responses=True, socket_timeout=5)


_UNLOCK = "if redis.call('get', KEYS[1]) == ARGV[1] then return redis.call('del', KEYS[1]) else return 0 end"


@contextmanager
def short_lock(name: str, ttl_seconds: int = 60) -> Iterator[bool]:
    """Non-blocking lock. Yields True if acquired; the caller should skip work otherwise."""
    r = get_redis()
    token = uuid.uuid4().hex
    key = f"lock:{settings.env}:{name}"
    acquired = bool(r.set(key, token, nx=True, ex=ttl_seconds))
    try:
        yield acquired
    finally:
        if acquired:
            r.eval(_UNLOCK, 1, key, token)


def incr_window(name: str, window_seconds: int) -> int:
    r = get_redis()
    bucket = int(time.time() // window_seconds)
    key = f"rl:{settings.env}:{name}:{bucket}"
    n = r.incr(key)
    if n == 1:
        r.expire(key, window_seconds * 2)
    return int(n)


def peek_window(name: str, window_seconds: int) -> int:
    bucket = int(time.time() // window_seconds)
    v = get_redis().get(f"rl:{settings.env}:{name}:{bucket}")
    return int(v) if v else 0
