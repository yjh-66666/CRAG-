"""M1 单元测试（不依赖 MySQL）：密码与令牌处理、按租户构造配置。

对应《Text2SQL 多租户改造任务书》第 7 节第 2 项（密码存储）中不经过接口的部分，
以及 6.3 第 3 步“为数据库构造一份配置”。
"""

import os
import sqlite3
from pathlib import Path

import pytest

from dataengineer.api.auth.tenant_auth_provider import (
    DB_FILE_NAME,
    TENANT_DATASOURCE,
    TenantAuthProvider,
    project_name_for,
)
from dataengineer.tenant import security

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
    bi_platforms: {{}}
"""


class TestPasswordHashing:
    def test_hash_is_bcrypt_and_not_plaintext(self):
        pw = "Correct-Horse-9"
        h = security.hash_password(pw)
        assert h != pw and pw not in h
        assert h.startswith("$2b$") and len(h) == 60, h

    def test_hash_is_salted(self):
        """同样的密码两次哈希结果不同（有随机盐）。"""
        assert security.hash_password("same-password") != security.hash_password("same-password")

    def test_verify(self):
        h = security.hash_password("Right-Pass-123")
        assert security.verify_password("Right-Pass-123", h)
        assert not security.verify_password("Wrong-Pass-123", h)
        assert not security.verify_password("x", "not-a-hash")

    def test_input_validation(self):
        assert security.validate_username("ab") is not None
        assert security.validate_username("a" * 33) is not None
        assert security.validate_username("bad name") is not None
        assert security.validate_username("../etc") is not None
        assert security.validate_username("alice_01") is None
        assert security.validate_password("short") is not None
        assert security.validate_password("x" * 65) is not None
        assert security.validate_password("long-enough-pw") is None


class TestLoginTokens:
    def test_token_is_random_and_only_hash_would_be_stored(self):
        t1, t2 = security.new_token(), security.new_token()
        assert t1 != t2 and len(t1) >= 40
        h = security.hash_token(t1)
        assert len(h) == 64 and t1 not in h
        assert security.token_matches(t1, h)
        assert not security.token_matches(t2, h)

    def test_dummy_verify_runs(self):
        security.dummy_verify()


def _write_base_config(tmp_path: Path) -> Path:
    home = tmp_path / "home"
    home.mkdir(parents=True, exist_ok=True)
    base_db = tmp_path / "base.sqlite"
    with sqlite3.connect(str(base_db)) as c:
        c.execute("CREATE TABLE base_only (id INTEGER)")
    cfg = tmp_path / "agent.yml"
    cfg.write_text(BASE_AGENT_YML.format(home=home.as_posix(), base_db=base_db.as_posix()), encoding="utf-8")
    return cfg


class TestTenantConfig:
    @pytest.fixture
    def provider(self, tmp_path):
        tenants = tmp_path / "tenants"
        (tenants / "7" / "3").mkdir(parents=True)
        db_path = tenants / "7" / "3" / DB_FILE_NAME
        with sqlite3.connect(str(db_path)) as c:
            c.execute("CREATE TABLE tenant_orders (id INTEGER)")
        os.chmod(db_path, 0o444)
        return TenantAuthProvider(tenants_dir=str(tenants), base_config=str(_write_base_config(tmp_path)))

    def test_project_id_spelling(self):
        # 路径管理器只允许 [A-Za-z0-9_.-]，所以用 u<用户ID>_d<数据库ID> 而不是冒号
        assert project_name_for(7, 3) == "u7_d3"

    def test_paths_follow_user_and_db_ids(self, provider):
        assert Path(provider.db_path(7, 3)).parts[-3:] == ("7", "3", "data.sqlite")
        assert Path(provider.db_path(7, 3)).is_file()

    def test_config_keeps_models_but_swaps_datasource(self, provider, tmp_path):
        cfg = provider.build_config(7, 3, provider.db_path(7, 3))
        assert cfg.project_name == "u7_d3"
        assert list(cfg.services.datasources) == [TENANT_DATASOURCE], "基础库 biz_ecommerce 不能出现在租户配置里"
        assert cfg.current_datasource == TENANT_DATASOURCE
        # 连接器会把本地文件路径规范化成 sqlite:/// URL，比较路径部分即可
        assert cfg.services.datasources[TENANT_DATASOURCE].uri.endswith(provider.db_path(7, 3))
        # 模型配置原样保留（否则租户无法提问）
        assert "mock" in cfg.models
        assert cfg.models["mock"].base_url == "http://127.0.0.1:9"
        # 数据根目录沿用基础配置的 agent.home（数据卷），没有显式指定时不另起目录
        assert Path(cfg.home) == tmp_path / "home"

    def test_sessions_and_indexes_are_sharded_per_tenant(self, provider, tmp_path):
        a = provider.build_config(7, 3, provider.db_path(7, 3))
        b = provider.build_config(8, 3, provider.db_path(8, 3))
        # 会话目录 = {数据根目录}/sessions/{项目名}/（运行时再按用户分子目录，见 M0 验证）
        # 数据根目录：优先用构造参数 home，其次沿用基础配置的 agent.home（线上是数据卷
        # /data/.dataengineer），都没有时才落到 tenants 目录旁，绝不写进容器临时层
        base_home = tmp_path / "home"
        assert Path(a.home) == base_home and Path(a.session_dir) == base_home / "sessions" / "u7_d3"
        assert Path(b.session_dir) == base_home / "sessions" / "u8_d3"
        assert Path(a.rag_base_path) != Path(b.rag_base_path)

    def test_explicit_home_kwarg_wins(self, tmp_path):
        provider = TenantAuthProvider(
            tenants_dir=str(tmp_path / "tenants"), base_config=str(_write_base_config(tmp_path)), home="/mnt/vol"
        )
        cfg = provider.build_config(7, 3, provider.db_path(7, 3))
        assert Path(cfg.home) == Path("/mnt/vol")

    def test_config_cache_returns_same_object_per_tenant(self, provider):
        p = provider.db_path(7, 3)
        assert provider.config_for(7, 3, p) is provider.config_for(7, 3, p)
        assert provider.config_for(7, 3, p) is not provider.build_config(7, 3, p)
        provider.forget_config(7, 3)
        assert provider.config_for(7, 3, p) is not None

    def test_base_config_object_is_not_mutated(self, provider):
        before = dict(provider._load_base_parts()[1]["services"]["datasources"])
        provider.build_config(7, 3, provider.db_path(7, 3))
        assert dict(provider._load_base_parts()[1]["services"]["datasources"]) == before
