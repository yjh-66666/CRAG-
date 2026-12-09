"""Blanket login guard for ``/api/v1/`` when the tenant auth provider is enabled.

Except for login and register, every ``/api/v1/`` request without a valid session
cookie is answered with 401 here — including routes that do not declare
``ServiceDep`` and therefore never reach the auth plugin.

The resolved session is stashed on ``request.state.tenant_session`` so the
provider's ``authenticate`` does not query MySQL twice for the same request.
"""

import re
from typing import Optional

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from dataengineer.api.auth.tenant_auth_provider import SESSION_COOKIE, UNAUTHENTICATED_MSG
from dataengineer.tenant.store import TenantStoreError

API_PREFIX = "/api/v1/"
PUBLIC_API_PATHS = frozenset({"/api/v1/auth/login", "/api/v1/auth/register"})

# Upload endpoint: reject oversized bodies before Starlette spools them to disk.
UPLOAD_PATH = "/api/v1/databases"
UPLOAD_MAX_BODY_BYTES = 50 * 1024 * 1024 + 1024 * 1024  # file limit + multipart overhead

# Tenant product surface: these legacy endpoints are not part of the product.
# They must be answered with 404, not the old dependency's 403/405.
TENANT_BLOCKED_PATHS = frozenset(
    {
        "/api/v1/chat/feedback",
        "/api/v1/chat/resume",
        "/api/v1/chat/stop",
        "/api/v1/chat/tool_result",
        "/api/v1/chat/user_interaction",
        "/api/v1/databases/deselect",
    }
)
TENANT_BLOCKED_RE = re.compile(r"^/api/v1/databases/\d+/select$")

_STATE_KEY = "tenant_session"


def add_tenant_guard(app: FastAPI) -> None:
    @app.middleware("http")
    async def tenant_guard(request: Request, call_next):
        provider = getattr(app.state, "tenant_provider", None)
        path = request.url.path
        if provider is None or request.method == "OPTIONS":
            return await call_next(request)
        if path in TENANT_BLOCKED_PATHS or TENANT_BLOCKED_RE.match(path):
            return JSONResponse(status_code=404, content={"detail": "Not Found"})
        if not path.startswith(API_PREFIX) or path in PUBLIC_API_PATHS:
            return await call_next(request)

        if request.method == "POST" and path.rstrip("/") == UPLOAD_PATH:
            length = request.headers.get("content-length", "")
            if length.isdigit() and int(length) > UPLOAD_MAX_BODY_BYTES:
                return JSONResponse(status_code=413, content={"detail": "文件超过 50MB"})

        try:
            session = await run_in_threadpool(
                provider.resolve_session, request.cookies.get(SESSION_COOKIE)
            )
        except TenantStoreError:
            return JSONResponse(status_code=503, content={"detail": "系统数据暂不可用，请稍后重试"})
        request.state.tenant_session = session
        if session is None:
            return JSONResponse(
                status_code=401,
                content={"detail": UNAUTHENTICATED_MSG},
                headers={"Cache-Control": "no-store"},
            )
        return await call_next(request)


def current_session(request: Request) -> Optional[dict]:
    """Session resolved by the guard (``None`` when not logged in / guard disabled)."""
    return getattr(request.state, _STATE_KEY, None)
