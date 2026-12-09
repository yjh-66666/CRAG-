from __future__ import annotations

from pathlib import Path
from typing import Optional, Set

from pydantic import AliasChoices, Field
from pydantic_settings import BaseSettings, SettingsConfigDict

# 包根目录 = 本文件所在目录。所有相对路径（.env / models / chroma_db ...）都以它为基准，
# 而不是以进程的 CWD 为基准 —— 否则从不同目录启动会解析到不同位置，静默读到空的模型目录。
BASE_DIR = Path(__file__).resolve().parent


def _safe_choice(value: Optional[str], allowed: set[str], default: str) -> str:
    if not value:
        return default
    value = str(value).strip().lower()
    return value if value in allowed else default


def _resolve_path(value: Optional[str], default: str) -> str:
    raw = Path(value or default).expanduser()
    return str(raw if raw.is_absolute() else (BASE_DIR / raw).resolve())


# ═══════════════════════════════════════════════════════════════
# RAGConfig — 统一配置中心 (pydantic-settings, 读取.env)
# 面试要能说出关键数字:
#   chunk_size=900, overlap=180(20%), hybrid_alpha=0.7
#   hybrid_fetch_k=40, top_k=10, freshness_weight=0.25
#   rerank_weight=0.7, rerank_top_n=20
# 向量库双后端: milvus(生产) / chroma(本地开发)
# 鉴权三模式: none / api_key / login
# ═══════════════════════════════════════════════════════════════
class RAGConfig(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=str(BASE_DIR / ".env"),
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    app_name: str = "RAG Project"
    app_host: str = "127.0.0.1"
    app_port: int = 8010

    vectorstore_type: str = "chroma"

    milvus_host: str = "127.0.0.1"
    milvus_port: int = 19530
    milvus_db_name: str = "default"
    milvus_collection: str = "rag_docs"
    milvus_user: Optional[str] = None
    milvus_password: Optional[str] = None

    chroma_path: str = "./chroma_db_rag"
    chroma_collection: str = "rag_docs"

    embedding_model_path: str = "./models/bge-small-zh-v1.5"
    embedding_device: str = "cpu"

    rerank_enabled: bool = False
    rerank_model_path: str = "./models/bge-reranker-base"
    rerank_device: str = "cpu"
    rerank_top_n: int = 20
    rerank_weight: float = 0.7

    openai_api_key: Optional[str] = None
    openai_base_url: str = "https://api.deepseek.com/v1"
    # 必须与 .env 一致：服务端只认 deepseek-flash / deepseek-v4-pro，
    # 旧的 "deepseekv3_1" 已失效（会返回 400）。
    openai_chat_model: str = "deepseek-v4-pro"

    max_upload_files: int = 5
    chunk_size: int = 900
    chunk_overlap: int = 180
    coarse_chunk_size: int = 1500
    coarse_chunk_overlap: int = 100
    max_upload_file_mb: int = 30

    top_k: int = 10
    hybrid_fetch_k: int = 40
    hybrid_alpha: float = 0.7
    freshness_weight: float = 0.25
    freshness_trigger_similarity: float = 0.55
    rewrite_enabled: bool = True

    auth_mode: str = "login"
    api_keys: str = ""
    # .env 里历史上写的是 USER_ACCOUNTS，而字段名是 user_accounts_raw。
    # pydantic-settings 默认只认「字段名的大写形式」= USER_ACCOUNTS_RAW，
    # 于是 USER_ACCOUNTS 那一行被 extra="ignore" 悄悄吞掉 —— 账号从来没加载过，
    # 登录必然失败。这里用 AliasChoices 同时认两个名字，旧 .env 不用改。
    user_accounts_raw: str = Field(
        default="{}",
        validation_alias=AliasChoices("USER_ACCOUNTS_RAW", "USER_ACCOUNTS"),
    )

    # 自助注册允许的部门白名单（逗号分隔）。默认只给 public：
    # 否则任何人都能注册成 finance，把按部门隔离的鉴权直接架空。
    # 需要开放更多部门时在 .env 里写 REGISTER_ALLOWED_DEPARTMENTS=public,hr
    register_allowed_departments: str = "public"

    chat_history_dir: str = "./chat_history_rag"
    chat_history_max_turns: int = 20

    upload_dir: str = "./rag_uploads"
    metadata_db_path: str = "./rag_metadata"

    def __init__(self, **data):
        super().__init__(**data)
        self.vectorstore_type = _safe_choice(self.vectorstore_type, {"milvus", "chroma"}, "chroma")
        self.auth_mode = _safe_choice(self.auth_mode, {"none", "api_key", "login"}, "login")
        self.chroma_path = _resolve_path(self.chroma_path, "./chroma_db_rag")
        self.embedding_model_path = _resolve_path(self.embedding_model_path, "./models/bge-small-zh-v1.5")
        self.rerank_model_path = _resolve_path(self.rerank_model_path, "./models/bge-reranker-base")
        self.chat_history_dir = _resolve_path(self.chat_history_dir, "./chat_history_rag")
        self.upload_dir = _resolve_path(self.upload_dir, "./rag_uploads")
        self.metadata_db_path = _resolve_path(self.metadata_db_path, "./rag_metadata")

    def allowed_register_departments(self) -> Set[str]:
        """自助注册可选的部门集合。默认 {"public"}。"""
        raw = (self.register_allowed_departments or "").split(",")
        return {x.strip().lower() for x in raw if x.strip()} or {"public"}
