from __future__ import annotations

from typing import List, Optional, Sequence, Tuple

from langchain_core.documents import Document
from sentence_transformers import CrossEncoder


# ═══════════════════════════════════════════════════════════════
# Reranker — BGE-reranker-base 精排模型 (面试要点)
# 模型: BGE-reranker-base (CrossEncoder), 比双塔模型更精确建模query-doc交互
# 延迟加载: load()首次调用时才初始化, 减少启动时间
# 融合: final = 0.7*rr_score + 0.3*base_score (以精排为主, 保留部分原始信号)
# ═══════════════════════════════════════════════════════════════
class Reranker:
    def __init__(self, model_path: str, device: str = "cpu"):
        self.model_path = model_path
        self.device = device
        self.model: Optional[CrossEncoder] = None  # 延迟加载, 首次调用load()才初始化

    def load(self) -> None:
        if self.model is None:
            self.model = CrossEncoder(self.model_path, device=self.device)

    # ═══════════════════════════════════════════════════════
    # rerank() — CrossEncoder逐对打分 + 加权融合
    # self.model.predict([(query, doc_content) for doc in candidates])
    # weight=0.7: 以精排信号为主, base_score占30%保留原始检索信号
    # ═══════════════════════════════════════════════════════
    def rerank(
        self,
        query: str,
        docs: Sequence[Document],
        base_scores: Optional[Sequence[float]] = None,
        top_n: int = 20,
        weight: float = 0.7,
    ) -> Tuple[List[Document], List[float]]:
        if not docs:
            return [], []

        self.load()
        assert self.model is not None

        candidates = list(docs[:top_n])
        rerank_scores = self.model.predict([(query, d.page_content) for d in candidates])
        base_scores = list(base_scores or [])

        combined = []
        for idx, (doc, rr) in enumerate(zip(candidates, rerank_scores)):
            base = float(base_scores[idx]) if idx < len(base_scores) else 0.0
            score = weight * float(rr) + (1 - weight) * base
            combined.append((doc, score))

        combined.sort(key=lambda x: x[1], reverse=True)
        return [d for d, _ in combined], [s for _, s in combined]
