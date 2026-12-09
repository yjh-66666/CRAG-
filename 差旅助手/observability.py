# -*- coding: utf-8 -*-
"""可观测：JSON 日志、请求统计、上游连续失败告警。"""
from __future__ import annotations

import json
import logging
import os
import statistics
import threading
import time
from collections import deque
from datetime import datetime
from typing import Deque, Dict, List, Tuple

import httpx


class JsonFormatter(logging.Formatter):
    """一行一个 JSON；不记录用户输入全文。"""

    def format(self, record: logging.LogRecord) -> str:
        payload = {
            "ts": datetime.now().astimezone().isoformat(timespec="seconds"),
            "level": record.levelname,
            "logger": record.name,
            "msg": record.getMessage(),
            "request_id": getattr(record, "request_id", "-"),
        }
        for key in ("ip", "path", "elapsed_ms", "ok", "reason", "tokens", "cache_hit", "method", "status"):
            value = getattr(record, key, None)
            if value is not None:
                payload[key] = value
        if record.exc_info:
            payload["exc"] = self.formatException(record.exc_info)[:800]
        return json.dumps(payload, ensure_ascii=False)


class RequestMetrics:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._rows: Deque[Tuple[float, float, bool]] = deque(maxlen=10000)
        self.total = 0
        self.failures = 0
        self.rate_limited = 0
        self._day = time.strftime("%Y-%m-%d")

    def _roll(self) -> None:
        today = time.strftime("%Y-%m-%d")
        if today != self._day:
            self._day = today
            self._rows.clear()
            self.total = 0
            self.failures = 0
            self.rate_limited = 0

    def record(self, elapsed_ms: float, ok: bool) -> None:
        with self._lock:
            self._roll()
            self.total += 1
            if not ok:
                self.failures += 1
            self._rows.append((time.time(), elapsed_ms, ok))

    def record_rate_limited(self) -> None:
        with self._lock:
            self._roll()
            self.rate_limited += 1

    def stats(self) -> Dict[str, float]:
        with self._lock:
            self._roll()
            durations = sorted(r[1] for r in self._rows)
            n = len(durations)
            def pct(p: float) -> float:
                if not n:
                    return 0.0
                idx = min(n - 1, max(0, int(round((n - 1) * p))))
                return round(durations[idx], 2)
            return {
                "requests": self.total,
                "success_rate": round((self.total - self.failures) / self.total, 4) if self.total else 0.0,
                "p50_ms": pct(0.50),
                "p95_ms": pct(0.95),
                "rate_limited": self.rate_limited,
            }


class AlertManager:
    """按来源分别统计连续失败；同一来源 15 分钟内不重复告警，恢复后发一条。"""

    def __init__(self, webhook: str = "", threshold: int = 3, cooldown: float = 900.0) -> None:
        self.webhook = webhook or os.getenv("FEISHU_WEBHOOK_URL", "")
        self.threshold = threshold
        self.cooldown = cooldown
        self._lock = threading.Lock()
        self._state: Dict[str, Dict[str, float]] = {}
        self._logger = logging.getLogger("alert")

    def note(self, ok: bool, reason: str = "", source: str = "default") -> None:
        with self._lock:
            st = self._state.setdefault(source, {"fails": 0, "last": 0.0, "alerting": 0})
            if ok:
                if st["alerting"]:
                    st.update(alerting=0, fails=0)
                    self._send(f"{source} 上游已恢复", "recovery")
                else:
                    st["fails"] = 0
                return
            st["fails"] += 1
            if st["fails"] < self.threshold:
                return
            now = time.time()
            if st["alerting"] and now - st["last"] < self.cooldown:
                return
            st["alerting"] = 1
            st["last"] = now
            text = f"{source} 连续失败 {int(st['fails'])} 次：{reason or 'unknown'}"
        self._send(text, "alert")

    def _send(self, text: str, kind: str) -> None:
        if not self.webhook:
            self._logger.warning("alert_no_webhook kind=%s text=%s", kind, text)
            return
        payload = {"msg_type": "text", "content": {"text": f"[travel-agent] {text}"}}
        try:
            httpx.post(self.webhook, json=payload, timeout=5.0)
            self._logger.info("alert_sent kind=%s", kind)
        except Exception as exc:
            self._logger.warning("alert_send_failed err=%s", exc)


metrics = RequestMetrics()
alert = AlertManager()
