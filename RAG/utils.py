from __future__ import annotations

import hashlib
import os
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Dict


def now_iso() -> str:
    return datetime.now().isoformat()


def new_request_id() -> str:
    return str(uuid.uuid4())


# ═══════════════════════════════════════════════════════
# file_sha256() — 文件哈希 (用于文档去重和断点续传)
# 分块读取(8KB), 避免大文件一次性加载内存
# 用作文档唯一标识(document_id)和重复检测
# ═══════════════════════════════════════════════════════
def file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(8192), b""):
            h.update(chunk)
    return h.hexdigest()


def current_user() -> str:
    try:
        return os.getlogin()
    except Exception:
        return os.environ.get("USER") or os.environ.get("USERNAME") or "system"


# ═══════════════════════════════════════════════════════
# ok() / fail() — 统一API响应格式 (面试点: 规范化的错误处理)
# 所有接口返回 {"success": bool, "data": ..., "error": {code, message}, "request_id": ...}
# request_id: 每条请求唯一标识, 方便日志追踪和问题排查
# ═══════════════════════════════════════════════════════
def ok(data: Dict[str, Any], request_id: str) -> Dict[str, Any]:
    return {"success": True, "data": data, "error": None, "request_id": request_id}


def fail(code: str, message: str, request_id: str) -> Dict[str, Any]:
    return {"success": False, "data": None, "error": {"code": code, "message": message}, "request_id": request_id}
