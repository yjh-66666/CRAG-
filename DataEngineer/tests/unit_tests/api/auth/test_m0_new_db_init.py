"""M0 可行性验证三：一个新上传的 SQLite 库要经过哪些步骤才能提问。

记录每一步是否调用大模型、耗时多少；并顺带验证：
  - 压缩包里的一组 CSV 能否离线转成一个 SQLite；
  - 对“带外部指向”的 SQLite 对象（非白名单虚拟表 / ATTACH / load_extension）能否在只读打开时检出。

不调用大模型：模型 base_url 指向本机不可达端口，并把 LLM 工厂函数替换成“一调用就报错”。
"""

import csv
import os
import re
import sqlite3
import time
import zipfile
from pathlib import Path

import pytest

from dataengineer.configuration.agent_config import AgentConfig
from dataengineer.storage.schema_metadata.local_init import init_local_schema
from dataengineer.storage.schema_metadata.store import SchemaWithValueRAG
from dataengineer.tools.db_tools.db_manager import DBManager

DS = "tenant"
ALLOWED_VIRTUAL_MODULES = {"fts3", "fts4", "fts5", "rtree", "rtree_i32"}


def _forbid_llm(*args, **kwargs):
    raise AssertionError("建索引阶段不允许调用大模型")


def _make_config(home: Path, db_path: Path, project_name: str = "ualice_d1") -> AgentConfig:
    cfg = AgentConfig(
        nodes={},
        home=str(home),
        target="mock",
        project_name=project_name,
        project_root=str(home / "workspace"),
        models={
            "mock": {
                "type": "openai",
                "api_key": "mock-key",
                "model": "mock-model",
                "base_url": "http://127.0.0.1:9",
            }
        },
        services={
            "datasources": {DS: {"type": "sqlite", "name": DS, "uri": str(db_path), "default": True}},
            "semantic_layer": {},
            "bi_platforms": {},
            "schedulers": {},
        },
        storage={},
    )
    cfg.current_datasource = DS
    return cfg


def _zip_of_csvs(path: Path, n_tables: int = 3, n_rows: int = 300) -> Path:
    """模拟用户上传的 CSV 压缩包。"""
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        for t in range(n_tables):
            p = path.parent / f"table_{t}.csv"
            with open(p, "w", newline="", encoding="utf-8") as f:
                w = csv.writer(f)
                w.writerow(["id", "region", "amount", "order_date"])
                for i in range(n_rows):
                    w.writerow([i, ["华南", "华北", "华东"][i % 3], round(i * 1.25, 2), f"2025-01-{i % 28 + 1:02d}"])
            zf.write(p, f"table_{t}.csv")
            p.unlink()
    return path


def csv_zip_to_sqlite(zip_path: Path, out_db: Path) -> int:
    """把压缩包里的 CSV 逐个转成表（原型，M2 再放进正式模块）。"""
    n = 0
    with zipfile.ZipFile(zip_path) as zf, sqlite3.connect(str(out_db)) as conn:
        for info in zf.infolist():
            if info.is_dir() or not info.filename.lower().endswith(".csv"):
                continue
            # 防目录穿越：只取文件名部分
            safe = re.sub(r"[^A-Za-z0-9_]+", "_", Path(info.filename).name[:-4]).strip("_") or "table"
            with zf.open(info) as raw:
                reader = csv.reader((line.decode("utf-8-sig") for line in raw))
                header = [re.sub(r"[^A-Za-z0-9_]+", "_", h).strip("_") or f"c{i}" for i, h in enumerate(next(reader))]
                conn.execute(f'CREATE TABLE "{safe}" ({", ".join(chr(34) + h + chr(34) + " TEXT" for h in header)})')
                conn.executemany(f'INSERT INTO "{safe}" VALUES ({",".join("?" * len(header))})', reader)
            n += 1
        conn.commit()
    return n


def _unsafe_in_sql(obj_type: str, name: str, sql: str) -> bool:
    """判断单个 sqlite_master 记录是否“可能指向外部”。"""
    s = (sql or "").lower()
    if "attach " in s or "load_extension" in s:
        return True
    m = re.search(r"create\s+virtual\s+table\s+.+?\s+using\s+([a-z0-9_]+)", s, re.S)
    return bool(m and m.group(1) not in ALLOWED_VIRTUAL_MODULES)


def find_unsafe_objects(db_path: Path) -> list:
    """只读打开，列出“可能指向外部”的对象：非白名单虚拟表、含 ATTACH/load_extension 的对象。"""
    bad = []
    conn = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
    try:
        rows = conn.execute("SELECT type, name, COALESCE(sql, '') FROM sqlite_master").fetchall()
        for typ, name, sql in rows:
            if _unsafe_in_sql(typ, name, sql):
                bad.append((typ, name))
    finally:
        conn.close()
    return bad


@pytest.fixture
def llm_guard():
    from unittest.mock import patch

    with (
        patch("dataengineer.models.base.LLMBaseModel.create_model", side_effect=_forbid_llm),
        patch("dataengineer.storage.embedding_openai.OpenAIEmbeddings.create", side_effect=_forbid_llm),
    ):
        yield


class TestNewDbInit:
    def test_csv_zip_to_index_without_llm(self, tmp_path, llm_guard):
        home = tmp_path / "home"
        (home / "workspace").mkdir(parents=True)
        tenant_dir = tmp_path / "tenants" / "alice" / "1"
        tenant_dir.mkdir(parents=True)
        z = _zip_of_csvs(tenant_dir / "upload.zip")
        db = tenant_dir / "data.sqlite"
        timings = {}

        t = time.perf_counter()
        n_tables = csv_zip_to_sqlite(z, db)
        timings["csv_zip→sqlite"] = time.perf_counter() - t
        os.chmod(db, 0o444)
        before = db.read_bytes()

        cfg = _make_config(home, db)
        t = time.perf_counter()
        store = SchemaWithValueRAG(cfg)
        timings["SchemaWithValueRAG()"] = time.perf_counter() - t

        t = time.perf_counter()
        init_local_schema(store, cfg, DBManager(cfg.datasource_configs), "overwrite", table_type="full", pool_size=1)
        timings["init_local_schema(含向量化)"] = time.perf_counter() - t

        t = time.perf_counter()
        store.after_init()
        timings["after_init(建索引)"] = time.perf_counter() - t

        t = time.perf_counter()
        schemas, values = store.search_similar("华南地区订单金额", top_n=3)
        timings["search_similar"] = time.perf_counter() - t

        assert n_tables == 3
        assert store.get_schema_size() == 3, store.get_schema_size()
        assert schemas.num_rows >= 1
        # 索引落在 该数据库自己的目录：{home}/data/{project_name}/dataengineer_db
        assert Path(cfg.rag_storage_path()) == home / "data" / "ualice_d1" / "dataengineer_db"
        assert (home / "data" / "ualice_d1" / "dataengineer_db").is_dir()
        # 建索引期间源文件没有被改动
        assert db.read_bytes() == before
        print("\n[M0] 新库初始化耗时：" + "，".join(f"{k}={v:.2f}s" for k, v in timings.items()))
        print(f"[M0] 索引条目：schema={store.get_schema_size()}，value={store.get_value_size()}")

    def test_unsafe_objects_detected(self, tmp_path):
        good = tmp_path / "good.sqlite"
        with sqlite3.connect(str(good)) as c:
            c.execute("CREATE TABLE t(a)")
            c.execute("CREATE VIRTUAL TABLE t_fts USING fts5(content)")
            c.execute("CREATE TRIGGER trg AFTER INSERT ON t BEGIN INSERT INTO t_fts VALUES (new.a); END")
        assert find_unsafe_objects(good) == []
        # 运行环境的 SQLite 没有 zipfile 这类能读外部文件的模块：建不出来（“no such module”）
        bad = tmp_path / "bad.sqlite"
        with sqlite3.connect(str(bad)) as c:
            with pytest.raises(sqlite3.OperationalError, match="no such module"):
                c.execute("CREATE VIRTUAL TABLE ext USING zipfile(data)")
        # 检测规则本身：对可疑 SQL 文本要能识别
        assert _unsafe_in_sql("table", "ext", "CREATE VIRTUAL TABLE ext USING zipfile(data)")
        assert _unsafe_in_sql("view", "v", "create view v as select load_extension('x')")
        assert _unsafe_in_sql("trigger", "t", "CREATE TRIGGER t AFTER INSERT ON a BEGIN ATTACH DATABASE 'x' AS y; END")
        assert not _unsafe_in_sql("table", "f", "CREATE VIRTUAL TABLE t_fts USING fts5(content)")
        assert not _unsafe_in_sql("table", "n", "CREATE TABLE orders(id INTEGER, amount REAL)")

    def test_cannot_write_via_readonly_uri(self, tmp_path):
        p = tmp_path / "x.sqlite"
        with sqlite3.connect(str(p)) as c:
            c.execute("CREATE TABLE t(a)")
        conn = sqlite3.connect(f"file:{p.as_posix()}?mode=ro", uri=True)
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            conn.execute("INSERT INTO t VALUES (1)")
        conn.close()
