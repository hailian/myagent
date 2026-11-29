"""确定性测试 embedder：无网络、无模型加载、固定维度。

按 token hash 分配向量，同文本恒等、不同文本可区分；replace=True 时
每次调用产生稳定但"接近"的新向量（用于维度迁移等场景断言不碰撞）。
"""

from __future__ import annotations

import hashlib
from collections.abc import Sequence

import numpy as np


class FakeEmbedder:
    def __init__(self, dim: int = 192) -> None:
        self.dim = dim
        self.name = f"fake-{dim}"
        self.calls = 0

    def embed_sync(self, texts: Sequence[str]) -> np.ndarray:
        vectors = np.zeros((len(texts), self.dim), dtype=np.float32)
        for row, text in enumerate(texts):
            digest = hashlib.sha256(text.encode("utf-8")).digest()
            seed = int.from_bytes(digest[:8], "big")
            for step in range(min(len(digest), self.dim)):
                vectors[row, (seed >> step) % self.dim] += float(digest[step]) / 255.0
        norms = np.linalg.norm(vectors, axis=1, keepdims=True)
        norms[norms == 0] = 1.0
        return vectors / norms

    async def embed(self, texts: Sequence[str]) -> np.ndarray:
        self.calls += 1
        return self.embed_sync(list(texts))

    async def embed_one(self, text: str) -> np.ndarray:
        return (await self.embed([text]))[0]
