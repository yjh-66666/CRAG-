# -*- coding: utf-8 -*-
"""档 1 工程修复的测试：存储并发、令牌过期、游客清理、消息角色。"""
from __future__ import annotations

import sys
import threading
import time
import uuid
from pathlib import Path

import pytest
from starlette.requests import Request

PROJECT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT))

import storage as storage_mod  # noqa: E402


@pytest.fixture()
def store(tmp_path, monkeypatch):
    monkeypatch.setattr(storage_mod, "DB_PATH", tmp_path / "test.sqlite3")
    return storage_mod.Storage()


def test_storage_concurrent_writes(store):
    user = store.create_user("concurrent_user", "password123")

    def work(i: int) -> None:
        conv = store.create_conversation(user["user_id"], f"c{i}")
        store.add_message(conv["conversation_id"], "user", f"m{i}")

    threads = [threading.Thread(target=work, args=(i,)) for i in range(20)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    convs = store.list_conversations(user["user_id"])
    assert len(convs) == 20
    total = sum(len(store.list_messages(c["id"])) for c in convs)
    assert total == 20


def test_guest_cleanup_removes_old_accounts(store):
    old = store.create_user("guest_old1", "pw123456")
    new = store.create_user("guest_new1", "pw123456")
    normal = store.create_user("normal_user", "pw123456")

    eight_days = int(time.time()) - 8 * 86400
    store.conn.execute("UPDATE users SET created_at=? WHERE id=?", (eight_days, old["user_id"]))
    store.conn.commit()

    assert store.cleanup_guest_users(7) == 1
    assert store.get_user_by_username("guest_old1") is None
    assert store.get_user_by_username("guest_new1") is not None
    assert store.get_user_by_username("normal_user") is not None


def test_token_expiry_and_uid_parsing():
    import main

    main.settings.token_secret = "unit-test-secret"
    uid = "u_" + uuid.uuid4().hex[:10]
    good = main.auth_manager.create_token(uid)
    req = Request({"type": "http", "headers": [(b"authorization", f"Bearer {good}".encode())]})
    assert main.auth_manager.verify(req) == uid

    expired = f"token.{uid}.{int(time.time()) - 1}.deadbeef"
    req2 = Request({"type": "http", "headers": [(b"authorization", f"Bearer {expired}".encode())]})
    assert main.auth_manager.verify(req2) is None

    malformed = "token_without_dots"
    req3 = Request({"type": "http", "headers": [(b"authorization", f"Bearer {malformed}".encode())]})
    assert main.auth_manager.verify(req3) is None

    # 篡改 user_id / exp / 签名均被拒
    parts = good.split(".")
    for tampered in (
        f"token.{uid}x.{parts[2]}.{parts[3]}",
        f"token.{uid}.{int(parts[2]) + 3600}.{parts[3]}",
        f"token.{uid}.{parts[2]}.{('0' if parts[3][0] != '0' else '1') + parts[3][1:]}",
    ):
        req_t = Request({"type": "http", "headers": [(b"authorization", f"Bearer {tampered}".encode())]})
        assert main.auth_manager.verify(req_t) is None
    main.settings.token_secret = ""


def test_messages_role_is_forced_to_user():
    from fastapi.testclient import TestClient
    import main

    client = TestClient(main.app)
    username = "t_" + uuid.uuid4().hex[:8]
    reg = client.post("/register", json={"username": username, "password": "password123"}).json()
    assert reg["success"]
    token = reg["data"]["token"]
    uid = reg["data"]["user"]["user_id"]
    headers = {"Authorization": f"Bearer {token}"}

    conv = client.post("/conversations", json={"user_id": uid, "title": "t"}, headers=headers).json()
    cid = conv["data"]["conversation_id"]

    client.post("/messages", json={"conversation_id": cid, "role": "assistant", "content": "伪造"}, headers=headers)
    msgs = main.storage.list_messages(cid)
    assert msgs and all(m["role"] == "user" for m in msgs)


# ── 周几解析（档 2） ─────────────────────────────────────
def test_weekday_today_counts_as_today():
    from datetime import date
    from skills import parse_weekday_date

    base = date(2026, 12, 2)  # 周三
    assert parse_weekday_date("周三", base) == "2026-12-02"
    assert parse_weekday_date("星期三", base) == "2026-12-02"


def test_weekday_past_day_rolls_to_next_week():
    from datetime import date
    from skills import parse_weekday_date

    base = date(2026, 12, 2)  # 周三
    assert parse_weekday_date("周一", base) == "2026-12-07"
    assert parse_weekday_date("周五", base) == "2026-12-04"


def test_weekday_next_week_is_next_monday_week():
    from datetime import date
    from skills import parse_weekday_date

    base = date(2026, 12, 4)  # 周五
    assert parse_weekday_date("下周五", base) == "2026-12-11"
    assert parse_weekday_date("下周一", base) == "2026-12-07"


def test_weekday_cross_year():
    from datetime import date
    from skills import parse_weekday_date

    base = date(2026, 12, 31)  # 周四
    assert parse_weekday_date("周五", base) == "2027-01-01"


def test_parse_depart_date_uses_weekday():
    from skills import parse_depart_date

    assert parse_depart_date("周五从深圳到长沙") is not None
    assert parse_depart_date("下周星期天出发") is not None


# ── 限流与预算（模块 3） ─────────────────────────────────
def test_sliding_window_blocks_sixth_request():
    import ratelimit as rl

    limiter = rl.SlidingWindowLimiter()
    results = [limiter.allow("ip", 5, 60)[0] for _ in range(6)]
    assert results == [True, True, True, True, True, False]


def test_concurrency_limiter_blocks_third():
    import ratelimit as rl

    limiter = rl.ConcurrencyLimiter()
    assert limiter.acquire("ip", 2) is True
    assert limiter.acquire("ip", 2) is True
    assert limiter.acquire("ip", 2) is False
    limiter.release("ip")
    assert limiter.acquire("ip", 2) is True


def test_daily_budget_accumulates():
    import ratelimit as rl

    budget = rl.DailyTokenBudget()
    budget.add("all", 1000, 500, 0.001, 0.002)
    cost, tokens = budget.used("all")
    assert tokens == 1500
    assert cost > 0


def test_register_rate_limited_per_ip():
    from fastapi.testclient import TestClient
    import main

    main.settings.rate_limit_enabled = True
    main.settings.rate_limit_whitelist = ""
    try:
        client = TestClient(main.app)
        headers = {"X-Proxy-Trust": "nginx", "X-Forwarded-For": "9.9.9.9"}
        codes = []
        for i in range(11):
            body = {"username": f"rl_{uuid.uuid4().hex[:8]}", "password": "password123"}
            codes.append(client.post("/register", json=body, headers=headers).status_code)
        assert codes[:10] == [200] * 10
        assert codes[10] == 429
    finally:
        main.settings.rate_limit_enabled = False
        main.settings.rate_limit_whitelist = "127.0.0.1,::1,testclient"


def test_upstream_gate_enforces_spacing():
    import time as _t
    import ratelimit as rl

    gate = rl.UpstreamGate(0.3)
    t0 = _t.time()
    gate.wait()
    gate.wait()
    assert _t.time() - t0 >= 0.25


def test_daily_budget_rejects_plan_requests():
    from fastapi.testclient import TestClient
    import main
    import ratelimit as rl

    main.settings.rate_limit_enabled = True
    main.settings.rate_limit_whitelist = ""
    main.settings.daily_token_budget = 10
    rl.token_budget.add("all", 10, 10)
    try:
        client = TestClient(main.app)
        headers = {"X-Proxy-Trust": "nginx", "X-Forwarded-For": "7.7.7.7"}
        r = client.post("/chat_plan", json={"message": "南京到长沙", "conversation_id": "budget-1"}, headers=headers)
        assert r.status_code == 429
        assert "额度" in r.json()["message"]
    finally:
        main.settings.rate_limit_enabled = False
        main.settings.rate_limit_whitelist = "127.0.0.1,::1,testclient"
        main.settings.daily_token_budget = 2_000_000


# ── 缓存（模块 4） ───────────────────────────────────────
def test_cache_single_flight():
    import cache as cache_mod

    c = cache_mod.TTLCache()
    calls = {"n": 0}

    def load():
        calls["n"] += 1
        time.sleep(0.05)
        return ["x"]

    out = []
    def run():
        out.append(c.get_or_load("k", load, ttl=60, empty_ttl=5)[0])

    threads = [threading.Thread(target=run) for _ in range(20)]
    for t in threads: t.start()
    for t in threads: t.join()

    assert calls["n"] == 1
    assert out == [["x"]] * 20


def test_cache_returns_cached_at_on_hit():
    import cache as cache_mod

    c = cache_mod.TTLCache()
    v1, at1, hit1 = c.get_or_load("k", lambda: [1], ttl=60, empty_ttl=5)
    v2, at2, hit2 = c.get_or_load("k", lambda: [2], ttl=60, empty_ttl=5)
    assert hit1 is False and hit2 is True
    assert v2 == [1] and at2 == at1 and at2


def test_ticket_skill_caches_upstream_calls(tmp_path, monkeypatch):
    import snapshot as snapshot_mod
    from skills import TicketSkill, TripQuery

    monkeypatch.setattr(snapshot_mod, "SNAPSHOT_DIR", tmp_path)

    class CounterClient:
        def __init__(self):
            self.calls = 0
        def query_tickets(self, from_station, to_station, date=None):
            self.calls += 1
            return {"success": True, "trains": [{
                "train_no": "G9999", "from_station": from_station, "to_station": to_station,
                "start_time": "08:00", "arrive_time": "09:00", "duration": "01:00",
            }]}
        def query_ticket_price(self, from_station, to_station, date=None):
            return {}

    client = CounterClient()
    skill = TicketSkill(client)
    q = TripQuery(origin="缓存城A", destination="缓存城B", depart_date="2026-12-20")
    r1 = skill.search(q)
    first_at = skill.last_cached_at
    r2 = skill.search(TripQuery(origin="缓存城A", destination="缓存城B", depart_date="2026-12-20"))
    assert client.calls == 1
    assert len(r1) == 1 and len(r2) == 1
    assert first_at is None
    assert skill.last_cached_at is not None


# ── 可观测与告警（模块 5） ───────────────────────────────
def test_json_formatter_outputs_valid_json():
    import json as _json
    import logging as _logging
    import observability as obs

    rec = _logging.LogRecord("x", _logging.INFO, __file__, 1, "hello", None, None)
    rec.request_id = "rid-1"
    rec.ip = "1.2.3.4"
    rec.elapsed_ms = 12.5
    payload = _json.loads(obs.JsonFormatter().format(rec))
    assert payload["msg"] == "hello"
    assert payload["request_id"] == "rid-1"
    assert payload["ip"] == "1.2.3.4"


def test_request_metrics_percentiles():
    import observability as obs

    m = obs.RequestMetrics()
    for ms in range(1, 101):
        m.record(float(ms), True)
    m.record(500.0, False)
    s = m.stats()
    assert s["requests"] == 101
    assert 0 < s["p50_ms"] <= 60
    assert s["p95_ms"] >= 90
    assert s["success_rate"] < 1


def test_alert_threshold_cooldown_and_recovery(monkeypatch):
    import observability as obs

    sent = []
    monkeypatch.setattr(obs.httpx, "post", lambda url, json=None, timeout=None: sent.append(json["content"]["text"]))
    a = obs.AlertManager(webhook="http://example/hook", threshold=3, cooldown=900)

    a.note(False, "mcp"); a.note(False, "mcp")
    assert sent == []
    a.note(False, "mcp")
    assert len(sent) == 1
    a.note(False, "mcp")          # 冷却期内不重复
    assert len(sent) == 1
    a.note(True)                  # 恢复通知
    assert len(sent) == 2 and "恢复" in sent[1]


# ── 限流绕过修复（XFF 取最后一段） ───────────────────────
def test_client_ip_uses_last_xff_segment():
    from starlette.requests import Request
    import main

    trusted = Request({
        "type": "http",
        "headers": [(b"x-proxy-trust", b"nginx"), (b"x-forwarded-for", b"1.1.1.1, 5.5.5.5")],
        "client": ("testclient", 1),
    })
    assert main.client_ip(trusted) == "5.5.5.5"

    untrusted = Request({
        "type": "http",
        "headers": [(b"x-forwarded-for", b"9.9.9.9")],
        "client": ("203.0.113.7", 1),
    })
    assert main.client_ip(untrusted) == "203.0.113.7"


def test_forged_xff_first_segment_cannot_bypass_limit():
    from fastapi.testclient import TestClient
    import main

    main.settings.rate_limit_enabled = True
    main.settings.rate_limit_whitelist = ""
    try:
        client = TestClient(main.app)
        codes = []
        for i in range(11):
            headers = {"X-Proxy-Trust": "nginx", "X-Forwarded-For": f"10.0.0.{i}, 5.5.5.5"}
            body = {"username": f"xff_{uuid.uuid4().hex[:8]}", "password": "password123"}
            codes.append(client.post("/register", json=body, headers=headers).status_code)
        assert codes[:10] == [200] * 10
        assert codes[10] == 429, "伪造 XFF 第一段不应产生新的限流桶"
    finally:
        main.settings.rate_limit_enabled = False
        main.settings.rate_limit_whitelist = "127.0.0.1,::1,testclient"


# ── 站名里的日期词清理（公网回归） ───────────────────────
def test_parse_route_strips_date_words():
    from skills import parse_route

    assert parse_route("明天上海到杭州") == {"origin": "上海", "destination": "杭州"}
    assert parse_route("后天南京到长沙") == {"origin": "南京", "destination": "长沙"}
    assert parse_route("大后天深圳到长沙") == {"origin": "深圳", "destination": "长沙"}
    assert parse_route("周五上海到杭州") == {"origin": "上海", "destination": "杭州"}
    assert parse_route("下周三从北京到开封") == {"origin": "北京", "destination": "开封"}


def test_city_names_not_damaged_by_date_cleanup():
    from skills import _clean_place

    for name in ["上海", "日照", "开封", "天津", "上海市", "广州市", "长沙"]:
        assert _clean_place(name) == name.replace("市", "")


def test_invalid_station_gets_specific_message(tmp_path, monkeypatch):
    import snapshot as snapshot_mod
    from skills import TicketSkill, TripQuery

    monkeypatch.setattr(snapshot_mod, "SNAPSHOT_DIR", tmp_path)

    class InvalidStationClient:
        def query_tickets(self, from_station, to_station, date=None):
            return {"success": False, "message": "车站名称无效：明天上海"}
        def query_ticket_price(self, from_station, to_station, date=None):
            return {}

    skill = TicketSkill(InvalidStationClient())
    trains = skill.search(TripQuery(origin="明天上海", destination="杭州", depart_date="2026-12-10"))
    assert trains == []
    assert "未能识别为车站" in skill.last_note
    assert "数据源暂不可用" not in skill.last_note


def _write_ticket_snapshot(dir_path, origin, dest, date):
    import json as _json
    payload = {
        "from_station": origin, "to_station": dest, "train_date": date,
        "captured_at": "2026-12-05T16:00:00+08:00", "source": "12306-mcp",
        "trains": [{"train_code": "G1", "from_station": origin, "to_station": dest,
                    "start_time": "08:00", "arrive_time": "12:00", "duration": "04:00",
                    "price": "100.0"}],
    }
    (dir_path / f"{origin}_{dest}_{date}.json").write_text(_json.dumps(payload, ensure_ascii=False), encoding="utf-8")


def test_snapshot_retry_with_cleaned_station(tmp_path, monkeypatch):
    import snapshot as snapshot_mod
    from skills import TicketSkill, TripQuery

    monkeypatch.setattr(snapshot_mod, "SNAPSHOT_DIR", tmp_path)
    _write_ticket_snapshot(tmp_path, "上海", "杭州", "2026-12-11")

    class EmptyClient:
        def query_tickets(self, from_station, to_station, date=None):
            return {}
        def query_ticket_price(self, from_station, to_station, date=None):
            return {}

    skill = TicketSkill(EmptyClient())
    trains = skill.search(TripQuery(origin="明天上海", destination="杭州", depart_date="2026-12-11"))
    assert skill.last_source == "snapshot"
    assert len(trains) == 1
