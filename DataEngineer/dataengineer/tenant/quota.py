# -*- coding: utf-8 -*-
"""每日提问配额：每用户每天 10 次、全站每天 200 次，北京时间 0 点重置。"""
from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

from fastapi import HTTPException

from dataengineer.tenant import store as tenant_store

DAILY_LIMIT = 10
SITE_DAILY_LIMIT = 200
QUOTA_MESSAGE = "今日提问次数已用完（每天 10 次），请明天再试。"
SITE_LIMIT_MESSAGE = "今日全站提问次数已达上限（200 次），请明天再试。"


def today_bj() -> str:
    return datetime.now(ZoneInfo("Asia/Shanghai")).date().isoformat()


def consume_or_429(user_id: int) -> None:
    """在请求开始时占用一次额度；已满直接 429。调用方在失败时 refund。"""
    status = tenant_store.get_store().try_consume_daily(
        int(user_id), today_bj(), DAILY_LIMIT, SITE_DAILY_LIMIT
    )
    if status == "site_limit":
        raise HTTPException(status_code=429, detail=SITE_LIMIT_MESSAGE)
    if status != "ok":
        raise HTTPException(status_code=429, detail=QUOTA_MESSAGE)


def refund(user_id: int) -> None:
    try:
        tenant_store.get_store().refund_daily(int(user_id), today_bj())
    except Exception:  # noqa: BLE001 - 退还不能影响主流程
        pass


def remaining(user_id: int) -> int:
    used = tenant_store.get_store().get_daily_usage(int(user_id), today_bj())
    return max(0, DAILY_LIMIT - used)
