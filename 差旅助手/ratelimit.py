# -*- coding: utf-8 -*-
"""进程内限流、并发闸门、每日 token 预算与上游串行化。

接口都做成小类，方便以后替换成 Redis 实现。
"""
from __future__ import annotations

import threading
import time
from collections import defaultdict, deque
from typing import Deque, Dict, Tuple


class SlidingWindowLimiter:
    """按 key 的滑动窗口计数。"""

    def __init__(self) -> None:
        self._hits: Dict[str, Deque[float]] = defaultdict(deque)
        self._lock = threading.Lock()

    def allow(self, key: str, limit: int, window_seconds: int) -> Tuple[bool, int]:
        now = time.time()
        with self._lock:
            q = self._hits[key]
            while q and now - q[0] >= window_seconds:
                q.popleft()
            if len(q) >= limit:
                retry = max(1, int(window_seconds - (now - q[0])) + 1)
                return False, retry
            q.append(now)
            return True, 0


class ConcurrencyLimiter:
    """同一 key 的最大并发数。"""

    def __init__(self) -> None:
        self._counts: Dict[str, int] = defaultdict(int)
        self._lock = threading.Lock()

    def acquire(self, key: str, limit: int) -> bool:
        with self._lock:
            if self._counts[key] >= limit:
                return False
            self._counts[key] += 1
            return True

    def release(self, key: str) -> None:
        with self._lock:
            if self._counts.get(key, 0) > 0:
                self._counts[key] -= 1


class DailyTokenBudget:
    """按输入/输出分别计费的每日预算。"""

    def __init__(self) -> None:
        self._used: Dict[str, float] = defaultdict(float)
        self._lock = threading.Lock()

    @staticmethod
    def _day() -> str:
        return time.strftime("%Y-%m-%d")

    def add(self, key: str, input_tokens: int, output_tokens: int,
            input_price_per_1k: float = 0.0, output_price_per_1k: float = 0.0) -> None:
        cost = (input_tokens / 1000.0) * input_price_per_1k + (output_tokens / 1000.0) * output_price_per_1k
        with self._lock:
            self._used[f"{self._day()}:{key}:cost"] += cost
            self._used[f"{self._day()}:{key}:tokens"] += input_tokens + output_tokens

    def used(self, key: str) -> Tuple[float, float]:
        day = self._day()
        with self._lock:
            return (
                self._used.get(f"{day}:{key}:cost", 0.0),
                self._used.get(f"{day}:{key}:tokens", 0.0),
            )


class UpstreamGate:
    """全站上游调用串行化：两次调用之间至少间隔 min_interval 秒。"""

    def __init__(self, min_interval: float = 1.0) -> None:
        self.min_interval = min_interval
        self._last = 0.0
        self._lock = threading.Lock()

    def wait(self) -> None:
        with self._lock:
            delta = time.time() - self._last
            if delta < self.min_interval:
                time.sleep(self.min_interval - delta)
            self._last = time.time()


# 全局实例（进程内）
minute_limiter = SlidingWindowLimiter()
hour_limiter = SlidingWindowLimiter()
stream_concurrency = ConcurrencyLimiter()
token_budget = DailyTokenBudget()
upstream_gate = UpstreamGate(1.0)
