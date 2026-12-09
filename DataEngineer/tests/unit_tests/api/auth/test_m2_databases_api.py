"""M2 接口测试（需要 MySQL）：数据库上传 / 列表 / 详情 / 样例 / 删除 / 选择，以及会话归属检查。

对应《Text2SQL 多租户改造任务书》第 7 节：
  第 3 项  新用户空白        第 4 项  上传            第 6 项  看不到别人的库
  第 7 项  用编号也拿不到    第 8 项  看不到别人的对话 第 9 项  提问不串库
  第 11 项 恶意文件被拒      第 12 项 上传库只读

运行方式：在能访问 MySQL 的容器里执行，连接串通过环境变量 DE_MYSQL_URL 提供（专门的测试库）。
建索引默认用一个“几毫秒完成”的替身，最后一个测试类用真实的本地向量模型建一次索引
（需要 HF_HOME 下已有离线模型文件；全程把大模型工厂替换成“一调用就报错”）。
"""

import csv
import hashlib
import io
import os
import sqlite3
import time
import uuid
import zipfile
from pathlib import Path

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from dataengineer.api import deps
from dataengineer.api.auth.tenant_auth_provider import DB_COOKIE, SESSION_COOKIE, TenantAuthProvider, project_name_for
from dataengineer.api.auth.tenant_guard import add_tenant_guard
from dataengineer.api.routes import auth_routes, chat_routes, databases_routes
from dataengineer.api.services.dataengineer_service_cache import DataEngineerServiceCache
from dataengineer.models.session_manager import SessionManager
from dataengineer.tenant import indexer as indexer_mod
from dataengineer.tenant import store as tenant_store
from dataengineer.tenant.worker import UploadWorker
from dataengineer.tools.db_tools.db_manager import DBManager

MYSQL_URL = os.environ.get("DE_MYSQL_URL", "")
pytestmark = pytest.mark.skipif(not MYSQL_URL, reason="需要 DE_MYSQL_URL（MySQL 测试库）才能运行 M2 接口测试")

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


# ---------------------------------------------------------------------------
# fixtures
# ---------------------------------------------------------------------------


class FakeIndexer(indexer_mod.Indexer):
    """Stands in for the local-vector-model indexer: records the call, creates the index dir."""

    def __init__(self):
        self.calls = []

    def build(self, config):
        self.calls.append(config.project_name)
        index_dir = Path(config.rag_storage_path())
        index_dir.mkdir(parents=True, exist_ok=True)
        (index_dir / "marker").write_text("ok", encoding="utf-8")
        return {"schema": 0, "value": 0, "fake": True}


def _store():
    tenant_store.reset_store()
    return tenant_store.get_store()


@pytest.fixture
def mysql():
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
    app.state.fake_indexer = FakeIndexer()
    add_tenant_guard(app)
    app.include_router(auth_routes.router)
    app.include_router(databases_routes.router)
    app.include_router(chat_routes.router)

    @app.get("/api/v1/_probe/tables")
    async def tables(request: Request, svc: deps.ServiceDep):
        conn = DBManager(svc.agent_config.datasource_configs).get_conn("tenant")
        res = conn.execute_pandas("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")
        return {"tables": [r[0] for r in res.sql_return.itertuples(index=False)]}

    @app.post("/api/v1/_probe/write")
    async def write(request: Request, svc: deps.ServiceDep):
        """让“模型”对上传库执行删除——走真实连接器，和提问时执行 SQL 是同一条路径。"""
        conn = DBManager(svc.agent_config.datasource_configs).get_conn("tenant")
        try:
            res = conn.execute_pandas("DELETE FROM orders")
            return {"success": bool(getattr(res, "success", False)), "error": str(getattr(res, "error", "") or "")[:160]}
        except Exception as e:  # noqa: BLE001
            return {"success": False, "error": str(e)[:160]}

    @app.post("/api/v1/_probe/touch/{sid}")
    async def touch(sid: str, request: Request, svc: deps.ServiceDep):
        """在当前用户的会话目录里落一个带记录的会话文件（等价于一次提问后的落盘）。"""
        ctx = deps.get_app_context(request)
        mgr = SessionManager(session_dir=svc.agent_config.session_dir, scope=ctx.user_id)
        mgr.get_session(sid)
        mgr.close_all_sessions()
        db_path = os.path.join(mgr.session_dir, f"{sid}.db")
        with sqlite3.connect(db_path) as c:
            c.execute("CREATE TABLE IF NOT EXISTS agent_sessions (session_id TEXT PRIMARY KEY)")
            c.execute("INSERT OR IGNORE INTO agent_sessions (session_id) VALUES (?)", (sid,))
        return {"ok": True, "path": db_path}

    @app.get("/")
    async def root():
        return {"ok": True}

    @app.on_event("shutdown")
    async def _shutdown():
        await cache.shutdown()

    return app


@pytest.fixture
def worker(app):
    w = UploadWorker(app.state.tenant_provider, indexer=app.state.fake_indexer)
    app.state.upload_worker = w
    w.start()
    yield w
    w.stop()


@pytest.fixture
def client(app, worker):
    with TestClient(app) as c:
        yield c


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _register(c, username=None, password="Passw0rd-xyz"):
    username = username or f"m2_{uuid.uuid4().hex[:10]}"
    r = c.post("/api/v1/auth/register", json={"username": username, "password": password})
    assert r.status_code == 201, r.text
    return username, r.json()["user_id"]


def _login(c, username):
    r = c.post("/api/v1/auth/login", json={"username": username, "password": "Passw0rd-xyz"})
    assert r.status_code == 200, r.text
    return r


def _upload(c, filename, data: bytes, name=None):
    files = {"file": (filename, io.BytesIO(data))}
    data_ = {"name": name} if name else None
    return c.post("/api/v1/databases", files=files, data=data_)


def _sqlite_bytes(table="orders", n=25) -> bytes:
    buf = Path(os.environ.get("M2_TMP", "/tmp")) / f"m2_{uuid.uuid4().hex}.sqlite"
    try:
        with sqlite3.connect(str(buf)) as c:
            c.execute(f"CREATE TABLE {table} (id INTEGER PRIMARY KEY, region TEXT, amount REAL)")
            c.executemany(f"INSERT INTO {table}(region, amount) VALUES (?, ?)", [("r", i) for i in range(n)])
        return buf.read_bytes()
    finally:
        buf.unlink(missing_ok=True)


def _zip_bytes(n_tables=3, n_rows=30) -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zf:
        for t in range(n_tables):
            s = io.StringIO()
            w = csv.writer(s)
            w.writerow(["id", "region", "amount", "order_date"])
            for i in range(n_rows):
                w.writerow([i, ["华南", "华北", "华东"][i % 3], round(i * 1.25, 2), f"2025-01-{i % 28 + 1:02d}"])
            zf.writestr(f"table_{t}.csv", s.getvalue().encode("utf-8-sig"))
    return out.getvalue()


def _wait(mysql, uid, db_id, timeout=20):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        row = mysql.get_database(uid, db_id)
        if row is not None and row["status"] != tenant_store.DB_STATUS_PROCESSING:
            return row
        time.sleep(0.05)
    raise AssertionError(f"database {db_id} still processing after {timeout}s")


def _upload_and_wait(c, mysql, filename, data, uid):
    r = _upload(c, filename, data)
    assert r.status_code == 202, r.text
    db_id = r.json()["db_id"]
    return db_id, _wait(mysql, uid, db_id)


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _paths(app, uid, db_id):
    provider = app.state.tenant_provider
    cfg = provider.build_config(uid, db_id, provider.db_path(uid, db_id))
    return {
        "file": Path(provider.db_path(uid, db_id)),
        "index": Path(cfg.rag_storage_path()).parent,
        "sessions": Path(cfg.session_dir),
    }


# ---------------------------------------------------------------------------
# 第 7 节 第 3 项：新用户空白
# ---------------------------------------------------------------------------


class TestNewUserBlank:
    def test_new_user_has_no_databases_and_no_sessions(self, client, mysql):
        username, uid = _register(client)
        _login(client, username)
        assert client.get("/api/v1/databases").json() == []
        assert client.get("/api/v1/auth/me").json()["current_db_id"] is None
        # 没有数据库时没有“当前数据库”，对话接口不可用（而不是去用别人的或内置的库）
        assert client.get("/api/v1/chat/sessions").status_code == 403

        db_id, _ = _upload_and_wait(client, mysql, "first.sqlite", _sqlite_bytes(), uid)
        assert client.post(f"/api/v1/databases/{db_id}/select").status_code == 200
        r = client.get("/api/v1/chat/sessions")
        assert r.status_code == 200 and r.json()["data"]["sessions"] == [] and r.json()["data"]["total_count"] == 0
        tables = client.get("/api/v1/_probe/tables").json()["tables"]
        assert tables == ["orders"]  # 不是基础配置里的 base_only


# ---------------------------------------------------------------------------
# 第 7 节 第 4 项：上传
# ---------------------------------------------------------------------------


class TestUpload:
    def test_sqlite_upload_processing_then_ready(self, client, app, mysql, worker):
        username, uid = _register(client)
        _login(client, username)
        r = _upload(client, "orders.sqlite", _sqlite_bytes(), name="销售数据")
        assert r.status_code == 202, r.text
        assert r.json()["status"] == "processing" and r.json()["name"] == "销售数据"
        db_id = r.json()["db_id"]

        row = _wait(mysql, uid, db_id)
        assert row["status"] == "ready" and row["error_msg"] is None
        assert row["table_count"] == 1 and row["size_bytes"] > 0
        p = _paths(app, uid, db_id)
        assert p["file"].is_file() and p["file"].stat().st_mode & 0o222 == 0, "库文件必须只读"
        assert p["index"].is_dir() and worker._indexer.calls == [project_name_for(uid, db_id)]
        assert list(p["file"].parent.glob("upload.*")) == [], "建好后原始上传文件应被清理"
        lst = client.get("/api/v1/databases").json()
        assert [d["db_id"] for d in lst] == [db_id] and lst[0]["is_current"] is False and lst[0]["status"] == "ready"

    def test_zip_upload_becomes_one_sqlite_with_one_table_per_csv(self, client, app, mysql):
        username, uid = _register(client)
        _login(client, username)
        db_id, row = _upload_and_wait(client, mysql, "tables.zip", _zip_bytes(3, 30), uid)
        assert row["status"] == "ready" and row["table_count"] == 3
        detail = client.get(f"/api/v1/databases/{db_id}").json()
        assert [t["name"] for t in detail["tables"]] == ["table_0", "table_1", "table_2"]
        assert detail["tables"][0]["row_count"] == 30
        assert [c["name"] for c in detail["tables"][0]["columns"]] == ["id", "region", "amount", "order_date"]

    def test_sample_rows_are_capped_at_20(self, client, mysql):
        username, uid = _register(client)
        _login(client, username)
        db_id, _ = _upload_and_wait(client, mysql, "t.zip", _zip_bytes(1, 45), uid)
        s = client.get(f"/api/v1/databases/{db_id}/tables/table_0/sample").json()
        assert len(s["rows"]) == 20 and s["columns"] == ["id", "region", "amount", "order_date"]
        assert len(client.get(f"/api/v1/databases/{db_id}/tables/table_0/sample?limit=5").json()["rows"]) == 5
        assert client.get(f"/api/v1/databases/{db_id}/tables/nope/sample").status_code == 404

    def test_corrupt_sqlite_is_rejected_with_reason(self, client, app, mysql):
        username, uid = _register(client)
        _login(client, username)
        r = _upload(client, "broken.sqlite", os.urandom(8192))
        # 口径 B：单文件 SQLite 在上传请求内完成校验，损坏文件当场 400
        assert r.status_code == 400, r.text
        assert any("\u4e00" <= ch <= "\u9fff" for ch in r.text), "失败原因应是中文"
        assert client.get("/api/v1/databases").json() == []

    def test_select_sets_cookie_and_deselect_clears(self, client, mysql):
        username, uid = _register(client)
        _login(client, username)
        db_id, _ = _upload_and_wait(client, mysql, "orders.sqlite", _sqlite_bytes(), uid)
        r = client.post(f"/api/v1/databases/{db_id}/select")
        assert r.status_code == 200 and r.json()["db_id"] == db_id
        header = r.headers["set-cookie"].lower()
        assert header.startswith("de_db=") and "httponly" in header and "samesite=lax" in header and "path=/" in header
        assert client.get("/api/v1/auth/me").json()["current_db_id"] == db_id
        assert client.get("/api/v1/_probe/tables").json()["tables"] == ["orders"]
        assert client.post("/api/v1/databases/deselect").status_code == 200
        assert client.get("/api/v1/auth/me").json()["current_db_id"] is None
        assert client.get("/api/v1/_probe/tables").status_code == 403

    def test_quota_of_five_databases(self, client, mysql):
        username, uid = _register(client)
        _login(client, username)
        for i in range(5):
            _upload_and_wait(client, mysql, f"d{i}.sqlite", _sqlite_bytes(), uid)
        r = _upload(client, "sixth.sqlite", _sqlite_bytes())
        assert r.status_code == 409 and "5" in r.json()["detail"]
        assert len(client.get("/api/v1/databases").json()) == 5


# ---------------------------------------------------------------------------
# 第 7 节 第 6 / 7 / 9 项：看不到别人的库、用编号也拿不到、提问不串库
# ---------------------------------------------------------------------------


class TestDatabaseIsolation:
    def test_other_users_database_is_invisible_and_untouchable(self, client, app, mysql):
        alice, alice_id = _register(client)
        _login(client, alice)
        with TestClient(app) as bob:
            bob_name, bob_id = _register(bob)
            _login(bob, bob_name)
            bob_db, _ = _upload_and_wait(bob, mysql, "bob_secret.zip", _zip_bytes(1, 5), bob_id)
            assert bob.get(f"/api/v1/databases/{bob_db}").status_code == 200

            # 6：甲的列表里没有乙的库
            assert client.get("/api/v1/databases").json() == []
            # 7：甲用乙的编号调用详情、样例、删除、选择——全部被拒绝
            assert client.get(f"/api/v1/databases/{bob_db}").status_code == 404
            assert client.get(f"/api/v1/databases/{bob_db}/tables/table_0/sample").status_code == 404
            assert client.delete(f"/api/v1/databases/{bob_db}").status_code == 404
            assert client.post(f"/api/v1/databases/{bob_db}/select").status_code == 404
            assert "table_0" not in client.get(f"/api/v1/databases/{bob_db}").text
            # 乙的库完好无损
            assert mysql.get_database(bob_id, bob_db)["status"] == "ready"
            assert _paths(app, bob_id, bob_db)["file"].is_file()

            # 9：甲提问时伪造“当前数据库”为乙的库 → 拒绝，且不会打开乙的文件
            r = client.get("/api/v1/_probe/tables", cookies={DB_COOKIE: str(bob_db)})
            assert r.status_code == 403 and "bob" not in r.text.lower()
            # 乙本人正常
            bob.post(f"/api/v1/databases/{bob_db}/select")
            assert bob.get("/api/v1/_probe/tables").json()["tables"] == ["table_0"]

    def test_delete_only_removes_own_database(self, client, app, mysql):
        _, uid = _register(client)
        _login(client, _)
        mine, _ = _upload_and_wait(client, mysql, "mine.sqlite", _sqlite_bytes(), uid)
        assert client.delete(f"/api/v1/databases/{mine + 1000}").status_code == 404
        assert client.get(f"/api/v1/databases/{mine}").status_code == 200


# ---------------------------------------------------------------------------
# 第 7 节 第 8 项：看不到别人的对话
# ---------------------------------------------------------------------------


class TestSessionIsolation:
    def test_other_users_session_cannot_be_read_or_deleted(self, client, app, mysql):
        alice, alice_id = _register(client)
        _login(client, alice)
        a_db, _ = _upload_and_wait(client, mysql, "a.sqlite", _sqlite_bytes(), alice_id)
        client.post(f"/api/v1/databases/{a_db}/select")
        assert client.post("/api/v1/_probe/touch/sess-alice").status_code == 200
        alice_session_file = _paths(app, alice_id, a_db)["sessions"] / alice_id.__str__() / "sess-alice.db"
        assert alice_session_file.is_file()

        with TestClient(app) as bob:
            bob_name, bob_id = _register(bob)
            _login(bob, bob_name)
            b_db, _ = _upload_and_wait(bob, mysql, "b.sqlite", _sqlite_bytes(), bob_id)
            bob.post(f"/api/v1/databases/{b_db}/select")
            # 乙的会话列表里没有甲的会话
            assert bob.get("/api/v1/chat/sessions").json()["data"]["sessions"] == []
            # 乙用甲的会话编号读取 / 删除 / 压缩 → 全部 404
            assert bob.get("/api/v1/chat/history?session_id=sess-alice").status_code == 404
            assert bob.delete("/api/v1/chat/sessions/sess-alice").status_code == 404
            assert bob.post("/api/v1/chat/sessions/sess-alice/compact", json={}).status_code == 404
            assert alice_session_file.is_file(), "乙不能删掉甲的会话文件"
            # 乙“继续”甲的会话：任务按数据库隔离，乙这边根本没有这个任务
            r = bob.post("/api/v1/chat/resume", json={"session_id": "sess-alice", "from_event_id": 0})
            assert r.status_code == 200 and r.json()["success"] is False

        # 甲本人：列表有、历史可读、能删；删掉后再操作是 404
        ids = [s["session_id"] for s in client.get("/api/v1/chat/sessions").json()["data"]["sessions"]]
        assert ids == ["sess-alice"]
        assert client.get("/api/v1/chat/history?session_id=sess-alice").status_code == 200
        assert client.delete("/api/v1/chat/sessions/sess-alice").status_code == 200
        assert not alice_session_file.exists()
        assert client.delete("/api/v1/chat/sessions/sess-alice").status_code == 404
        assert client.get("/api/v1/chat/history?session_id=sess-alice").status_code == 404
        assert client.get("/api/v1/chat/history?session_id=never-existed").status_code == 404
        assert client.delete("/api/v1/chat/sessions/../../etc/passwd").status_code in (404, 400)


# ---------------------------------------------------------------------------
# 第 7 节 第 11 项：恶意文件被拒
# ---------------------------------------------------------------------------


class TestMaliciousFiles:
    @pytest.mark.parametrize("filename", ["../../evil.sqlite", "dir/../../x.zip", "x.exe", "notes.txt"])
    def test_bad_filename_or_extension_rejected(self, client, filename):
        username, _ = _register(client)
        _login(client, username)
        r = _upload(client, filename, _sqlite_bytes())
        assert r.status_code == 400, (filename, r.text)

    def test_zip_with_traversal_entry_rejected(self, client, app):
        username, uid = _register(client)
        _login(client, username)
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("../../../../tmp/evil.csv", "a\n1\n")
        r = _upload(client, "evil.zip", buf.getvalue())
        assert r.status_code == 400 and "不安全的路径" in r.json()["detail"]
        tenants = Path(app.state.tenant_provider.tenants_dir)
        assert not tenants.exists() or list(tenants.iterdir()) == [], "被拒的文件不能落盘"
        assert client.get("/api/v1/databases").json() == []

    def test_not_a_zip_rejected(self, client):
        username, _ = _register(client)
        _login(client, username)
        r = _upload(client, "fake.zip", b"this is not a zip archive")
        assert r.status_code == 400

    def test_oversized_upload_rejected_before_reading_body(self, client):
        username, _ = _register(client)
        _login(client, username)
        r = _upload(client, "big.sqlite", b"x" * (51 * 1024 * 1024))
        assert r.status_code == 413 and "50MB" in r.json()["detail"]
        assert client.get("/api/v1/databases").json() == []

    def test_upload_requires_login(self, client):
        r = _upload(client, "x.sqlite", _sqlite_bytes())
        assert r.status_code == 401

    def test_databases_endpoints_require_login(self, client):
        for method, path in (
            ("GET", "/api/v1/databases"),
            ("GET", "/api/v1/databases/1"),
            ("GET", "/api/v1/databases/1/tables/t/sample"),
            ("DELETE", "/api/v1/databases/1"),
            ("POST", "/api/v1/databases/1/select"),
            ("POST", "/api/v1/databases/deselect"),
        ):
            assert client.request(method, path).status_code == 401, path


# ---------------------------------------------------------------------------
# 第 7 节 第 12 项：上传库只读
# ---------------------------------------------------------------------------


class TestUploadIsReadOnly:
    def test_write_attempts_fail_and_file_is_unchanged(self, client, app, mysql):
        username, uid = _register(client)
        _login(client, username)
        db_id, _ = _upload_and_wait(client, mysql, "orders.sqlite", _sqlite_bytes(n=25), uid)
        client.post(f"/api/v1/databases/{db_id}/select")
        p = _paths(app, uid, db_id)
        before = _sha256(p["file"])

        # 模型执行“删除所有数据”：走真实连接器
        r = client.post("/api/v1/_probe/write").json()
        assert r["success"] is False and "readonly" in r["error"].lower(), r
        # 直接用 sqlite 写也不行
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            with sqlite3.connect(str(p["file"])) as c:
                c.execute("DELETE FROM orders")
        assert _sha256(p["file"]) == before
        assert p["file"].stat().st_mode & 0o222 == 0
        assert client.get(f"/api/v1/databases/{db_id}").json()["tables"][0]["row_count"] == 25
        assert len(client.get(f"/api/v1/databases/{db_id}/tables/orders/sample").json()["rows"]) == 20

    def test_read_queries_still_work(self, client, mysql):
        username, uid = _register(client)
        _login(client, username)
        db_id, _ = _upload_and_wait(client, mysql, "orders.sqlite", _sqlite_bytes(), uid)
        client.post(f"/api/v1/databases/{db_id}/select")
        assert client.get("/api/v1/_probe/tables").json()["tables"] == ["orders"]


# ---------------------------------------------------------------------------
# 删除
# ---------------------------------------------------------------------------


class TestDelete:
    def test_delete_removes_row_files_index_and_sessions(self, client, app, mysql):
        username, uid = _register(client)
        _login(client, username)
        db_id, _ = _upload_and_wait(client, mysql, "orders.sqlite", _sqlite_bytes(), uid)
        client.post(f"/api/v1/databases/{db_id}/select")
        client.post("/api/v1/_probe/touch/sess-1")
        p = _paths(app, uid, db_id)
        assert p["file"].is_file() and p["index"].is_dir() and p["sessions"].is_dir()

        r = client.delete(f"/api/v1/databases/{db_id}")
        assert r.status_code == 200 and r.json() == {"db_id": db_id, "deleted": True}
        assert mysql.get_database(uid, db_id) is None
        assert not p["file"].parent.exists() and not p["index"].exists() and not p["sessions"].exists()
        assert client.get("/api/v1/auth/me").json()["current_db_id"] is None  # 当前数据库 Cookie 已清除
        assert client.get("/api/v1/_probe/tables").status_code == 403
        assert client.delete(f"/api/v1/databases/{db_id}").status_code == 404
        assert (uid, db_id) not in [(int(k[0]), int(k[1])) for k in getattr(app.state.tenant_provider, "_configs", {})]
        assert deps.get_service_cache().peek(project_name_for(uid, db_id)) is None

    def test_database_in_use_cannot_be_deleted(self, client, app, mysql):
        username, uid = _register(client)
        _login(client, username)
        db_id, _ = _upload_and_wait(client, mysql, "orders.sqlite", _sqlite_bytes(), uid)
        client.post(f"/api/v1/databases/{db_id}/select")
        project = project_name_for(uid, db_id)

        class Busy:
            def has_active_tasks(self):
                return True

        deps.get_service_cache()._cache[project] = Busy()
        r = client.delete(f"/api/v1/databases/{db_id}")
        assert r.status_code == 409 and "对话" in r.json()["detail"]
        assert mysql.get_database(uid, db_id)["status"] == "ready"
        assert _paths(app, uid, db_id)["file"].is_file()
        deps.get_service_cache()._cache.pop(project)
        assert client.delete(f"/api/v1/databases/{db_id}").status_code == 200


# ---------------------------------------------------------------------------
# 重启恢复
# ---------------------------------------------------------------------------


class TestRecovery:
    def test_interrupted_upload_resumes(self, client, app, mysql):
        username, uid = _register(client)
        _login(client, username)
        # 模拟“上传已落盘、行已写入、还没来得及处理就重启”
        db_id = mysql.create_database(uid, "crashed.zip")
        tenant_dir = Path(app.state.tenant_provider.db_path(uid, db_id)).parent
        tenant_dir.mkdir(parents=True)
        (tenant_dir / "upload.zip").write_bytes(_zip_bytes(2, 5))
        w = UploadWorker(app.state.tenant_provider, indexer=FakeIndexer())
        assert w.recover() == 1
        w.start()
        try:
            assert w.wait_idle(20)
        finally:
            w.stop()
        row = mysql.get_database(uid, db_id)
        assert row["status"] == "ready" and row["table_count"] == 2

    def test_processing_row_without_upload_is_failed(self, client, app, mysql):
        username, uid = _register(client)
        _login(client, username)
        db_id = mysql.create_database(uid, "vanished.sqlite")
        w = UploadWorker(app.state.tenant_provider, indexer=FakeIndexer())
        assert w.recover() == 1
        w.start()
        try:
            assert w.wait_idle(20)
        finally:
            w.stop()
        row = mysql.get_database(uid, db_id)
        assert row["status"] == "failed" and "重新上传" in row["error_msg"]


# ---------------------------------------------------------------------------
# 真实建索引（本地向量模型，禁止大模型）
# ---------------------------------------------------------------------------


def _forbid_llm(*args, **kwargs):
    raise AssertionError("建索引阶段不允许调用大模型")


class TestRealIndexBuild:
    def test_index_built_with_local_model_only(self, client, app, mysql):
        from unittest.mock import patch

        from dataengineer.storage.schema_metadata.store import SchemaWithValueRAG

        username, uid = _register(client)
        _login(client, username)
        w = UploadWorker(app.state.tenant_provider, indexer=indexer_mod.LocalIndexer())
        app.state.upload_worker = w
        w.start()
        try:
            with (
                patch("dataengineer.models.base.LLMBaseModel.create_model", side_effect=_forbid_llm),
                patch("dataengineer.storage.embedding_openai.OpenAIEmbeddings.create", side_effect=_forbid_llm),
            ):
                db_id, row = _upload_and_wait(client, mysql, "tables.zip", _zip_bytes(3, 300), uid)
            assert row["status"] == "ready", row
        finally:
            w.stop()

        provider = app.state.tenant_provider
        cfg = provider.build_config(uid, db_id, provider.db_path(uid, db_id))
        assert Path(cfg.rag_storage_path()).is_dir()
        store = SchemaWithValueRAG(cfg)
        assert store.get_schema_size() == 3
        schemas, _values = store.search_similar("华南地区订单金额", top_n=3)
        assert schemas.num_rows >= 1


class TestBehaviorFixes:
    """M2 三项口径：单 CSV、空库同步拒绝、删除选中清空。"""

    def test_single_csv_upload_becomes_table(self, client, mysql):
        username, uid = _register(client)
        _login(client, username)
        data = "订单号,客户名称,金额\nA0001,客户1,10\nA0002,客户2,20\n".encode("utf-8")
        db_id, row = _upload_and_wait(client, mysql, "orders.csv", data, uid)
        assert row["status"] == tenant_store.DB_STATUS_READY
        detail = client.get(f"/api/v1/databases/{db_id}").json()
        cols = [c["name"] for c in detail["tables"][0]["columns"]]
        assert cols == ["订单号", "客户名称", "金额"]

    def test_empty_sqlite_rejected_synchronously(self, client, mysql):
        username, uid = _register(client)
        _login(client, username)
        buf = Path(os.environ.get("M2_TMP", "/tmp")) / f"empty_{uuid.uuid4().hex}.sqlite"
        try:
            sqlite3.connect(str(buf)).close()
            r = _upload(client, "empty.sqlite", buf.read_bytes())
            assert r.status_code == 400, r.text
            assert "没有表" in r.text
        finally:
            buf.unlink(missing_ok=True)
        assert client.get("/api/v1/databases").json() == []

    def test_delete_selected_db_clears_current(self, client, mysql):
        username, uid = _register(client)
        _login(client, username)
        db_id, _ = _upload_and_wait(client, mysql, "first.sqlite", _sqlite_bytes(), uid)
        assert client.post(f"/api/v1/databases/{db_id}/select").status_code == 200
        assert client.get("/api/v1/auth/me").json()["current_db_id"] == db_id
        assert client.delete(f"/api/v1/databases/{db_id}").status_code == 200
        assert client.get("/api/v1/auth/me").json()["current_db_id"] is None


class TestQuotaAndCount:
    """步骤 6 + M3：名额只算有效库、每日 3 次配额。"""

    def test_count_databases_ignores_failed(self, client, mysql):
        username, uid = _register(client)
        mysql.create_database(uid, "ok1")
        mysql.create_database(uid, "bad1", status=tenant_store.DB_STATUS_FAILED)
        assert mysql.count_databases(uid) == 1
        mysql.create_database(uid, "ok2", status=tenant_store.DB_STATUS_READY)
        assert mysql.count_databases(uid) == 2

    def test_daily_quota_try_consume_and_refund(self, client, mysql):
        from dataengineer.tenant import quota

        username, uid = _register(client)
        day = quota.today_bj()
        assert [mysql.try_consume_daily(uid, day, quota.DAILY_LIMIT) for _ in range(4)] == [True, True, True, False]
        assert mysql.get_daily_usage(uid, day) == 3
        mysql.refund_daily(uid, day)
        assert mysql.get_daily_usage(uid, day) == 2
        assert mysql.try_consume_daily(uid, day, quota.DAILY_LIMIT) is True

    def test_chat_stream_returns_429_when_quota_exhausted(self, client, mysql):
        from dataengineer.tenant import quota

        username, uid = _register(client)
        _login(client, username)
        db_id, _ = _upload_and_wait(client, mysql, "first.sqlite", _sqlite_bytes(), uid)
        assert client.post(f"/api/v1/databases/{db_id}/select").status_code == 200
        day = quota.today_bj()
        for _ in range(quota.DAILY_LIMIT):
            assert mysql.try_consume_daily(uid, day, quota.DAILY_LIMIT) is True
        r = client.post("/api/v1/chat/stream", json={"message": "hi"})
        assert r.status_code == 429, r.text
        assert "今日提问次数已用完" in r.text


    def test_me_reports_remaining_quota(self, client, mysql):
        from dataengineer.tenant import quota

        username, uid = _register(client)
        _login(client, username)
        assert client.get("/api/v1/auth/me").json()["remaining_today"] == 3
        day = quota.today_bj()
        assert mysql.try_consume_daily(uid, day, quota.DAILY_LIMIT) is True
        body = client.get("/api/v1/auth/me").json()
        assert body["remaining_today"] == 2 and body["quota_limit"] == 3
