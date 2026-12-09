"""Login / register / logout / me endpoints for the multi-tenant service.

All four live under ``/api/v1/auth/``. ``login`` and ``register`` are the only
``/api/v1/`` paths reachable without a session cookie (see ``tenant_guard``).
"""

import threading
import time
from typing import Dict, List, Optional

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, Field

from dataengineer.api.auth.tenant_auth_provider import DB_COOKIE, SESSION_COOKIE, SESSION_MAX_AGE
from dataengineer.api.auth.tenant_guard import current_session
from dataengineer.tenant import security
from dataengineer.tenant import store as tenant_store
from dataengineer.utils.loggings import get_logger

logger = get_logger(__name__)

from dataengineer.tenant import quota

router = APIRouter(prefix="/api/v1/auth", tags=["auth"])

# In-memory login throttle: single-process deployment, reset on restart is fine.
LOGIN_WINDOW_SECONDS = 15 * 60
LOGIN_MAX_FAILURES = 5
_LOGIN_LOCK = threading.Lock()
_LOGIN_FAILURES: Dict[str, List[float]] = {}


def _ensure_not_locked(username: str) -> None:
    now = time.time()
    with _LOGIN_LOCK:
        times = [
            t for t in _LOGIN_FAILURES.get(username, [])
            if now - t < LOGIN_WINDOW_SECONDS
        ]
        _LOGIN_FAILURES[username] = times
        if len(times) >= LOGIN_MAX_FAILURES:
            raise HTTPException(
                status_code=429,
                detail="登录尝试次数过多，请 15 分钟后再试",
                headers={"Retry-After": "900"},
            )


def _record_login_failure(username: str) -> None:
    now = time.time()
    with _LOGIN_LOCK:
        times = [
            t for t in _LOGIN_FAILURES.get(username, [])
            if now - t < LOGIN_WINDOW_SECONDS
        ]
        times.append(now)
        _LOGIN_FAILURES[username] = times


def _clear_login_failures(username: str) -> None:
    with _LOGIN_LOCK:
        _LOGIN_FAILURES.pop(username, None)


class RegisterRequest(BaseModel):
    username: str = Field(..., min_length=1, max_length=200)
    password: str = Field(..., min_length=1, max_length=200)


class LoginRequest(RegisterRequest):
    pass


class UserResponse(BaseModel):
    user_id: int
    username: str
    current_db_id: Optional[int] = None
    remaining_today: int = 0
    quota_limit: int = 10


class MessageResponse(BaseModel):
    success: bool
    message: str


def _store() -> tenant_store.TenantStore:
    try:
        store = tenant_store.get_store()
        # Idempotent (CREATE TABLE IF NOT EXISTS, skipped once done): register /
        # login must not depend on the auth provider having been constructed first.
        store.init_schema()
        return store
    except tenant_store.TenantStoreError as e:
        raise HTTPException(status_code=503, detail="系统数据暂不可用，请稍后重试") from e


def _run(fn, *args):
    """Map store errors to HTTP status codes."""
    try:
        return fn(*args)
    except tenant_store.DuplicateUsername as e:
        raise HTTPException(status_code=409, detail=str(e)) from e
    except tenant_store.TenantStoreError as e:
        logger.error(f"tenant store error in auth route: {e}")
        raise HTTPException(status_code=503, detail="系统数据暂不可用，请稍后重试") from e


@router.post("/register", response_model=UserResponse, status_code=201)
def register(body: RegisterRequest) -> UserResponse:
    err = security.validate_username(body.username) or security.validate_password(body.password)
    if err:
        raise HTTPException(status_code=400, detail=err)
    store = _store()
    user_id = _run(store.create_user, body.username, security.hash_password(body.password))
    return UserResponse(user_id=user_id, username=body.username)


@router.post("/login", response_model=UserResponse)
def login(body: LoginRequest, request: Request, response: Response) -> UserResponse:
    _ensure_not_locked(body.username)
    store = _store()
    user = _run(store.get_user_by_username, body.username)
    if user is None:
        security.dummy_verify()  # same timing as "wrong password"
        _record_login_failure(body.username)
        raise HTTPException(status_code=401, detail="用户名或密码错误")
    if user["disabled"]:
        raise HTTPException(status_code=403, detail="该账号已被停用")
    if not security.verify_password(body.password, user["password_hash"]):
        _record_login_failure(body.username)
        raise HTTPException(status_code=401, detail="用户名或密码错误")

    _clear_login_failures(body.username)
    token = security.new_token()
    _run(store.create_login_token, int(user["user_id"]), security.hash_token(token))
    response.set_cookie(
        key=SESSION_COOKIE,
        value=token,
        max_age=SESSION_MAX_AGE,
        httponly=True,
        samesite="lax",
        path="/",
    )
    raw_db = request.cookies.get(DB_COOKIE)
    current_db_id = int(raw_db) if raw_db and raw_db.isdigit() else None
    return UserResponse(user_id=int(user["user_id"]), username=user["username"], current_db_id=current_db_id)


@router.post("/logout", response_model=MessageResponse)
def logout(request: Request, response: Response) -> MessageResponse:
    session = current_session(request)
    token = request.cookies.get(SESSION_COOKIE)
    if session is not None and token:
        try:
            tenant_store.get_store().delete_login_token(int(session["user_id"]), security.hash_token(token))
        except tenant_store.TenantStoreError as e:
            logger.error(f"tenant store error on logout: {e}")
    response.delete_cookie(SESSION_COOKIE, path="/")
    return MessageResponse(success=True, message="已退出登录")


@router.get("/me", response_model=UserResponse)
def me(request: Request) -> UserResponse:
    session = current_session(request)
    if session is None:
        raise HTTPException(status_code=401, detail="未登录或登录已过期，请重新登录")
    raw_db = request.cookies.get(DB_COOKIE)
    current_db_id = int(raw_db) if raw_db and raw_db.isdigit() else None
    uid = int(session["user_id"])
    return UserResponse(
        user_id=uid,
        username=session["username"],
        current_db_id=current_db_id,
        remaining_today=quota.remaining(uid),
        quota_limit=quota.DAILY_LIMIT,
    )
