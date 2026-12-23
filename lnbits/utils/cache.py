from __future__ import annotations

from time import time
from typing import Any, NamedTuple


class Cached(NamedTuple):
    value: Any
    expiry: float
    created: float

    def older_than(self, seconds: float) -> bool:
        return time() - self.created > seconds


class Cache:
    """
    Small caching utility providing simple get/set interface (very much like redis)
    """

    def __init__(self) -> None:
        self._values: dict[Any, Cached] = {}

    def value(self, key: str) -> Cached | None:
        return self._values.get(key)

    def get(self, key: str, default=None) -> Any | None:
        cached = self._values.get(key)
        if cached is not None:
            if cached.expiry > time():
                return cached.value
            else:
                self._values.pop(key)
        return default

    def set(self, key: str, value: Any, expiry: float = 10):
        now = time()
        self._values[key] = Cached(value, now + expiry, now)

    def pop(self, key: str, default=None) -> Any | None:
        cached = self._values.pop(key, None)
        if cached and cached.expiry > time():
            return cached.value
        return default

    def pop_by_value(self, prefix: str, value: Any) -> None:
        keys = [
            key
            for key, entry in self._values.items()
            if key.startswith(prefix) and entry.value == value
        ]
        for key in keys:
            self._values.pop(key)

    async def save_result(self, coro, key: str, expiry: float = 10) -> Any:
        """
        If `key` exists, return its value, otherwise call coro and cache its result
        """
        missing = object()
        cached = self.get(key, default=missing)
        if cached is not missing:
            return cached
        else:
            value = await coro()
            self.set(key, value, expiry=expiry)
            return value

    async def invalidate_cache(self):
        ts = time()
        expired = [k for k, v in self._values.items() if v.expiry < ts]
        for k in expired:
            self._values.pop(k)


cache = Cache()
