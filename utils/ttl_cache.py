from __future__ import annotations

import time
from threading import Lock
from typing import Callable, Generic, Hashable, TypeVar

T = TypeVar("T")

# Every cache registers itself here so writes can invalidate all read caches at once.
_ALL_CACHES: list["TTLCache"] = []


def clear_all_caches() -> None:
    """Drop every cached read. Called after any successful write request."""
    for cache in _ALL_CACHES:
        cache.clear()


class TTLCache(Generic[T]):
    def __init__(self, ttl_seconds: float, maxsize: int = 512):
        self._ttl_seconds = float(ttl_seconds)
        self._maxsize = int(maxsize)
        self._lock = Lock()
        self._store: dict[Hashable, tuple[float, T]] = {}
        _ALL_CACHES.append(self)

    def clear(self) -> None:
        with self._lock:
            self._store.clear()

    def get(self, key: Hashable) -> T | None:
        now = time.monotonic()
        with self._lock:
            item = self._store.get(key)
            if not item:
                return None
            expires_at, value = item
            if expires_at <= now:
                self._store.pop(key, None)
                return None
            return value

    def set(self, key: Hashable, value: T) -> None:
        now = time.monotonic()
        with self._lock:
            if len(self._store) >= self._maxsize:
                # Drop expired first; if still full, drop one arbitrary item.
                expired = [k for k, (exp, _) in self._store.items() if exp <= now]
                for k in expired:
                    self._store.pop(k, None)
                if len(self._store) >= self._maxsize and self._store:
                    self._store.pop(next(iter(self._store)))
            self._store[key] = (now + self._ttl_seconds, value)

    def get_or_set(self, key: Hashable, factory: Callable[[], T]) -> T:
        cached = self.get(key)
        if cached is not None:
            return cached
        value = factory()
        self.set(key, value)
        return value

