# -*- coding: utf-8 -*-
"""进程内 TTL 缓存，带单飞（同一 key 并发只放一个请求去查）与抖动。

接口刻意保持简单，以后可替换为 Redis 实现。
"""
from __future__ import annotations

import random
import threading
import time
from typing import Any, Callable, Dict, Hashable, Optional, Tuple


class SkipCache(Exception):
    """loader 抛出它表示本次结果不可缓存（例如上游失败）。"""


class TTLCache:
    def __init__(self) -> None:
        self._data: Dict[Hashable, Tuple[Any, float, str]] = {}
        self._locks: Dict[Hashable, threading.Lock] = {}
        self._lock = threading.Lock()
        self.hits = 0
        self.misses = 0

    def _get(self, key: Hashable):
        item = self._data.get(key)
        if not item:
            return None
        value, expire_at, cached_at = item
        if time.time() >= expire_at:
            self._data.pop(key, None)
            return None
        return value, cached_at

    def set(self, key: Hashable, value: Any, ttl: float, jitter: float = 0.1) -> str:
        cached_at = time.strftime("%Y-%m-%dT%H:%M:%S")
        real_ttl = max(1.0, ttl * (1 + random.uniform(-jitter, jitter)))
        with self._lock:
            self._data[key] = (value, time.time() + real_ttl, cached_at)
        return cached_at

    def get_or_load(
        self,
        key: Hashable,
        loader: Callable[[], Any],
        ttl: float,
        empty_ttl: float,
        jitter: float = 0.1,
    ) -> Tuple[Any, Optional[str], bool]:
        """返回 (value, cached_at, hit)。空结果用更短的 TTL 防穿透。"""
        hit = self._get(key)
        if hit is not None:
            with self._lock:
                self.hits += 1
            return hit[0], hit[1], True

        with self._lock:
            self.misses += 1
            key_lock = self._locks.setdefault(key, threading.Lock())

        with key_lock:
            # 等锁期间可能已被别的请求填好
            hit = self._get(key)
            if hit is not None:
                return hit[0], hit[1], True
            try:
                value = loader()
            except SkipCache:
                raise
            cached_at = self.set(key, value, ttl if value else empty_ttl, jitter)
            return value, cached_at, False

    def stats(self) -> Dict[str, int]:
        with self._lock:
            return {"hits": self.hits, "misses": self.misses, "size": len(self._data)}


ticket_cache = TTLCache()
poi_cache = TTLCache()
