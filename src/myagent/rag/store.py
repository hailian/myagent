"""SQLite-backed vector store for RAG chunks.

One database file holds documents and embedded chunks; similarity search is
brute-force cosine with numpy. This is deliberately boring: zero infrastructure,
transactional, easy to inspect. The store interface (``add``/``search``/
``delete``) is all a Qdrant/pgvector backend needs to implement as a drop-in.

多租户：documents/chunks 带租户列，读路径一律按 :class:`KbScope` 过滤（作用域在
服务入口从 principal 解析后下推，存储层是唯一强制点）。``scope=None`` 与
``tenant=""`` 等价（默认租户）——零配置部署行为不变；admin 的 ``all_tenants``
作用域不带租户谓词。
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

from ..security.permissions import KbScope


def _to_thread(fn: Any, *args: Any, **kwargs: Any) -> Any:
    return asyncio.to_thread(fn, *args, **kwargs)


def _tenant_clause(scope: KbScope | None, column: str = "tenant") -> tuple[str, tuple]:
    """租户 WHERE 片段：默认租户 / 指定租户返回谓词；all_tenants 返回空（无谓词）。"""
    if scope is not None and scope.all_tenants:
        return "", ()
    tenant = scope.tenant if scope is not None else ""
    return f"{column} = ?", (tenant,)


@dataclass
class Document:
    id: str
    kb: str
    title: str
    source: str = ""
    chunk_count: int = 0
    created_at: float = field(default_factory=time.time)
    metadata: dict[str, Any] = field(default_factory=dict)
    tenant: str = ""  # 检索层租户（"" = 默认租户；旧行迁移后回填空串）

    def public(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "kb": self.kb,
            "title": self.title,
            "source": self.source,
            "chunk_count": self.chunk_count,
            "created_at": self.created_at,
            "metadata": self.metadata,
            "tenant": self.tenant,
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
    tenant: str = ""  # 与文档同租户（检索层行过滤的键）
    content_hash: str = ""  # 段落内容哈希——增量同步的版本指纹（面试点 #9）


class VectorStore:
    def __init__(self, path: Path | str) -> None:
        self.path = str(path)
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(self.path, check_same_thread=False)
        # 共享连接的写操作互斥（全库核对二 中-14）：execute 与 commit 两步无锁时，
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
                metadata TEXT NOT NULL DEFAULT '{}',
                tenant TEXT NOT NULL DEFAULT ''
            );
            CREATE TABLE IF NOT EXISTS chunks (
                id TEXT PRIMARY KEY,
                document_id TEXT NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
                kb TEXT NOT NULL,
                idx INTEGER NOT NULL DEFAULT 0,
                text TEXT NOT NULL,
                embedding BLOB,
                page INTEGER,
                heading TEXT NOT NULL DEFAULT '',
                tenant TEXT NOT NULL DEFAULT '',
                content_hash TEXT NOT NULL DEFAULT ''
            );
            CREATE INDEX IF NOT EXISTS idx_chunks_kb ON chunks(kb);
            CREATE INDEX IF NOT EXISTS idx_chunks_doc ON chunks(document_id);
            """
        )
        # 旧库升级（knowledge.db 是裸 sqlite3，没有主库的轻量列迁移）：缺租户列
        # 以 ADD COLUMN 补齐——旧行 tenant='' 即默认租户，零配置升级后可见性不变。
        # content_hash 同款迁移（面试点 #9 增量同步）：旧行空串表示无版本指纹，
        # 下次同标题更新时按内容哈希 diff（旧行为全量重建，语义上保守安全）。
        for table in ("documents", "chunks"):
            columns = {row[1] for row in self._conn.execute(f"PRAGMA table_info({table})")}
            if columns and "tenant" not in columns:
                self._conn.execute(f"ALTER TABLE {table} ADD COLUMN tenant TEXT NOT NULL DEFAULT ''")
        columns = {row[1] for row in self._conn.execute("PRAGMA table_info(chunks)")}
        if columns and "content_hash" not in columns:
            self._conn.execute("ALTER TABLE chunks ADD COLUMN content_hash TEXT NOT NULL DEFAULT ''")
        self._conn.execute("CREATE INDEX IF NOT EXISTS idx_chunks_tenant_kb ON chunks(tenant, kb)")
        self._conn.execute("PRAGMA foreign_keys = ON")
        # WAL + busy_timeout 对齐主库配置（全库核对二 低-25）：knowledge.db 原为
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
                "(id, kb, title, source, chunk_count, created_at, metadata, tenant) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    document.id,
                    document.kb,
                    document.title,
                    document.source,
                    document.chunk_count,
                    document.created_at,
                    json.dumps(document.metadata, ensure_ascii=False),
                    document.tenant,
                ),
            )
            self._conn.commit()
        return document

    def get_document(self, document_id: str, *, scope: KbScope | None = None) -> Document | None:
        tenant_sql, tenant_params = _tenant_clause(scope)
        row = self._conn.execute(
            f"SELECT * FROM documents WHERE id = ?{(' AND ' + tenant_sql) if tenant_sql else ''}",
            (document_id, *tenant_params),
        ).fetchone()
        return self._doc_from_row(row) if row else None

    def get_chunks(self, document_id: str, *, scope: KbScope | None = None) -> list[StoredChunk]:
        """按文档取全部 chunk（增量同步的 diff 基线，面试点 #9）。"""
        tenant_sql, tenant_params = _tenant_clause(scope)
        suffix = f" AND {tenant_sql}" if tenant_sql else ""
        rows = self._conn.execute(
            f"SELECT id, document_id, kb, idx, text, embedding, page, heading, tenant, content_hash "
            f"FROM chunks WHERE document_id = ?{suffix}",
            (document_id, *tenant_params),
        ).fetchall()
        return [self._chunk_from_row(row) for row in rows]

    def prune_chunks(self, document_id: str, keep_ids: set[str], *, scope: KbScope | None = None) -> int:
        """删除该文档下不在 keep_ids 的 chunk 行（增量同步：被删改的段落）。"""
        tenant_sql, tenant_params = _tenant_clause(scope)
        suffix = f" AND {tenant_sql}" if tenant_sql else ""
        with self._write_lock:
            if keep_ids:
                # 动态构造占位符集合；规模 = 段落数（数百级），安全
                marks = ",".join("?" for _ in keep_ids)
                cursor = self._conn.execute(
                    f"DELETE FROM chunks WHERE document_id = ? AND id NOT IN ({marks}){suffix}",
                    (document_id, *keep_ids, *tenant_params),
                )
            else:
                cursor = self._conn.execute(
                    f"DELETE FROM chunks WHERE document_id = ?{suffix}", (document_id, *tenant_params)
                )
            self._conn.commit()
        return cursor.rowcount

    def list_documents(self, kb: str | None = None, *, scope: KbScope | None = None) -> list[Document]:
        where, params = [], []
        tenant_sql, tenant_params = _tenant_clause(scope)
        if tenant_sql:
            where.append(tenant_sql)
            params.extend(tenant_params)
        if kb:
            where.append("kb = ?")
            params.append(kb)
        clause = f" WHERE {' AND '.join(where)}" if where else ""
        rows = self._conn.execute(
            "SELECT id, kb, title, source, chunk_count, created_at, metadata, tenant "
            f"FROM documents{clause} ORDER BY created_at DESC",
            tuple(params),
        ).fetchall()
        return [self._doc_from_row(row) for row in rows]

    def list_kbs(self, scope: KbScope | None = None) -> list[str]:
        """该作用域内实际存在的知识库名（kb=None 检索的候选集合）。"""
        tenant_sql, tenant_params = _tenant_clause(scope)
        clause = f" WHERE {tenant_sql}" if tenant_sql else ""
        rows = self._conn.execute(f"SELECT DISTINCT kb FROM documents{clause}", tenant_params).fetchall()
        return sorted(row[0] for row in rows)

    def delete_document(self, document_id: str, *, scope: KbScope | None = None) -> bool:
        tenant_sql, tenant_params = _tenant_clause(scope)
        suffix = f" AND {tenant_sql}" if tenant_sql else ""
        with self._write_lock:
            cursor = self._conn.execute(
                f"DELETE FROM chunks WHERE document_id = ?{suffix}", (document_id, *tenant_params)
            )
            cursor2 = self._conn.execute(
                f"DELETE FROM documents WHERE id = ?{suffix}", (document_id, *tenant_params)
            )
            self._conn.commit()
        return cursor2.rowcount > 0 or cursor.rowcount > 0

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
            tenant=row[7] if len(row) > 7 else "",
        )

    # ───────────────────────── chunks ─────────────────────────
    def add_chunks(self, chunks: list[StoredChunk]) -> int:
        with self._write_lock:
            self._conn.executemany(
                "INSERT OR REPLACE INTO chunks "
                "(id, document_id, kb, idx, text, embedding, page, heading, tenant, content_hash) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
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
                        chunk.tenant,
                        chunk.content_hash,
                    )
                    for chunk in chunks
                ],
            )
            self._conn.commit()
        return len(chunks)

    def update_embedding(self, chunk_id: str, embedding: np.ndarray, *, scope: KbScope | None = None) -> None:
        """In-place vector refresh (re-embed migration, keeps text/index intact)."""
        tenant_sql, tenant_params = _tenant_clause(scope)
        suffix = f" AND {tenant_sql}" if tenant_sql else ""
        with self._write_lock:
            self._conn.execute(
                f"UPDATE chunks SET embedding = ? WHERE id = ?{suffix}",
                (embedding.astype(np.float32).tobytes(), chunk_id, *tenant_params),
            )
            self._conn.commit()

    def dim_histogram(self, kb: str | None = None, *, scope: KbScope | None = None) -> dict[int, int]:
        """Vector byte-size histogram — dims*4 per chunk (0 = chunk without vector)."""
        where, params = [], []
        tenant_sql, tenant_params = _tenant_clause(scope)
        if tenant_sql:
            where.append(tenant_sql)
            params.extend(tenant_params)
        if kb:
            where.append("kb = ?")
            params.append(kb)
        clause = f" WHERE {' AND '.join(where)}" if where else ""
        query = f"SELECT length(embedding), COUNT(*) FROM chunks{clause} GROUP BY length(embedding)"
        rows = self._conn.execute(query, tuple(params)).fetchall()
        return {int(row[0] or 0) // 4: int(row[1]) for row in rows}

    def all_chunks(self, kb: str | None = None, *, scope: KbScope | None = None) -> list[StoredChunk]:
        where, params = [], []
        tenant_sql, tenant_params = _tenant_clause(scope)
        if tenant_sql:
            where.append(tenant_sql)
            params.extend(tenant_params)
        if kb:
            where.append("kb = ?")
            params.append(kb)
        clause = f" WHERE {' AND '.join(where)}" if where else ""
        rows = self._conn.execute(
            f"SELECT id, document_id, kb, idx, text, embedding, page, heading, tenant FROM chunks{clause}",
            tuple(params),
        ).fetchall()
        return [self._chunk_from_row(row) for row in rows]

    def get_chunk(self, chunk_id: str, *, scope: KbScope | None = None) -> StoredChunk | None:
        tenant_sql, tenant_params = _tenant_clause(scope)
        suffix = f" AND {tenant_sql}" if tenant_sql else ""
        row = self._conn.execute(
            f"SELECT id, document_id, kb, idx, text, embedding, page, heading, tenant FROM chunks WHERE id = ?{suffix}",
            (chunk_id, *tenant_params),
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
            tenant=row[8] if len(row) > 8 else "",
            content_hash=row[9] if len(row) > 9 else "",
        )

    def stats(self, kb: str | None = None, *, scope: KbScope | None = None) -> dict[str, int]:
        where, params = [], []
        tenant_sql, tenant_params = _tenant_clause(scope)
        if tenant_sql:
            where.append(tenant_sql)
            params.extend(tenant_params)
        if kb:
            where.append("kb = ?")
            params.append(kb)
        clause = f" WHERE {' AND '.join(where)}" if where else ""
        docs = self._conn.execute(f"SELECT COUNT(*) FROM documents{clause}", tuple(params)).fetchone()[0]
        chunks = self._conn.execute(f"SELECT COUNT(*) FROM chunks{clause}", tuple(params)).fetchone()[0]
        return {"documents": docs, "chunks": chunks}


