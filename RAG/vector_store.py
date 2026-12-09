from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple

from langchain_core.documents import Document
from langchain_community.vectorstores import Chroma, Milvus

from .config import RAGConfig


def _build_milvus_connection_args(config: RAGConfig) -> Dict[str, Any]:
    return {
        "host": config.milvus_host,
        "port": str(config.milvus_port),
        "db_name": config.milvus_db_name,
    }


# ═══════════════════════════════════════════════════════════════
# 分数约定收敛 —— 这是本模块存在的意义之一
#
# 两个后端返回的原始 score 都是【距离】(越小越相似):
#   · Chroma: similarity_search_with_score 返回 L2 距离
#     官方文档原文 "Lower score represents more similarity"
#   · Milvus: langchain_community 建索引时所有 index 类型的
#     metric_type 默认都是 "L2" (见 langchain_community/vectorstores/milvus.py
#     的 INDEX_PARAM 表), 返回的同样是距离
#
# 而上层 HybridRetriever._normalize_map() 的语义是"越大越好"。
# 如果直接把距离透传上去, min-max 归一化会把【最不相关】的文档映射成 1.0、
# 最相关的映射成 0.0, 排序被整个反过来 —— 而 dense 在融合里占大头。
#
# 所以统一在这里翻转成相似度, 让"越大越好"成为进入上层前的唯一约定。
# (min-max 是单调变换, 所以这个翻转只影响方向, 不影响相对次序)
#
# ⚠️ 若以后把 Milvus 索引改成 IP / COSINE (metric_type 为内积, 本身就是
#    越大越好), 这个函数必须同步去掉, 否则方向又反回去。
# ═══════════════════════════════════════════════════════════════
def _distance_to_similarity(distance: float) -> float:
    return 1.0 / (1.0 + max(float(distance), 0.0))


def _get_milvus_store(embeddings, connection_args, collection_name, documents=None):
    if documents:
        return Milvus.from_documents(
            documents,
            embeddings,
            connection_args=connection_args,
            collection_name=collection_name,
        )

    return Milvus(
        embedding_function=embeddings,
        connection_args=connection_args,
        collection_name=collection_name,
    )


# ═══════════════════════════════════════════════════════════════
# VectorStoreManager — 向量库双后端管理 (面试要点)
# Milvus: 生产环境, 分布式, 原生scalar filtering(expr), 百万级向量
# Chroma: 本地开发, 零运维, 文件持久化, 内嵌运行
# 通过 RAGConfig.vectorstore_type 环境变量一键切换, 上层代码透明
# Milvus scalar filtering在数据库层过滤, Chroma在代码层二次过滤
# ═══════════════════════════════════════════════════════════════
class VectorStoreManager:
    def __init__(self, config: RAGConfig, embeddings: Any):
        self.config = config
        self.embeddings = embeddings
        self.vectorstore: Optional[Any] = None

    @staticmethod
    def _milvus_search_kwargs(expr: Optional[str] = None) -> Dict[str, Any]:
        kwargs: Dict[str, Any] = {}
        if expr:
            kwargs["expr"] = expr
        return kwargs

    # ═══════════════════════════════════════════════════════
    # build_or_load() — 向量库初始化 (双后端分支)
    # documents=None → 加载已有向量库 | documents有值 → 重新入库
    # Milvus: from_documents(有docs) / 直接构造函数(无docs)
    # Chroma: from_documents(有docs) / 直接构造函数(无docs, 从persist_directory加载)
    # ═══════════════════════════════════════════════════════
    def build_or_load(self, documents: Optional[List[Document]] = None) -> None:
        if self.config.vectorstore_type == "milvus":
            connection_args = _build_milvus_connection_args(self.config)
            self.vectorstore = _get_milvus_store(
                self.embeddings,
                connection_args,
                self.config.milvus_collection,
                documents,
            )
            return

        if documents:
            self.vectorstore = Chroma.from_documents(
                documents=documents,
                embedding=self.embeddings,
                persist_directory=self.config.chroma_path,
                collection_name=self.config.chroma_collection,
            )
        else:
            self.vectorstore = Chroma(
                embedding_function=self.embeddings,
                persist_directory=self.config.chroma_path,
                collection_name=self.config.chroma_collection,
            )

    # ═══════════════════════════════════════════════════════
    # similarity_search_with_score() — 统一检索接口
    # Milvus: 传入expr做数据库层scalar filtering (按department过滤)
    # Chroma: 不传expr, 在rag_system中代码层二次过滤
    # ═══════════════════════════════════════════════════════
    def all_documents(self) -> Optional[List[Document]]:
        """Every chunk in the collection, or None when the backend cannot enumerate.

        Needed by the true-hybrid path: BM25 has to be able to surface a chunk the dense
        retriever never returned, so it needs the whole corpus rather than the top-k slice.
        Chroma can dump the collection; Milvus cannot without a full scan, so it reports None
        and the caller keeps the re-scoring path.
        """
        if self.vectorstore is None:
            return None
        if self.config.vectorstore_type != "chroma":
            return None
        try:
            raw = self.vectorstore.get()
        except Exception:
            return None
        texts = raw.get("documents") or []
        metadatas = raw.get("metadatas") or []
        docs: List[Document] = []
        for text, metadata in zip(texts, metadatas):
            if text:
                docs.append(Document(page_content=text, metadata=dict(metadata or {})))
        return docs or None

    def similarity_search_with_score(self, query: str, k: int, expr: Optional[str] = None) -> List[Tuple[Document, float]]:
        """统一检索接口。返回的 score 一律是【相似度】(越大越相似)。

        两个后端的原生返回都是距离，这里统一翻转（见 _distance_to_similarity）。
        """
        if self.vectorstore is None:
            raise RuntimeError("向量库尚未初始化")

        if self.config.vectorstore_type == "milvus":
            raw = self.vectorstore.similarity_search_with_score(query, k=k, **self._milvus_search_kwargs(expr))
        else:
            raw = self.vectorstore.similarity_search_with_score(query, k=k)

        return [(d, _distance_to_similarity(s)) for d, s in raw]