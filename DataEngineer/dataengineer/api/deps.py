"""FastAPI dependency injection — plugin-based auth + DataEngineerService cache."""

from typing import Annotated, Optional

from fastapi import Depends, HTTPException, Request

from dataengineer.api.auth.context import AppContext
from dataengineer.api.auth.provider import AuthProvider
from dataengineer.api.services.dataengineer_service import DataEngineerService
from dataengineer.api.services.dataengineer_service_cache import DataEngineerServiceCache
from dataengineer.configuration.agent_config_loader import load_agent_config
from dataengineer.tenant import store as tenant_store
from dataengineer.utils.loggings import get_logger

logger = get_logger(__name__)

# Module-level singletons (set during lifespan via init_deps)
_auth_provider: Optional[AuthProvider] = None
_service_cache: Optional[DataEngineerServiceCache] = None
_datasource: str = "default"
_default_source: Optional[str] = None
_default_interactive: bool = True
_stream_thinking: bool = False
_tenant_mode: bool = False

_DEFAULT_PROJECT_KEY = "default"


def init_deps(
    auth_provider: AuthProvider,
    cache: DataEngineerServiceCache,
    datasource: str = "default",
    default_source: Optional[str] = None,
    default_interactive: bool = True,
    stream_thinking: bool = False,
) -> None:
    """Initialize global auth provider and service cache.

    Called from main.py lifespan to inject dependencies.
    """
    global _auth_provider, _service_cache, _datasource, _default_source, _default_interactive, _stream_thinking
    global _tenant_mode
    _auth_provider = auth_provider
    _service_cache = cache
    _datasource = datasource
    _default_source = default_source
    _default_interactive = default_interactive
    _stream_thinking = stream_thinking
    from dataengineer.api.auth.tenant_auth_provider import TenantAuthProvider

    _tenant_mode = isinstance(auth_provider, TenantAuthProvider)
    # Wire eviction callback: auth config changes trigger cache eviction
    auth_provider.on_evict(cache.evict)


def is_tenant_mode() -> bool:
    """True when the multi-tenant (login cookie) auth provider is active."""
    return _tenant_mode


def get_service_cache() -> Optional[DataEngineerServiceCache]:
    return _service_cache


async def get_dataengineer_service(request: Request) -> DataEngineerService:
    """Primary dependency for all agent routes.

    Authenticates the request, caches the resulting ``AppContext`` on
    ``request.state`` for downstream dependencies (e.g. ``AppContextDep``),
    then returns a cached-per-project DataEngineerService. If AppContext has no
    config, loads it on-demand from YAML.
    """
    if _auth_provider is None:
        raise RuntimeError("Auth provider not initialized. Call init_deps() in lifespan.")
    if _service_cache is None:
        raise RuntimeError("Service cache not initialized. Call init_deps() in lifespan.")

    ctx: AppContext = await _auth_provider.authenticate(request)
    request.state.app_context = ctx

    expected_fp = DataEngineerService.compute_fingerprint(ctx.config) if ctx.config is not None else None
    cache_key = ctx.project_id or _DEFAULT_PROJECT_KEY

    async def _factory() -> DataEngineerService:
        # Load config on-demand if not provided by auth provider
        agent_config = ctx.config
        if agent_config is None:
            try:
                agent_config = load_agent_config(datasource=_datasource)
            except Exception as e:
                logger.error(f"Failed to load agent config for datasource '{_datasource}': {e}")
                raise RuntimeError(f"Failed to load agent config: {e}") from e

        return DataEngineerService(
            agent_config=agent_config,
            project_id=cache_key,
            default_source=_default_source,
            default_interactive=_default_interactive,
            stream_thinking=_stream_thinking,
        )

    return await _service_cache.get_or_create(cache_key, _factory, expected_fingerprint=expected_fp)


async def get_session_dataengineer_service(request: Request) -> DataEngineerService:
    """Service for a session scope, using X-Session-Id and the tenant's DB rows.

    Without the header this falls back to the legacy per-selected-database
    dependency, so non-UI callers keep working. The session row must exist and
    belong to the current user; otherwise 404.
    """
    if not _tenant_mode:
        return await get_dataengineer_service(request)
    from dataengineer.api.auth.tenant_auth_provider import (
        ScopeTooLarge,
        ScopeUnavailable,
        TenantAuthProvider,
    )

    tenant_session = getattr(request.state, "tenant_session", None)
    if tenant_session is None:
        raise HTTPException(status_code=401, detail="未登录或登录已过期，请重新登录")
    session_id = request.headers.get("X-Session-Id", "").strip()
    if not session_id:
        return await get_dataengineer_service(request)
    user_id = int(tenant_session["user_id"])
    try:
        row = tenant_store.get_store().get_chat_session(user_id, session_id)
    except tenant_store.TenantStoreError:
        raise HTTPException(status_code=503, detail="系统数据暂不可用，请稍后重试")
    if row is None:
        raise HTTPException(status_code=404, detail="会话不存在")
    scope_db_id = row.get("scope_db_id")
    provider = _auth_provider
    if not isinstance(provider, TenantAuthProvider):
        return await get_dataengineer_service(request)
    try:
        rows = provider.scope_db_rows(user_id, scope_db_id)
        config = provider.build_scope_config(user_id, rows)
    except ScopeTooLarge as e:
        raise HTTPException(status_code=400, detail=str(e))
    except ScopeUnavailable as e:
        raise HTTPException(status_code=403, detail=str(e))
    except tenant_store.TenantStoreError:
        raise HTTPException(status_code=503, detail="系统数据暂不可用，请稍后重试")

    project_id = f"u{user_id}_{'all' if scope_db_id is None else 'd' + str(scope_db_id)}"
    ctx = AppContext(user_id=str(user_id), project_id=project_id, config=config)
    request.state.app_context = ctx
    cache_key = project_id
    expected_fp = DataEngineerService.compute_fingerprint(config)

    async def _factory() -> DataEngineerService:
        return DataEngineerService(
            agent_config=config,
            project_id=cache_key,
            default_source=_default_source,
            default_interactive=_default_interactive,
            stream_thinking=_stream_thinking,
        )

    if _service_cache is None:
        raise RuntimeError("Service cache not initialized")
    return await _service_cache.get_or_create(cache_key, _factory, expected_fingerprint=expected_fp)


def get_app_context(request: Request) -> AppContext:
    """Return the ``AppContext`` cached on the request by ``get_dataengineer_service``.

    Must be used together with (and after) ``ServiceDep`` on the same route.
    """
    ctx = getattr(request.state, "app_context", None)
    if ctx is None:
        raise RuntimeError(
            "AppContext not found on request.state — ensure ServiceDep is declared before AppContextDep."
        )
    return ctx


ServiceDep = Annotated[DataEngineerService, Depends(get_dataengineer_service)]
SessionServiceDep = Annotated[DataEngineerService, Depends(get_session_dataengineer_service)]
AppContextDep = Annotated[AppContext, Depends(get_app_context)]
