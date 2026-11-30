"""Embedding providers behind one small interface.

``FastEmbedEmbedder`` runs official BGE ONNX models locally (no torch, no
paddle); ``OpenAICompatEmbedder`` talks to any ``/v1/embeddings`` endpoint.
Both are wrapped by ``CachedEmbedder`` (LRU + TTL) at build time.
"""

from __future__ import annotations

import asyncio
import os
import re
import threading
from collections import OrderedDict
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import numpy as np

from ...errors import EmbeddingError, LLMError

_WORD_RE = re.compile(r"[a-z0-9_]+")
_CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff]+")


def cosine(a: np.ndarray, b: np.ndarray) -> float:
    denom = float(np.linalg.norm(a) * np.linalg.norm(b))
    return float(np.dot(a, b) / denom) if denom else 0.0


class Embedder:
    name: str
    dim: int | None = None

    async def embed(self, texts: Sequence[str]) -> np.ndarray:
        raise NotImplementedError

    async def embed_one(self, text: str) -> np.ndarray:
        return (await self.embed([text]))[0]


_FASTEMBED_CACHE: dict[tuple[str, str], Any] = {}
_FASTEMBED_LOCK = threading.Lock()


def _shared_fastembed(model: str, cache_dir: str | None) -> Any:
    """进程级模型单例：同 model+cache_dir 只加载一次（测试/多服务共享）。"""
    from fastembed import TextEmbedding

    key = (model, cache_dir or "")
    with _FASTEMBED_LOCK:
        if key not in _FASTEMBED_CACHE:
            _FASTEMBED_CACHE[key] = TextEmbedding(model, cache_dir=cache_dir or None)
    return _FASTEMBED_CACHE[key]


class FastEmbedEmbedder(Embedder):
    """Local embeddings via fastembed (ONNX, no torch) — see module docstring."""

    def __init__(self, model: str = "BAAI/bge-small-zh-v1.5", *, cache_dir: str | None = None, max_length: int = 512) -> None:
        # HF_ENDPOINT 只为 fastembed 首次下载服务；加载完成后恢复原值——否则
        # 进程内所有后续 HuggingFace 下载都被永久导向第三方镜像（全库核对一 低-7）
        self._hf_endpoint_set = "HF_ENDPOINT" not in os.environ
        os.environ.setdefault("HF_ENDPOINT", "https://hf-mirror.com")
        self.model_name = model
        self.name = f"fastembed:{model.split('/')[-1]}"
        self._cache_dir = cache_dir
        self.max_length = max_length
        self._model: Any | None = None
        self._dim: int | None = None
        self._lock = asyncio.Lock()

    @property
    def dim(self) -> int | None:  # type: ignore[override]
        self._ensure_loaded()
        return self._dim

    def _ensure_loaded(self) -> Any:
        if self._model is None:
            try:
                self._model = _shared_fastembed(self.model_name, self._cache_dir)
                probe = next(iter(self._model.embed(["dim"])))
                self._dim = int(np.asarray(probe).shape[0])
            except Exception as exc:
                # 裸 traceback 不可操作（审计 P2：离线新环境 KB 入库/重嵌入直接崩）
                raise EmbeddingError(
                    f"本地嵌入模型 {self.model_name} 加载失败（{exc.__class__.__name__}）。"
                    "离线环境请先在有网机器预下载模型到 data/models/（fastembed 缓存目录），"
                    "或配置 MYAGENT_EMBEDDINGS__PROVIDER=openai + BASE_URL/API_KEY 指向可用嵌入端点；"
                    "详见 README「已知边界」。"
                ) from exc
            finally:
                # 恢复必须覆盖失败路径：加载抛错后进程环境若仍指向 hf-mirror，
                # 后续所有 HuggingFace 下载都被永久导向第三方镜像（全库核对二 低-21）
                if self._hf_endpoint_set:
                    os.environ.pop("HF_ENDPOINT", None)  # 我们设的默认值：加载完（无论成败）即恢复
        return self._model

    def embed_sync(self, texts: list[str]) -> np.ndarray:
        model = self._ensure_loaded()
        vectors = np.asarray(list(model.embed(texts)), dtype=np.float32)
        norms = np.linalg.norm(vectors, axis=1, keepdims=True)
        norms[norms == 0] = 1.0
        return vectors / norms

    async def embed(self, texts: Sequence[str]) -> np.ndarray:
        if not texts:
            return np.zeros((0, self.dim or 1), dtype=np.float32)
        async with self._lock:  # one ONNX inference at a time (small CPU box)
            return await asyncio.to_thread(self.embed_sync, list(texts))


class OpenAICompatEmbedder(Embedder):
    def __init__(
        self,
        *,
        model: str,
        api_key: str,
        base_url: str | None = None,
        name: str | None = None,
        batch_size: int = 64,
        timeout: float = 30.0,
        max_retries: int = 2,
        http_client: Any | None = None,
    ) -> None:
        self.model = model
        self.name = name or model
        self.batch_size = max(1, batch_size)
        self.max_retries = max_retries
        from openai import AsyncOpenAI

        self._client = AsyncOpenAI(api_key=api_key, base_url=base_url, timeout=timeout, max_retries=0, http_client=http_client)

    async def _request(self, batch: list[str]) -> list[list[float]]:
        last: Exception | None = None
        for attempt in range(self.max_retries + 1):
            try:
                response = await self._client.embeddings.create(model=self.model, input=batch)
                return [item.embedding for item in sorted(response.data, key=lambda item: item.index)]
            except Exception as exc:  # noqa: BLE001 - retried below
                last = exc
                name = exc.__class__.__name__
                retryable = name in {"APITimeoutError", "APIConnectionError", "InternalServerError", "RateLimitError"}
                if not retryable or attempt >= self.max_retries:
                    break
                await asyncio.sleep(0.5 * (2**attempt))
        raise LLMError(f"embedding request failed: {last}", retryable=False, details={"model": self.model})

    async def embed(self, texts: Sequence[str]) -> np.ndarray:
        if not texts:
            return np.zeros((0, self.dim or 1), dtype=np.float32)
        rows: list[list[float]] = []
        for start in range(0, len(texts), self.batch_size):
            rows.extend(await self._request([text if text else " " for text in texts[start : start + self.batch_size]]))
        self.dim = len(rows[0])
        return np.asarray(rows, dtype=np.float32)

    async def aclose(self) -> None:
        await self._client.close()


class CachedEmbedder(Embedder):
    """LRU + TTL cache in front of another embedder (queries repeat a lot)."""

    def __init__(self, inner: Embedder, *, max_entries: int = 10_000, ttl: float = 7 * 86400, metrics: Any | None = None) -> None:
        self.inner = inner
        self.max_entries = max_entries
        self.ttl = ttl
        self.metrics = metrics
        self.name = inner.name
        self.hits = 0
        self.misses = 0
        self._cache: OrderedDict[str, tuple[float, np.ndarray]] = OrderedDict()

    @property
    def dim(self) -> int | None:  # type: ignore[override]
        return self.inner.dim

    def _bump(self, name: str) -> None:
        if self.metrics is not None:
            self.metrics.incr("embedding_requests_total", {"embedder": self.name, "result": name})

    async def embed(self, texts: Sequence[str]) -> np.ndarray:
        import time

        now = time.monotonic()
        missing = [text for text in texts if text not in self._cache or now - self._cache[text][0] > self.ttl]
        fresh: dict[str, np.ndarray] = {}
        if missing:
            unique = list(dict.fromkeys(missing))
            vectors = await self.inner.embed(unique)
            fresh = {text: vectors[index] for index, text in enumerate(unique)}
            for text, vector in fresh.items():
                self._cache[text] = (now, vector)
                self._cache.move_to_end(text)
            while len(self._cache) > self.max_entries:
                self._cache.popitem(last=False)
            self.misses += len(missing)
            self._bump("miss")
        self.hits += len(texts) - len(missing)
        if len(texts) > len(missing):
            self._bump("hit")
        return np.asarray([self._cache[text][1] for text in texts], dtype=np.float32)

    async def aclose(self) -> None:
        closer = getattr(self.inner, "aclose", None)
        if callable(closer):
            await closer()


def build_embedder(settings: Any, metrics: Any | None = None) -> Embedder:
    """Build the configured embedder from :class:`myagent.config.Settings`."""
    cfg = settings.embeddings
    if settings.embedding_provider == "fastembed":
        local = FastEmbedEmbedder(
            cfg.model if cfg.model != "text-embedding-3-small" else "BAAI/bge-small-zh-v1.5",
            # 缓存目录跟随 data_dir（低-31：原先硬编码 CWD 相对 data/models——迁移
            # data_dir 的部署把模型缓存在 CWD，容器只读 CWD 时嵌入加载失败）
            cache_dir=str(Path(settings.data_dir) / "models"),
        )
        return CachedEmbedder(local, max_entries=cfg.cache_size, metrics=metrics)
    api_key = cfg.api_key or settings.llm.api_key
    base_url = cfg.base_url or settings.llm.base_url
    inner = OpenAICompatEmbedder(
        model=cfg.model,
        api_key=api_key,
        base_url=base_url,
        batch_size=cfg.batch_size,
    )
    return CachedEmbedder(inner, max_entries=cfg.cache_size, metrics=metrics)
