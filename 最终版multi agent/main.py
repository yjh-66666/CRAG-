from __future__ import annotations

import logging
import os
import time
import uuid
from pathlib import Path
from typing import Any, Dict, Optional

from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from schemas import (
    ApiResponse,
    ChatQuery,
    ConversationCreateRequest,
    LoginRequest,
    MessageCreateRequest,
    RegisterRequest,
    TripQuery,
)
from settings import settings
from skill_registry import SkillRegistry
from mcp_manager import McpProcessManager
from skills import (
    AnalyzeSkill,
    IntentAgent,
    LlmSkill,
    MapSkill,
    Mcp12306HttpClient,
    SessionSkill,
    TicketSkill,
    build_amap_url,
)
from storage import storage
from workflow import EnterpriseTravelWorkflow

logger = logging.getLogger("travel_app")
logging.basicConfig(
    level=getattr(logging, settings.log_level.upper(), logging.INFO),
    format="%(asctime)s %(levelname)s [%(name)s] [rid=%(request_id)s] %(message)s",
)


class RequestIdFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        if not hasattr(record, "request_id"):
            record.request_id = "-"
        return True


for handler in logging.getLogger().handlers:
    handler.addFilter(RequestIdFilter())


class TravelOrchestrator:
    def __init__(self, ticket_mcp: Optional[Any] = None) -> None:
        self.ticket = TicketSkill(mcp_client=ticket_mcp)
        self.map = MapSkill()
        self.analyze = AnalyzeSkill()

    def plan(self, q: TripQuery) -> Dict[str, Any]:
        all_trains = self.ticket.search(q)
        for t in all_trains:
            t.score = self.analyze.score_train(t, q.preference)
        all_trains.sort(key=lambda x: x.score, reverse=True)
        classic_train = all_trains[0] if all_trains else None

        city = q.destination
        hotels = [self._with_link(x.model_dump(), city) for x in self.map.hotels(city)[:3]]
        foods = [self._with_link(x.model_dump(), city) for x in self.map.foods(city)[:3]]
        attractions = [self._with_link(x.model_dump(), city) for x in self.map.attractions(city)[:3]]

        tips = [
            "本系统支持多轮对话，后续可直接追问。",
            "酒店/美食/景点均来自高德地图实时检索，并附跳转链接。",
        ]
        ticket_note = getattr(self.ticket, "last_note", "") or ""
        if self.ticket.last_source != "12306-mcp":
            tips.append("12306 数据源本次不可用，未返回任何车次（系统不生成伪造车次）。")
        elif not all_trains and ticket_note:
            tips.append(ticket_note)
        if self.map.last_source != "amap-live":
            tips.append("高德 POI 本次不可用，未返回酒店/美食/景点（系统不拼接伪造地点）。")

        used_date = q.depart_date or "自动获取当天"
        return {
            "route_summary": f"{q.origin} -> {q.destination}（{used_date}）",
            "ticket_note": ticket_note,
            "classic_train": classic_train.model_dump() if classic_train else None,
            "all_trains": [x.model_dump() for x in all_trains],
            "nearby_hotels": hotels,
            "nearby_foods": foods,
            "nearby_attractions": attractions,
            "analysis": {
                "strategy": "Agent图编排：意图->补槽位->票务->排序->POI->汇总",
                "train_count": len(all_trains),
                "data_sources": {
                    "ticket": self.ticket.last_source,
                    "price": self.ticket.last_price_source,
                    "poi": self.map.last_source,
                    "llm": "deepseek" if llm_skill.enabled() else "unavailable",
                },
            },
            "tips": tips,
        }

    @staticmethod
    def _with_link(item: Dict[str, Any], city: str) -> Dict[str, Any]:
        item["amap_url"] = build_amap_url(item.get("name", ""), city)
        return item


class AuthManager:
    def create_token(self, user_id: str) -> str:
        return f"token_{user_id}_{uuid.uuid4().hex[:12]}"

    def verify(self, request: Request) -> Optional[str]:
        auth = request.headers.get("Authorization", "")
        if auth.startswith("Bearer "):
            token = auth.removeprefix("Bearer ").strip()
            if token.startswith("token_"):
                parts = token.split("_")
                if len(parts) >= 3:
                    return parts[1]
        return None



def _ok(request_id: str, data: Any, message: str = "success") -> Dict[str, Any]:
    return ApiResponse(success=True, code="ok", message=message, request_id=request_id, data=data).model_dump()



def _error(code: str, message: str, request_id: str, details: Optional[str] = None, status_code: int = 500) -> JSONResponse:
    payload = ApiResponse(success=False, code=code, message=message, request_id=request_id, data={"details": details}).model_dump()
    return JSONResponse(status_code=status_code, content=payload)


load_dotenv()

# ═══════════════════════════════════════════════════════════════
# 依赖装配 
# 按依赖顺序组装: SessionSkill → LlmSkill → IntentAgent → MCP客户端
# → TravelOrchestrator → EnterpriseTravelWorkflow
# MCP不可用时传入None → TicketSkill 返回空并标记 unavailable, 不再伪造车次
# ═══════════════════════════════════════════════════════════════
app = FastAPI(title=settings.app_name, version=settings.app_version)
session_skill = SessionSkill()
llm_skill = LlmSkill()
intent_agent = IntentAgent(llm_skill)
# Skill 注册表只常驻元数据; MCP 进程按需拉起、空闲回收, 不再要求人工常驻
skill_registry = SkillRegistry()
mcp_manager = McpProcessManager(skill_registry)
mcp_manager.start_reaper(interval=5.0)


def _ensure_train_ticket() -> Dict[str, Any]:
    return mcp_manager.ensure_ready("train_ticket")


MCP_AUTOSTART = os.getenv("MCP_AUTOSTART", "1") != "0"
mcp_12306 = Mcp12306HttpClient(
    base_url=settings.mcp_12306_http_url or None,
    ensure_hook=_ensure_train_ticket if MCP_AUTOSTART else None,
)
orc = TravelOrchestrator(ticket_mcp=mcp_12306 if mcp_12306.enabled() else None)
workflow = EnterpriseTravelWorkflow(intent_agent=intent_agent, llm_skill=llm_skill, planner=orc)
auth_manager = AuthManager()


@app.middleware("http")
async def request_context_middleware(request: Request, call_next):
    request_id = request.headers.get("X-Request-ID") or str(uuid.uuid4())
    request.state.request_id = request_id
    start = time.time()

    # API Key鉴权: 公开端点(/,/health,/register,/login)不校验, 其余需X-API-Key
    if settings.api_key_enabled and request.url.path not in {"/", "/health", "/static", "/register", "/login"}:
        provided = request.headers.get("X-API-Key", "")
        if provided != settings.api_key_value:
            return _error("unauthorized", "API Key 无效", request_id, status_code=401)

    try:
        response = await call_next(request)
        response.headers["X-Request-ID"] = request_id
        elapsed_ms = round((time.time() - start) * 1000, 2)
        logger.info(
            "request success method=%s path=%s status=%s elapsed_ms=%s",
            request.method,
            request.url.path,
            response.status_code,
            elapsed_ms,
            extra={"request_id": request_id},
        )
        return response
    except Exception as exc:
        logger.exception("request failed", extra={"request_id": request_id})
        return _error("internal_error", "服务内部错误", request_id, details=str(exc), status_code=500)


base_dir = Path(__file__).resolve().parent
static_dir = base_dir / "static"
app.mount("/static", StaticFiles(directory=str(static_dir)), name="static")


@app.get("/")
def index() -> FileResponse:
    return FileResponse(str(static_dir / "index.html"))


# ═══════════════════════════════════════════════════════════════
# GET /health — 健康检查 (实时显示各依赖服务状态)
# 面试亮点: 暴露 llm/mcp/amap 可用性, 方便运维排查
# ═══════════════════════════════════════════════════════════════
@app.get("/health")
def health(request: Request) -> Dict[str, Any]:
    data = {
        "ok": True,
        "env": settings.app_env,
        "llm_enabled": llm_skill.enabled(),
        "mcp_ticket_enabled": orc.ticket.mcp_client is not None,
        "mcp_ticket_ping": mcp_12306.health_ping() if mcp_12306.enabled() else False,
        "amap_api_enabled": orc.map.enabled(),
        "workflow_engine": "langgraph",
    }
    return _ok(request.state.request_id, data)


@app.post("/register")
def register(payload: RegisterRequest, request: Request) -> Dict[str, Any]:
    existing = storage.get_user_by_username(payload.username)
    if existing:
        return _error("conflict", "用户名已存在", request.state.request_id, status_code=409)
    user = storage.create_user(payload.username, payload.password)
    token = auth_manager.create_token(user["user_id"])
    return _ok(request.state.request_id, {"user": user, "token": token})


@app.post("/login")
def login(payload: LoginRequest, request: Request) -> Dict[str, Any]:
    user = storage.verify_user(payload.username, payload.password)
    if not user:
        return _error("unauthorized", "用户名或密码错误", request.state.request_id, status_code=401)
    token = auth_manager.create_token(user["user_id"])
    return _ok(request.state.request_id, {"user": user, "token": token})


@app.get("/me")
def me(request: Request) -> Dict[str, Any]:
    user_id = auth_manager.verify(request)
    if not user_id:
        return _error("unauthorized", "未登录", request.state.request_id, status_code=401)
    return _ok(request.state.request_id, {"user_id": user_id})


@app.post("/conversations")
def create_conversation(payload: ConversationCreateRequest, request: Request) -> Dict[str, Any]:
    conv = storage.create_conversation(payload.user_id, payload.title)
    state = session_skill.get_or_create_by_conversation(conv["conversation_id"])
    storage.save_state(conv["conversation_id"], state)
    return _ok(request.state.request_id, conv)


@app.get("/conversations")
def list_conversations(user_id: str, request: Request) -> Dict[str, Any]:
    return _ok(request.state.request_id, storage.list_conversations(user_id))


@app.get("/conversations/{conversation_id}/messages")
def list_messages(conversation_id: str, request: Request) -> Dict[str, Any]:
    return _ok(request.state.request_id, storage.list_messages(conversation_id))


@app.post("/messages")
def add_message(payload: MessageCreateRequest, request: Request) -> Dict[str, Any]:
    storage.add_message(payload.conversation_id, payload.role, payload.content)
    return _ok(request.state.request_id, {"ok": True})


@app.post("/plan_trip")
def plan_trip(query: TripQuery, request: Request) -> Dict[str, Any]:
    try:
        result = orc.plan(query)
        result["assistant_text"] = llm_skill.summarize("请规划行程", result, [])
        return _ok(request.state.request_id, result)
    except Exception as exc:
        logger.exception("plan_trip failed", extra={"request_id": request.state.request_id})
        raise HTTPException(status_code=500, detail=f"plan_trip_failed: {exc}") from exc


# ═══════════════════════════════════════════════════════════════
# POST /chat_plan — 多轮对话规划 (核心接口)
# 流程: 获取/创建会话状态 → 合并request参数 → workflow.run() →
#       更新槽位 → 判断need_clarification → 保存消息到SQLite
# ═══════════════════════════════════════════════════════════════
@app.post("/chat_plan")
def chat_plan(query: ChatQuery, request: Request) -> Dict[str, Any]:
    conversation_id = query.conversation_id or query.session_id
    if not conversation_id:
        return _error("bad_request", "conversation_id 不能为空", request.state.request_id, status_code=400)

    state = session_skill.get_or_create_by_conversation(conversation_id)
    state.history.append({"role": "user", "content": query.message})

    if query.depart_date:
        state.depart_date = query.depart_date
    if query.preference:
        state.preference = query.preference
    if query.people_count:
        state.people_count = query.people_count

    try:
        final_state = workflow.run(message=query.message, session_state=state)
        context = final_state.get("context", {})

        state.origin = context.get("origin")
        state.destination = context.get("destination")
        if not query.depart_date:
            state.depart_date = context.get("depart_date")
        else:
            state.depart_date = query.depart_date
        state.preference = context.get("preference") or state.preference
        state.intent = context.get("intent") or state.intent
        state.people_count = int(context.get("people_count") or state.people_count or 1)
        session_skill.save(conversation_id, state)
        storage.save_state(conversation_id, state)

        assistant_text = final_state.get("assistant_text", "系统繁忙，请稍后再试。")
        state.history.append({"role": "assistant", "content": assistant_text})

        storage.add_message(conversation_id, "user", query.message)
        storage.add_message(conversation_id, "assistant", assistant_text)

        if final_state.get("need_clarification"):
            payload = {
                "assistant_text": assistant_text,
                "conversation_id": conversation_id,
                "context": {
                    "origin": state.origin,
                    "destination": state.destination,
                    "depart_date": state.depart_date,
                    "people_count": state.people_count,
                    "preference": state.preference,
                    "missing_slots": context.get("missing_slots") or [],
                },
                "node_timings": final_state.get("node_timings") or [],
            }
            storage.save_state(conversation_id, state)
            return _ok(request.state.request_id, payload, message="need_clarification")

        plan = final_state.get("plan", {})
        if not isinstance(plan, dict):
            plan = {}

        plan["assistant_text"] = assistant_text
        plan["conversation_id"] = conversation_id
        plan["context"] = {
            "origin": state.origin,
            "destination": state.destination,
            "depart_date": state.depart_date,
            "people_count": state.people_count,
            "preference": state.preference,
            "missing_slots": [],
        }
        plan["node_timings"] = final_state.get("node_timings") or []
        storage.save_state(conversation_id, state)
        return _ok(request.state.request_id, plan)
    except Exception as exc:
        logger.exception("chat_plan failed", extra={"request_id": request.state.request_id})
        raise HTTPException(status_code=500, detail=f"chat_plan_failed: {exc}") from exc
