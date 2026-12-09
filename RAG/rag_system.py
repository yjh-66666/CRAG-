from __future__ import annotations

import json
import re
from datetime import datetime
from pathlib import Path
from threading import Lock
from typing import Any, Dict, List, Optional

from langchain_core.documents import Document
from langchain_openai import ChatOpenAI

from .config import RAGConfig
from .document_processor import DocumentProcessor
from .embeddings import LocalEmbeddings
from .models import ChatMessage
from .rerank import Reranker
from .retrieval import HybridRetriever, build_department_expr
from .vector_store import VectorStoreManager


# ═══════════════════════════════════════════════════════════════
# EnterpriseRAG — 核心编排引擎 (面试重点)
# 职责: 调度所有子模块，串联"检索→改写→回答"全链路
# 依赖注入: DocumentProcessor / VectorStoreManager / HybridRetriever / Reranker / LLM
# ═══════════════════════════════════════════════════════════════
class EnterpriseRAG:
    def __init__(self, config: Optional[RAGConfig] = None):
        self.config = config or RAGConfig()
        # 文档处理器: PDF增强管线(清洗→表格→OCR→字体标题)
        self.doc_processor = DocumentProcessor(self.config)
        # 本地Embedding: BGE-small-zh-v1.5, 384维, 支持CPU/CUDA切换
        self.embeddings = LocalEmbeddings(self.config.embedding_model_path, device=self.config.embedding_device)
        # 向量库: 支持Milvus(生产)/Chroma(本地开发) 双后端切换
        self.vector_store = VectorStoreManager(self.config, self.embeddings)
        # 混合检索: Dense(BGE) + BM25(自实现), alpha=0.7 偏向语义
        self.hybrid = HybridRetriever(alpha=self.config.hybrid_alpha)
        # 精排模型: BGE-reranker-base CrossEncoder, 首次调用延迟加载
        self.reranker = Reranker(self.config.rerank_model_path, device=self.config.rerank_device)
        # LLM: DeepSeek v3, 延迟初始化 (首次调用init_llm)
        self.llm: Optional[ChatOpenAI] = None

        # 对话历史写入的线程安全锁
        self._history_lock = Lock()
        # 全量语料 BM25 索引缓存: (文档数, 索引)。文档数变了就重建。
        self._bm25_cache = None
        # 最近一次回答的引用统计(RAG_CITATION_V2 打开时写入), 供评测脚本读取。
        self.last_citation_stats = {}
        # 最近一次事实核查的结果(RAG_SELF_CHECK 打开时写入)。
        self.last_self_check_stats = {}

        Path(self.config.upload_dir).mkdir(parents=True, exist_ok=True)
        Path(self.config.metadata_db_path).mkdir(parents=True, exist_ok=True)
        Path(self.config.chat_history_dir).mkdir(parents=True, exist_ok=True)

    def _metadata_file(self) -> Path:
        return Path(self.config.metadata_db_path) / "metadata.json"

    def _load_metadata(self) -> Dict[str, Dict[str, Any]]:
        p = self._metadata_file()
        if not p.exists():
            return {}
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            return {}

    def get_document_info(self, document_id: str) -> Optional[Dict[str, Any]]:
        db = self._load_metadata()
        return db.get(document_id)

    def init_llm(self) -> None:
        if self.llm is not None:
            return
        if not self.config.openai_api_key:
            raise ValueError("未配置 OPENAI_API_KEY")
        self.llm = ChatOpenAI(
            model=self.config.openai_chat_model,
            api_key=self.config.openai_api_key,
            base_url=self.config.openai_base_url,
            temperature=0.2,
            timeout=40,
            max_tokens=1800,
        )

    @staticmethod
    def detect_intent(question: str) -> str:
        q = question.lower()
        if any(k in q for k in ["document_id", "文档id", "哈希", "file_hash", "上传者", "元数据"]):
            return "doc_meta"
        if any(k in q for k in ["查找", "检索", "有哪些", "相关文档", "搜索"]):
            return "search"
        return "qa"

    # ═══════════════════════════════════════════════════════════════
    # rewrite_query() — 多轮对话Query改写 (解决指代消解)
    # 触发条件: rewrite_enabled=True 且 question ≤ 40字符
    # 逻辑: 将最近20轮对话 + 当前问题 → LLM改写为独立可检索的一句话
    # 如: "那第二条呢?" → "年假政策的第二条是什么?"
    # ═══════════════════════════════════════════════════════════════
    def rewrite_query(self, question: str, chat_history: Optional[List[Dict[str, str]]] = None) -> str:
        if not self.config.rewrite_enabled:
            return question.strip()
        if not chat_history:
            return question.strip()
        if len(question.strip()) > 40:
            return question.strip()
        try:
            self.init_llm()
            history = chat_history[-20:]
            history_text = "\n".join([f"{m.get('role')}: {m.get('content')}" for m in history if m.get("content")])
            prompt = (
                "你是查询改写助手。请将用户最后问题改写为可独立检索的一句话。只输出改写文本。\n\n"
                f"对话历史:\n{history_text}\n\n"
                f"用户问题:\n{question}\n\n"
                "改写结果:"
            )
            resp = self.llm.invoke(prompt)
            out = (getattr(resp, "content", None) or str(resp)).strip()
            return out or question.strip()
        except Exception:
            return question.strip()

    def ingest_files(self, file_paths: List[Path], department: str, user: str, custom_metadata: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        custom_metadata = custom_metadata or {}
        docs, sources = self.doc_processor.ingest_uploaded_files(file_paths, department=department, custom_metadata=custom_metadata)
        if not docs:
            return {"status": "no_documents", "documents": 0, "chunks": 0}

        chunks = self.doc_processor.split_documents(docs)
        for c in chunks:
            c.metadata["department"] = department
            c.metadata["ingest_user"] = user

        self.vector_store.build_or_load(chunks)
        self.doc_processor.persist_metadata(self.config.metadata_db_path, sources)
        return {"status": "ok", "documents": len(sources), "chunks": len(chunks)}

    # ═══════════════════════════════════════════════════════════════
    # _calculate_freshness() — 文档新鲜度衰减
    # 设计理念: 企业文档越新越有价值, 2年以上的文档视为过时
    # ≤90天=1.0 | 90~720天线性衰减 | ≥720天=0.0
    # 最终打分中freshness_weight=0.25, 不影响语义相关性主导地位
    # ═══════════════════════════════════════════════════════════════
    def _calculate_freshness(self, doc: Document) -> float:
        t = doc.metadata.get("last_modified") or doc.metadata.get("upload_time")
        try:
            dt = datetime.fromisoformat(str(t))
        except Exception:
            return 0.5
        days = max(0, (datetime.now() - dt).days)
        if days <= 90:
            return 1.0
        if days >= 720:
            return 0.0
        return max(0.0, 1 - (days - 90) / 630)

    @staticmethod
    def _normalize_score_list(values: List[float]) -> List[float]:
        if not values:
            return []
        mn = min(values)
        mx = max(values)
        if abs(mx - mn) < 1e-9:
            return [0.5 for _ in values]
        return [(v - mn) / (mx - mn) for v in values]

    def _bm25_index(self):
        """Corpus-wide BM25, built once per corpus size and reused.

        None when the backend cannot enumerate its collection (Milvus) - the caller then keeps
        the legacy re-scoring path, which is still correct, just narrower.
        """
        if not self._true_hybrid_enabled():
            return None
        try:
            docs = self.vector_store.all_documents()
        except Exception:
            docs = None
        if not docs:
            return None
        if self._bm25_cache is None or self._bm25_cache[0] != len(docs):
            from .retrieval import BM25Index

            self._bm25_cache = (len(docs), BM25Index(docs))
        return self._bm25_cache[1]

    @staticmethod
    def _true_hybrid_enabled() -> bool:
        import os

        return os.getenv("RAG_TRUE_HYBRID", "").strip().lower() in ("1", "true", "yes", "on")

    def _dense_candidates(self, query: str, department: str, fetch_k: int, expr: Optional[str]):
        final_expr = build_department_expr(department, custom_expr=expr)
        dense_raw = self.vector_store.similarity_search_with_score(query, k=fetch_k, expr=final_expr)

        docs = [d for d, _ in dense_raw]
        scores = [float(s) for _, s in dense_raw]

        if self.config.vectorstore_type == "chroma":
            keep_docs, keep_scores = [], []
            dept_key = str(department or "").strip().lower()
            for d, s in zip(docs, scores):
                doc_department = str(d.metadata.get("department", "")).strip().lower()
                # public 文档对所有部门可见（公共制度本来就该全员可查），
                # 其余必须严格同部门 —— 这是 Chroma 缺 scalar filtering 的代码层兜底。
                if doc_department != dept_key and doc_department != "public":
                    continue
                keep_docs.append(d)
                keep_scores.append(s)
            return keep_docs, keep_scores

        return docs, scores

    # ═══════════════════════════════════════════════════════════════
    # search() — 完整7步检索链路 (面试必讲)
    # Step1 Dense检索 → Step2 BM25召回 → Step3 融合 → Step4 部门过滤
    # → Step5 Rerank精排 → Step6 新鲜度衰减 → Step7 最终加权打分
    # ═══════════════════════════════════════════════════════════════
    def search(self, query: str, department: str, k: int = 10, expr: Optional[str] = None):
        if self.vector_store.vectorstore is None:
            self.vector_store.build_or_load(documents=None)

        fetch_k = max(self.config.hybrid_fetch_k, k)
        # [Step 1] Dense向量检索: Milvus scalar filtering 在数据库层过滤部门
        dense_docs, dense_scores = self._dense_candidates(query, department, fetch_k, expr)

        # Chroma补偿: 候选不足时扩大召回范围 (Chroma filter能力有限, 代码层兜底)
        if len(dense_docs) < k and self.config.vectorstore_type == "chroma":
            dense_docs, dense_scores = self._dense_candidates(query, department, max(fetch_k * 3, 50), expr)

        # [Step 1b] RAG_MULTIHOP=1 —— 把 "A 和 B" 拆成两个子问题各召回一次，池化后交给后面
        # 同一条融合链路。子问题的结果排在原问题结果之后：原问题是用户真正问的，子问题只是
        # 补召回，不能让它们盖掉原问题的排名。
        import os

        if os.getenv("RAG_MULTIHOP", "").strip().lower() in ("1", "true", "yes", "on"):
            from .retrieval import decompose_query

            sub_queries = decompose_query(query)
            if sub_queries:
                seen = {str(d.metadata.get("chunk_uid") or d.metadata.get("document_id") or id(d)) for d in dense_docs}
                for sub in sub_queries:
                    sub_docs, sub_scores = self._dense_candidates(sub, department, fetch_k, expr)
                    for doc, score in zip(sub_docs, sub_scores):
                        key = str(doc.metadata.get("chunk_uid") or doc.metadata.get("document_id") or id(doc))
                        if key in seen:
                            continue
                        seen.add(key)
                        dense_docs.append(doc)
                        dense_scores.append(float(score))

        # [Step 2+3] 两条路:
        #   默认 —— BM25 对 Dense 候选集重打分, Min-Max 归一化后加权求和(旧路径, 保留可回滚)
        #   RAG_TRUE_HYBRID=1 —— BM25 从全量语料独立召回, 与 Dense 用 RRF 融合
        bm25_index = self._bm25_index()
        if bm25_index is not None:
            from .retrieval import rrf_fuse

            import os

            bm25_docs = bm25_index.ranked(query, top_n=fetch_k)
            # Dense is the stronger retriever on this corpus, so BM25 gets a smaller vote.
            # 1.0 (plain RRF) was measured at MRR 0.862 vs the 0.934 baseline - see the report.
            bm25_weight = float(os.getenv("RAG_RRF_BM25_WEIGHT", "0.35") or 0.35)
            fused_pairs = rrf_fuse(
                [dense_docs, bm25_docs], top_k=max(k, fetch_k), weights=[1.0, bm25_weight]
            )
            docs = [d for d, _ in fused_pairs]
            fused_scores = [s for _, s in fused_pairs]
        else:
            bm25_map = self.hybrid.bm25_score_map(query, dense_docs)
            docs, fused_scores = self.hybrid.fuse(dense_docs, dense_scores, bm25_map, top_k=max(k, fetch_k))

        def _normalize_department(value: str) -> str:
            return str(value or "").strip().lower()

        target_department = _normalize_department(department)
        filtered_docs, filtered_scores = [], []
        for d, s in zip(docs, fused_scores):
            doc_department = _normalize_department(d.metadata.get("department", ""))
            # 同部门 or public 才放行。public 是全员可见的公共制度，
            # 之前只做等值匹配，导致 finance/hr/it 用户查不到任何公共文档。
            if target_department and doc_department != target_department and doc_department != "public":
                continue
            filtered_docs.append(d)
            filtered_scores.append(float(s))

        # [Step 4] 部门二次过滤: 确保department精确匹配 (Chroma模式下必要, Milvus已在数据库层过滤)
        hybrid_scores = [float(s) for s in filtered_scores]
        # [Step 6] 新鲜度计算: ≤90天=1.0, 90-720天线性衰减, ≥720天=0.0
        freshness_scores = [float(self._calculate_freshness(d)) for d in filtered_docs]
        rerank_scores = [0.0 for _ in filtered_docs]

        # [Step 5] Rerank精排: BGE-reranker-base CrossEncoder逐对打分, weight=0.7偏向精排信号
        if self.config.rerank_enabled and filtered_docs:
            rerank_limit = max(k, self.config.rerank_top_n)
            rerank_docs = filtered_docs[:rerank_limit]
            rerank_base_scores = filtered_scores[:rerank_limit]
            try:
                rerank_docs, rerank_out_scores = self.reranker.rerank(
                    query=query,
                    docs=rerank_docs,
                    base_scores=rerank_base_scores,
                    top_n=self.config.rerank_top_n,
                    weight=self.config.rerank_weight,
                )
                rerank_map = {id(d): float(s) for d, s in zip(rerank_docs, rerank_out_scores)}
                rerank_scores = [rerank_map.get(id(d), 0.0) for d in filtered_docs]
            except Exception:
                rerank_scores = [0.0 for _ in filtered_docs]

        # [Step 7] 三路融合最终打分: hybrid(0.7) + freshness(0.25) + rerank(0.7)
        # 注意: 三个权重不是归一化到1.0的关系, 而是各自独立贡献
        hybrid_norm = self._normalize_score_list(hybrid_scores)
        freshness_norm = self._normalize_score_list(freshness_scores)
        rerank_norm = self._normalize_score_list(rerank_scores)

        final_docs = []
        for idx, d in enumerate(filtered_docs):
            final_score = (
                self.config.hybrid_alpha * (hybrid_norm[idx] if idx < len(hybrid_norm) else 0.0)
                + self.config.freshness_weight * (freshness_norm[idx] if idx < len(freshness_norm) else 0.0)
                + self.config.rerank_weight * (rerank_norm[idx] if idx < len(rerank_norm) else 0.0)
            )
            final_docs.append((d, final_score))

        final_docs = sorted(final_docs, key=lambda x: x[1], reverse=True)
        ordered = [x[0] for x in final_docs]
        scores_out = [float(x[1]) for x in final_docs]

        import os as _os

        # Dedup runs before the MMR selection: two identical passages are not "diverse", they
        # are one passage occupying two slots.
        if _os.getenv("RAG_DEDUP", "").strip().lower() in ("1", "true", "yes", "on"):
            kept: List[str] = []
            kept_docs, kept_scores = [], []
            for doc, score in zip(ordered, scores_out):
                text = re.sub(r"\s+", "", doc.page_content or "")[:120]
                key = (str(doc.metadata.get("source_file") or ""), text)
                if key in kept:
                    continue
                kept.append(key)
                kept_docs.append(doc)
                kept_scores.append(score)
            ordered, scores_out = kept_docs, kept_scores

        if _os.getenv("RAG_MMR", "").strip().lower() in ("1", "true", "yes", "on"):
            from .retrieval import mmr

            try:
                diverse = mmr(
                    query,
                    ordered,
                    self.embeddings,
                    lambda_param=float(_os.getenv("RAG_MMR_LAMBDA", "0.7") or 0.7),
                    limit=k,
                )
                score_by_id = {id(doc): score for doc, score in zip(ordered, scores_out)}
                ordered = diverse
                scores_out = [score_by_id.get(id(doc), 0.0) for doc in diverse]
            except Exception:
                pass

        return ordered[:k], scores_out[:k]

    def _history_file(self, user: str, department: str, session_id: str) -> Path:
        safe = lambda s: re.sub(r"[^a-zA-Z0-9_-]", "_", s or "default")
        return Path(self.config.chat_history_dir) / f"chat_{safe(user)}_{safe(department)}_{safe(session_id)}.jsonl"

    def load_history(self, user: str, department: str, session_id: str) -> List[Dict[str, str]]:
        p = self._history_file(user, department, session_id)
        if not p.exists():
            return []
        out: List[Dict[str, str]] = []
        for line in p.read_text(encoding="utf-8").splitlines():
            try:
                obj = json.loads(line)
                if isinstance(obj, dict) and obj.get("content"):
                    out.append({"role": str(obj.get("role", "user")), "content": str(obj.get("content", ""))})
            except Exception:
                continue
        return out

    def save_history(self, user: str, department: str, session_id: str, messages: List[Dict[str, str]]) -> None:
        p = self._history_file(user, department, session_id)
        trimmed = messages[-self.config.chat_history_max_turns * 2 :]
        with self._history_lock:
            lines = [json.dumps(ChatMessage(role=m["role"], content=m["content"]).model_dump(), ensure_ascii=False) for m in trimmed]
            p.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")

    # ═══════════════════════════════════════════════════════════════
    # answer() — LLM答案生成 (防幻觉设计 — 面试重点)
    # 4层防幻觉:
    #   1. Prompt约束: "仅根据提供上下文回答, 不要编造"
    #   2. 明确拒答: "如果证据不足, 请回答: 根据现有知识库信息, 无法回答该问题"
    #   3. 引用机制: [1][2] 强制关联证据来源
    #   4. temperature=0.2 降低随机性
    # LLM: DeepSeek v3, timeout=40s, max_tokens=1800
    # ═══════════════════════════════════════════════════════════════
    def answer(self, question: str, docs: List[Document], chat_history: Optional[List[Dict[str, str]]] = None) -> str:
        if not docs:
            return "根据当前权限和知识库内容，无法回答该问题。"

        try:
            self.init_llm()
        except Exception:
            refs = "\n".join([f"[{i + 1}] {d.page_content[:180]}" for i, d in enumerate(docs[:5])])
            return f"当前未配置大模型密钥，先返回检索摘要：\n{refs}"

        context = "\n\n".join(
            [f"[{i + 1}] {d.page_content}\n(source={d.metadata.get('source_file')}, document_id={d.metadata.get('document_id')}, page={d.metadata.get('page_index')})" for i, d in enumerate(docs)]
        )
        history_text = ""
        if chat_history:
            history_text = "\n".join([f"{m.get('role')}: {m.get('content')}" for m in chat_history[-20:]])

        import os

        format_contract = ""
        if os.getenv("RAG_FORMAT_CONTRACT", "").strip().lower() in ("1", "true", "yes", "on"):
            # The citation rule the old prompt gave ("回答中请使用引用标记") did not say which
            # sentence needs one, so markers ended up clustered on some claims and absent from
            # others. Naming the unit - every sentence that states a fact - is what makes the
            # marker set checkable.
            format_contract = (
                "输出格式（严格遵守）：\n"
                "1. 第一行用一句话给出结论。\n"
                "2. 然后分点列出依据，每条依据的末尾标注来源编号，如 [1]。\n"
                "3. 每一句陈述事实的话都必须至少带一个来源编号；没有来源支持的推断不要写。\n"
                "4. 只使用上面上下文里出现过的编号，不要编造编号。\n"
                "5. 如果上下文不足以回答，直接回答：根据现有知识库信息，无法回答该问题。\n\n"
            )
        prompt = (
            "你是企业知识助手。仅根据提供上下文回答，不要编造。\n"
            "如果证据不足，请回答：根据现有知识库信息，无法回答该问题。\n"
            "回答中请使用引用标记 [1][2]。\n\n"
            f"{format_contract}"
            f"对话历史:\n{history_text}\n\n"
            f"上下文:\n{context}\n\n"
            f"问题: {question}\n\n"
            "回答:"
        )
        resp = self.llm.invoke(prompt)
        answer = (getattr(resp, "content", None) or str(resp)).strip()

        # RAG_SELF_CHECK=1 —— 第二遍只做一件事: 逐句问"上下文支持这句话吗", 把不支持的删掉。
        # 第一遍的 prompt 已经说了"不要编造", 说了不等于做到; 把答案本身当成待审计对象再读一遍,
        # 是唯一能在不换模型的前提下压掉无据断言的杠杆。
        if os.getenv("RAG_SELF_CHECK", "").strip().lower() in ("1", "true", "yes", "on"):
            checked, self.last_self_check_stats = self._verify_claims(question, context, answer)
            answer = checked

        if os.getenv("RAG_CITATION_V2", "").strip().lower() in ("1", "true", "yes", "on"):
            from .citations import normalize

            answer, self.last_citation_stats = normalize(answer, docs)
        return answer

    def _verify_claims(self, question: str, context: str, answer: str):
        """Second pass: (checked_answer, stats). Returns the original answer on any failure.

        The check is deliberately narrow - delete what the context does not support, change
        nothing else - because a pass that also rewrites is a second generation, and its errors
        would be indistinguishable from the first pass's.
        """
        stats: Dict[str, object] = {"checked": False, "unsupported": 0}
        prompt = (
            "你是事实核查员。下面是一份答案和它依据的上下文。\n"
            "逐句检查答案：这一句表达的信息，能在上下文里找到依据吗？\n"
            "只做一件事：把找不到依据的句子从答案里删掉，其余内容一字不改。\n"
            "引用编号 [n] 原样保留。不要润色，不要补充。\n\n"
            f"上下文:\n{context}\n\n"
            f"问题: {question}\n\n"
            f"答案:\n{answer}\n\n"
            "只输出一个 JSON 对象，不要有其他文字：\n"
            '{"unsupported": ["删掉的句子原文", ...], "answer": "删除后的完整答案"}'
        )
        try:
            resp = self.llm.invoke(prompt)
            raw = (getattr(resp, "content", None) or str(resp)).strip()
            match = re.search(r"\{.*\}", raw, flags=re.S)
            if not match:
                return answer, stats
            payload = json.loads(match.group(0))
            checked = str(payload.get("answer") or "").strip()
            unsupported = payload.get("unsupported") or []
            # An empty or near-empty rewrite means the model deleted everything; that is a
            # failure of the checker, not evidence that the answer was wrong.
            if len(checked) < max(10, 0.3 * len(answer)):
                return answer, stats
            stats = {"checked": True, "unsupported": len(unsupported) if isinstance(unsupported, list) else 0}
            return checked, stats
        except Exception:
            return answer, stats
