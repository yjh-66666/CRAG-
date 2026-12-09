# -*- coding: utf-8 -*-
"""模块 1：SSE 流式的测试（关闭 LLM，保证模板路径确定性）。"""
from __future__ import annotations

import json
import sys
import threading
import uuid
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

PROJECT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT))

import main  # noqa: E402


@pytest.fixture()
def client(monkeypatch):
    # 关闭 LLM，流式与非流式都走模板，便于比较
    monkeypatch.setattr(main.llm_skill, "enabled", lambda: False)
    return TestClient(main.app)


def _collect(client, message: str, cid: str):
    events = []
    texts = []
    with client.stream("POST", "/api/plan/stream", json={"message": message, "conversation_id": cid}) as r:
        assert r.status_code == 200
        cur = None
        for line in r.iter_lines():
            if line.startswith("event:"):
                cur = line.split(":", 1)[1].strip()
            elif line.startswith("data:"):
                payload = json.loads(line[5:])
                events.append((cur, payload))
                if cur == "token":
                    texts.append(payload["text"])
            elif line.startswith(": ping"):
                events.append(("ping", {}))
    return events, "".join(texts)


def test_stream_matches_non_stream(client):
    cid = "t-" + uuid.uuid4().hex[:6]
    plain = client.post("/chat_plan", json={"message": "2026-12-06 从上海到杭州", "conversation_id": cid}).json()
    plain_text = (plain.get("data") or {}).get("assistant_text", "")

    cid2 = "t-" + uuid.uuid4().hex[:6]
    events, stream_text = _collect(client, "2026-12-06 从上海到杭州", cid2)

    assert stream_text == plain_text
    kinds = [k for k, _ in events]
    assert "status" in kinds and "token" in kinds and "data" in kinds and "done" in kinds
    # status 只含节点名
    for k, p in events:
        if k == "status":
            assert set(p.keys()) == {"node"}


def test_stream_seq_increments(client):
    cid = "t-" + uuid.uuid4().hex[:6]
    seqs = []
    with client.stream("POST", "/api/plan/stream", json={"message": "2026-12-06 从上海到杭州", "conversation_id": cid}) as r:
        for line in r.iter_lines():
            if line.startswith("id:"):
                seqs.append(int(line.split(":", 1)[1].strip()))
    assert seqs == list(range(1, len(seqs) + 1))


def test_stream_data_matches_chat_plan_recommendations(client):
    """流式 data 事件要带上推荐班次，且与 /chat_plan 的结果一致。"""
    plain = client.post(
        "/chat_plan",
        json={"message": "2026-12-06 下午从上海到杭州", "conversation_id": "t-" + uuid.uuid4().hex[:6]},
    ).json()
    plain_plan = plain.get("data") or {}

    cid = "t-" + uuid.uuid4().hex[:6]
    with client.stream(
        "POST", "/api/plan/stream", json={"message": "2026-12-06 下午从上海到杭州", "conversation_id": cid}
    ) as r:
        assert r.status_code == 200
        cur = None
        payloads = []
        for line in r.iter_lines():
            if line.startswith("event:"):
                cur = line.split(":", 1)[1].strip()
            elif line.startswith("data:"):
                payloads.append((cur, json.loads(line[5:])))
    data = [p for k, p in payloads if k == "data"]
    assert len(data) == 1

    for field in ("top_trains", "depart_window", "window_relaxed", "ticket_note"):
        assert field in data[0]
    assert data[0]["top_trains"] == plain_plan.get("top_trains", [])
    assert data[0]["window_relaxed"] == bool(plain_plan.get("window_relaxed"))


def test_data_event_arrives_before_first_token(client):
    """方案要先于正文到达：页面才能把推荐卡片放在正文上方，而不是等文字写完才冒出来。"""
    events, _ = _collect(client, "2026-12-06 从上海到杭州", "t-" + uuid.uuid4().hex[:6])
    kinds = [k for k, _ in events if k != "ping"]
    assert kinds.count("data") == 1, "data 事件必须且只能发一次"
    assert kinds.index("data") < kinds.index("token")
    data = next(p for k, p in events if k == "data")
    assert data["train_total"] == len(data["all_trains"])
    assert data["preference"] == "fast"


def test_assistant_message_keeps_plan_for_history(client):
    """重新打开会话时推荐卡片和车次表还在：方案随消息一起落库。"""
    cid = "t-" + uuid.uuid4().hex[:6]
    events, text = _collect(client, "2026-12-06 从上海到杭州", cid)
    assert "done" in [k for k, _ in events]
    msgs = main.storage.list_messages(cid)
    assert [m["role"] for m in msgs][-2:] == ["user", "assistant"]
    assert msgs[-2]["meta"] is None
    plan = (msgs[-1]["meta"] or {}).get("plan") or {}
    assert plan["train_total"] == len(next(p for k, p in events if k == "data")["all_trains"])
    assert len(plan["all_trains"]) <= 60, "落库的车次表只留前 60 条，不把全量塞进消息表"
    assert plan["nearby_hotels"] == next(p for k, p in events if k == "data")["nearby_hotels"]


def test_summarize_sends_compact_plan_not_every_train(monkeypatch):
    """给模型的数据要精简：车次最多 15 条，且正文提示词禁止逐条罗列。"""
    captured = {}

    def fake_chat(messages, temperature=0.3):
        captured["messages"] = messages
        return "ok"

    monkeypatch.setattr(main.llm_skill, "enabled", lambda: True)
    monkeypatch.setattr(main.llm_skill, "chat", fake_chat)
    monkeypatch.setattr(main.llm_skill, "chat_stream", lambda *a, **k: None)
    trains = [{"train_code": f"G{i}", "start_time": "08:00", "from_station": "上海"} for i in range(300)]
    main.llm_skill.summarize("明天去杭州", {"all_trains": trains, "top_trains": trains[:5], "nearby_hotels": []}, [])
    system = captured["messages"][0]["content"]
    assert "不要用列表或表格逐条罗列" in system
    payload = json.loads(captured["messages"][1]["content"].split("数据:", 1)[1])
    assert len(payload["all_trains"]) == 15
    assert payload["train_count"] == 300


def test_two_streams_do_not_mix(client):
    results = {}

    def run(message: str, key: str) -> None:
        cid = "t-" + uuid.uuid4().hex[:6]
        _, text = _collect(client, message, cid)
        results[key] = text

    t1 = threading.Thread(target=run, args=("2026-12-06 从上海到杭州", "a"))
    t2 = threading.Thread(target=run, args=("2026-12-06 从南京到长沙", "b"))
    t1.start(); t2.start(); t1.join(); t2.join()

    assert "上海" in results["a"] and "杭州" in results["a"]
    assert "南京" in results["b"] and "长沙" in results["b"]
    assert "南京" not in results["a"]
    assert "上海" not in results["b"]
