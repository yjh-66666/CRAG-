# -*- coding: utf-8 -*-
"""统一的行程结果组装：/plan_trip 与 /chat_plan 共用，避免两套口径漂移。"""
from __future__ import annotations

from typing import Any, Dict, List, Optional


def _dump(item: Any) -> Any:
    return item.model_dump() if hasattr(item, "model_dump") else item


def assemble_plan(
    *,
    origin: str,
    destination: str,
    used_date: str,
    trains: List[Any],
    classic_train: Optional[Any],
    hotels: List[Any],
    foods: List[Any],
    attractions: List[Any],
    ticket_source: str,
    price_source: str,
    poi_source: str,
    ticket_note: str = "",
    captured_at: str = "",
    cache_cached_at: str = "",
    ticket_date: Optional[str] = None,
    top_trains: Optional[List[Any]] = None,
    depart_window: Optional[str] = None,
    window_relaxed: bool = False,
    llm_enabled: bool = True,
) -> Dict[str, Any]:
    tips = [
        "本系统支持多轮对话，后续可直接追问。",
        "酒店/美食/景点均来自高德地图实时检索，并附跳转链接。",
    ]
    if ticket_source == "snapshot":
        tips.append(ticket_note or "实时车次源不可用，当前展示离线快照。")
    elif ticket_source != "12306-mcp":
        tips.append("12306 数据源本次不可用，未返回任何车次（系统不生成伪造车次）。")
    elif not trains and ticket_note:
        tips.append(ticket_note)

    if poi_source != "amap-live":
        tips.append("高德 POI 本次不可用，未返回酒店/美食/景点（系统不拼接伪造地点）。")

    if window_relaxed:
        suffix = "该时段车次不足，已放宽到全天。"
        ticket_note = f"{ticket_note} {suffix}".strip() if ticket_note else suffix
        tips.append(suffix)

    return {
        "route_summary": f"{origin} -> {destination}（{used_date}）",
        "ticket_note": ticket_note,
        "ticket_captured_at": str(captured_at or "")[:10],
        "ticket_cached_at": cache_cached_at or None,
        "ticket_date": ticket_date,
        "top_trains": [_dump(t) for t in (top_trains or [])],
        "depart_window": depart_window,
        "window_relaxed": window_relaxed,
        "classic_train": _dump(classic_train) if classic_train else None,
        "all_trains": [_dump(t) for t in trains],
        "nearby_hotels": hotels,
        "nearby_foods": foods,
        "nearby_attractions": attractions,
        "analysis": {
            "strategy": "Agent图编排：意图->补槽位->票务->排序->POI->汇总",
            "train_count": len(trains),
            "data_sources": {
                "ticket": ticket_source,
                "price": price_source,
                "poi": poi_source,
                "llm": "deepseek" if llm_enabled else "unavailable",
            },
        },
        "tips": tips,
    }
