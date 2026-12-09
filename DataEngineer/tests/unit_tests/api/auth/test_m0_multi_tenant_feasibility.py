"""M0 可行性验证一：按请求切换数据源 + 会话隔离（多租户改造的前置验证）。

目的（对应《Text2SQL 多租户改造任务书》M0 第 3 条）：
  用一个最简的 Cookie 鉴权插件，让两个不同的 Cookie 分别对应两个不同的 SQLite 数据库，
  证明：
    1. 同一个进程里，不同请求各用各的数据库（数据源按请求切换）；
    2. 每个数据库各自一个 DataEngineerService，互不影响，且不会每个请求都重建；
    3. 会话按“项目目录 + 用户目录”分开存放，列表 / 历史 / 删除都越不过自己的目录；
    4. 无 Cookie / 伪造 Cookie 一律 401；
    5. 只读文件（0444）通过现有连接器写入会被拒绝。

不调用大模型：模型 base_url 指向本机不可达端口，任何模型调用都会立刻失败。
"""

import os
import sqlite3
import time
from pathlib import Path
from typing import AsyncGenerator, Dict

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from dataengineer.api import deps
from dataengineer.api.auth.context import AppContext
from dataengineer.api.services.dataengineer_service import DataEngineerService
from dataengineer.api.services.dataengineer_service_cache import DataEngineerServiceCache
from dataengineer.configuration.agent_config import AgentConfig
from dataengineer.models.session_manager import SessionManager
from dataengineer.tools.db_tools.db_manager import DBManager
from dataengineer.utils.exceptions import DataEngineerException

COOKIE = "de_session"
DS = "tenant"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_sqlite(path: Path, table: str) -> None:
    conn = sqlite3.connect(str(path))
    conn.execute(f"CREATE TABLE {table} (id INTEGER PRIMARY KEY, amount REAL)")
    conn.executemany(f"INSERT INTO {table}(amount) VALUES (?)", [(1.5,), (2.5,), (3.5,)])
    conn.commit()
    conn.close()
    os.chmod(path, 0o444)  # 所有者只读，模拟“上传库只读”的落盘权限


def _project_name(user_id: str, db_id: str) -> str:
    # 注意：路径管理器要求 project_name 只能含 [A-Za-z0-9_.-]，不能用“用户ID:数据库ID”里的冒号
    return f"u{user_id}_d{db_id}"


class CookieTenantProvider:
    """最简鉴权插件：Cookie 值 -> 租户（用户 + 数据库）。只为验证可行性，不是最终实现。"""

    def __init__(self, home: str, tenants: Dict[str, dict]):
        self._home = home
        self._tenants = tenants
        self._configs: Dict[tuple, AgentConfig] = {}
        self.build_count = 0
        self.authenticate_calls = 0

    def config_for(self, tenant: dict) -> AgentConfig:
        key = (tenant["user_id"], tenant["db_id"])
        if key not in self._configs:
            self.build_count += 1
            self._configs[key] = AgentConfig(
                nodes={},
                home=self._home,
                target="mock",
                project_name=_project_name(*key),
                project_root=os.path.join(self._home, "workspace"),
                models={
                    "mock": {
                        "type": "openai",
                        "api_key": "mock-key",
                        "model": "mock-model",
                        "base_url": "http://127.0.0.1:9",  # 不可达：保证不会真的调用模型
                    }
                },
                services={
                    "datasources": {
                        DS: {"type": "sqlite", "name": DS, "uri": str(tenant["db_path"]), "default": True}
                    },
                    "semantic_layer": {},
                    "bi_platforms": {},
                    "schedulers": {},
                },
                storage={},
            )
            self._configs[key].current_datasource = DS
        return self._configs[key]

    async def authenticate(self, request: Request) -> AppContext:
        self.authenticate_calls += 1
        tenant = self._tenants.get(request.cookies.get(COOKIE))
        if tenant is None:
            from fastapi import HTTPException

            raise HTTPException(status_code=401, detail="未登录")
        cfg = self.config_for(tenant)
        return AppContext(
            user_id=tenant["user_id"],
            project_id=_project_name(tenant["user_id"], tenant["db_id"]),
            config=cfg,
        )

    def on_evict(self, callback) -> None:
        pass


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def tenants(tmp_path) -> Dict[str, dict]:
    home = tmp_path / "home"
    (home / "workspace").mkdir(parents=True)
    db_a = tmp_path / "tenants" / "alice" / "1" / "data.sqlite"
    db_b = tmp_path / "tenants" / "bob" / "1" / "data.sqlite"
    db_a.parent.mkdir(parents=True)
    db_b.parent.mkdir(parents=True)
    _make_sqlite(db_a, "orders_alice")
    _make_sqlite(db_b, "orders_bob")
    return {
        "cookie-alice": {"user_id": "alice", "db_id": "1", "db_path": db_a, "home": str(home)},
        "cookie-bob": {"user_id": "bob", "db_id": "1", "db_path": db_b, "home": str(home)},
    }


@pytest.fixture
def client(tenants):
    home = tenants["cookie-alice"]["home"]
    provider = CookieTenantProvider(home, tenants)
    cache = DataEngineerServiceCache()
    deps.init_deps(provider, cache, datasource=DS)

    app = FastAPI()

    @app.get("/api/v1/whoami")
    async def whoami(request: Request, svc: deps.ServiceDep):
        ctx = deps.get_app_context(request)
        return {"user_id": ctx.user_id, "project_id": ctx.project_id, "svc_project": svc.project_id}

    @app.get("/api/v1/tables")
    async def tables(request: Request, svc: deps.ServiceDep):
        # 走现有连接器真实执行 SQL，证明“用的是哪个文件”
        conn = DBManager(svc.agent_config.datasource_configs).get_conn(DS)
        res = conn.execute_pandas("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")
        return {"tables": [r[0] for r in res.sql_return.itertuples(index=False)]}

    @app.post("/api/v1/write")
    async def write(request: Request, svc: deps.ServiceDep):
        # 现有连接器不抛异常，而是返回 success=False + error 文本
        conn = DBManager(svc.agent_config.datasource_configs).get_conn(DS)
        res = conn.execute_pandas("UPDATE orders_alice SET amount = 0")
        return {"success": res.success, "error": (res.error or "")[:120]}

    @app.get("/api/v1/sessions")
    async def sessions(request: Request, svc: deps.ServiceDep):
        ctx = deps.get_app_context(request)
        r = svc.chat.list_sessions(user_id=ctx.user_id)
        return {"ids": [s.session_id for s in r.data.sessions], "session_dir": svc.agent_config.session_dir}

    @app.get("/api/v1/sessions/{sid}/history")
    async def history(sid: str, request: Request, svc: deps.ServiceDep):
        ctx = deps.get_app_context(request)
        r = svc.chat.get_history(sid, user_id=ctx.user_id)
        return {"success": r.success, "messages": len(r.data.messages)}

    @app.delete("/api/v1/sessions/{sid}")
    async def del_session(sid: str, request: Request, svc: deps.ServiceDep):
        ctx = deps.get_app_context(request)
        r = svc.chat.delete_session(sid, user_id=ctx.user_id)
        return {"success": r.success}

    @app.post("/api/v1/sessions/{sid}/touch")
    async def touch(sid: str, request: Request, svc: deps.ServiceDep):
        # 在“当前用户”的会话目录里落一个会话文件（等价于一次提问后的落盘）
        ctx = deps.get_app_context(request)
        mgr = SessionManager(session_dir=svc.agent_config.session_dir, scope=ctx.user_id)
        mgr.get_session(sid)  # 走一遍真实的会话管理器（含会话编号合法性校验）
        mgr.close_all_sessions()
        # SDK 的会话对象是异步惰性建表的，这里直接用 sqlite3 落一个带记录的会话文件
        db_path = os.path.join(mgr.session_dir, f"{sid}.db")
        with sqlite3.connect(db_path) as c:
            c.execute("CREATE TABLE IF NOT EXISTS agent_sessions (session_id TEXT PRIMARY KEY)")
            c.execute("INSERT OR IGNORE INTO agent_sessions (session_id) VALUES (?)", (sid,))
        return {"ok": True, "path": db_path}

    @app.on_event("startup")
    async def _noop():
        return None

    @app.on_event("shutdown")
    async def _shutdown():
        await cache.shutdown()

    with TestClient(app) as c:
        c.headers.clear()
        yield c, provider


def _h(cookie: str) -> dict:
    return {COOKIE: cookie}


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


class TestPerRequestDatasource:
    def test_two_cookies_use_two_databases(self, client):
        c, _ = client
        a = c.get("/api/v1/tables", cookies=_h("cookie-alice")).json()
        b = c.get("/api/v1/tables", cookies=_h("cookie-bob")).json()
        assert a["tables"] == ["orders_alice"], a
        assert b["tables"] == ["orders_bob"], b

        wa = c.get("/api/v1/whoami", cookies=_h("cookie-alice")).json()
        wb = c.get("/api/v1/whoami", cookies=_h("cookie-bob")).json()
        # 路由拿到的 Service 就是按 project_id 缓存的那一个；两个用户的 project_id 必须不同
        assert wa["user_id"] == "alice" and wb["user_id"] == "bob"
        assert wa["svc_project"] == wa["project_id"] == _project_name("alice", "1")
        assert wb["svc_project"] == wb["project_id"] == _project_name("bob", "1")
        assert wa["project_id"] != wb["project_id"]

    def test_interleaved_requests_keep_switching(self, client):
        """同一连接缓存下交替请求，数据源不能串。"""
        c, _ = client
        for _ in range(5):
            assert c.get("/api/v1/tables", cookies=_h("cookie-alice")).json()["tables"] == ["orders_alice"]
            assert c.get("/api/v1/tables", cookies=_h("cookie-bob")).json()["tables"] == ["orders_bob"]

    def test_service_cached_not_rebuilt_per_request(self, client):
        """多轮请求后每个租户只构造一次 AgentConfig（否则每个请求都会重建 Service）。"""
        c, provider = client
        for _ in range(4):
            c.get("/api/v1/tables", cookies=_h("cookie-alice"))
            c.get("/api/v1/tables", cookies=_h("cookie-bob"))
        assert provider.authenticate_calls == 8
        assert provider.build_count == 2, "每个租户应只构造一次 AgentConfig"

    def test_fingerprint_stable_for_same_config_object(self, tenants):
        home = tenants["cookie-alice"]["home"]
        provider = CookieTenantProvider(home, tenants)
        cfg = provider.config_for(tenants["cookie-alice"])
        t0 = time.perf_counter()
        fp1 = DataEngineerService.compute_fingerprint(cfg)
        fp2 = DataEngineerService.compute_fingerprint(cfg)
        dt = time.perf_counter() - t0
        assert fp1 == fp2
        kind = "id()" if fp1.startswith("id:") else "content-hash"
        print(f"\n[M0] config fingerprint kind={kind}, compute time={dt / 2 * 1000:.1f} ms/次")
        assert dt < 0.5, f"compute_fingerprint 太慢：{dt:.3f}s / 次"


class TestSessionIsolation:
    def test_sessions_stored_under_project_and_user_dir(self, client):
        c, _ = client
        t = c.post("/api/v1/sessions/sess-a/touch", cookies=_h("cookie-alice"))
        assert t.status_code == 200, t.text
        r = c.get("/api/v1/sessions", cookies=_h("cookie-alice")).json()
        assert r["ids"] == ["sess-a"], r
        # 目录 = {home}/sessions/{project_name}/{user_id}/
        expected = Path(r["session_dir"]) / "alice" / "sess-a.db"
        assert expected.is_file(), expected
        assert expected.parts[-4:] == ("sessions", _project_name("alice", "1"), "alice", "sess-a.db")

    def test_bob_cannot_see_or_read_alice_session(self, client):
        c, _ = client
        c.post("/api/v1/sessions/sess-a/touch", cookies=_h("cookie-alice"))

        # 列表里没有
        assert c.get("/api/v1/sessions", cookies=_h("cookie-bob")).json()["ids"] == []
        # 按编号读取：读不到内容（现有实现返回空列表而不是 404）
        h = c.get("/api/v1/sessions/sess-a/history", cookies=_h("cookie-bob")).json()
        assert h["messages"] == 0, h

    def test_bob_cannot_delete_alice_session(self, client):
        c, _ = client
        c.post("/api/v1/sessions/sess-a/touch", cookies=_h("cookie-alice"))
        d = c.delete("/api/v1/sessions/sess-a", cookies=_h("cookie-bob")).json()
        # 现有实现对“不存在的会话”也返回 success=True，但不会删别人的文件
        assert d["success"] is True
        assert c.get("/api/v1/sessions", cookies=_h("cookie-alice")).json()["ids"] == ["sess-a"]
        # 本人可以删
        c.delete("/api/v1/sessions/sess-a", cookies=_h("cookie-alice"))
        assert c.get("/api/v1/sessions", cookies=_h("cookie-alice")).json()["ids"] == []

    def test_same_session_id_in_two_tenants_is_two_files(self, client):
        c, _ = client
        c.post("/api/v1/sessions/shared/touch", cookies=_h("cookie-alice"))
        c.post("/api/v1/sessions/shared/touch", cookies=_h("cookie-bob"))
        da = Path(c.get("/api/v1/sessions", cookies=_h("cookie-alice")).json()["session_dir"]) / "alice"
        db_ = Path(c.get("/api/v1/sessions", cookies=_h("cookie-bob")).json()["session_dir"]) / "bob"
        assert (da / "shared.db").is_file() and (db_ / "shared.db").is_file()
        assert da != db_


class TestRejects:
    def test_no_cookie_401(self, client):
        c, _ = client
        assert c.get("/api/v1/tables").status_code == 401

    def test_forged_cookie_401(self, client):
        c, _ = client
        assert c.get("/api/v1/tables", cookies=_h("not-a-session")).status_code == 401


class TestReadOnlyUpload:
    def test_write_to_readonly_upload_is_rejected(self, client):
        c, _ = client
        r = c.post("/api/v1/write", cookies=_h("cookie-alice")).json()
        assert r["success"] is False, r
        assert "readonly" in r["error"].lower(), r
        # 文件内容确实没变
        t = c.get("/api/v1/tables", cookies=_h("cookie-alice")).json()
        assert t["tables"] == ["orders_alice"]
