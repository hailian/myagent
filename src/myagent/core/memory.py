"""Long-term memory per user: extraction, recall, merging, forgetting.

Storage is a dedicated SQLite file (safe for concurrent API workers) holding
text + embedding + metadata; similarity search is brute-force cosine over the
user's items (thousands of rows are fine at this scale — a vector DB is the
upgrade path, see `docs` in README).

Write path: the runner asks :class:`MemoryService.extract_and_store` after each
turn when ``memory.auto_extract`` is on; a small-tier model proposes durable
facts, each deduplicated against existing memories (cosine ≥ merge threshold →
merge, i.e. the newer wording wins).
"""

from __future__ import annotations

import json
import logging
import re
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

import numpy as np

from ..context import charge_run_budget
from ..utils import estimate_tokens, new_id, truncate_by_tokens
from .llm.base import ChatParams
from .llm.embeddings import Embedder
from .types import Message, Role

logger = logging.getLogger(__name__)

_EXTRACTION_PROMPT = """Extract durable, reusable facts about the user from this exchange.

Rules:
- Only stable, useful-later knowledge: preferences, constraints, ongoing projects, important personal context.
- Never store transient task details, secrets (passwords/keys), or anything the user asked to forget.
- One fact per line, prefixed with kind: preference | fact | goal | context, then " | importance 0-1 | text".
- Return ONLY the lines, no explanations. Return nothing if there is nothing durable."""

_EXAMPLES = """用户: 以后都用中文回复我，我是负责支付方向的架构师
assistant: 好的，已记下
→ preference | 0.9 | 用户要求始终用中文回复
→ context | 0.8 | 用户是支付方向的架构师"""


class MemoryItem:
    __slots__ = ("id", "subject", "text", "kind", "importance", "embedding", "created_at", "updated_at", "hits", "metadata")

    def __init__(
        self,
        id: str,
        subject: str,
        text: str,
        kind: str = "fact",
        importance: float = 0.5,
        embedding: np.ndarray | None = None,
        created_at: float = 0.0,
        updated_at: float = 0.0,
        hits: int = 0,
        metadata: dict[str, Any] | None = None,
    ) -> None:
        self.id, self.subject, self.text = id, subject, text
        self.kind, self.importance = kind, importance
        self.embedding = embedding
        self.created_at = created_at or time.time()
        self.updated_at = updated_at or self.created_at
        self.hits = hits
        self.metadata = metadata or {}

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "subject": self.subject,
            "text": self.text,
            "kind": self.kind,
            "importance": self.importance,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "hits": self.hits,
            "metadata": self.metadata,
        }


class MemoryStore:
    """SQLite persistence for memory items (one row per fact)."""

    def __init__(self, path: Path | str) -> None:
        self.path = str(path)
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(self.path, check_same_thread=False)
        # 写操作互斥（全库核对五 中-8）：共享连接 check_same_thread=False 且
        # upsert/delete/bump_hits 经 to_thread 并发进入——execute 与 commit 两步
        # 无锁时互相收掉对方的事务："cannot commit - no transaction is active" /
        # "cannot start a transaction within a transaction"（实测 8 线程一轮 17 次
        # 异常、丢 42/2400 行；生产路径外层 suppress(Exception) 完全静默）。
        # knowledge.db 的同款修复（全库核对二 中-14）当时漏掉了 memory.db。
        self._write_lock = threading.Lock()
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS memories (
                id TEXT PRIMARY KEY,
                subject TEXT NOT NULL,
                text TEXT NOT NULL,
                kind TEXT NOT NULL DEFAULT 'fact',
                importance REAL NOT NULL DEFAULT 0.5,
                embedding BLOB,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL,
                hits INTEGER NOT NULL DEFAULT 0,
                metadata TEXT NOT NULL DEFAULT '{}'
            );
            CREATE INDEX IF NOT EXISTS idx_memories_subject ON memories(subject);
            """
        )
        self._conn.commit()
        # WAL + busy_timeout 对齐主库与 knowledge.db（journal_mode=delete 时并行
        # 访问即 database is locked）
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA busy_timeout=5000")
        self._conn.commit()

    def close(self) -> None:
        self._conn.close()

    # ───────────────────────── CRUD (sync; callers wrap in to_thread) ─────────────────────────
    def upsert(self, item: MemoryItem) -> MemoryItem:
        with self._write_lock:
            self._conn.execute(
                "INSERT INTO memories (id, subject, text, kind, importance, embedding, created_at, updated_at, hits, metadata) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(id) DO UPDATE SET text=excluded.text, kind=excluded.kind, importance=excluded.importance, "
                "embedding=excluded.embedding, updated_at=excluded.updated_at, hits=excluded.hits, metadata=excluded.metadata",
                (
                    item.id,
                    item.subject,
                    item.text,
                    item.kind,
                    item.importance,
                    _dump(item.embedding),
                    item.created_at,
                    item.updated_at,
                    item.hits,
                    json.dumps(item.metadata, ensure_ascii=False),
                ),
            )
            self._conn.commit()
        return item

    def all_for(self, subject: str) -> list[MemoryItem]:
        rows = self._conn.execute("SELECT * FROM memories WHERE subject = ?", (subject,)).fetchall()
        return [_row_to_item(row) for row in rows]

    def all_items(self, subject: str | None = None) -> list[MemoryItem]:
        """全部记忆（可按属主过滤）——维度迁移（reembed_mismatched）用。"""
        if subject is None:
            rows = self._conn.execute("SELECT * FROM memories").fetchall()
        else:
            rows = self._conn.execute("SELECT * FROM memories WHERE subject = ?", (subject,)).fetchall()
        return [_row_to_item(row) for row in rows]

    def get(self, item_id: str) -> MemoryItem | None:
        row = self._conn.execute("SELECT * FROM memories WHERE id = ?", (item_id,)).fetchone()
        return _row_to_item(row) if row else None

    def delete(self, item_id: str) -> bool:
        with self._write_lock:
            cursor = self._conn.execute("DELETE FROM memories WHERE id = ?", (item_id,))
            self._conn.commit()
        return cursor.rowcount > 0

    def bump_hits(self, item_ids: list[str]) -> None:
        if not item_ids:
            return
        marks = ",".join("?" for _ in item_ids)
        with self._write_lock:
            self._conn.execute(f"UPDATE memories SET hits = hits + 1 WHERE id IN ({marks})", item_ids)
            self._conn.commit()


def _dump(embedding: np.ndarray | None) -> bytes | None:
    return embedding.astype(np.float32).tobytes() if embedding is not None else None


def _row_to_item(row: tuple) -> MemoryItem:
    embedding = np.frombuffer(row[5], dtype=np.float32) if row[5] else None
    return MemoryItem(
        id=row[0],
        subject=row[1],
        text=row[2],
        kind=row[3],
        importance=row[4],
        embedding=embedding,
        created_at=row[6],
        updated_at=row[7],
        hits=row[8],
        metadata=json.loads(row[9] or "{}"),
    )


def _clamp01(value: float) -> float:
    return max(0.0, min(1.0, value))


class MemoryService:
    """High-level memory API used by the agent runtime and the API."""

    def __init__(
        self,
        store: MemoryStore,
        embedder: Embedder,
        llm: Any | None = None,
        *,
        recall_top_k: int = 5,
        recall_threshold: float = 0.55,
        merge_threshold: float = 0.9,
        auto_extract: bool = True,
        extract_min_importance: float = 0.4,
        extract_tier_llm: Any | None = None,
    ) -> None:
        self.store = store
        self.embedder = embedder
        self.llm = llm
        self.extract_llm = extract_tier_llm or llm
        self.recall_top_k = recall_top_k
        self.recall_threshold = recall_threshold
        self.merge_threshold = merge_threshold
        self.auto_extract = auto_extract
        self.extract_min_importance = extract_min_importance
        # 维度漂移告警只发一次（全库核对七 低项）：每次召回逐条 WARNING 会刷屏
        self._dim_warned = False
        self.dim_mismatch_count = 0

    async def reembed_mismatched(self, subject: str | None = None) -> dict[str, Any]:
        """按当前 embedding 模型重嵌入维度不匹配的记忆（切换 embedding 模型后的迁移）。

        与知识库的 kb-reembed 对应：记忆条目保留原文，直接按原文重嵌入即可。
        """
        items = await _call_threaded(self.store.all_items, subject)
        probe = np.asarray(await self.embedder.embed_one("dimension probe"))
        dim = int(probe.shape[0])
        mismatched = [item for item in items if item.embedding is None or item.embedding.shape[0] != dim]
        for item in mismatched:
            item.embedding = np.asarray(await self.embedder.embed_one(item.text), dtype=np.float32)
            await _call_threaded(self.store.upsert, item)
        self._dim_warned = False
        return {"current_dim": dim, "total": len(items), "mismatched": len(mismatched), "reembedded": len(mismatched)}

    def _note_dim_mismatch(self, count: int, dim: int) -> None:
        self.dim_mismatch_count += count
        if self._dim_warned:
            return
        self._dim_warned = True
        logger.warning(
            "记忆库有 %d 条记忆的向量维度与当前 embedding 模型（%d 维）不一致（切换过 embedding 模型？）："
            "这些记忆暂不参与召回与去重合并；运行 `myagent memory-reembed`（或 POST /api/v1/memory/reembed）按原文重嵌入",
            count,
            dim,
        )

    # ───────────────────────── writes ─────────────────────────
    async def remember(
        self,
        subject: str,
        text: str,
        *,
        kind: str = "fact",
        importance: float = 0.6,
        metadata: dict[str, Any] | None = None,
    ) -> MemoryItem:
        """Store a fact; near-duplicates merge into the existing item (newer wording wins)."""
        text = text.strip()
        if not text:
            raise ValueError("memory text must not be empty")
        embedding = await self.embedder.embed_one(text)
        existing = await self.recall(subject, text, k=1, record_hits=False)
        if existing and existing[0][1] >= self.merge_threshold:
            item = existing[0][0]
            item.text, item.kind = text, kind
            item.importance = max(item.importance, importance)
            item.embedding = embedding
            item.updated_at = time.time()
            item.metadata = {**item.metadata, **(metadata or {})}
            await _call_threaded(self.store.upsert, item)
            return item
        item = MemoryItem(
            id=new_id("mem"),
            subject=subject,
            text=truncate_by_tokens(text, 400),
            kind=kind,
            importance=_clamp01(importance),
            embedding=embedding,
            metadata=metadata or {},
        )
        await _call_threaded(self.store.upsert, item)
        return item

    async def forget(self, subject: str, item_id: str) -> bool:
        item = await _call_threaded(self.store.get, item_id)
        if item is None or item.subject != subject:
            return False
        return await _call_threaded(self.store.delete, item_id)

    # ───────────────────────── reads ─────────────────────────
    async def recall(
        self,
        subject: str,
        query: str,
        *,
        k: int | None = None,
        threshold: float | None = None,
        record_hits: bool = True,
    ) -> list[tuple[MemoryItem, float]]:
        """Rank the user's memories by relevance × importance with a recency bonus."""
        top_k = k or self.recall_top_k
        floor = threshold if threshold is not None else self.recall_threshold
        items = await _call_threaded(self.store.all_for, subject)
        if not items:
            return []
        query_vec = await self.embedder.embed_one(query) if query.strip() else None
        now = time.time()
        scored: list[tuple[float, MemoryItem, float]] = []
        mismatched = 0
        for item in items:
            similarity = 0.0
            if query_vec is not None and item.embedding is not None:
                if item.embedding.shape[0] != query_vec.shape[0]:
                    # 维度漂移（全库核对七 低项）：原实现直接 np.dot → ValueError: shapes (8,) and
                    # (4,) not aligned，recall/remember 整体失效；现在跳过这些条目并在下方告警一次
                    mismatched += 1
                    continue
                denom = float(np.linalg.norm(query_vec) * np.linalg.norm(item.embedding))
                similarity = float(np.dot(query_vec, item.embedding) / denom) if denom else 0.0
            elif query_vec is None:
                similarity = 1.0  # no query: rank by importance/recency only
            age_days = max(0.0, (now - item.updated_at) / 86_400)
            recency = 1.0 / (1.0 + age_days / 30.0)
            score = similarity * (0.65 + 0.35 * item.importance) + 0.1 * recency
            if similarity >= floor:
                scored.append((score, item, similarity))
        if mismatched and query_vec is not None:
            self._note_dim_mismatch(mismatched, int(query_vec.shape[0]))
        scored.sort(key=lambda entry: entry[0], reverse=True)
        picked = [(item, similarity) for _score, item, similarity in scored[:top_k]]
        if record_hits and picked:
            await _call_threaded(self.store.bump_hits, [item.id for item, _ in picked])
        return picked

    async def recall_block(self, subject: str, query: str) -> str:
        """Render memories as a context-injection block ("" when nothing applies)."""
        picked = await self.recall(subject, query)
        if not picked:
            return ""
        lines = ["Long-term memory about this user (use when relevant):"]
        lines += [f"- {item.text}" for item, _ in picked]
        return "\n".join(lines)

    # ───────────────────────── auto-extraction ─────────────────────────
    async def extract_and_store(self, subject: str, user_message: str, assistant_message: str) -> list[MemoryItem]:
        """Ask a small model which parts of this exchange are worth remembering."""
        if not (self.auto_extract and self.extract_llm):
            return []
        if estimate_tokens(user_message + assistant_message) > 6_000:
            user_message, assistant_message = (
                truncate_by_tokens(user_message, 2_000),
                truncate_by_tokens(assistant_message, 2_000),
            )
        prompt = [
            Message(role=Role.SYSTEM, content=f"{_EXTRACTION_PROMPT}\n\n{_EXAMPLES}"),
            Message(role=Role.USER, content=f"用户: {user_message}\n\nassistant: {assistant_message}"),
        ]
        response = await self.extract_llm.chat(prompt, ChatParams(temperature=0.0, max_tokens=300))
        # 计入 run 预算（全库核对七 中-9）：抽取原先不记账
        charge_run_budget(response, self.extract_llm, what="memory_extract", prompt_text=prompt[-1].content)
        saved: list[MemoryItem] = []
        for line in response.content.splitlines():
            cleaned = line.strip()
            # 容忍 few-shot 示例教的同款前缀（全库核对四 杂项）：示例行带 "→ "
            # 前缀、真实小模型常照抄或加列表序号（"1. " / "- "）——精确匹配会
            # 静默零抽取。剥掉装饰前缀再解析。
            while cleaned and cleaned[0] in "→>-•*\t ":
                cleaned = cleaned[1:].lstrip()
            cleaned = re.sub(r"^\d+[.、)]\s*", "", cleaned)
            parts = [p.strip() for p in cleaned.split("|")]
            if len(parts) < 3:
                continue
            kind = parts[0].lower()
            if kind not in ("preference", "fact", "goal", "context"):
                continue
            try:
                importance = float(parts[1])
            except ValueError:
                continue
            text = " | ".join(parts[2:]).strip("-• ").strip()
            if not text or importance < self.extract_min_importance:
                continue
            saved.append(await self.remember(subject, text, kind=kind, importance=importance, metadata={"source": "auto"}))
        return saved

    async def list_for(self, subject: str) -> list[MemoryItem]:
        return await _call_threaded(self.store.all_for, subject)


async def _call_threaded(fn: Any, *args: Any) -> Any:
    import asyncio

    return await asyncio.to_thread(fn, *args)


__all__ = ["MemoryItem", "MemoryService", "MemoryStore"]
