"""Qdrant-backed vector store — drop-in alternative to the SQLite store.

Same surface as :class:`~myagent.rag.store.VectorStore`（documents + chunks
两级结构、update_embedding/dim_histogram/stats 管理接口），底层用
qdrant-client：

* ``:memory:`` 或本地文件路径 → qdrant local 模式（无需服务器，测试友好）；
* ``http://host:6333`` → 远程 Qdrant 服务（生产多副本）。

文档元数据存 Qdrant payload；选型通过 Settings/构建函数切换，检索链路
（KnowledgeService）无需任何改动。
"""

from __future__ import annotations

import logging
import uuid
from collections import defaultdict
from typing import Any

import numpy as np

from ..errors import RetrievalError
from ..security.permissions import KbScope
from .store import Document, StoredChunk

logger = logging.getLogger(__name__)

_COLLECTION_DOCS = "myagent_documents"
_COLLECTION_CHUNKS = "myagent_chunks"


def _norm_dim(vector: np.ndarray | None) -> int:
    return int(vector.shape[0]) if vector is not None else 0


def _scope_filter(scope: KbScope | None, kb: str | None = None):
    """作用域过滤：租户条件 + 可选 kb 条件（all_tenants 无租户谓词）。

    与 SQLite 侧 ``_tenant_clause`` 同口径——存储层是多租户过滤的唯一强制点。"""
    from qdrant_client.models import FieldCondition, Filter, MatchValue

    must = []
    if scope is None or not scope.all_tenants:
        tenant = scope.tenant if scope is not None else ""
        must.append(FieldCondition(key="tenant", match=MatchValue(value=tenant)))
    if kb:
        must.append(FieldCondition(key="kb", match=MatchValue(value=kb)))
    return Filter(must=must) if must else None


class QdrantVectorStore:
    """VectorStore 接口的 Qdrant 实现（local/remote 双模式）。"""

    def __init__(self, path_or_url: str = ":memory:", *, dim: int = 512, page_size: int = 1000) -> None:
        from qdrant_client import QdrantClient

        self._dim_hint = dim
        self._page_size = max(1, int(page_size))
        if path_or_url.startswith(("http://", "https://")):
            self._client = QdrantClient(url=path_or_url, timeout=10)
        else:
            # :memory: 或本地文件路径（qdrant local 模式）
            self._client = QdrantClient(path=path_or_url)
        self._ensure_collection(_COLLECTION_DOCS, 4)  # 文档集合用 4 维占位向量
        self._chunk_dim = dim
        self._chunks_ready = False  # chunks 集合延迟到首个真实向量再建（全库核对一 中-19：
        # 原硬编码 512 维，任何非 512 维嵌入入库即失败；维度以首块实际向量为准）
        # 重启接续（全库核对六 中-15）：chunks 集合已存在时读出真实维度——否则换
        # 嵌入模型后首个 upsert 打到老集合是裸 ValueError（"Vector dimension error"）。
        try:
            if self._client.collection_exists(_COLLECTION_CHUNKS):
                size = self._client.get_collection(_COLLECTION_CHUNKS).config.params.vectors.size
                if size:
                    self._chunk_dim = int(size)
                    self._chunks_ready = True
        except Exception:  # noqa: BLE001 - 远端暂时不可达时保持延迟创建语义
            pass
        self._backfill_tenant_payloads()

    def _chunks_collection_ready(self) -> bool:
        """chunks 集合是否已就绪（实例标记或库里真实存在）。全新部署（集合尚未创建）
        的读路径按空库处理——原先直接 scroll 抛裸 ValueError → 500（实测 /kb/search、
        stats、reembed 全部 500）。"""
        if self._chunks_ready:
            return True
        try:
            return bool(self._client.collection_exists(_COLLECTION_CHUNKS))
        except Exception:  # noqa: BLE001
            return False

    def _ensure_collection(self, name: str, dim: int) -> None:
        from qdrant_client.models import Distance, VectorParams

        if not self._client.collection_exists(name):
            self._client.create_collection(name, vectors_config=VectorParams(size=max(dim, 1), distance=Distance.COSINE))

    def _backfill_tenant_payloads(self) -> None:
        """旧点缺 tenant payload 一次性回填为默认租户（升级后可见性不变）。

        新库/已回填零写入；失败不阻断启动（只影响升级窗口内的旧点可见性）。"""
        try:
            for collection in (_COLLECTION_DOCS, _COLLECTION_CHUNKS):
                if not self._client.collection_exists(collection):
                    continue
                pending: list[str] = []
                points, offset = self._client.scroll(collection, limit=self._page_size, with_payload=True)
                while True:
                    for point in points:
                        if "tenant" not in (point.payload or {}):
                            pending.append(str(point.id))
                    if offset is None:
                        break
                    points, offset = self._client.scroll(collection, limit=self._page_size, offset=offset, with_payload=True)
                if pending:
                    self._client.set_payload(collection, payload={"tenant": ""}, points=pending)
                    logger.info("backfilled tenant='' on %d legacy point(s) in %s", len(pending), collection)
        except Exception as exc:  # noqa: BLE001 - 升级兼容，失败不阻断启动
            logger.warning("tenant payload backfill skipped (%s: %.80s)", exc.__class__.__name__, str(exc))

    def close(self) -> None:
        self._client.close()

    # ───────────────────────── documents ─────────────────────────
    def add_document(self, document: Document) -> Document:
        from qdrant_client.models import PointStruct

        self._client.upsert(
            _COLLECTION_DOCS,
            [
                PointStruct(
                    id=str(uuid.uuid5(uuid.NAMESPACE_URL, document.id)),
                    vector=[0.0] * 4,
                    payload={**document.public(), "doc_id": document.id},
                )
            ],
        )
        return document

    def _doc_from_payload(self, payload: dict[str, Any]) -> Document:
        return Document(
            id=payload.get("doc_id", ""),
            kb=payload.get("kb", ""),
            title=payload.get("title", ""),
            source=payload.get("source", ""),
            chunk_count=payload.get("chunk_count", 0),
            created_at=payload.get("created_at", 0.0),
            metadata=payload.get("metadata", {}),
            tenant=payload.get("tenant", ""),
        )

    def get_document(self, document_id: str, *, scope: KbScope | None = None) -> Document | None:
        from qdrant_client.models import FieldCondition, Filter, MatchValue

        flt = _scope_filter(scope)
        doc_cond = FieldCondition(key="doc_id", match=MatchValue(value=document_id))
        if flt is not None:
            flt.must.append(doc_cond)
        else:
            flt = Filter(must=[doc_cond])
        points = self._client.scroll(_COLLECTION_DOCS, scroll_filter=flt, limit=1)[0]
        return self._doc_from_payload(points[0].payload) if points else None

    def _scroll_all(self, collection: str, flt: Any, *, with_vectors: bool = False) -> list[Any]:
        """带偏移翻页的 scroll（全库核对一 中-19：原单页 limit——超过 1000/10000 条
        的部分静默不可见）。"""
        points, offset = self._client.scroll(collection, scroll_filter=flt, limit=self._page_size, with_vectors=with_vectors)
        out = list(points)
        while offset is not None:
            points, offset = self._client.scroll(
                collection, scroll_filter=flt, limit=self._page_size, offset=offset, with_vectors=with_vectors
            )
            out.extend(points)
        return out

    def list_documents(self, kb: str | None = None, *, scope: KbScope | None = None) -> list[Document]:
        points = self._scroll_all(_COLLECTION_DOCS, _scope_filter(scope, kb))
        docs = sorted((self._doc_from_payload(p.payload) for p in points), key=lambda d: d.created_at, reverse=True)
        return docs

    def list_kbs(self, scope: KbScope | None = None) -> list[str]:
        """该作用域内实际存在的知识库名（kb=None 检索的候选集合）。"""
        return sorted({doc.kb for doc in self.list_documents(scope=scope)})

    def delete_document(self, document_id: str, *, scope: KbScope | None = None) -> bool:
        from qdrant_client.models import FieldCondition, Filter, MatchValue

        existed = self.get_document(document_id, scope=scope) is not None
        if self._chunks_collection_ready():
            chunk_flt = _scope_filter(scope)
            doc_cond = FieldCondition(key="document_id", match=MatchValue(value=document_id))
            if chunk_flt is not None:
                chunk_flt.must.append(doc_cond)
            else:
                chunk_flt = Filter(must=[doc_cond])
            self._client.delete(_COLLECTION_CHUNKS, points_selector=chunk_flt)
        doc_flt = _scope_filter(scope)
        doc_only = FieldCondition(key="doc_id", match=MatchValue(value=document_id))
        if doc_flt is not None:
            doc_flt.must.append(doc_only)
        else:
            doc_flt = Filter(must=[doc_only])
        self._client.delete(_COLLECTION_DOCS, points_selector=doc_flt)
        return existed

    # ───────────────────────── chunks ─────────────────────────
    def add_chunks(self, chunks: list[StoredChunk]) -> int:
        from qdrant_client.models import PointStruct

        if chunks and not self._chunks_ready:
            dim = _norm_dim(chunks[0].embedding) or self._chunk_dim
            self._ensure_collection(_COLLECTION_CHUNKS, dim)
            self._chunk_dim = dim
            self._chunks_ready = True
        points = []
        for chunk in chunks:
            vector = chunk.embedding if chunk.embedding is not None else [0.0] * self._chunk_dim
            got = _norm_dim(vector)
            if got is not None and self._chunks_ready and got != self._chunk_dim:
                # 集合维度固定且全库共享（全库核对二 低-32）：换嵌入模型后新入库直接
                # 打到 Qdrant 是裸 ValueError——包成可操作领域错误并指路 kb-reembed。
                raise RetrievalError(
                    f"嵌入维度不匹配：集合为 {self._chunk_dim} 维，收到 {got} 维（chunk {chunk.id}）。"
                    "请先运行 myagent kb-reembed 迁移历史向量，或改回原嵌入模型后再入库。"
                )
            points.append(
                PointStruct(
                    id=str(uuid.uuid5(uuid.NAMESPACE_URL, chunk.id)),
                    vector=[float(v) for v in np.asarray(vector, dtype=np.float32)],
                    payload={
                        "chunk_id": chunk.id,
                        "document_id": chunk.document_id,
                        "kb": chunk.kb,
                        "idx": chunk.index,
                        "text": chunk.text,
                        "page": chunk.page,
                        "heading": chunk.heading,
                        "tenant": chunk.tenant,
                        "content_hash": chunk.content_hash,
                    },
                )
            )
        if points:
            try:
                self._client.upsert(_COLLECTION_CHUNKS, points)
            except ValueError as exc:
                # 集合维度不匹配（重启后换嵌入模型等）：裸 ValueError → 可操作领域错误
                # （全库核对六 中-15，与上方 _chunks_ready 分支同口径）
                raise RetrievalError(
                    f"向量写入失败：{exc}。请运行 myagent kb-reembed 迁移历史向量，或改回原嵌入模型后再入库。"
                ) from exc
        return len(chunks)

    def all_chunks(self, kb: str | None = None, *, scope: KbScope | None = None) -> list[StoredChunk]:
        if not self._chunks_collection_ready():
            return []  # 全新部署：集合尚未创建，按空库处理（中-15）
        chunks = self._scroll_all(_COLLECTION_CHUNKS, _scope_filter(scope, kb), with_vectors=True)
        out = []
        for point in chunks:
            payload = point.payload
            vector = (
                np.asarray(point.vector.get("default") if isinstance(point.vector, dict) else point.vector, dtype=np.float32)
                if point.vector
                else None
            )
            out.append(
                StoredChunk(
                    id=payload.get("chunk_id", ""),
                    document_id=payload.get("document_id", ""),
                    kb=payload.get("kb", ""),
                    index=payload.get("idx", 0),
                    text=payload.get("text", ""),
                    embedding=vector,
                    page=payload.get("page"),
                    heading=payload.get("heading", ""),
                    tenant=payload.get("tenant", ""),
                )
            )
        return out

    def get_chunk(self, chunk_id: str, *, scope: KbScope | None = None) -> StoredChunk | None:
        from qdrant_client.models import FieldCondition, Filter, MatchValue

        if not self._chunks_collection_ready():
            return None  # 全新部署：集合尚未创建（中-15）
        flt = _scope_filter(scope)
        chunk_cond = FieldCondition(key="chunk_id", match=MatchValue(value=chunk_id))
        if flt is not None:
            flt.must.append(chunk_cond)
        else:
            flt = Filter(must=[chunk_cond])
        points = self._client.scroll(
            _COLLECTION_CHUNKS,
            scroll_filter=flt,
            limit=1,
            with_vectors=True,
        )[0]
        if not points:
            return None
        payload = points[0].payload
        vector = points[0].vector
        return StoredChunk(
            id=payload.get("chunk_id", ""),
            document_id=payload.get("document_id", ""),
            kb=payload.get("kb", ""),
            index=payload.get("idx", 0),
            text=payload.get("text", ""),
            embedding=np.asarray(vector, dtype=np.float32) if vector else None,
            page=payload.get("page"),
            heading=payload.get("heading", ""),
            tenant=payload.get("tenant", ""),
            content_hash=payload.get("content_hash", ""),
        )

    def get_chunks(self, document_id: str, *, scope: KbScope | None = None) -> list[StoredChunk]:
        """按文档取全部 chunk（增量同步的 diff 基线，面试点 #9）。"""
        from qdrant_client.models import FieldCondition, Filter, MatchValue

        if not self._chunks_collection_ready():
            return []
        flt = _scope_filter(scope)
        doc_cond = FieldCondition(key="document_id", match=MatchValue(value=document_id))
        if flt is not None:
            flt.must.append(doc_cond)
        else:
            flt = Filter(must=[doc_cond])
        points = self._client.scroll(_COLLECTION_CHUNKS, scroll_filter=flt, limit=500, with_vectors=True)[0]
        out = []
        for point in points:
            payload = point.payload
            vector = (
                np.asarray(point.vector.get("default") if isinstance(point.vector, dict) else point.vector, dtype=np.float32)
                if point.vector
                else None
            )
            out.append(
                StoredChunk(
                    id=payload.get("chunk_id", ""),
                    document_id=payload.get("document_id", ""),
                    kb=payload.get("kb", ""),
                    index=payload.get("idx", 0),
                    text=payload.get("text", ""),
                    embedding=vector,
                    page=payload.get("page"),
                    heading=payload.get("heading", ""),
                    tenant=payload.get("tenant", ""),
                    content_hash=payload.get("content_hash", ""),
                )
            )
        return out

    def prune_chunks(self, document_id: str, keep_ids: set[str], *, scope: KbScope | None = None) -> int:
        """删除该文档下不在 keep_ids 的 chunk point（增量同步：被删改的段落）。"""
        from qdrant_client.models import FieldCondition, Filter, MatchValue

        if not self._chunks_collection_ready() or not keep_ids:
            # keep_ids 为空：整文档段落全删
            flt = _scope_filter(scope)
            doc_cond = FieldCondition(key="document_id", match=MatchValue(value=document_id))
            if flt is not None:
                flt.must.append(doc_cond)
            else:
                flt = Filter(must=[doc_cond])
            self._client.delete(_COLLECTION_CHUNKS, points_selector=flt)
            return 0
        removed = 0
        flt = _scope_filter(scope)
        doc_cond = FieldCondition(key="document_id", match=MatchValue(value=document_id))
        if flt is not None:
            flt.must.append(doc_cond)
        else:
            flt = Filter(must=[doc_cond])
        points = self._client.scroll(_COLLECTION_CHUNKS, scroll_filter=flt, limit=1000, with_vectors=False)[0]
        stale = [
            str(uuid.uuid5(uuid.NAMESPACE_URL, p.payload.get("chunk_id", "")))
            for p in points
            if p.payload.get("chunk_id") not in keep_ids
        ]
        if stale:
            self._client.delete(_COLLECTION_CHUNKS, points_selector=stale)
            removed = len(stale)
        return removed

    def recreate_collection_for_dim(self, dim: int) -> None:
        """维度迁移专用：删除并按新维度重建 chunks 集合（全库核对一 中-19）。

        Qdrant 集合维度固定，换嵌入模型后 update_embedding 必然失败、kb-reembed
        无法迁移。调用方（KnowledgeService.reembed_mismatched）重建后以
        add_chunks 整批回填全部块（SQLite 侧是权威数据）。
        """
        old = self._chunk_dim
        self._client.delete_collection(_COLLECTION_CHUNKS)
        self._ensure_collection(_COLLECTION_CHUNKS, dim)
        self._chunk_dim = dim
        self._chunks_ready = True
        logger.warning("Qdrant chunk 集合维度迁移 %d→%d：旧向量已清空，等待整批回填", old, dim)

    def update_embedding(self, chunk_id: str, embedding: np.ndarray, *, scope: KbScope | None = None) -> None:
        embedding = np.asarray(embedding, dtype=np.float32)
        new_dim = _norm_dim(embedding)
        needs_recreate = bool(new_dim and self._chunks_ready and new_dim != self._chunk_dim)
        # 先取块（保留 text/kb 等 payload），再按需重建集合——重建后旧点已清空
        chunk = self.get_chunk(chunk_id, scope=scope)
        if chunk is None:
            return
        if needs_recreate:
            self.recreate_collection_for_dim(new_dim)
        chunk.embedding = embedding
        self.add_chunks([chunk])

    def dim_histogram(self, kb: str | None = None, *, scope: KbScope | None = None) -> dict[int, int]:
        histogram: dict[int, int] = defaultdict(int)
        for chunk in self.all_chunks(kb, scope=scope):
            histogram[_norm_dim(chunk.embedding)] += 1
        return dict(histogram)

    def stats(self, kb: str | None = None, *, scope: KbScope | None = None) -> dict[str, int]:
        docs = len(self.list_documents(kb, scope=scope))
        chunks = len(self.all_chunks(kb, scope=scope))
        return {"documents": docs, "chunks": chunks}


__all__ = ["QdrantVectorStore"]
