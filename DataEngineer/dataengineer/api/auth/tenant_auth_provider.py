"""Login-cookie based AuthProvider for the multi-tenant Text-to-SQL service.

Flow of ``authenticate(request)`` (one call per API request, after ``tenant_guard``):

1. Read the session cookie, look its SHA-256 up in ``login_tokens`` → 401 if unknown/expired.
2. Read the "current database" cookie, check in ``databases`` that it belongs to the
   current user and is ``ready`` → 403 otherwise.
3. Build an ``AgentConfig`` for that database: everything (models, nodes, storage ...)
   comes from the base ``agent.yml``; only the datasource (the tenant's read-only
   SQLite file) and ``project_name`` are swapped, so sessions and vector indexes
   land in ``{home}/sessions/<project>/`` and ``{home}/data/<project>/``.
4. Return ``AppContext(user_id, project_id, config)`` — ``deps.py`` then serves the
   request through the ``DataEngineerService`` cached for that ``project_id``.

Identity is taken ONLY from the cookie; any user id sent by the client is ignored.
"""

import copy
import os
import sqlite3
import threading
from typing import Any, Dict, List, Optional, Tuple

from fastapi import HTTPException, Request
from starlette.concurrency import run_in_threadpool

from dataengineer.api.auth.context import AppContext
from dataengineer.configuration.agent_config import AgentConfig
from dataengineer.configuration.agent_config_loader import load_agent_config_parts
from dataengineer.tenant import store as tenant_store
from dataengineer.tenant.security import hash_token
from dataengineer.utils.loggings import get_logger

logger = get_logger(__name__)

SESSION_COOKIE = "de_session"
DB_COOKIE = "de_db"
SESSION_MAX_AGE = tenant_store.SESSION_TTL_HOURS * 3600
TENANT_DATASOURCE = "tenant"

# Provisional schema budget; the 30-table performance test will tune these.
MAX_SCOPE_TABLES = 30
MAX_SCOPE_SCHEMA_CHARS = 20000


class ScopeUnavailable(RuntimeError):
    pass


class ScopeTooLarge(RuntimeError):
    pass
DEFAULT_TENANTS_DIR = "/data/tenants"
DB_FILE_NAME = "data.sqlite"

UNAUTHENTICATED_MSG = "未登录或登录已过期，请重新登录"
NO_DATABASE_MSG = "当前数据库不可用，请先选择一个可用的数据库"


def project_name_for(user_id: int, db_id: int) -> str:
    """Project id used for service cache keys and directory names.

    The path manager only accepts ``[A-Za-z0-9_.-]``, so the task book's
    ``用户ID:数据库ID`` is spelled ``u<用户ID>_d<数据库ID>``.
    """
    return f"u{int(user_id)}_d{int(db_id)}"


class TenantAuthProvider:
    """AuthProvider implementation backed by MySQL + per-tenant SQLite files."""

    def __init__(
        self,
        tenants_dir: str = DEFAULT_TENANTS_DIR,
        base_config: str = "",
        home: Optional[str] = None,
    ):
        self.tenants_dir = os.path.abspath(tenants_dir)
        # Where sessions / vector indexes of tenants go. Resolution order (see
        # ``build_config``): explicit ``home`` kwarg > ``agent.home`` from agent.yml >
        # ``{parent of tenants_dir}/.dataengineer``. The latter two normally point at
        # the data volume (``/data/.dataengineer``); the library default
        # ``~/.dataengineer`` would live inside the container and vanish on redeploy.
        self.home = home
        self._base_config = base_config
        self._base_lock = threading.Lock()
        self._base_parts: Optional[Tuple[Dict[str, Any], Dict[str, Any]]] = None
        self._config_lock = threading.Lock()
        self._configs: Dict[Tuple[int, int], AgentConfig] = {}
        self._evict = None
        try:
            tenant_store.get_store().init_schema()
        except tenant_store.TenantStoreError as e:
            # Do not crash the whole API at boot; every tenant request will answer 503
            # until MySQL is reachable again.
            logger.error(f"Tenant store not available at startup: {e}")

    # -- session -------------------------------------------------------------

    def resolve_session(self, token: Optional[str]) -> Optional[Dict[str, Any]]:
        """Cookie value → ``{user_id, username, expires_at}`` or ``None``."""
        if not token or len(token) > 200:
            return None
        return tenant_store.get_store().get_user_by_token(hash_token(token))

    # -- per-tenant configuration --------------------------------------------

    def db_path(self, user_id: int, db_id: int) -> str:
        """``{tenants_dir}/<用户ID>/<数据库ID>/data.sqlite`` — built from ints only."""
        return os.path.join(self.tenants_dir, str(int(user_id)), str(int(db_id)), DB_FILE_NAME)

    def _load_base_parts(self) -> Tuple[Dict[str, Any], Dict[str, Any]]:
        with self._base_lock:
            if self._base_parts is None:
                self._base_parts = load_agent_config_parts(config=self._base_config)
            return self._base_parts

    def build_config(self, user_id: int, db_id: int, db_path: str) -> AgentConfig:
        """Fresh ``AgentConfig`` for one tenant database (no caching; see ``config_for``)."""
        nodes, raw = self._load_base_parts()
        raw = copy.deepcopy(raw)
        raw["home"] = (
            self.home
            or raw.get("home")
            or os.path.join(os.path.dirname(self.tenants_dir), ".dataengineer")
        )
        raw["project_name"] = project_name_for(user_id, db_id)
        services = dict(raw.get("services") or {})
        services["datasources"] = {
            TENANT_DATASOURCE: {"type": "sqlite", "name": TENANT_DATASOURCE, "uri": db_path, "default": True}
        }
        raw["services"] = services
        config = AgentConfig(nodes=copy.deepcopy(nodes), **raw)
        config.current_datasource = TENANT_DATASOURCE
        return config

    def scope_db_rows(self, user_id: int, scope_db_id: Optional[int] = None) -> List[Dict[str, Any]]:
        """Return this user's ready database rows in scope (server-derived)."""
        store = tenant_store.get_store()
        if scope_db_id is not None:
            rows = [store.get_database(int(user_id), int(scope_db_id))]
            rows = [r for r in rows if r]
        else:
            rows = [r for r in store.list_databases(int(user_id)) if r["status"] == tenant_store.DB_STATUS_READY]
        out = []
        for row in rows:
            path = self.db_path(int(user_id), int(row["db_id"]))
            if row["status"] == tenant_store.DB_STATUS_READY and os.path.isfile(path):
                out.append(row)
        if not out:
            raise ScopeUnavailable("当前没有可用的数据库，请先选择一个")
        return out

    def _schema_context(self, user_id: int, rows: List[Dict[str, Any]], multi: bool) -> str:
        parts: List[str] = []
        table_count = 0
        aliases: List[str] = []
        for row in rows:
            db_id = int(row["db_id"])
            alias = f"db_{db_id}"
            aliases.append(f"{alias}={row['name']}")
            path = self.db_path(int(user_id), db_id)
            conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
            try:
                tables = [
                    r[0]
                    for r in conn.execute(
                        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
                    )
                ]
                for table in tables:
                    table_count += 1
                    safe = table.replace('"', '""')
                    cols = conn.execute(f'PRAGMA table_info("{safe}")').fetchall()
                    col_text = ", ".join(f"{c[1]} {c[2]}".strip() for c in cols)
                    display = f"{alias}.{table}" if multi else table
                    parts.append(f"{display}({col_text})")
            finally:
                conn.close()
        if table_count > MAX_SCOPE_TABLES:
            raise ScopeTooLarge(f"当前范围表结构过多（{table_count} 张表），请手动指定一个数据库后再提问")
        text = "\n".join(parts)
        if multi:
            text = "库别名映射：" + "；".join(aliases) + "。\n跨库查询请使用 库别名.表名。\n" + text
        if len(text) > MAX_SCOPE_SCHEMA_CHARS:
            raise ScopeTooLarge(f"当前范围表结构过大（{len(text)} 字符），请手动指定一个数据库后再提问")
        return text

    def build_scope_config(self, user_id: int, rows: List[Dict[str, Any]]) -> AgentConfig:
        """Config for a session scope: one DB (unchanged behavior) or all scoped DBs."""
        nodes, raw = self._load_base_parts()
        raw = copy.deepcopy(raw)
        raw["home"] = (
            self.home
            or raw.get("home")
            or os.path.join(os.path.dirname(self.tenants_dir), ".dataengineer")
        )
        # Stable per-user project: changing session scope must not move its history.
        raw["project_name"] = f"u{int(user_id)}"
        multi = len(rows) > 1
        first_path = self.db_path(int(user_id), int(rows[0]["db_id"]))
        ds: Dict[str, Any] = {
            "type": "sqlite",
            "name": TENANT_DATASOURCE,
            "uri": first_path,
            "default": True,
        }
        if multi:
            ds["attachments"] = [
                {"alias": f"db_{int(r['db_id'])}", "path": self.db_path(int(user_id), int(r["db_id"]))}
                for r in rows
            ]
            ds["multi"] = True
        services = dict(raw.get("services") or {})
        services["datasources"] = {TENANT_DATASOURCE: ds}
        raw["services"] = services
        config = AgentConfig(nodes=copy.deepcopy(nodes), **raw)
        config.current_datasource = TENANT_DATASOURCE
        config.schema_context = self._schema_context(int(user_id), rows, multi)
        return config

    def config_for(self, user_id: int, db_id: int, db_path: str) -> AgentConfig:
        key = (int(user_id), int(db_id))
        with self._config_lock:
            cfg = self._configs.get(key)
            if cfg is None:
                cfg = self._configs[key] = self.build_config(user_id, db_id, db_path)
            return cfg

    def forget_config(self, user_id: int, db_id: int) -> None:
        """Drop the cached config of a deleted database."""
        with self._config_lock:
            self._configs.pop((int(user_id), int(db_id)), None)

    # -- AuthProvider interface ----------------------------------------------

    async def authenticate(self, request: Request) -> AppContext:
        session = getattr(request.state, "tenant_session", None)
        if session is None:
            session = await run_in_threadpool(
                self.resolve_session, request.cookies.get(SESSION_COOKIE)
            )
            request.state.tenant_session = session
        if session is None:
            raise HTTPException(status_code=401, detail=UNAUTHENTICATED_MSG)
        user_id = int(session["user_id"])

        raw_db = request.cookies.get(DB_COOKIE)
        db_id = int(raw_db) if raw_db and raw_db.isdigit() and len(raw_db) <= 12 else None
        row = (
            await run_in_threadpool(
                tenant_store.get_store().get_database, user_id, db_id
            )
            if db_id is not None
            else None
        )
        db_path = self.db_path(user_id, db_id) if db_id is not None else ""
        if (
            row is None
            or row["status"] != tenant_store.DB_STATUS_READY
            or not os.path.isfile(db_path)
        ):
            # Not selected, not this user's, still processing, failed or file missing:
            # one generic answer, so the response does not reveal whether the id exists.
            raise HTTPException(status_code=403, detail=NO_DATABASE_MSG)

        return AppContext(
            user_id=str(user_id),
            project_id=project_name_for(user_id, db_id),
            config=self.config_for(user_id, db_id, db_path),
        )

    def on_evict(self, callback) -> None:
        self._evict = callback
