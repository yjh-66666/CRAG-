#口测试
import uuid

from fastapi.testclient import TestClient

from main import app


client = TestClient(app)


def test_health_envelope():
    resp = client.get("/health")
    assert resp.status_code == 200
    body = resp.json()
    assert body["success"] is True
    assert body["code"] == "ok"
    assert "data" in body
    assert body["data"]["workflow_engine"] == "langgraph"


def test_chat_plan_clarification():
    # conversation_id 是 /chat_plan 的必填项（前端始终会带），这里补上
    payload = {"message": "帮我查高铁", "conversation_id": f"test-{uuid.uuid4().hex[:8]}"}
    resp = client.post("/chat_plan", json=payload)
    assert resp.status_code == 200
    body = resp.json()
    assert body["success"] is True
    assert body["message"] in {"success", "need_clarification"}
    assert "data" in body


def test_chat_plan_full_flow():
    payload = {"message": "南京到长沙明天高铁", "preference": "fast", "conversation_id": f"test-{uuid.uuid4().hex[:8]}"}
    resp = client.post("/chat_plan", json=payload)
    assert resp.status_code == 200
    body = resp.json()
    assert body["success"] is True
    data = body["data"]
    assert "assistant_text" in data
    # 返回字段是 conversation_id（/chat_plan 的会话主键），不是早年的 session_id
    assert "conversation_id" in data
