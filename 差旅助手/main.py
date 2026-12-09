from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import os
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Dict, Optional

from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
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
from plan_builder import assemble_plan
import streaming
import ratelimit
import observability

logger = logging.getLogger("travel_app")
logging.basicConfig(
    level=getattr(logging, settings.log_level.upper(), logging.INFO),
    handlers=[logging.StreamHandler()],
)
for _h in logging.getLogger().handlers:
    _h.setFormatter(observability.JsonFormatter())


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
        window = getattr(q, "depart_window", None)
        all_trains, window_relaxed, details = self.analyze.rank(
            all_trains, q.preference, window, q.origin, q.destination
        )
        classic_train = all_trains[0] if all_trains else None
        top_trains = [
            {**t.model_dump(), **details.get(id(t), {})}
            for t in all_trains[:5]
        ]

        city = q.destination
        hotels = [self._with_link(x.model_dump(), city) for x in self.map.hotels(city)[:3]]
        foods = [self._with_link(x.model_dump(), city) for x in self.map.foods(city)[:3]]
        attractions = [self._with_link(x.model_dump(), city) for x in self.map.attractions(city)[:3]]

        ticket_note = getattr(self.ticket, "last_note", "") or ""
        snap_info = getattr(self.ticket, "last_snapshot", None) or {}
        captured_at = str(snap_info.get("captured_at", ""))[:10]

        return assemble_plan(
            origin=q.origin,
            destination=q.destination,
            used_date=q.depart_date or "自动获取当天",
            trains=all_trains,
            classic_train=classic_train,
            hotels=hotels,
            foods=foods,
            attractions=attractions,
            ticket_source=self.ticket.last_source,
            price_source=getattr(self.ticket, "last_price_source", "unavailable"),
            poi_source=self.map.last_source,
            ticket_note=ticket_note,
            captured_at=captured_at,
            cache_cached_at=getattr(self.ticket, "last_cached_at", "") or "",
            ticket_date=getattr(self.ticket, "last_date", None),
            top_trains=top_trains,
            depart_window=window,
            window_relaxed=window_relaxed,
            llm_enabled=llm_skill.enabled(),
        )

    @staticmethod
    def _with_link(item: Dict[str, Any], city: str) -> Dict[str, Any]:
        item["amap_url"] = build_amap_url(item.get("name", ""), city)
        return item


class AuthManager:
    """HMAC-SHA256 签名令牌：token.{uid}.{exp}.{sig}，7 天过期，常量时间比较。"""

    @staticmethod
    def _sign(user_id: str, exp: str) -> str:
        secret = (settings.token_secret or "").encode("utf-8")
        return hmac.new(secret, f"{user_id}.{exp}".encode("utf-8"), hashlib.sha256).hexdigest()[:32]

    def create_token(self, user_id: str) -> str:
        exp = str(int(time.time()) + max(1, settings.token_ttl_days) * 86400)
        return f"token.{user_id}.{exp}.{self._sign(user_id, exp)}"

    def verify(self, request: Request) -> Optional[str]:
        auth = request.headers.get("Authorization", "")
        if not auth.startswith("Bearer "):
            return None
        token = auth.removeprefix("Bearer ").strip()
        parts = token.split(".")
        if len(parts) != 4 or parts[0] != "token":
            return None
        user_id, exp, sig = parts[1], parts[2], parts[3]
        if not settings.token_secret:
            return None
        if not hmac.compare_digest(sig, self._sign(user_id, exp)):
            return None
        try:
            if time.time() > int(exp):
                return None
        except ValueError:
            return None
        return user_id



def _ok(request_id: str, data: Any, message: str = "success") -> Dict[str, Any]:
    return ApiResponse(success=True, code="ok", message=message, request_id=request_id, data=data).model_dump()



def _error(code: str, message: str, request_id: str, details: Optional[str] = None, status_code: int = 500) -> JSONResponse:
    payload = ApiResponse(success=False, code=code, message=message, request_id=request_id, data={"details": details}).model_dump()
    return JSONResponse(status_code=status_code, content=payload)


load_dotenv()

# 生产环境缺关键密钥直接启动失败，避免"看起来能跑但全是模板兜底"
if settings.app_env == "prod":
    _missing = []
    if not (settings.llm_api_key or os.getenv("LLM_API_KEY", "")):
        _missing.append("LLM_API_KEY")
    if not (settings.amap_maps_api_key or settings.amap_key or os.getenv("AMAP_MAPS_API_KEY", "")):
        _missing.append("AMAP_MAPS_API_KEY")
    if not settings.token_secret:
        _missing.append("TOKEN_SECRET")
    if _missing:
        raise SystemExit("启动失败：生产环境缺少必需配置 -> " + ", ".join(_missing))

# ═══════════════════════════════════════════════════════════════
# 依赖装配 
# 按依赖顺序组装: SessionSkill → LlmSkill → IntentAgent → MCP客户端
# → TravelOrchestrator → EnterpriseTravelWorkflow
# MCP不可用时传入None → TicketSkill 返回空并标记 unavailable, 不再伪造车次
# ═══════════════════════════════════════════════════════════════
app = FastAPI(title=settings.app_name, version=settings.app_version)

# 默认只允许同源；需要跨域时通过 CORS_ALLOW_ORIGINS 配置白名单
_cors_origins = [o.strip() for o in (settings.cors_allow_origins or "").split(",") if o.strip()]
if _cors_origins:
    app.add_middleware(CORSMiddleware, allow_origins=_cors_origins,
                       allow_methods=["GET", "POST", "DELETE", "OPTIONS"],
                       allow_headers=["*"])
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

# 启动时清理过期游客账号，避免游客模式无限增长
try:
    _removed = storage.cleanup_guest_users(settings.guest_retention_days)
    if _removed:
        logger.info("guest_cleanup removed=%s retention_days=%s", _removed, settings.guest_retention_days)
except Exception:
    logger.warning("guest_cleanup_failed")

# 启动自检：当天没有可用快照时打警告（上线检查清单里也有一项）
try:
    import snapshot as snapshot_store

    snapshot_store.ensure_seed()
    snapshot_store.warn_if_missing()
except Exception:
    logger.warning("snapshot_selfcheck_failed")
auth_manager = AuthManager()

PLAN_PATHS = {"/plan_trip", "/chat_plan", "/api/plan/stream"}
AUTH_PATHS = {"/register", "/login"}


def client_ip(request: Request) -> str:
    """默认取直连地址；只有带 nginx 注入标记时才信任 X-Forwarded-For。"""
    marker = request.headers.get(settings.proxy_trust_header, "")
    if marker == settings.proxy_trust_value:
        xff = request.headers.get("X-Forwarded-For", "")
        if xff:
            # nginx 用 $remote_addr 覆盖写入；取最后一段，防止上游追加伪造段
            return xff.split(",")[-1].strip()
    return request.client.host if request.client else "unknown"


@app.middleware("http")
async def request_context_middleware(request: Request, call_next):
    request_id = request.headers.get("X-Request-ID") or str(uuid.uuid4())
    request.state.request_id = request_id
    start = time.time()

    # API Key鉴权: 公开端点(/,/health,/register,/login)不校验, 其余需X-API-Key
    _path = request.url.path

    if settings.rate_limit_enabled:
        _ip = client_ip(request)
        _wl = {x.strip() for x in settings.rate_limit_whitelist.split(",") if x.strip()}
        if _ip not in _wl:
            _ok_limit, _retry, _msg = True, 0, "请求过于频繁，请稍后再试"
            if _path in PLAN_PATHS:
                _ok_limit, _retry = ratelimit.minute_limiter.allow(f"m:{_ip}", settings.rate_plan_per_minute, 60)
                if _ok_limit:
                    _ok_limit, _retry = ratelimit.minute_limiter.allow(f"d:{_ip}", settings.rate_plan_per_day, 86400)
                if _ok_limit:
                    _, _tokens = ratelimit.token_budget.used("all")
                    if _tokens >= settings.daily_token_budget:
                        _ok_limit, _retry, _msg = False, 60, "今日额度已用完"
            elif _path in AUTH_PATHS:
                _ok_limit, _retry = ratelimit.hour_limiter.allow(f"h:{_ip}", settings.rate_auth_per_hour, 3600)
            if not _ok_limit:
                observability.metrics.record_rate_limited()
                _resp = _error("rate_limited", _msg, request_id, status_code=429)
                _resp.headers["Retry-After"] = str(max(1, _retry))
                return _resp

    _public = _path in {"/", "/health", "/register", "/login"} or _path == "/static" or _path.startswith("/static/")
    if settings.api_key_enabled and not _public:
        provided = request.headers.get("X-API-Key", "")
        if provided != settings.api_key_value:
            return _error("unauthorized", "API Key 无效", request_id, status_code=401)

    try:
        response = await call_next(request)
        response.headers["X-Request-ID"] = request_id
        elapsed_ms = round((time.time() - start) * 1000, 2)
        ok = response.status_code < 400
        observability.metrics.record(elapsed_ms, ok)
        logger.info(
            "request method=%s path=%s status=%s elapsed_ms=%s ok=%s",
            request.method,
            request.url.path,
            response.status_code,
            elapsed_ms,
            ok,
            extra={
                "request_id": request_id,
                "ip": client_ip(request),
                "path": request.url.path,
                "method": request.method,
                "status": response.status_code,
                "elapsed_ms": elapsed_ms,
                "ok": ok,
            },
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
# ═══════════════════════════════════════════════════════════════
# POST /api/plan/stream — SSE 流式规划
# 事件：status / token / data / error / done；心跳以 ": ping" 注释发送
# ═══════════════════════════════════════════════════════════════
@app.post("/api/plan/stream")
async def plan_stream(query: ChatQuery, request: Request):
    conversation_id = query.conversation_id or query.session_id
    if not conversation_id:
        return _error("bad_request", "conversation_id 不能为空", request.state.request_id, status_code=400)

    _ip = client_ip(request)
    if not ratelimit.stream_concurrency.acquire(_ip, settings.stream_max_per_ip):
        _resp = _error("rate_limited", "并发连接数已达上限，请稍后再试", request.state.request_id, status_code=429)
        _resp.headers["Retry-After"] = "10"
        return _resp

    state = session_skill.get_or_create_by_conversation(conversation_id)
    state.history.append({"role": "user", "content": query.message})
    if query.depart_date:
        state.depart_date = query.depart_date
    if query.preference:
        state.preference = query.preference
    if query.people_count:
        state.people_count = query.people_count

    initial = {
        "message": query.message,
        "history": list(state.history),
        "context": {
            "origin": state.origin,
            "destination": state.destination,
            "depart_date": state.depart_date,
            "people_count": state.people_count,
            "preference": state.preference,
            "intent": state.intent,
        },
    }

    loop = asyncio.get_running_loop()
    queue: "asyncio.Queue" = asyncio.Queue()
    cancel = threading.Event()
    pieces = []
    acc: Dict[str, Any] = {}

    def put(kind, payload):
        asyncio.run_coroutine_threadsafe(queue.put((kind, payload)), loop)

    def on_delta(text: str) -> None:
        if cancel.is_set():
            return
        pieces.append(text)
        put("token", {"text": text})

    def build_payload(plan: Dict[str, Any]) -> Dict[str, Any]:
        """data 事件的内容：页面据此渲染推荐卡片、住宿和车次表。"""
        all_trains = list(plan.get("all_trains") or [])
        sources = (plan.get("analysis") or {}).get("data_sources") or {}
        trip = acc.get("trip")
        return {
            "source": sources.get("ticket", "unavailable"),
            "price_source": sources.get("price", "unavailable"),
            "poi_source": sources.get("poi", "unavailable"),
            "captured_at": plan.get("ticket_captured_at", ""),
            "ticket_date": plan.get("ticket_date"),
            "route_summary": plan.get("route_summary"),
            "classic_train": plan.get("classic_train"),
            "train_total": len(all_trains),
            "all_trains": all_trains,
            "nearby_hotels": plan.get("nearby_hotels", []),
            "nearby_foods": plan.get("nearby_foods", []),
            "nearby_attractions": plan.get("nearby_attractions", []),
            "tips": plan.get("tips", []),
            # 与 /chat_plan 对齐：前端流式结束后直接渲染推荐卡片，不必再调一次接口
            "top_trains": plan.get("top_trains", []),
            "depart_window": plan.get("depart_window"),
            "window_relaxed": bool(plan.get("window_relaxed")),
            "ticket_note": plan.get("ticket_note", ""),
            "preference": getattr(trip, "preference", "") or "",
        }

    def worker() -> None:
        cb_token = streaming.DELTA_CB.set(on_delta)
        cancel_token = streaming.CANCEL.set(cancel)
        sent_plan = False

        def send_data(plan: Dict[str, Any]) -> Dict[str, Any]:
            """方案只推一次，且必须在第一个字之前到达：推荐卡片先出现，正文在其下方逐字输出。"""
            nonlocal sent_plan
            payload = build_payload(plan)
            if not sent_plan and not cancel.is_set():
                sent_plan = True
                put("data", payload)
            return payload

        try:
            for update in workflow.graph.stream(initial, stream_mode="updates"):
                if cancel.is_set():
                    logger.info("stream_cancelled phase=node")
                    break
                for node, delta in (update or {}).items():
                    if node.startswith("__"):
                        continue
                    if isinstance(delta, dict):
                        acc.update(delta)
                    # 汇总节点一完成就先把方案推给前端，不必等大模型把正文写完
                    if node == "plan_assemble_agent" and isinstance(delta, dict) and delta.get("plan"):
                        send_data(delta["plan"])
                    put("status", {"node": node})
            if cancel.is_set():
                return
            plan = acc.get("plan") or {}
            payload = send_data(plan)
            text = "".join(pieces)
            if not text:
                text = acc.get("assistant_text") or ""
                if text:
                    pieces.append(text)
                    put("token", {"text": text})
            if acc.get("error"):
                put("error", {"code": "node_failed", "message": "部分节点执行失败，结果可能不完整", "detail": str(acc["error"])[:200]})
            # 落库：文本 = 推给前端的片段拼接结果；结构化方案存进 meta，重新打开会话时卡片和车次表还在
            state.history.append({"role": "assistant", "content": text})
            session_skill.save(conversation_id, state)
            storage.save_state(conversation_id, state)
            storage.add_message(conversation_id, "user", query.message)
            meta = None
            if payload["train_total"] or payload["nearby_hotels"]:
                meta = {"plan": {**payload, "all_trains": payload["all_trains"][:60]}}
            storage.add_message(conversation_id, "assistant", text, meta)
        except Exception as exc:
            logger.exception("stream_failed")
            put("error", {"code": "stream_failed", "message": "生成失败，请稍后重试", "detail": str(exc)[:200]})
        finally:
            streaming.DELTA_CB.reset(cb_token)
            streaming.CANCEL.reset(cancel_token)
            try:
                ratelimit.stream_concurrency.release(client_ip(request))
            except Exception:
                pass
            put("done", {"conversation_id": conversation_id, "chars": len("".join(pieces))})

    thread = threading.Thread(target=worker, name="plan-stream", daemon=True)
    thread.start()

    async def event_gen():
        seq = 0
        try:
            while True:
                if await request.is_disconnected():
                    cancel.set()
                    logger.info("stream_client_disconnected conversation_id=%s", conversation_id)
                    break
                try:
                    kind, payload = await asyncio.wait_for(queue.get(), timeout=10)
                except asyncio.TimeoutError:
                    yield streaming.HEARTBEAT
                    continue
                seq += 1
                yield streaming.format_event(seq, kind, payload)
                if kind == "done":
                    break
        except asyncio.CancelledError:
            # uvicorn 在客户端断开时会取消生成器；这里记录并通知工作线程停止
            cancel.set()
            logger.info("stream_client_disconnected conversation_id=%s", conversation_id)
            raise
        finally:
            cancel.set()

    headers = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no", "Connection": "keep-alive"}
    return StreamingResponse(event_gen(), media_type="text/event-stream", headers=headers)


@app.get("/admin/stats")
def admin_stats(request: Request) -> Any:
    provided = request.headers.get("X-API-Key", "")
    if not settings.api_key_value or not hmac.compare_digest(provided, settings.api_key_value):
        return _error("unauthorized", "API Key 无效", request.state.request_id, status_code=401)
    import cache as cache_mod

    data = dict(observability.metrics.stats())
    cost, tokens = ratelimit.token_budget.used("all")
    data.update({
        "tokens": int(tokens),
        "cost": round(cost, 6),
        "cache": {
            "ticket": cache_mod.ticket_cache.stats(),
            "poi": cache_mod.poi_cache.stats(),
        },
    })
    return _ok(request.state.request_id, data)


@app.get("/health")
def health(request: Request) -> Dict[str, Any]:
    import snapshot as snapshot_store
    from datetime import date

    today = date.today().isoformat()
    dates = sorted(snapshot_store.available_dates())
    data = {
        "ok": True,
        "env": settings.app_env,
        "version": settings.app_version,
        "commit": settings.git_commit or os.getenv("GIT_COMMIT", ""),
        "llm_enabled": llm_skill.enabled(),
        "mcp_ticket_enabled": orc.ticket.mcp_client is not None,
        "mcp_ticket_ping": mcp_12306.health_ping() if mcp_12306.enabled() else False,
        "amap_api_enabled": orc.map.enabled(),
        "workflow_engine": "langgraph",
        "snapshot_today": today in dates,
        "snapshot_dates": len(dates),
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
    # 角色由服务端固定：客户端不能伪造 assistant 消息
    storage.add_message(payload.conversation_id, "user", payload.content)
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
        # 节点异常不能让调用方误以为一切正常
        if final_state.get("error"):
            plan["error"] = final_state["error"]
            plan.setdefault("tips", []).append("部分节点执行失败，结果可能不完整。")
        storage.save_state(conversation_id, state)
        return _ok(request.state.request_id, plan)
    except Exception as exc:
        logger.exception("chat_plan failed", extra={"request_id": request.state.request_id})
        raise HTTPException(status_code=500, detail=f"chat_plan_failed: {exc}") from exc
