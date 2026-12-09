from __future__ import annotations

import hashlib
import logging
from typing import List

import numpy as np

logger = logging.getLogger(__name__)

# bge-small-zh-v1.5 的真实维度是 512（384 是 bge-small-en 的维度）。
# 降级向量必须和真模型同维度，否则两种维度的向量会被写进同一个 collection。
FALLBACK_DIMENSION = 512


class LocalEmbeddings:
    def __init__(self, model_path: str, device: str = "cpu"):
        self.model_path = model_path
        self.device = device
        self.model = None
        self.dimension = FALLBACK_DIMENSION
        self.is_fallback = False
        self._load_model()

    def _load_model(self) -> None:
        try:
            from sentence_transformers import SentenceTransformer

            self.model = SentenceTransformer(self.model_path, device=self.device, local_files_only=True)
            self.dimension = int(self.model.get_sentence_embedding_dimension())
            self.is_fallback = False
            logger.info("Embedding 模型已加载: %s (%d 维)", self.model_path, self.dimension)
        except Exception as exc:
            # 这里以前是静默 except：模型缺失时不报错，改用 md5(text) 当种子生成伪随机向量，
            # 检索结果等于随机排序，但整个系统看起来"跑得好好的"。
            # 现在改成大声报警 —— 宁可吵，也不能让人在随机结果上做评测。
            self.model = None
            self.dimension = FALLBACK_DIMENSION
            self.is_fallback = True
            logger.error(
                "\n%s\n"
                "!! Embedding 模型加载失败，已降级为【伪随机向量】，检索结果无意义 !!\n"
                "   模型路径: %s\n"
                "   原因    : %s\n"
                "   处理    : 确认该目录下有 model.safetensors / pytorch_model.bin\n"
                "%s",
                "!" * 72,
                self.model_path,
                exc,
                "!" * 72,
            )

    def embed_documents(self, texts: List[str]) -> List[List[float]]:
        if self.model is not None:
            return self.model.encode(texts, normalize_embeddings=True).tolist()
        return [self.embed_query(t) for t in texts]

    def embed_query(self, text: str) -> List[float]:
        if self.model is not None:
            return self.model.encode(text, normalize_embeddings=True).tolist()

        seed = int(hashlib.md5(text.encode("utf-8")).hexdigest()[:8], 16) % 10000
        rng = np.random.default_rng(seed)
        vec = rng.standard_normal(self.dimension) * 0.1
        norm = np.linalg.norm(vec)
        if norm > 0:
            vec = vec / norm
        return vec.tolist()
