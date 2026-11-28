"""Embedding providers behind one small interface.

``OpenAICompatEmbedder`` talks to any ``/v1/embeddings`` endpoint; the
``HashingEmbedder`` is a dependency-free, deterministic fallback (signed feature
hashing of word / CJK-bi-gram features) so RAG and semantic memory work offline.
"""

from __future__ import annotations

import asyncio
import hashlib
import re
from collections import OrderedDict
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import numpy as np

from ...errors import LLMError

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


class HashingEmbedder(Embedder):
    """Deterministic offline embeddings.

    Each word / Chinese character bi-gram is hashed into ``seeds`` signed
    buckets of a ``dim``-wide vector; the result is L2-normalised, so cosine
    similarity approximates n-gram overlap (a cheap Jaccard).
    """

    def __init__(self, dim: int = 256, *, seeds: Sequence[int] = (1, 7, 13)) -> None:
        if dim < 16:
            raise ValueError("embedding dim must be >= 16")
        self.name = f"hash-{dim}"
        self.dim = dim
        self.seeds = tuple(seeds)

    @staticmethod
    def _features(text: str) -> list[str]:
        lowered = text.lower()
        features = ["w:" + word for word in _WORD_RE.findall(lowered)]
        for run in _CJK_RUN_RE.findall(lowered):
            if len(run) == 1:
                features.append("c:" + run)
            features.extend("c:" + run[i : i + 2] for i in range(len(run) - 1))
        return features

    def embed_sync(self, texts: Sequence[str]) -> np.ndarray:
        vectors = np.zeros((len(texts), self.dim), dtype=np.float32)
        for row, text in enumerate(texts):
            vector = vectors[row]
            for feature in self._features(text or " "):
                for seed in self.seeds:
                    digest = hashlib.blake2b(f"{seed}:{feature}".encode(), digest_size=8).digest()
                    hashed = int.from_bytes(digest, "big")
                    vector[hashed % self.dim] += 1.0 if hashed >> 63 else -1.0
        norms = np.linalg.norm(vectors, axis=1, keepdims=True)
        norms[norms == 0] = 1.0
        return (vectors / norms).astype(np.float32)

    async def embed(self, texts: Sequence[str]) -> np.ndarray:
        return await asyncio.to_thread(self.embed_sync, list(texts))


class FastEmbedEmbedder(Embedder):
    """Local embeddings via fastembed (ONNX, no torch).

    Models run in-process on CPU — e.g. ``BAAI/bge-small-zh-v1.5`` (~100MB,
    strong Chinese retrieval quality). Weights are downloaded once from
    HuggingFace (set ``HF_ENDPOINT=https://hf-mirror.com`` behind the GFW)
    and cached under ``<data_dir>/models``; afterwards it works offline.
    """

    def __init__(self, model: str = "BAAI/bge-small-zh-v1.5", *, cache_dir: str | None = None, max_length: int = 512) -> None:
        self.model_name = model
        self.name = f"fastembed:{model.split('/')[-1]}"
        self._cache_dir = cache_dir
        self.max_length = max_length
        self._model: Any | None = None
        self._lock = asyncio.Lock()

    @property
    def dim(self) -> int | None:  # type: ignore[override]
        self._ensure_loaded()
        return self._dim

    def _load_sync(self) -> Any:
        from fastembed import TextEmbedding

        return TextEmbedding(self.model_name, cache_dir=self._cache_dir or None)

    def _ensure_loaded(self) -> Any:
        if self._model is None:
            self._model = self._load_sync()
            probe = next(iter(self._model.embed(["dim"])))
            self._dim = int(np.asarray(probe).shape[0])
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
    if settings.embedding_provider == "hash":
        return CachedEmbedder(HashingEmbedder(cfg.dim), max_entries=cfg.cache_size, metrics=metrics)
    if settings.embedding_provider == "fastembed":
        local = FastEmbedEmbedder(
            cfg.model if cfg.model != "text-embedding-3-small" else "BAAI/bge-small-zh-v1.5",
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
