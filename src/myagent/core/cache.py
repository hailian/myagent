"""Answer caching: exact-match plus optional semantic hit to skip repeated LLM calls.

Exact layer: normalized (subject, agent, conversation history, user text) hash — always safe.
Semantic layer: cosine against cached queries; a hit above the threshold
returns the cached answer with ``cache_hit: semantic`` metadata so the UI can
show provenance. Writes happen only for completed, guardrail-clean answers.

上下文维度（全库核对七 中-2）：key 原先只有 subject + agent + 文本——同用户在**全新
会话**里首条就发"那换货呢"，会原样回放他在别的会话里对"退货要多久"的追问答案。
现在 key 带会话历史指纹（``conversation_context_key``），语义层也只在同一历史下匹配：
无历史（首条消息）之间可互相命中，追问只在完全相同的对话前缀下命中。
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import time
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

import numpy as np

# Redis 异常后的重试退避秒数：到期自动放行重试（成功即恢复，失败再退避），
# 避免"一次抖动 → 永久降级 → 须重启进程"（全库核对二 中-20）
REDIS_RETRY_BACKOFF_SECONDS = 30.0

# 无会话历史（首条消息）的上下文键
NO_CONTEXT = "-"


def conversation_context_key(messages: Iterable[Any]) -> str:
    """会话历史（当前用户消息之前的消息）→ 缓存上下文键；空历史返回 ``NO_CONTEXT``。

    只取协议身份（角色 / 正文 / tool_call id），不取 metadata——同一对话在内存与
    从库里读回时 metadata 表示可能不同，指纹要稳定。正文不截断：追问的语义可能依赖
    很早之前的一句，截断会让不同历史撞到同一指纹。
    """
    parts: list[str] = []
    for message in messages:
        role = getattr(message, "role", None)
        calls = getattr(message, "tool_calls", None) or []
        parts.append(
            "{}|{}|{}|{}".format(
                getattr(role, "value", role or ""),
                getattr(message, "content", "") or "",
                getattr(message, "tool_call_id", "") or "",
                ",".join(str(getattr(call, "id", "")) for call in calls),
            )
        )
    if not parts:
        return NO_CONTEXT
    return hashlib.blake2b("\n".join(parts).encode("utf-8"), digest_size=16).hexdigest()


@dataclass
class CacheEntry:
    query_hash: str
    query: str
    embedding: np.ndarray | None
    answer: str
    metadata: dict[str, Any] = field(default_factory=dict)
    created_at: float = field(default_factory=time.time)
    hits: int = 0


class RedisCacheBackend:
    """Redis 存储层：应答 JSON 结构，多副本共享缓存。

    与 SemanticCache 组合（两级：内存 LRU → Redis）；Redis 不可达时所有
    操作静默降级为 no-op（缓存永远只是加速层，不承担正确性）。
    """

    def __init__(self, url: str = "redis://127.0.0.1:6379/0", *, prefix: str = "myagent:cache:", ttl_seconds: int = 3600) -> None:
        import redis as redis_lib

        self.prefix = prefix
        self.ttl = ttl_seconds
        self._client = redis_lib.Redis.from_url(url, decode_responses=False, socket_connect_timeout=2, socket_timeout=2)
        self._available = True
        self._retry_at = 0.0  # 退避到期时刻（monotonic 时间戳），仅 _available=False 时有意义

    @staticmethod
    def _serialize(entry: CacheEntry) -> bytes:
        # pickle → JSON：Redis 是多副本共享存储，pickle.loads 反序列化他人写入的
        # 字节即成反序列化攻击面（全库核对二 中-20）。条目落盘字段全部是基本类型
        # （query/answer 字符串 + metadata 基本类型字典，见 runner 调用点）；
        # metadata 若混入非 JSON 值按字符串显式降级而不是让写入失败。
        # embedding（ndarray）本就不跨副本传输，不序列化。
        payload = {"query": entry.query, "answer": entry.answer, "metadata": entry.metadata}
        return json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8")

    @staticmethod
    def _deserialize(raw: bytes | str) -> CacheEntry:
        if isinstance(raw, str):
            raw = raw.encode("utf-8")
        payload = json.loads(raw.decode("utf-8"))
        return CacheEntry(
            query_hash="",
            query=payload["query"],
            embedding=None,
            answer=payload["answer"],
            metadata=payload.get("metadata") or {},
        )

    def _gate(self) -> bool:
        """可用性闸门：退避期内直接跳过 Redis；退避到期放行本次重试。

        重试成功后保持 _available=True（恢复正常）；再次失败会重新进入退避。
        """
        if self._available:
            return True
        if time.monotonic() >= self._retry_at:
            self._available = True
            return True
        return False

    def get(self, key: str) -> CacheEntry | None:
        if not self._gate():
            return None
        try:
            raw = self._client.get(self.prefix + key)
            if raw is None:
                return None
            self._client.expire(self.prefix + key, self.ttl)  # 命中续期
            return self._deserialize(raw)
        except Exception:  # noqa: BLE001 - Redis 不可达 → 退避降级（到期自动重试）
            self._available = False
            self._retry_at = time.monotonic() + REDIS_RETRY_BACKOFF_SECONDS
            return None

    def put(self, key: str, entry: CacheEntry) -> None:
        if not self._gate():
            return
        try:
            self._client.setex(self.prefix + key, self.ttl, self._serialize(entry))
        except Exception:  # noqa: BLE001 - Redis 不可达 → 退避降级（到期自动重试）
            self._available = False
            self._retry_at = time.monotonic() + REDIS_RETRY_BACKOFF_SECONDS

    def invalidate(self, agent: str | None = None) -> int:
        """清理本前缀下的缓存键；agent 给定时按条目 metadata 过滤（逐键读取）。"""
        if not self._gate():
            return 0
        removed = 0
        try:
            keys = list(self._client.scan_iter(f"{self.prefix}*"))
            for key in keys:
                if agent is None:
                    self._client.delete(key)
                    removed += 1
                    continue
                raw = self._client.get(key)
                if raw is None:
                    continue
                try:
                    if self._deserialize(raw).metadata.get("agent") == agent:
                        self._client.delete(key)
                        removed += 1
                except Exception:  # noqa: BLE001 - 单键损坏跳过
                    continue
            return removed
        except Exception:  # noqa: BLE001 - Redis 不可达 → 退避降级（到期自动重试）
            self._available = False
            self._retry_at = time.monotonic() + REDIS_RETRY_BACKOFF_SECONDS
            return removed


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
        redis_url: str | None = None,
    ) -> None:
        self.embedder = embedder
        self.ttl = ttl_seconds
        self.max_entries = max_entries
        self.semantic_enabled = semantic_enabled and embedder is not None
        self.threshold = semantic_threshold
        self.metrics = metrics
        self._entries: dict[str, CacheEntry] = {}
        self.redis_backend: Any | None = None
        if redis_url:
            try:
                self.redis_backend = RedisCacheBackend(redis_url, ttl_seconds=ttl_seconds)
            except Exception:  # noqa: BLE001 - Redis 初始化失败 → 纯内存态
                self.redis_backend = None

    # ───────────────────────── lookup ─────────────────────────
    async def get(
        self,
        agent: str,
        query: str,
        *,
        subject: str | None = None,
        model_tier: str | None = None,
        context: str | None = None,
    ) -> CacheEntry | None:
        now = time.time()
        ctx = context or NO_CONTEXT
        exact_key = self._exact_key(agent, query, subject, ctx)
        entry = self._entries.get(exact_key)
        if entry is not None and now - entry.created_at <= self.ttl:
            entry.hits += 1
            self._metric("hit", "exact")
            return entry
        if entry is not None:
            self._entries.pop(exact_key, None)
        if self.redis_backend is not None:
            # 同步 redis 客户端经线程池执行（2s socket 超时不得阻塞事件循环）
            remote = await asyncio.to_thread(self.redis_backend.get, exact_key)
            if remote is not None:
                self._entries[exact_key] = remote  # 回填内存层
                self._metric("hit", "redis")
                return remote
        if self.semantic_enabled:
            query_vec = await self.embedder.embed_one(query)
            best: tuple[float, CacheEntry] | None = None
            for candidate in self._entries.values():
                if candidate.embedding is None or now - candidate.created_at > self.ttl:
                    continue
                # 语义层同样按属主与 agent 隔离：A 用户/B agent 的缓存答案
                # 不得回给另一用户/另一 agent（审计 P1-7）
                if subject is not None and candidate.metadata.get("subject") != subject:
                    continue
                entry_agent = candidate.metadata.get("agent")
                if entry_agent is not None and entry_agent != agent:
                    continue
                # 也按会话历史隔离（全库核对七 中-2）：不同对话前缀下的同一句话
                #（"是的，确认" / "那第二个呢"）语义相近但答案不同，不得互相命中
                if candidate.metadata.get("context", NO_CONTEXT) != ctx:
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

    async def put(
        self,
        agent: str,
        query: str,
        answer: str,
        *,
        metadata: dict[str, Any] | None = None,
        subject: str | None = None,
        context: str | None = None,
    ) -> None:
        if not answer.strip():
            return
        ctx = context or NO_CONTEXT
        embedding = await self.embedder.embed_one(query) if self.semantic_enabled else None
        merged = {**(metadata or {})}
        if subject is not None:
            merged.setdefault("subject", subject)
        merged.setdefault("context", ctx)
        entry = CacheEntry(
            query_hash=self._exact_key(agent, query, subject, ctx),
            query=query,
            embedding=embedding,
            answer=answer,
            metadata=merged,
        )
        self._entries[entry.query_hash] = entry
        if self.redis_backend is not None:
            await asyncio.to_thread(self.redis_backend.put, entry.query_hash, entry)
        while len(self._entries) > self.max_entries:
            oldest = min(self._entries.values(), key=lambda entry: entry.created_at)
            self._entries.pop(oldest.query_hash, None)

    async def invalidate(self, agent: str | None = None) -> int:
        if agent is None:
            count = len(self._entries)
            self._entries.clear()
        else:
            stale = [key for key, entry in self._entries.items() if entry.metadata.get("agent") == agent]
            for key in stale:
                self._entries.pop(key, None)
            count = len(stale)
        if self.redis_backend is not None:
            # 透传共享层：只清内存层会让其他副本继续返回旧答案（审计 P1-7）
            with contextlib.suppress(Exception):
                await asyncio.to_thread(self.redis_backend.invalidate, agent)
        return count

    def stats(self) -> dict[str, Any]:
        return {"entries": len(self._entries), "semantic_enabled": self.semantic_enabled, "ttl_seconds": self.ttl}

    @staticmethod
    def _exact_key(agent: str, query: str, subject: str | None = None, context: str = NO_CONTEXT) -> str:
        normalized = " ".join(query.lower().split())
        scope = f"{subject}@" if subject else ""
        return hashlib.sha256(f"{scope}{agent}:{context}:{normalized}".encode()).hexdigest()

    def _metric(self, result: str, layer: str | None = None) -> None:
        if self.metrics is not None:
            labels: dict[str, str] = {"result": result}
            if layer:
                labels["layer"] = layer
            self.metrics.incr("cache_lookups_total", labels)


__all__ = ["NO_CONTEXT", "CacheEntry", "SemanticCache", "conversation_context_key"]
