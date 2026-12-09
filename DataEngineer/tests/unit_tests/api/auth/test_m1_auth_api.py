"""M1 接口测试（需要 MySQL）：注册 / 登录 / 退出 / 当前用户，以及未登录拦截。

对应《Text2SQL 多租户改造任务书》第 7 节：
  第 1 项  注册登录    第 2 项 密码存储    第 10 项 未登录被拒
另含 6.3 鉴权插件的“当前数据库归属”检查（为 M2 铺路）。

运行方式：在能访问 MySQL 的容器里执行，连接串通过环境变量 DE_MYSQL_URL 提供
（指向专门的测试库，测试会增删其中的 users / login_tokens / databases 行）。
没有该变量时整文件跳过，并在跳过原因里说明。
"""

import os
import sqlite3
import uuid
from pathlib import Path

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from dataengineer.api import deps
from dataengineer.api.auth.tenant_auth_provider import SESSION_COOKIE, DB_COOKIE, TenantAuthProvider
from dataengineer.api.auth.tenant_guard import add_tenant_guard
from dataengineer.api.routes import auth_routes
from dataengineer.api.services.dataengineer_service_cache import DataEngineerServiceCache
from dataengineer.tools.db_tools.db_manager import DBManager
from dataengineer.tenant import store as tenant_store

MYSQL_URL = os.environ.get("DE_MYSQL_URL", "")
pytestmark = pytest.mark.skipif(not MYSQL_URL, reason="需要 DE_MYSQL_URL（MySQL 测试库）才能运行 M1 接口测试")

BASE_AGENT_YML = """\
agent:
  home: {home}
  target: mock
  project_name: base_project
  models:
    mock:
      type: openai
      api_key: mock-key
      model: mock-model
      base_url: http://127.0.0.1:9
  services:
    datasources:
      biz_ecommerce:
        type: sqlite
        name: biz_ecommerce
        uri: {base_db}
        default: true
"""

# 不依赖 ServiceDep 的真实路由文件：用来证明“统一拦截”覆盖到了不经鉴权插件的接口
REAL_ROUTE_MODULES = ("chat_routes", "config_routes", "models_routes", "database_routes")


def _store() -> tenant_store.TenantStore:
    tenant_store.reset_store()
    return tenant_store.get_store()


@pytest.fixture
def mysql():
    """清空测试库中的系统表（仅本模块建的那 5 张），结束时再清一次。"""
    store = _store()
    store.init_schema()
    tables = ("login_tokens", "usage_log", "usage_daily", "databases", "users")
    with store.transaction() as conn:
        for t in tables:
            conn.cursor().execute(f"DELETE FROM `{t}`")
    yield store
    with store.transaction() as conn:
        for t in tables:
            conn.cursor().execute(f"DELETE FROM `{t}`")
    tenant_store.reset_store()


def _make_sqlite(path: Path, table: str) -> None:
    with sqlite3.connect(str(path)) as c:
        c.execute(f"CREATE TABLE {table} (id INTEGER PRIMARY KEY, amount REAL)")
        c.executemany(f"INSERT INTO {table}(amount) VALUES (?)", [(1.5,), (2.5,)])
    os.chmod(path, 0o444)


@pytest.fixture
def app(mysql, tmp_path):
    home = tmp_path / "home"
    home.mkdir(parents=True)
    base_db = tmp_path / "base.sqlite"
    with sqlite3.connect(str(base_db)) as c:
        c.execute("CREATE TABLE base_only (id INTEGER)")
    cfg = tmp_path / "agent.yml"
    cfg.write_text(BASE_AGENT_YML.format(home=home.as_posix(), base_db=base_db.as_posix()), encoding="utf-8")

    provider = TenantAuthProvider(tenants_dir=str(tmp_path / "tenants"), base_config=str(cfg))
    cache = DataEngineerServiceCache()
    deps.init_deps(provider, cache, datasource="biz_ecommerce")

    app = FastAPI()
    app.state.tenant_provider = provider
    add_tenant_guard(app)
    app.include_router(auth_routes.router)
    for name in REAL_ROUTE_MODULES:
        app.include_router(__import__(f"dataengineer.api.routes.{name}", fromlist=["router"]).router)

    @app.get("/")
    async def root():
        return {"ok": True}

    @app.get("/health")
    async def health():
        return {"ok": True}

    @app.get("/api/v1/_probe/tables")
    async def tables(request: Request, svc: deps.ServiceDep):
        # 走真实连接器执行 SQL，证明请求用的是当前租户的数据库文件
        conn = DBManager(svc.agent_config.datasource_configs).get_conn("tenant")
        res = conn.execute_pandas("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")
        return {"tables": [r[0] for r in res.sql_return.itertuples(index=False)]}

    @app.get("/api/v1/_probe/whoami")
    async def whoami(request: Request, svc: deps.ServiceDep):
        ctx = deps.get_app_context(request)
        return {"user_id": ctx.user_id, "project_id": ctx.project_id}

    @app.on_event("shutdown")
    async def _shutdown():
        await cache.shutdown()

    return app


@pytest.fixture
def client(app):
    with TestClient(app) as c:
        yield c


def _register(c, username=None, password="Passw0rd-xyz"):
    username = username or f"m1_{uuid.uuid4().hex[:10]}"
    r = c.post("/api/v1/auth/register", json={"username": username, "password": password})
    return username, r


def _login(c, username, password="Passw0rd-xyz"):
    return c.post("/api/v1/auth/login", json={"username": username, "password": password})


# ---------------------------------------------------------------------------
# 第 7 节 第 1 项：注册登录
# ---------------------------------------------------------------------------


class TestRegisterLogin:
    def test_register_then_login_logout(self, client):
        username, r = _register(client)
        assert r.status_code == 201, r.text
        assert r.json()["username"] == username

        r = _login(client, username)
        assert r.status_code == 200, r.text
        assert SESSION_COOKIE in r.cookies
        me = client.get("/api/v1/auth/me")
        assert me.status_code == 200
        assert me.json()["username"] == username
        assert me.json()["current_db_id"] is None

        r = client.post("/api/v1/auth/logout")
        assert r.status_code == 200
        # 退出后凭证立即失效（库里已删除，不只是浏览器清了 Cookie）
        assert client.get("/api/v1/auth/me").status_code == 401

    def test_wrong_password_is_rejected(self, client):
        username, _ = _register(client)
        assert _login(client, username, "not-the-password").status_code == 401

    def test_unknown_user_is_rejected(self, client):
        assert _login(client, "nobody_here_zz").status_code == 401

    def test_duplicate_username_rejected(self, client):
        username, _ = _register(client)
        assert _register(client, username)[1].status_code == 409

    def test_weak_input_rejected(self, client):
        assert _register(client, "ab")[1].status_code == 400
        assert _register(client, "bad name!")[1].status_code == 400
        assert _register(client, password="short")[1].status_code == 400

    def test_login_cookie_attributes(self, client):
        username, _ = _register(client)
        r = _login(client, username)
        header = r.headers["set-cookie"]
        assert "HttpOnly" in header
        assert "SameSite=lax" in header or "SameSite=Lax" in header
        assert "Path=/" in header
        assert "Max-Age=43200" in header  # 12 小时

    def test_forged_cookie_is_rejected(self, client):
        client.get("/api/v1/auth/me")
        r = client.get("/api/v1/auth/me", cookies={SESSION_COOKIE: "forged-token-value"})
        assert r.status_code == 401

    def test_expired_token_is_rejected(self, client, mysql):
        username, _ = _register(client)
        r = _login(client, username)
        token = r.cookies[SESSION_COOKIE]
        with mysql.transaction() as conn:
            conn.cursor().execute("UPDATE `login_tokens` SET `expires_at` = '2000-01-01 00:00:00'")
        client.cookies.clear()
        assert client.get("/api/v1/auth/me", cookies={SESSION_COOKIE: token}).status_code == 401

    def test_disabled_account_cannot_login(self, client, mysql):
        username, r = _register(client)
        uid = r.json()["user_id"]
        with mysql.transaction() as conn:
            conn.cursor().execute("UPDATE `users` SET `disabled` = 1 WHERE `user_id` = %s", (uid,))
        assert _login(client, username).status_code == 403


# ---------------------------------------------------------------------------
# 第 7 节 第 2 项：密码存储
# ---------------------------------------------------------------------------


class TestPasswordStorage:
    def test_password_hash_is_not_plaintext(self, client, mysql):
        username, r = _register(client, password="My-Secret-Pass-1")
        uid = r.json()["user_id"]
        row = mysql.get_user_by_username(username)
        stored = row["password_hash"]
        assert stored != "My-Secret-Pass-1" and "My-Secret-Pass-1" not in stored
        assert stored.startswith("$2b$") and len(stored) == 60
        # get_user（本人资料）不返回密码哈希：接口层拿不到它
        assert "password_hash" not in mysql.get_user(int(uid))

    def test_token_is_stored_as_hash(self, client, mysql):
        username, _ = _register(client)
        token = _login(client, username).cookies[SESSION_COOKIE]
        with mysql.transaction() as conn:
            cur = conn.cursor()
            cur.execute("SELECT `token_hash` FROM `login_tokens`")
            rows = cur.fetchall()
        assert len(rows) == 1
        assert rows[0]["token_hash"] != token and token not in rows[0]["token_hash"]
        assert len(rows[0]["token_hash"]) == 64


# ---------------------------------------------------------------------------
# 第 7 节 第 10 项：未登录被拒
# ---------------------------------------------------------------------------


class TestUnauthenticatedRejected:
    PROTECTED = (
        "/api/v1/auth/me",
        "/api/v1/auth/logout",
        "/api/v1/_probe/tables",
        "/api/v1/_probe/whoami",
        # 真实接口（部分不声明 ServiceDep，必须由统一拦截兜住）；路径为各路由文件的真实前缀
        "/api/v1/chat/sessions",
        "/api/v1/config/agent",
        "/api/v1/config/datasources",
        "/api/v1/models",
        "/api/v1/catalog/list",
    )

    @pytest.mark.parametrize("path", PROTECTED)
    def test_api_requires_login(self, client, path):
        r = client.get(path)
        assert r.status_code == 401, (path, r.status_code, r.text[:200])
        assert "登录" in r.json()["detail"]

    @pytest.mark.parametrize("path", ["/api/v1/chat/stream", "/api/v1/config/models/test", "/api/v1/chat/sessions/abc/stop"])
    def test_post_without_login_is_rejected(self, client, path):
        """POST 也不例外；“测试模型连通”未登录时不能被调用（否则会真实消耗模型费用）。"""
        assert client.post(path, json={}).status_code == 401

    def test_login_and_register_stay_reachable(self, client):
        assert _login(client, "someone_unknown").status_code == 401  # 到达了接口（不是被拦截）
        assert client.post("/api/v1/auth/register", json={"username": "ab", "password": "x"}).status_code == 400

    def test_non_api_paths_are_not_guarded(self, client):
        """页面和健康检查不要求登录（否则登录页本身都打不开）。"""
        assert client.get("/").status_code == 200
        assert client.get("/health").status_code == 200


# ---------------------------------------------------------------------------
# 6.3 第 2 步：当前数据库必须属于本人且可用
# ---------------------------------------------------------------------------


class TestCurrentDatabaseCheck:
    def _ready_db(self, app, mysql, user_id, table):
        db_id = mysql.create_database(user_id, f"db-{table}", status=tenant_store.DB_STATUS_READY)
        path = Path(app.state.tenant_provider.db_path(user_id, db_id))
        path.parent.mkdir(parents=True, exist_ok=True)
        _make_sqlite(path, table)
        return db_id

    def test_logged_in_without_database_gets_403(self, client):
        username, _ = _register(client)
        assert _login(client, username).status_code == 200
        r = client.get("/api/v1/_probe/whoami")
        assert r.status_code == 403, r.text

    def test_own_ready_database_is_used(self, client, app, mysql):
        username, r = _register(client)
        uid = r.json()["user_id"]
        db_id = self._ready_db(app, mysql, uid, "orders_mine")
        _login(client, username)

        c = {DB_COOKIE: str(db_id)}
        who = client.get("/api/v1/_probe/whoami", cookies=c).json()
        assert who == {"user_id": str(uid), "project_id": f"u{uid}_d{db_id}"}
        tables = client.get("/api/v1/_probe/tables", cookies=c).json()["tables"]
        assert tables == ["orders_mine"], tables  # 不是基础库的 base_only

    def test_other_users_database_is_rejected(self, client, app, mysql):
        alice, r_a = _register(client)
        bob, r_b = _register(client)
        bob_db = self._ready_db(app, mysql, r_b.json()["user_id"], "orders_bob")
        _login(client, alice)

        r = client.get("/api/v1/_probe/whoami", cookies={DB_COOKIE: str(bob_db)})
        assert r.status_code == 403, r.text
        assert "bob" not in r.text.lower()

    def test_not_ready_or_missing_database_is_rejected(self, client, app, mysql):
        username, r = _register(client)
        uid = r.json()["user_id"]
        processing = mysql.create_database(uid, "still-processing", status=tenant_store.DB_STATUS_PROCESSING)
        failed = mysql.create_database(uid, "failed-one", status=tenant_store.DB_STATUS_FAILED)
        _login(client, username)
        for db_id in (processing, failed, "999999", "not-a-number"):
            assert client.get("/api/v1/_probe/whoami", cookies={DB_COOKIE: str(db_id)}).status_code == 403

    def test_store_never_returns_another_users_row(self, client, app, mysql):
        _, r_b = _register(client)
        bob_id = r_b.json()["user_id"]
        bob_db = self._ready_db(app, mysql, bob_id, "orders_bob2")
        stranger = bob_id + 100000
        assert mysql.get_database(stranger, bob_db) is None
        assert mysql.delete_database(stranger, bob_db) is False
        assert mysql.get_database(bob_id, bob_db)["db_id"] == bob_db
        assert [d["db_id"] for d in mysql.list_databases(stranger)] == []
        assert mysql.delete_login_token(stranger, "x" * 64) is False
