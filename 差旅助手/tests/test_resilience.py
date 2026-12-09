# -*- coding: utf-8 -*-
"""模块 2：降级与快照的单元测试。"""
from __future__ import annotations

import json
import logging
import sys
from pathlib import Path

import httpx
import pytest

PROJECT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT))

import snapshot as snapshot_mod  # noqa: E402
from skills import Mcp12306HttpClient, TicketSkill, TripQuery  # noqa: E402


# ── 快照匹配：必须三项一致 ────────────────────────────────
def _write_snapshot(tmp_path, origin, dest, date, trains=1):
    payload = {
        "from_station": origin,
        "to_station": dest,
        "train_date": date,
        "captured_at": "2026-12-05T16:00:00+08:00",
        "source": "12306-mcp",
        "trains": [
            {
                "train_code": "G1",
                "from_station": origin,
                "to_station": dest,
                "start_time": "08:00",
                "arrive_time": "12:00",
                "duration": "04:00",
                "price": "100.0",
            }
        ][:trains],
    }
    p = tmp_path / f"{origin}_{dest}_{date}.json"
    p.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return p


def test_snapshot_exact_match(tmp_path, monkeypatch):
    monkeypatch.setattr(snapshot_mod, "SNAPSHOT_DIR", tmp_path)
    _write_snapshot(tmp_path, "上海", "杭州", "2026-12-06")
    assert snapshot_mod.load("上海", "杭州", "2026-12-06") is not None


def test_snapshot_rejects_other_date(tmp_path, monkeypatch):
    monkeypatch.setattr(snapshot_mod, "SNAPSHOT_DIR", tmp_path)
    _write_snapshot(tmp_path, "上海", "杭州", "2026-12-06")
    assert snapshot_mod.load("上海", "杭州", "2026-12-07") is None


def test_snapshot_rejects_other_route(tmp_path, monkeypatch):
    monkeypatch.setattr(snapshot_mod, "SNAPSHOT_DIR", tmp_path)
    _write_snapshot(tmp_path, "上海", "杭州", "2026-12-06")
    assert snapshot_mod.load("南京", "长沙", "2026-12-06") is None


# ── 降级：MCP 不可用时返回快照，且来源标记正确 ────────────
def test_ticket_falls_back_to_snapshot(tmp_path, monkeypatch):
    monkeypatch.setattr(snapshot_mod, "SNAPSHOT_DIR", tmp_path)
    _write_snapshot(tmp_path, "上海", "杭州", "2026-12-06")

    dead = Mcp12306HttpClient(base_url="http://127.0.0.1:9/mcp")
    skill = TicketSkill(dead)
    trains = skill.search(TripQuery(origin="上海", destination="杭州", depart_date="2026-12-06"))

    assert skill.last_source == "snapshot"
    assert len(trains) == 1
    assert skill.last_snapshot["captured_at"] == "2026-12-05T16:00:00+08:00"
    assert "快照" in skill.last_note


def test_ticket_no_snapshot_when_date_mismatch(tmp_path, monkeypatch):
    monkeypatch.setattr(snapshot_mod, "SNAPSHOT_DIR", tmp_path)
    _write_snapshot(tmp_path, "上海", "杭州", "2026-12-06")

    dead = Mcp12306HttpClient(base_url="http://127.0.0.1:9/mcp")
    skill = TicketSkill(dead)
    trains = skill.search(TripQuery(origin="上海", destination="杭州", depart_date="2026-12-07"))

    assert trains == []
    assert skill.last_source == "unavailable"
    assert skill.last_snapshot is None
    assert "数据源暂不可用" in skill.last_note


class _EmptyClient:
    """模拟"数据源正常、该日期确实没有车次"。"""

    def query_tickets(self, from_station, to_station, date=None):
        return {"success": True, "count": 0, "trains": []}


def test_ticket_legit_empty_is_not_reported_as_outage(tmp_path, monkeypatch):
    monkeypatch.setattr(snapshot_mod, "SNAPSHOT_DIR", tmp_path)  # 隔离真实快照目录
    skill = TicketSkill(_EmptyClient())
    trains = skill.search(TripQuery(origin="上海", destination="杭州", depart_date="2026-12-08"))
    assert trains == []
    assert skill.last_source == "unavailable"
    assert "暂无可售车次" in skill.last_note
    assert "数据源暂不可用" not in skill.last_note


# ── SSE 解析：必须取 id 匹配的那条 ────────────────────────
def _resp(body: str) -> httpx.Response:
    return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=body.encode())


def test_decode_body_picks_matching_id():
    body = (
        'event: message\ndata: {"jsonrpc":"2.0","method":"notifications/progress","params":{}}\n\n'
        'event: message\ndata: {"jsonrpc":"2.0","id":7,"result":{"ok":true}}\n\n'
    )
    data = Mcp12306HttpClient._decode_body(_resp(body), 7)
    assert data.get("id") == 7
    assert data["result"]["ok"] is True


def test_decode_body_ignores_other_ids():
    body = (
        'event: message\ndata: {"jsonrpc":"2.0","id":1,"result":{"wrong":true}}\n\n'
        'event: message\ndata: {"jsonrpc":"2.0","id":7,"result":{"right":true}}\n\n'
    )
    data = Mcp12306HttpClient._decode_body(_resp(body), 7)
    assert data["result"]["right"] is True


# ── 快照覆盖与告警 ────────────────────────────────────────
def test_available_dates_lists_snapshot_days(tmp_path, monkeypatch):
    monkeypatch.setattr(snapshot_mod, "SNAPSHOT_DIR", tmp_path)
    _write_snapshot(tmp_path, "上海", "杭州", "2026-12-06")
    _write_snapshot(tmp_path, "上海", "杭州", "2026-12-07")
    assert snapshot_mod.available_dates() == {"2026-12-06", "2026-12-07"}


def test_warn_if_missing_logs_when_absent(tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(snapshot_mod, "SNAPSHOT_DIR", tmp_path)
    _write_snapshot(tmp_path, "上海", "杭州", "2026-12-06")
    with caplog.at_level(logging.WARNING):
        assert snapshot_mod.warn_if_missing("2026-12-09") is False
    assert "snapshot_missing" in caplog.text


# ── 初始快照回填 ──────────────────────────────────────────
def test_ensure_seed_copies_only_when_runtime_empty(tmp_path, monkeypatch):
    seed = tmp_path / "seed"; runtime = tmp_path / "runtime"
    seed.mkdir(); runtime.mkdir()
    _write_snapshot(seed, "上海", "杭州", "2026-12-05")
    monkeypatch.setattr(snapshot_mod, "SEED_DIR", seed)
    monkeypatch.setattr(snapshot_mod, "SNAPSHOT_DIR", runtime)

    assert snapshot_mod.ensure_seed() == 1
    assert (runtime / "上海_杭州_2026-12-05.json").exists()

    # 已有运行数据时不再覆盖
    _write_snapshot(runtime, "上海", "杭州", "2026-12-09")
    assert snapshot_mod.ensure_seed() == 0
