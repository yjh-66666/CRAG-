"""
API routes for Chat endpoints.

All business logic (session queries, history retrieval) is delegated to
ChatService via DataEngineerService. Routes are thin wrappers that handle HTTP
concerns only.

Streaming endpoints use the project-scoped ChatTaskManager (via
DataEngineerService.task_manager) to run the agentic loop in a background
asyncio.Task so that client disconnects do not cancel the computation.
"""

import json
from typing import Annotated, Optional

from fastapi import APIRouter, HTTPException, Path, Query, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

from dataengineer.api.constants import BUILTIN_SUBAGENTS
from dataengineer.api.deps import AppContextDep, ServiceDep, SessionServiceDep
from dataengineer.api.models.base_models import Result
from dataengineer.api.models.chat_models import (
    ResumeChatInput,
    StopChatInput,
    ToolResultData,
    ToolResultInput,
)
from dataengineer.api.models.cli_models import (
    ChatHistoryData,
    ChatModelData,
    ChatSessionData,
    CompactSessionData,
    CompactSessionInput,
    FeedbackChatInput,
    IMessageContent,
    SSEDataType,
    SSEMessageData,
    SSEMessagePayload,
    StreamChatInput,
    UserInteractionInput,
)
from dataengineer.utils.feedback_prompt import build_reaction_feedback_prompt
from dataengineer.tenant import quota
from dataengineer.tenant import store as tenant_store
from dataengineer.api.auth.tenant_guard import current_session

router = APIRouter(prefix="/api/v1/chat", tags=["chat"])


def _used_tables_from_sql(sql: str):
    if not sql:
        return []
    try:
        from sqlglot import exp, parse_one

        tree = parse_one(sql, read="sqlite")
        cte_names = {cte.alias_or_name.lower() for cte in tree.find_all(exp.CTE)}
        out = []
        for table in tree.find_all(exp.Table):
            name = table.name
            if not name or name.lower().startswith("sqlite_"):
                continue
            if name.lower() in cte_names:
                # CTE references are not physical tables.
                continue
            out.append(f"{table.db}.{name}" if table.db else name)
        return list(dict.fromkeys(out))
    except Exception:
        return []


class ChatSessionRenameInput(BaseModel):
    title: str


class ChatSessionCreateInput(BaseModel):
    title: Optional[str] = None
    scope_db_id: Optional[int] = None


class ChatSessionScopeInput(BaseModel):
    scope_db_id: Optional[int] = None


# Additional builtin subagents accepted by ``stream_chat`` beyond the canonical
# ``BUILTIN_SUBAGENTS`` set — these are wired directly in
# ``ChatTaskManager._create_node`` but are not listed as user-creatable agents
# in ``datus.api.constants``. Keep this list in sync with the dispatch branches
# in :meth:`ChatTaskManager._create_node`.
_EXTRA_BUILTIN_SUBAGENTS = {"feedback"}


def _is_valid_subagent_id(svc, subagent_id: str) -> bool:
    """Return True if *subagent_id* resolves to a builtin or custom sub-agent."""
    if subagent_id in BUILTIN_SUBAGENTS or subagent_id in _EXTRA_BUILTIN_SUBAGENTS:
        return True
    agentic_nodes = getattr(svc.agent_config, "agentic_nodes", None) or {}
    if subagent_id in agentic_nodes:
        return True
    # Custom sub-agents may be keyed by sanitized node_name with the original
    # UUID id stored under "id" — match either form.
    for entry in agentic_nodes.values():
        if isinstance(entry, dict) and entry.get("id") == subagent_id:
            return True
    return False


# ========== Stream Chat ==========


@router.post(
    "/sessions",
    summary="Create Chat Session",
    description="Create a session owned by the current user; default scope is all databases",
)
async def create_session(
    request: Request,
    body: ChatSessionCreateInput,
) -> Result[dict]:
    session = current_session(request)
    if session is None:
        raise HTTPException(status_code=401, detail="未登录或登录已过期，请重新登录")
    user_id = int(session["user_id"])
    title = (body.title or "新会话").strip() or "新会话"
    if len(title) > 200:
        raise HTTPException(status_code=400, detail="会话名称长度需在 1～200 个字符之间")
    scope = body.scope_db_id
    try:
        store = tenant_store.get_store()
        if scope is not None:
            row = store.get_database(user_id, int(scope))
            if row is None or row["status"] != tenant_store.DB_STATUS_READY:
                raise HTTPException(status_code=400, detail="数据库不可用")
        session_id = store.create_chat_session(user_id, title, scope)
    except tenant_store.TenantStoreError:
        raise HTTPException(status_code=503, detail="系统数据暂不可用，请稍后重试")
    return Result[dict](success=True, data={"session_id": session_id, "title": title, "scope_db_id": scope})


@router.patch(
    "/sessions/{session_id}/scope",
    summary="Set Session Scope",
    description="Set or clear the database scope of a session owned by the current user",
)
async def set_session_scope(
    request: Request,
    session_id: Annotated[str, Path(description="Session ID")],
    body: ChatSessionScopeInput,
) -> Result[dict]:
    session = current_session(request)
    if session is None:
        raise HTTPException(status_code=401, detail="未登录或登录已过期，请重新登录")
    user_id = int(session["user_id"])
    scope = body.scope_db_id
    try:
        store = tenant_store.get_store()
        if store.get_chat_session(user_id, session_id) is None:
            raise HTTPException(status_code=404, detail="会话不存在")
        if scope is not None:
            row = store.get_database(user_id, int(scope))
            if row is None or row["status"] != tenant_store.DB_STATUS_READY:
                raise HTTPException(status_code=400, detail="数据库不可用")
        ok = store.update_chat_session_scope(user_id, session_id, scope)
    except tenant_store.TenantStoreError:
        raise HTTPException(status_code=503, detail="系统数据暂不可用，请稍后重试")
    if not ok:
        raise HTTPException(status_code=404, detail="会话不存在")
    return Result[dict](success=True, data={"session_id": session_id, "scope_db_id": scope})


@router.get(
    "/sessions/registry",
    summary="List Chat Sessions (metadata)",
    description="List sessions recorded in chat_sessions for the current user",
)
async def list_session_registry(request: Request) -> Result[dict]:
    session = current_session(request)
    if session is None:
        raise HTTPException(status_code=401, detail="未登录或登录已过期，请重新登录")
    try:
        rows = tenant_store.get_store().list_chat_sessions(int(session["user_id"]))
    except tenant_store.TenantStoreError:
        raise HTTPException(status_code=503, detail="系统数据暂不可用，请稍后重试")
    return Result[dict](success=True, data={"sessions": rows})


@router.post(
    "/stream",
    summary="Stream Chat Message",
    description="Send chat message with streaming response (Server-Sent Events). "
    "Set subagent_id to route to a specific sub-agent.",
)
async def stream_chat(
    request: StreamChatInput,
    svc: SessionServiceDep,
    ctx: AppContextDep,
):
    sub_agent_id = request.subagent_id
    if sub_agent_id and not _is_valid_subagent_id(svc, sub_agent_id):
        raise HTTPException(
            status_code=404,
            detail=f"Subagent '{sub_agent_id}' not found",
        )

    try:
        owned = tenant_store.get_store().get_chat_session(int(ctx.user_id), request.session_id)
    except tenant_store.TenantStoreError:
        raise HTTPException(status_code=503, detail="系统数据暂不可用，请稍后重试")
    if owned is None:
        raise HTTPException(status_code=404, detail="会话不存在")

    quota.consume_or_429(ctx.user_id)
    used_tables = []
    used_injected = False

    async def generate_sse():
        nonlocal used_injected
        saw_end = False
        failed = False
        try:
            async for event in svc.chat.stream_chat(request, sub_agent_id=sub_agent_id, user_id=ctx.user_id):
                if event.event == "message":
                    try:
                        payload = event.data.model_dump().get("payload") or {}
                        for item in payload.get("content") or []:
                            if isinstance(item, dict) and item.get("type") == "call-tool":
                                tool = item.get("payload") or {}
                                if tool.get("toolName") in ("read_query", "execute_write", "execute_ddl"):
                                    sql = (tool.get("toolParams") or {}).get("sql") or ""
                                    for table in _used_tables_from_sql(sql):
                                        if table not in used_tables:
                                            used_tables.append(table)
                    except Exception:  # noqa: BLE001 - annotation must never break the stream
                        pass
                if event.event == "end":
                    if used_tables and not used_injected:
                        try:
                            used_msg = SSEMessageData(
                                type=SSEDataType.CREATE_MESSAGE,
                                payload=SSEMessagePayload(
                                    message_id=f"used_tables_{event.id}",
                                    role="assistant",
                                    content=[
                                        IMessageContent(
                                            type="markdown",
                                            payload={"content": "本次使用表：" + ", ".join(used_tables)},
                                        )
                                    ],
                                    depth=0,
                                    parent_action_id=None,
                                ),
                            )
                            yield f"id: used_{event.id}\nevent: message\ndata: {used_msg.model_dump_json()}\n\n"
                            used_injected = True
                        except Exception:  # noqa: BLE001
                            pass
                    saw_end = True
                elif event.event == "error":
                    failed = True
                elif event.event == "message":
                    # 模型/工具错误可能以 message.content[].type == "error" 的形式出现
                    try:
                        payload = event.data.model_dump().get("payload") or {}
                        for item in payload.get("content") or []:
                            if isinstance(item, dict) and item.get("type") == "error":
                                failed = True
                    except Exception:  # noqa: BLE001 - 判定失败不能影响转发
                        pass
                yield f"id: {event.id}\nevent: {event.event}\ndata: {event.data.model_dump_json()}\n\n"
        finally:
            # 失败、报错或流未正常结束的这次不计数
            if failed or not saw_end:
                quota.refund(ctx.user_id)

    return StreamingResponse(generate_sse(), media_type="text/event-stream", headers=_sse_headers())


# ========== Reaction-triggered Feedback ==========


@router.post(
    "/feedback",
    summary="Stream Feedback Agent (reaction-triggered)",
    description=(
        "Trigger the feedback agent from a reaction event (IM emoji, UI thumbs, etc.). "
        "The server builds the canonical user prompt from reaction_emoji/reference_msg/reaction_msg "
        "and routes the request to the feedback sub-agent, which copies the source session and archives reusable knowledge."
    ),
)
async def stream_chat_feedback(
    request: FeedbackChatInput,
    svc: ServiceDep,
    ctx: AppContextDep,
):
    rendered_message = build_reaction_feedback_prompt(
        reaction_emoji=request.reaction_emoji,
        reference_msg=request.reference_msg,
        reaction_msg=request.reaction_msg,
    )
    stream_input = StreamChatInput(
        **request.model_dump(
            exclude={"message", "reaction_emoji", "reference_msg", "reaction_msg"},
        ),
        message=rendered_message,
        subagent_id="feedback",
    )

    async def generate_sse():
        async for event in svc.chat.stream_chat(stream_input, sub_agent_id="feedback", user_id=ctx.user_id):
            yield f"id: {event.id}\nevent: {event.event}\ndata: {event.data.model_dump_json()}\n\n"

    return StreamingResponse(generate_sse(), media_type="text/event-stream", headers=_sse_headers())


# ========== Resume Chat ==========


@router.post(
    "/resume",
    summary="Resume Chat Session",
    description="Reconnect to a running chat task and consume events from a given cursor",
)
async def resume_chat(
    request: ResumeChatInput,
    svc: ServiceDep,
):
    task_manager = svc.task_manager
    task = task_manager.get_task(request.session_id)
    if task is None:
        return Result[dict](
            success=False,
            errorCode="TASK_NOT_FOUND",
            errorMessage="Task not found or already completed. Use the history API to retrieve messages.",
        )

    async def generate_sse():
        async for event in task_manager.consume_events(task, start_from=request.from_event_id):
            yield f"id: {event.id}\nevent: {event.event}\ndata: {event.data.model_dump_json()}\n\n"

    return StreamingResponse(generate_sse(), media_type="text/event-stream", headers=_sse_headers())


# ========== Stop Chat ==========


@router.post(
    "/stop",
    response_model=Result[dict],
    summary="Stop Chat Session",
    description="Stop a currently running chat session",
)
async def stop_chat(
    request: StopChatInput,
    svc: ServiceDep,
) -> Result[dict]:
    stopped = await svc.task_manager.stop_task(request.session_id)
    if stopped:
        return Result[dict](success=True, data={"session_id": request.session_id, "stopped": True})
    return Result[dict](
        success=False,
        errorCode="SESSION_NOT_RUNNING",
        errorMessage=f"Session {request.session_id} is not currently running",
    )


# ========== Session Management ==========


def _ensure_session_owned(svc, ctx, session_id: str) -> None:
    """Multi-tenant: a session id that is not this user's (in this database) is a 404.

    Sessions live under ``{home}/sessions/<project>/<user_id>/``; the lookup below only
    ever looks there, so another user's id simply does not exist — answer 404 instead of
    "empty history" / "deleted" so callers cannot tell ids apart by behaviour.
    """
    from dataengineer.api.deps import is_tenant_mode

    if not is_tenant_mode():
        return
    try:
        exists = svc.chat.session_exists(session_id, user_id=ctx.user_id)
    except ValueError:  # invalid session id (path characters etc.)
        exists = False
    if not exists:
        # A newly created session may not have a message file yet; the registry
        # row is still the owner check for rename/delete/history.
        try:
            row = tenant_store.get_store().get_chat_session(int(ctx.user_id), session_id)
        except tenant_store.TenantStoreError:
            row = None
        if row is None:
            raise HTTPException(status_code=404, detail="会话不存在")


@router.post(
    "/sessions/{session_id}/compact",
    response_model=Result[CompactSessionData],
    summary="Compact Chat Session",
    description="Compact chat session by summarizing conversation history",
)
async def compact_chat_session(
    session_id: Annotated[str, Path(description="Session ID to compact")],
    svc: ServiceDep,
    ctx: AppContextDep,
) -> Result[CompactSessionData]:
    _ensure_session_owned(svc, ctx, session_id)
    return await svc.chat.compact_session(CompactSessionInput(session_id=session_id), user_id=ctx.user_id)


@router.get(
    "/sessions",
    response_model=Result[ChatSessionData],
    summary="List Chat Sessions",
    description=(
        "List chat sessions. Pass subagent_id to filter by agent "
        "(use 'chat' for the default chat agent, or any builtin/custom subagent id). "
        "Omit to return every session for the user."
    ),
)
async def list_sessions(
    svc: ServiceDep,
    ctx: AppContextDep,
    subagent_id: Optional[str] = Query(
        default=None,
        description="Filter by subagent id; 'chat' selects the default chat agent",
    ),
) -> Result[ChatSessionData]:
    return svc.chat.list_sessions(user_id=ctx.user_id, subagent_id=subagent_id)


@router.delete(
    "/sessions/{session_id}",
    response_model=Result[ChatSessionData],
    summary="Delete Chat Session",
    description="Delete a chat session by ID",
)
async def delete_session(
    session_id: Annotated[str, Path(description="Session ID to delete")],
    svc: SessionServiceDep,
    ctx: AppContextDep,
) -> Result[ChatSessionData]:
    _ensure_session_owned(svc, ctx, session_id)
    result = svc.chat.delete_session(session_id, user_id=ctx.user_id)
    tenant_store.get_store().delete_chat_session(int(ctx.user_id), session_id)
    return result


@router.patch(
    "/sessions/{session_id}",
    summary="Rename Chat Session",
    description="Rename a chat session owned by the current user",
)
async def rename_session(
    request: Request,
    session_id: Annotated[str, Path(description="Session ID to rename")],
    body: ChatSessionRenameInput,
) -> Result[dict]:
    session = current_session(request)
    if session is None:
        raise HTTPException(status_code=401, detail="未登录或登录已过期，请重新登录")
    title = (body.title or "").strip()
    if not title or len(title) > 200:
        raise HTTPException(status_code=400, detail="会话名称长度需在 1～200 个字符之间")
    try:
        store = tenant_store.get_store()
        if store.get_chat_session(int(session["user_id"]), session_id) is None:
            raise HTTPException(status_code=404, detail="会话不存在")
        ok = store.rename_chat_session(int(session["user_id"]), session_id, title)
    except tenant_store.TenantStoreError:
        raise HTTPException(status_code=503, detail="系统数据暂不可用，请稍后重试")
    if not ok:
        raise HTTPException(status_code=404, detail="会话不存在")
    return Result[dict](success=True, data={"session_id": session_id, "title": title})


# ========== Chat History (GET /api/v1/history/chat?session_id=xxx) ==========


@router.get(
    "/history",
    response_model=Result[ChatHistoryData],
    summary="Get Chat History",
    description="Get full conversation messages for a chat session",
)
async def get_chat_history(
    svc: SessionServiceDep,
    ctx: AppContextDep,
    session_id: str = Query(..., description="Session ID to retrieve history for"),
) -> Result[ChatHistoryData]:
    _ensure_session_owned(svc, ctx, session_id)
    return svc.chat.get_history(session_id, user_id=ctx.user_id)


# ========== Current Chat Model ==========


@router.get(
    "/model",
    response_model=Result[ChatModelData],
    summary="Get Current Chat Model",
    description="Return the active chat model identity (type and model)",
)
async def get_chat_model(
    svc: ServiceDep,
) -> Result[ChatModelData]:
    return svc.chat.get_model()


# ========== User Interaction ==========


@router.post(
    "/user_interaction",
    response_model=Result[dict],
    summary="Submit User Interaction",
    description="Submit user's choice or input for an interactive dialog",
)
async def submit_user_interaction(
    request: UserInteractionInput,
    svc: ServiceDep,
) -> Result[dict]:
    task_manager = svc.task_manager
    task = task_manager.get_task(request.session_id)
    if task is None or task.node is None:
        return Result[dict](
            success=False,
            errorCode="SESSION_NOT_FOUND",
            errorMessage="No active task found for this session",
        )

    broker = task.node.interaction_broker
    if not broker:
        return Result[dict](
            success=False,
            errorCode="BROKER_NOT_FOUND",
            errorMessage="Interaction broker not found for this session",
        )

    # Validate: each answer must be non-empty
    if not request.input or any(len(ans) == 0 for ans in request.input):
        return Result[dict](
            success=False,
            errorCode="INVALID_INPUT",
            errorMessage="Each answer must contain at least one value",
        )

    # Convert List[List[str]] → broker format
    # Single-element lists unwrap to string, multi-element stay as list
    answers = [ans[0] if len(ans) == 1 else ans for ans in request.input]
    if len(answers) == 1:
        answer = answers[0]
        user_choice = json.dumps(answer) if isinstance(answer, list) else answer
    else:
        user_choice = json.dumps(answers)
    success = await broker.submit(request.interaction_key, user_choice)
    return Result[dict](
        success=success,
        data={"interaction_key": request.interaction_key, "submitted": success},
    )


# ========== Tool Result ==========


@router.post(
    "/tool_result",
    response_model=Result[ToolResultData],
    summary="Submit Tool Execution Result",
    description="Receive tool execution result from frontend after filesystem operation",
)
async def submit_tool_result(
    request: ToolResultInput,
    svc: ServiceDep,
) -> Result[ToolResultData]:
    """Receive tool execution result from frontend."""
    task_manager = svc.task_manager
    task = task_manager.get_task(request.session_id) if request.session_id else None
    if not task or not task.node:
        return Result[ToolResultData](
            success=False,
            errorCode="TASK_NOT_FOUND",
            errorMessage="No active task found for this session",
        )

    await task.node.tool_channel.publish(request.call_tool_id, request.tool_result.model_dump())
    return Result[ToolResultData](
        success=True,
        data=ToolResultData(call_tool_id=request.call_tool_id, status="received"),
    )


# ========== Helpers ==========


def _sse_headers() -> dict:
    return {
        "Cache-Control": "no-cache",
        "Connection": "keep-alive",
        "Access-Control-Allow-Origin": "*",
        "Content-Type": "text/event-stream; charset=utf-8",
    }
