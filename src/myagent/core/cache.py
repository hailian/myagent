"""Answer caching: exact-match plus optional semantic hit to skip repeated LLM calls.

Exact layer: normalized (agent, user text) hash — always safe.
Semantic layer: cosine against cached queries; a hit above the threshold
returns the cached answer with ``cache_hit: semantic`` metadata so the UI can
show provenance. Writes happen only for completed, guardrail-clean answers.
"""

from __future__ import annotations

import hashlib
import time
from dataclasses import dataclass, field
from typing import Any

import numpy as np


@dataclass
class CacheEntry:
    query_hash: str
    query: str
    embedding: np.ndarray | None
    answer: str
    metadata: dict[str, Any] = field(default_factory=dict)
    created_at: float = field(default_factory=time.time)
    hits: int = 0


class SemanticCache:
    def __init__(
        self,
        embedder: Any | None = None,
        *,
        ttl_seconds: int = 3600,
        max_entries: int = 1000,
        semantic_enabled: bool = False,
        semantic_threshold: float = 0.93,
        metrics: Any | None = None,
    ) -> None:
        self.embedder = embedder
        self.ttl = ttl_seconds
        self.max_entries = max_entries
        self.semantic_enabled = semantic_enabled and embedder is not None
        self.threshold = semantic_threshold
        self.metrics = metrics
        self._entries: dict[str, CacheEntry] = {}

    # ───────────────────────── lookup ─────────────────────────
    async def get(self, agent: str, query: str, *, model_tier: str | None = None) -> CacheEntry | None:
        now = time.time()
        exact_key = self._exact_key(agent, query)
        entry = self._entries.get(exact_key)
        if entry is not None and now - entry.created_at <= self.ttl:
            entry.hits += 1
            self._metric("hit", "exact")
            return entry
        if entry is not None:
            self._entries.pop(exact_key, None)
        if self.semantic_enabled:
            query_vec = await self.embedder.embed_one(query)
            best: tuple[float, CacheEntry] | None = None
            for candidate in self._entries.values():
                if candidate.embedding is None or now - candidate.created_at > self.ttl:
                    continue
                denom = float(np.linalg.norm(query_vec) * np.linalg.norm(candidate.embedding))
                if not denom:
                    continue
                similarity = float(np.dot(query_vec, candidate.embedding) / denom)
                if best is None or similarity > best[0]:
                    best = (similarity, candidate)
            if best is not None and best[0] >= self.threshold:
                best[1].hits += 1
                self._metric("hit", "semantic")
                return best[1]
        self._metric("miss")
        return None

    async def put(self, agent: str, query: str, answer: str, *, metadata: dict[str, Any] | None = None) -> None:
        if not answer.strip():
            return
        embedding = await self.embedder.embed_one(query) if self.semantic_enabled else None
        self._entries[self._exact_key(agent, query)] = CacheEntry(
            query_hash=self._exact_key(agent, query),
            query=query,
            embedding=embedding,
            answer=answer,
            metadata=metadata or {},
        )
        while len(self._entries) > self.max_entries:
            oldest = min(self._entries.values(), key=lambda entry: entry.created_at)
            self._entries.pop(oldest.query_hash, None)

    def invalidate(self, agent: str | None = None) -> int:
        if agent is None:
            count = len(self._entries)
            self._entries.clear()
            return count
        stale = [key for key, entry in self._entries.items() if entry.metadata.get("agent") == agent]
        for key in stale:
            self._entries.pop(key, None)
        return len(stale)

    def stats(self) -> dict[str, Any]:
        return {"entries": len(self._entries), "semantic_enabled": self.semantic_enabled, "ttl_seconds": self.ttl}

    @staticmethod
    def _exact_key(agent: str, query: str) -> str:
        normalized = " ".join(query.lower().split())
        return hashlib.sha256(f"{agent}:{normalized}".encode()).hexdigest()

    def _metric(self, result: str, layer: str | None = None) -> None:
        if self.metrics is not None:
            labels: dict[str, str] = {"result": result}
            if layer:
                labels["layer"] = layer
            self.metrics.incr("cache_lookups_total", labels)


__all__ = ["CacheEntry", "SemanticCache"]
