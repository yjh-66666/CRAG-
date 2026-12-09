# -*- coding: utf-8 -*-
"""车次排序：去截断、站名过滤、同车次去重、时段、归一化加权、无票靠后。"""
from __future__ import annotations

import glob
import json
import sys
from pathlib import Path

import pytest

PROJECT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT))

from skills import AnalyzeSkill, Mcp12306HttpClient, TrainItem  # noqa: E402


def _train(code, start, dur="04:00", price="100.0", second="有", first="无", no_seat="无",
           frm="上海虹桥", to="杭州东"):
    return TrainItem(
        train_code=code, from_station=frm, to_station=to,
        start_time=start, arrive_time="12:00", duration=dur,
        price=price, second_class=second, first_class=first, no_seat=no_seat,
    )


def _detail_map(ordered, details):
    return {id(t): details[id(t)] for t in ordered}


def _raw_with_trains(n: int):
    trains = [
        {"train_no": f"G{i}", "from_station": "上海虹桥", "to_station": "杭州东",
         "start_time": "06:00", "arrive_time": "07:00", "duration": "01:00",
         "seats": {"second_class": "有", "first_class": "无", "no_seat": "无"}}
        for i in range(n)
    ]
    payload = {"success": True, "count": n, "trains": trains}
    return {"result": {"content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False)}]}}


def test_parse_keeps_all_rows():
    from skills import TicketSkill

    client = Mcp12306HttpClient(base_url="http://127.0.0.1:9/mcp")
    rows = TicketSkill(client)._parse_ticket_response(_raw_with_trains(352))
    assert len(rows) == 352


# ── A：同车次多行，分项不能互相覆盖 ─────────────────────
def test_same_train_rows_have_independent_details():
    analyze = AnalyzeSkill()
    fast_row = _train("G7303", "08:00", dur="01:00")
    slow_row = _train("G7303", "16:00", dur="03:00")
    ordered, _, details = analyze.rank([fast_row, slow_row], "fast")

    assert len(ordered) == 1  # 去重后只剩一行
    kept = ordered[0]
    assert kept.start_time == "08:00"
    # 保留下来的行，分项与总分必须自洽
    d = details[id(kept)]
    expected = round(0.75 * d["score_duration"] + 0.15 * d["score_price"] + 0.10 * d["score_seat"], 2)
    assert kept.score == expected


def test_details_not_keyed_by_train_code():
    analyze = AnalyzeSkill()
    rows = [_train("G1", "08:00", dur="01:00"), _train("G1", "09:00", dur="02:00", frm="上海松江")]
    ordered, _, details = analyze.rank(rows, "fast", origin=None, destination=None)
    # 去重后仅一行，但 details 的键必须是对象 id 而不是车次号
    assert all(isinstance(k, int) for k in details)
    assert len(ordered) == 1


# ── B：站名过滤与去重 ──────────────────────────────────
def test_station_filter_drops_suburban_rows():
    analyze = AnalyzeSkill()
    rows = [
        _train("G1", "08:00", frm="上海虹桥", to="杭州东"),
        _train("G2", "08:10", frm="金山北", to="杭州东"),
        _train("G3", "08:20", frm="上海虹桥", to="海宁西"),
    ]
    ordered, _, _ = analyze.rank(rows, "fast", origin="上海", destination="杭州")
    assert [t.train_code for t in ordered] == ["G1"]


def test_station_filter_falls_back_when_empty():
    analyze = AnalyzeSkill()
    rows = [_train("G1", "08:00", frm="金山北", to="杭州东")]
    ordered, _, _ = analyze.rank(rows, "fast", origin="上海", destination="杭州")
    assert [t.train_code for t in ordered] == ["G1"]


def test_dedupe_keeps_earliest_row():
    analyze = AnalyzeSkill()
    rows = [
        _train("G7303", "12:50", frm="上海虹桥", to="杭州东"),
        _train("G7303", "10:00", frm="上海松江", to="杭州东"),
    ]
    ordered, _, _ = analyze.rank(rows, "fast", origin="上海", destination="杭州")
    assert len(ordered) == 1
    assert ordered[0].start_time == "10:00"
    assert ordered[0].from_station == "上海松江"


# ── C：无票车次排最后，且不挤进 Top5 ───────────────────
def test_seatless_ranked_last_and_not_in_top5():
    analyze = AnalyzeSkill()
    ticketed = [
        _train(f"G{i}", f"0{i}:00", dur="01:00", price="100.0", second="有")
        for i in range(1, 6)
    ]
    sold_out = _train("K9", "07:30", dur="00:30", price="10.0", second="无", first="无", no_seat="无")
    ordered, _, details = analyze.rank(ticketed + [sold_out], "cheap")

    assert ordered[-1].train_code == "K9"
    assert details[id(ordered[-1])]["reason"] == "暂无余票"
    assert "K9" not in [t.train_code for t in ordered[:5]]


# ── 时段筛选与放宽 ────────────────────────────────────
def test_window_filter_and_relax():
    analyze = AnalyzeSkill()
    trains = [_train("G1", "06:00"), _train("G2", "14:00"), _train("G3", "19:00")]

    ordered, relaxed, _ = analyze.rank(trains, "fast", "下午")
    assert [t.train_code for t in ordered] == ["G2"]
    assert relaxed is False

    early = [_train("G1", "06:00"), _train("G2", "07:00")]
    ordered2, relaxed2, _ = analyze.rank(early, "fast", "下午")
    assert relaxed2 is True
    assert len(ordered2) == 2


def test_window_relax_message_in_plan():
    from plan_builder import assemble_plan

    plan = assemble_plan(
        origin="上海", destination="杭州", used_date="2026-12-12",
        trains=[_train("G1", "06:00")], classic_train=None,
        hotels=[], foods=[], attractions=[],
        ticket_source="12306-mcp", price_source="12306-mcp", poi_source="amap-live",
        top_trains=[], depart_window="下午", window_relaxed=True,
    )
    assert "已放宽到全天" in plan["ticket_note"]
    assert plan["window_relaxed"] is True


# ── 三种偏好：合成数据保证三种车各赢一次 ────────────────
def test_three_preferences_pick_expected_trains():
    analyze = AnalyzeSkill()
    rows = [
        _train("G_fast", "08:00", dur="00:30", price="200.0", second="有", first="无"),
        _train("G_comfy", "09:00", dur="01:00", price="100.0", second="有", first="有"),
        _train("D_cheap", "10:00", dur="01:30", price="50.0", second="有", first="无"),
        _train("K_none", "07:00", dur="00:20", price="10.0", second="无", first="无", no_seat="无"),
    ]
    fast, _, _ = analyze.rank(rows, "fast", None, "上海", "杭州")
    cheap, _, _ = analyze.rank(rows, "cheap", None, "上海", "杭州")
    comfy, _, _ = analyze.rank(rows, "comfy", None, "上海", "杭州")

    assert fast[0].train_code == "G_fast"
    assert cheap[0].train_code == "D_cheap"
    assert comfy[0].train_code == "G_comfy"
    assert {fast[0].train_code, cheap[0].train_code, comfy[0].train_code} == {"G_fast", "D_cheap", "G_comfy"}


# ── 真实快照：只断言属性，不要求三者互不相同 ────────────
@pytest.mark.skipif(not glob.glob(str(PROJECT / "snapshots.seed" / "上海_杭州_*.json")), reason="无快照")
def test_real_snapshot_preference_properties():
    path = sorted(glob.glob(str(PROJECT / "snapshots.seed" / "上海_杭州_*.json")))[0]
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    trains = [TrainItem(**row) for row in data["trains"]]
    analyze = AnalyzeSkill()

    fast, _, fast_det = analyze.rank(trains, "fast", "下午", "上海", "杭州")
    cheap, _, cheap_det = analyze.rank(trains, "cheap", "下午", "上海", "杭州")
    comfy, _, _ = analyze.rank(trains, "comfy", "下午", "上海", "杭州")

    assert fast[0].train_code.startswith("G")
    assert analyze._seat_score(fast[0]) > 0
    assert analyze._seat_score(cheap[0]) > 0
    # 权重表里便宜偏好给价格 0.75，最快只给 0.15：便宜选中的车价格分应不低于最快的
    assert cheap_det[id(cheap[0])]["score_price"] >= fast_det[id(fast[0])]["score_price"]
    assert comfy[0].first_class not in ("-", "无")


# ── 价格边界与稳定性 ──────────────────────────────────
def test_missing_price_uses_median():
    analyze = AnalyzeSkill()
    trains = [_train("G1", "08:00", price="-"), _train("G2", "09:00", price="100.0"), _train("G3", "10:00", price="200.0")]
    ordered, _, details = analyze.rank(trains, "cheap")
    det = {t.train_code: details[id(t)] for t in ordered}
    assert det["G1"]["score_price"] == pytest.approx(50.0, abs=0.01)


def test_all_same_price_normalizes_to_one():
    analyze = AnalyzeSkill()
    trains = [_train("G1", "08:00", price="100.0"), _train("G2", "09:00", price="100.0")]
    ordered, _, details = analyze.rank(trains, "cheap")
    det = {t.train_code: details[id(t)] for t in ordered}
    assert det["G1"]["score_price"] == 100.0
    assert det["G2"]["score_price"] == 100.0


def test_tie_breaks_by_start_time_then_code():
    analyze = AnalyzeSkill()
    trains = [_train("G2", "09:00"), _train("G1", "08:00"), _train("G0", "08:00")]
    ordered, _, _ = analyze.rank(trains, "fast")
    assert [t.train_code for t in ordered] == ["G0", "G1", "G2"]


def test_window_words_do_not_damage_city_names():
    from skills import parse_route

    assert parse_route("下午上海到杭州") == {"origin": "上海", "destination": "杭州"}
    assert parse_route("中午从南京到长沙") == {"origin": "南京", "destination": "长沙"}
    assert parse_route("晚上北京到天津") == {"origin": "北京", "destination": "天津"}
