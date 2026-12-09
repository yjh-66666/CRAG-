# -*- coding: utf-8 -*-
"""车次快照兜底：实时数据源不可用时，返回「同线路 + 同乘车日」的离线快照。

原则：
1. 快照只由 tools/capture_snapshot.py 从真实查询结果生成，不手写、不由模型生成；
2. 必须同时满足 出发站 / 到达站 / 乘车日 三项一致才返回，**不允许拿别的日期顶替**；
3. 返回结果带 captured_at，调用方必须把"抓取日期 + 乘车日"展示给用户。
"""
from __future__ import annotations

import json
import logging
import os
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Optional

logger = logging.getLogger(__name__)

SNAPSHOT_DIR = Path(os.getenv("SNAPSHOT_DIR") or (Path(__file__).resolve().parent / "snapshots"))
# 仓库自带的初始快照；运行时抓取的快照只落在 SNAPSHOT_DIR，不进版本库
SEED_DIR = Path(os.getenv("SNAPSHOT_SEED_DIR") or (Path(__file__).resolve().parent / "snapshots.seed"))


def ensure_seed() -> int:
    """运行时目录为空时，用初始快照填充；已有数据则不覆盖。返回复制数量。"""
    if not SEED_DIR.is_dir():
        return 0
    try:
        SNAPSHOT_DIR.mkdir(parents=True, exist_ok=True)
        if any(SNAPSHOT_DIR.glob("*.json")):
            return 0
        count = 0
        for p in SEED_DIR.glob("*.json"):
            try:
                (SNAPSHOT_DIR / p.name).write_bytes(p.read_bytes())
                count += 1
            except Exception:
                continue
        if count:
            logger.info("snapshot_seed_loaded count=%s dir=%s", count, SNAPSHOT_DIR)
        return count
    except Exception as exc:
        logger.warning("snapshot_seed_failed err=%s", exc)
        return 0


def _path(origin: str, destination: str, train_date: str) -> Path:
    return SNAPSHOT_DIR / f"{origin}_{destination}_{train_date}.json"


def load(origin: str, destination: str, train_date: Optional[str]) -> Optional[Dict[str, Any]]:
    """只在三项完全匹配时返回快照，否则 None。"""
    if not origin or not destination or not train_date:
        return None
    p = _path(origin, destination, train_date)
    if not p.exists():
        return None
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return None
    if (
        data.get("from_station") != origin
        or data.get("to_station") != destination
        or data.get("train_date") != train_date
    ):
        return None
    if not data.get("trains"):
        return None
    return data


def available_dates() -> set[str]:
    """当前快照覆盖的乘车日集合，用于上线检查。"""
    if not SNAPSHOT_DIR.is_dir():
        return set()
    out = set()
    for p in SNAPSHOT_DIR.glob("*.json"):
        parts = p.stem.rsplit("_", 1)
        if len(parts) == 2 and len(parts[1]) == 10:
            out.add(parts[1])
    return out


def warn_if_missing(train_date: Optional[str] = None) -> bool:
    """当天没有可用快照时打一条警告，供启动自检与上线检查使用。"""
    day = train_date or datetime.now().date().isoformat()
    if not SNAPSHOT_DIR.is_dir():
        logger.warning("snapshot_dir_missing dir=%s", SNAPSHOT_DIR)
        return False
    files = list(SNAPSHOT_DIR.glob(f"*_{day}.json"))
    if not files:
        logger.warning(
            "snapshot_missing date=%s dir=%s（当天无可用快照，数据源故障时只能提示不可用）",
            day, SNAPSHOT_DIR,
        )
        return False
    return True
