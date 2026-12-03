from __future__ import annotations

import math
import re
from collections import Counter
from typing import Dict, List, Optional, Tuple

from langchain_core.documents import Document

from .text_cleaning import tokenize_zh_en


# ═══════════════════════════════════════════════════════════════
# HybridRetriever — 混合检索引擎 (面试重点)
# 实现: Dense(BGE向量) + BM25(自实现关键词) 混合检索
# 为什么自实现BM25而不是用Elasticsearch?
#   1. 零外部依赖, 不需要额外部署ES集群
#   2. 对Dense候选集做"重打分", 而非全量检索, 计算量可控
#   3. 中英文混合分词策略(中文逐字+英文词级)简单有效
# ═══════════════════════════════════════════════════════════════
class HybridRetriever:
    def __init__(self, alpha: float = 0.7):
        # alpha: Dense vs BM25 的融合权重, 0.7更信任语义匹配
        # 通过离线评测集网格搜索调参
        self.alpha = max(0.0, min(1.0, alpha))

    # ═══════════════════════════════════════════════════════
    # bm25_score_map() — 自实现BM25关键词评分
    # 标准BM25公式:
    #   IDF = log((N - df + 0.5) / (df + 0.5) + 1)  平滑IDF
    #   TF  = f*(k1+1) / (f + k1*(1-b + b*dl/avgdl))
    #   k1=1.5(词频饱和度), b=0.75(长度归一化)
    # 分词: tokenize_zh_en() → 中文逐字 + 英文词级
    # ═══════════════════════════════════════════════════════

    def bm25_score_map(self, query: str, docs: List[Document]) -> Dict[str, float]:
        q = tokenize_zh_en(query)
        if not q or not docs:
            return {}

        tokenized = [tokenize_zh_en(d.page_content) for d in docs]
        n = len(tokenized)
        avgdl = sum(len(t) for t in tokenized) / max(1, n)

        df = Counter()
        for toks in tokenized:
            df.update(set(toks))

        k1, b = 1.5, 0.75
        out: Dict[str, float] = {}

        for d, toks in zip(docs, tokenized):
            tf = Counter(toks)
            dl = len(toks)
            s = 0.0
            for t in q:
                nt = df.get(t, 0)
                if nt == 0:
                    continue
                idf = math.log((n - nt + 0.5) / (nt + 0.5) + 1)
                f = tf.get(t, 0)
                denom = f + k1 * (1 - b + b * dl / max(avgdl, 1e-9))
                s += idf * ((f * (k1 + 1)) / max(denom, 1e-9))
            key = str(d.metadata.get("chunk_uid") or d.metadata.get("document_id") or id(d))
            out[key] = s
        return out

    @staticmethod
    def _normalize_map(m: Dict[str, float]) -> Dict[str, float]:
        if not m:
            return {}
        vals = list(m.values())
        mn, mx = min(vals), max(vals)
        if abs(mx - mn) < 1e-9:
            return {k: 0.5 for k in m}
        return {k: (v - mn) / (mx - mn) for k, v in m.items()}

    # ═══════════════════════════════════════════════════════
    # fuse() — Dense+BM25融合 (面试重点)
    # 1. Min-Max归一化: 将dense和bm25的原始分数映射到[0,1]
    # 2. 加权求和: final = 0.7*dense_norm + 0.3*bm25_norm
    # 3. 取top_k返回
    # alpha=1.0=纯语义(漏精确术语), alpha=0.0=纯关键词(漏同义表达)
    # ═══════════════════════════════════════════════════════
    def fuse(
        self,
        dense_docs: List[Document],
        dense_scores: List[float],
        bm25_map: Dict[str, float],
        top_k: int,
    ) -> Tuple[List[Document], List[float]]:
        if not dense_docs:
            return [], []

        dense_map: Dict[str, float] = {}
        by_key: Dict[str, Document] = {}
        for d, s in zip(dense_docs, dense_scores):
            key = str(d.metadata.get("chunk_uid") or d.metadata.get("document_id") or id(d))
            dense_map[key] = float(s)
            by_key[key] = d

        nd = self._normalize_map(dense_map)
        nb = self._normalize_map(bm25_map)

        all_keys = set(nd) | set(nb)
        fused: Dict[str, float] = {}
        for k in all_keys:
            fused[k] = self.alpha * nd.get(k, 0.0) + (1 - self.alpha) * nb.get(k, 0.0)

        ranked = sorted(fused.items(), key=lambda x: x[1], reverse=True)[:top_k]
        docs = [by_key[k] for k, _ in ranked if k in by_key]
        scores = [fused[k] for k, _ in ranked if k in by_key]
        return docs, scores


# ═══════════════════════════════════════════════════════════════
# 真·混合检索：BM25 建在全量语料上，与 Dense 用 RRF 融合
#
# 上面的 HybridRetriever 是"对 Dense 候选集重打分"——BM25 只能在 Dense 已经捞回来的
# fetch_k 个块里排序，Dense 漏掉的块 BM25 永远看不见。真正的混合检索要让两路各自
# 从全量语料召回，再融合——这样"语义召回不到但关键词精确命中"(型号、条款号、专有名词)
# 的块才有机会进入候选。
#
# 融合用 RRF 而不是加权求和：Dense 的余弦相似度和 BM25 的分数不同量纲，min-max
# 归一化对分布敏感(一个离群点就能把其余全压到 0 附近)，而 RRF 只用名次，
# 对两路的分数尺度完全免疫，也不用调 alpha。
# ═══════════════════════════════════════════════════════════════


class BM25Index:
    """全量语料上的 BM25。分词结果和 df 只算一次，按文档数缓存失效。"""

    def __init__(self, docs: List[Document]):
        self.docs = list(docs)
        self.tokens = [tokenize_zh_en(d.page_content) for d in self.docs]
        self.n = len(self.tokens)
        self.avgdl = sum(len(t) for t in self.tokens) / max(1, self.n)
        self.df: Counter = Counter()
        for toks in self.tokens:
            self.df.update(set(toks))

    def ranked(self, query: str, top_n: int) -> List[Document]:
        q = tokenize_zh_en(query)
        if not q or not self.docs:
            return []
        k1, b = 1.5, 0.75
        scored = []
        for doc, toks in zip(self.docs, self.tokens):
            tf = Counter(toks)
            dl = len(toks)
            s = 0.0
            for t in q:
                nt = self.df.get(t, 0)
                if nt == 0:
                    continue
                idf = math.log((self.n - nt + 0.5) / (nt + 0.5) + 1)
                f = tf.get(t, 0)
                denom = f + k1 * (1 - b + b * dl / max(self.avgdl, 1e-9))
                s += idf * ((f * (k1 + 1)) / max(denom, 1e-9))
            if s > 0:
                scored.append((s, doc))
        scored.sort(key=lambda x: x[0], reverse=True)
        return [doc for _, doc in scored[:top_n]]


def _doc_key(doc: Document) -> str:
    return str(doc.metadata.get("chunk_uid") or doc.metadata.get("document_id") or id(doc))


def rrf_fuse(
    ranked_lists: List[List[Document]],
    top_k: int,
    rrf_k: int = 60,
    weights: Optional[List[float]] = None,
) -> List[Tuple[Document, float]]:
    """Weighted Reciprocal Rank Fusion: score(d) = Σ w_i / (rrf_k + rank_i(d)).

    The weights matter when one retriever is much stronger than the other: plain RRF lets a
    weak list promote its own rank-1 into a tie with the strong list's rank-1, which on a
    Chinese corpus (where char-level BM25 is the weak side) pushes correct documents down.
    """
    fused: Dict[str, float] = {}
    by_key: Dict[str, Document] = {}
    for index, docs in enumerate(ranked_lists):
        weight = 1.0 if not weights else float(weights[index])
        if weight <= 0:
            continue
        for rank, doc in enumerate(docs, start=1):
            key = _doc_key(doc)
            by_key[key] = doc
            fused[key] = fused.get(key, 0.0) + weight / (rrf_k + rank)
    ranked = sorted(fused.items(), key=lambda x: x[1], reverse=True)[:top_k]
    return [(by_key[key], score) for key, score in ranked]


def dedupe(docs: List[Document], limit: int) -> List[Document]:
    """Collapse chunks whose text repeats, keeping the first (highest-ranked) copy.

    Overlapping chunks from one long section re-enter the top-k as near-identical text. They
    consume slots that another document could have used, which shows up as low precision@k.
    The comparison is on a normalised prefix: two chunks that start the same way are the same
    passage, and any real difference later is not worth two slots.
    """
    seen: set = set()
    kept: List[Document] = []
    for doc in docs:
        text = re.sub(r"\s+", "", (doc.page_content or ""))[:120]
        source = str(doc.metadata.get("source_file") or "")
        key = (source, text)
        if key in seen:
            continue
        seen.add(key)
        kept.append(doc)
        if len(kept) >= limit:
            break
    return kept


def mmr(
    query: str,
    docs: List[Document],
    embeddings,
    lambda_param: float = 0.7,
    limit: int = 10,
) -> List[Document]:
    """Maximal Marginal Relevance over an already-ranked candidate list.

    Relevance is the candidate's own rank (the list arrives sorted), so this needs only the
    pairwise similarity - one embedding call for the query and one per candidate. Diversity is
    traded against rank, not against a score, because the upstream scores are not comparable
    across retrievers.
    """
    if not docs:
        return []
    try:
        query_vec = embeddings.embed_query(query)
        doc_vecs = embeddings.embed_documents([d.page_content for d in docs])
    except Exception:
        return docs[:limit]

    def cos(a, b) -> float:
        dot = sum(x * y for x, y in zip(a, b))
        na = math.sqrt(sum(x * x for x in a)) or 1e-9
        nb = math.sqrt(sum(y * y for y in b)) or 1e-9
        return dot / (na * nb)

    n = len(docs)
    rank_norm = [1.0 - i / max(1, n - 1) for i in range(n)]
    selected: List[int] = []
    remaining = set(range(n))
    while remaining and len(selected) < limit:
        best, best_score = None, None
        for i in remaining:
            redundancy = max((cos(doc_vecs[i], doc_vecs[j]) for j in selected), default=0.0)
            score = lambda_param * rank_norm[i] - (1 - lambda_param) * redundancy
            if best_score is None or score > best_score:
                best, best_score = i, score
        selected.append(best)
        remaining.discard(best)
    return [docs[i] for i in selected]


# Conjunctions that actually join two *questions* in this corpus ("报销 和 差旅" is two topics,
# "报销流程和审批人" is one). Splitting is deliberately conservative: a sub-query shorter than
# four characters, or more than three parts, is not a decomposition and returns nothing.
_SPLIT = re.compile(r"以及|还有|分别|和|与|、")
_MIN_PART = 4
_MAX_PARTS = 3


def decompose_query(query: str) -> List[str]:
    """Rule-based multi-hop decomposition: sub-queries, or [] when the question is single-hop.

    No model call. The conjunction is the only signal the corpus offers, so this stays cheap
    and deterministic - and it is why the measured gain is small: a question that needs two
    retrievals but uses no conjunction is not split.
    """
    text = (query or "").strip().rstrip("?？。")
    if not text:
        return []
    parts = [p.strip() for p in _SPLIT.split(text)]
    parts = [p for p in parts if len(p) >= _MIN_PART]
    if len(parts) < 2 or len(parts) > _MAX_PARTS:
        return []
    return parts


def build_department_expr(department: str, custom_expr: Optional[str] = None) -> str:
    """构造 Milvus scalar filtering 表达式。

    public 是全员可见的公共制度，所以任何部门都要把 public 一起放进来：
        (department == "finance" or department == "public")
    之前只写了等值匹配，Milvus 后端在数据库层就把公共文档过滤光了，
    和 Chroma 分支的代码层过滤保持同一套语义。
    """
    dept = str(department or "").strip()
    if dept and dept != "public":
        base = f'(department == "{dept}" or department == "public")'
    else:
        base = f'department == "{dept or "public"}"'
    if custom_expr:
        return f"({base}) and ({custom_expr})"
    return base
