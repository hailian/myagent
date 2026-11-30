"""SQLite-backed vector store for RAG chunks.

One database file holds documents and embedded chunks; similarity search is
brute-force cosine with numpy. This is deliberately boring: zero infrastructure,
transactional, easy to inspect. The store interface (``add``/``search``/
``delete``) is all a Qdrant/pgvector backend needs to implement as a drop-in.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import numpy as np


def _to_thread(fn: Any, *args: Any) -> Any:
    return asyncio.to_thread(fn, *args)


@dataclass
class Document:
    id: str
    kb: str
    title: str
    source: str = ""
    chunk_count: int = 0
    created_at: float = field(default_factory=time.time)
    metadata: dict[str, Any] = field(default_factory=dict)

    def public(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "kb": self.kb,
            "title": self.title,
            "source": self.source,
            "chunk_count": self.chunk_count,
            "created_at": self.created_at,
            "metadata": self.metadata,
        }


@dataclass
class StoredChunk:
    id: str
    document_id: str
    kb: str
    text: str
    embedding: np.ndarray | None
    page: int | None = None
    heading: str = ""
    index: int = 0


class VectorStore:
    def __init__(self, path: Path | str) -> None:
        self.path = str(path)
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(self.path, check_same_thread=False)
        # 共享连接的写操作互斥（list.md 中-14）：execute 与 commit 两步无锁时，
        # A 线程的隐式事务会被 B 线程的 commit 提前收掉——"cannot commit - no
        # transaction is active" 随机崩溃（并发入库实测复现）。
        self._write_lock = threading.Lock()
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS documents (
                id TEXT PRIMARY KEY,
                kb TEXT NOT NULL,
                title TEXT NOT NULL,
                source TEXT NOT NULL DEFAULT '',
                chunk_count INTEGER NOT NULL DEFAULT 0,
                created_at REAL NOT NULL,
                metadata TEXT NOT NULL DEFAULT '{}'
            );
            CREATE TABLE IF NOT EXISTS chunks (
                id TEXT PRIMARY KEY,
                document_id TEXT NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
                kb TEXT NOT NULL,
                idx INTEGER NOT NULL DEFAULT 0,
                text TEXT NOT NULL,
                embedding BLOB,
                page INTEGER,
                heading TEXT NOT NULL DEFAULT ''
            );
            CREATE INDEX IF NOT EXISTS idx_chunks_kb ON chunks(kb);
            CREATE INDEX IF NOT EXISTS idx_chunks_doc ON chunks(document_id);
            """
        )
        self._conn.execute("PRAGMA foreign_keys = ON")
        # WAL + busy_timeout 对齐主库配置（list.md 低-25）：knowledge.db 原为
        # journal_mode=delete，服务运行中并行跑离线脚本即 database is locked。
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA busy_timeout=5000")
        self._conn.commit()

    def close(self) -> None:
        self._conn.close()

    # ───────────────────────── documents ─────────────────────────
    def add_document(self, document: Document) -> Document:
        with self._write_lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO documents "
                "(id, kb, title, source, chunk_count, created_at, metadata) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    document.id,
                    document.kb,
                    document.title,
                    document.source,
                    document.chunk_count,
                    document.created_at,
                    json.dumps(document.metadata, ensure_ascii=False),
                ),
            )
            self._conn.commit()
        return document

    def get_document(self, document_id: str) -> Document | None:
        row = self._conn.execute("SELECT * FROM documents WHERE id = ?", (document_id,)).fetchone()
        return self._doc_from_row(row) if row else None

    def list_documents(self, kb: str | None = None) -> list[Document]:
        if kb:
            rows = self._conn.execute("SELECT * FROM documents WHERE kb = ? ORDER BY created_at DESC", (kb,)).fetchall()
        else:
            rows = self._conn.execute("SELECT * FROM documents ORDER BY created_at DESC").fetchall()
        return [self._doc_from_row(row) for row in rows]

    def delete_document(self, document_id: str) -> bool:
        with self._write_lock:
            cursor = self._conn.execute("DELETE FROM chunks WHERE document_id = ?", (document_id,))
            cursor2 = self._conn.execute("DELETE FROM documents WHERE id = ?", (document_id,))
            self._conn.commit()
        return cursor2.rowcount > 0 or cursor.rowcount > 0

    def rename_document(self, document_id: str, title: str) -> bool:
        with self._write_lock:
            cursor = self._conn.execute("UPDATE documents SET title = ? WHERE id = ?", (title, document_id))
            self._conn.commit()
        return cursor.rowcount > 0

    @staticmethod
    def _doc_from_row(row: tuple) -> Document:
        return Document(
            id=row[0],
            kb=row[1],
            title=row[2],
            source=row[3],
            chunk_count=row[4],
            created_at=row[5],
            metadata=json.loads(row[6] or "{}"),
        )

    # ───────────────────────── chunks ─────────────────────────
    def add_chunks(self, chunks: list[StoredChunk]) -> int:
        with self._write_lock:
            self._conn.executemany(
                "INSERT OR REPLACE INTO chunks "
                "(id, document_id, kb, idx, text, embedding, page, heading) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    (
                        chunk.id,
                        chunk.document_id,
                        chunk.kb,
                        chunk.index,
                        chunk.text,
                        chunk.embedding.astype(np.float32).tobytes() if chunk.embedding is not None else None,
                        chunk.page,
                        chunk.heading,
                    )
                    for chunk in chunks
                ],
            )
            self._conn.commit()
        return len(chunks)

    def update_embedding(self, chunk_id: str, embedding: np.ndarray) -> None:
        """In-place vector refresh (re-embed migration, keeps text/index intact)."""
        with self._write_lock:
            self._conn.execute(
                "UPDATE chunks SET embedding = ? WHERE id = ?",
                (embedding.astype(np.float32).tobytes(), chunk_id),
            )
            self._conn.commit()

    def dim_histogram(self, kb: str | None = None) -> dict[int, int]:
        """Vector byte-size histogram — dims*4 per chunk (0 = chunk without vector)."""
        query = "SELECT length(embedding), COUNT(*) FROM chunks"
        params: tuple = ()
        if kb:
            query += " WHERE kb = ?"
            params = (kb,)
        query += " GROUP BY length(embedding)"
        rows = self._conn.execute(query, params).fetchall()
        return {int(row[0] or 0) // 4: int(row[1]) for row in rows}

    def all_chunks(self, kb: str | None = None) -> list[StoredChunk]:
        if kb:
            rows = self._conn.execute(
                "SELECT id, document_id, kb, idx, text, embedding, page, heading FROM chunks WHERE kb = ?", (kb,)
            ).fetchall()
        else:
            rows = self._conn.execute("SELECT id, document_id, kb, idx, text, embedding, page, heading FROM chunks").fetchall()
        return [self._chunk_from_row(row) for row in rows]

    def get_chunk(self, chunk_id: str) -> StoredChunk | None:
        row = self._conn.execute(
            "SELECT id, document_id, kb, idx, text, embedding, page, heading FROM chunks WHERE id = ?", (chunk_id,)
        ).fetchone()
        return self._chunk_from_row(row) if row else None

    @staticmethod
    def _chunk_from_row(row: tuple) -> StoredChunk:
        return StoredChunk(
            id=row[0],
            document_id=row[1],
            kb=row[2],
            index=row[3],
            text=row[4],
            embedding=np.frombuffer(row[5], dtype=np.float32) if row[5] else None,
            page=row[6],
            heading=row[7],
        )

    def stats(self, kb: str | None = None) -> dict[str, int]:
        if kb:
            docs = self._conn.execute("SELECT COUNT(*) FROM documents WHERE kb = ?", (kb,)).fetchone()[0]
            chunks = self._conn.execute("SELECT COUNT(*) FROM chunks WHERE kb = ?", (kb,)).fetchone()[0]
        else:
            docs = self._conn.execute("SELECT COUNT(*) FROM documents").fetchone()[0]
            chunks = self._conn.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]
        return {"documents": docs, "chunks": chunks}


def cosine_matrix(query: np.ndarray, matrix: np.ndarray) -> np.ndarray:
    """Cosine similarity of ``query`` against every row of ``matrix``."""
    if matrix.size == 0:
        return np.zeros(0)
    q_norm = np.linalg.norm(query)
    m_norms = np.linalg.norm(matrix, axis=1)
    denom = q_norm * m_norms
    denom[denom == 0] = 1e-9
    return (matrix @ query) / denom


__all__ = ["Document", "StoredChunk", "VectorStore", "cosine_matrix"]
