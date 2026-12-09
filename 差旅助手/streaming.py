# -*- coding: utf-8 -*-
"""SSE 流式的共享上下文与协议格式。

- DELTA_CB：每个请求独立的文本片段回调（放在上下文变量里，线程间通过 copy_context 传递）
- CANCEL：每个请求独立的取消事件，LLM 流式循环会检查它
- format_event：统一的事件编码，带递增 seq
"""
from __future__ import annotations

import contextvars
import json
import threading
from typing import Any, Callable, Dict, Optional

DELTA_CB: contextvars.ContextVar[Optional[Callable[[str], None]]] = contextvars.ContextVar(
    "delta_cb", default=None
)
CANCEL: contextvars.ContextVar[Optional[threading.Event]] = contextvars.ContextVar(
    "cancel_event", default=None
)


def _current_delta_cb() -> Optional[Callable[[str], None]]:
    return DELTA_CB.get()


def _stream_cancelled() -> bool:
    ev = CANCEL.get()
    return bool(ev and ev.is_set())


def format_event(seq: int, event: str, payload: Dict[str, Any]) -> str:
    body = json.dumps(payload, ensure_ascii=False)
    return f"id: {seq}\nevent: {event}\ndata: {body}\n\n"


HEARTBEAT = ": ping\n\n"
