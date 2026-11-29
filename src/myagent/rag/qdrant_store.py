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

from .store import Document, StoredChunk

logger = logging.getLogger(__name__)

_COLLECTION_DOCS = "myagent_documents"
_COLLECTION_CHUNKS = "myagent_chunks"


def _norm_dim(vector: np.ndarray | None) -> int:
    return int(vector.shape[0]) if vector is not None else 0


class QdrantVectorStore:
    """VectorStore 接口的 Qdrant 实现（local/remote 双模式）。"""

    def __init__(self, path_or_url: str = ":memory:", *, dim: int = 512) -> None:
        from qdrant_client import QdrantClient

        self._dim_hint = dim
        if path_or_url.startswith(("http://", "https://")):
            self._client = QdrantClient(url=path_or_url, timeout=10)
        else:
            # :memory: 或本地文件路径（qdrant local 模式）
            self._client = QdrantClient(path=path_or_url)
        self._ensure_collection(_COLLECTION_DOCS, 4)  # 文档集合用 4 维占位向量
        self._ensure_collection(_COLLECTION_CHUNKS, dim)
        self._chunk_dim = dim

    def _ensure_collection(self, name: str, dim: int) -> None:
        from qdrant_client.models import Distance, VectorParams

        if not self._client.collection_exists(name):
            self._client.create_collection(name, vectors_config=VectorParams(size=max(dim, 1), distance=Distance.COSINE))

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
        )

    def get_document(self, document_id: str) -> Document | None:
        from qdrant_client.models import FieldCondition, Filter, MatchValue

        points = self._client.scroll(
            _COLLECTION_DOCS,
            scroll_filter=Filter(must=[FieldCondition(key="doc_id", match=MatchValue(value=document_id))]),
            limit=1,
        )[0]
        return self._doc_from_payload(points[0].payload) if points else None

    def list_documents(self, kb: str | None = None) -> list[Document]:
        from qdrant_client.models import FieldCondition, Filter, MatchValue

        flt = Filter(must=[FieldCondition(key="kb", match=MatchValue(value=kb))]) if kb else None
        points, _offset = self._client.scroll(_COLLECTION_DOCS, scroll_filter=flt, limit=1000)
        docs = sorted((self._doc_from_payload(p.payload) for p in points), key=lambda d: d.created_at, reverse=True)
        return docs

    def delete_document(self, document_id: str) -> bool:
        from qdrant_client.models import FieldCondition, Filter, MatchValue

        existed = self.get_document(document_id) is not None
        self._client.delete(
            _COLLECTION_CHUNKS,
            points_selector=Filter(must=[FieldCondition(key="document_id", match=MatchValue(value=document_id))]),
        )
        self._client.delete(
            _COLLECTION_DOCS, points_selector=Filter(must=[FieldCondition(key="doc_id", match=MatchValue(value=document_id))])
        )
        return existed

    def rename_document(self, document_id: str, title: str) -> bool:
        from qdrant_client.models import FieldCondition, Filter, MatchValue

        document = self.get_document(document_id)
        if document is None:
            return False
        points = self._client.scroll(
            _COLLECTION_DOCS,
            scroll_filter=Filter(must=[FieldCondition(key="doc_id", match=MatchValue(value=document_id))]),
            limit=1,
        )[0]
        self._client.set_payload(
            _COLLECTION_DOCS,
            payload={"title": title},
            points_selector=Filter(must=[FieldCondition(key="doc_id", match=MatchValue(value=document_id))]),
        )
        return True

    # ───────────────────────── chunks ─────────────────────────
    def add_chunks(self, chunks: list[StoredChunk]) -> int:
        from qdrant_client.models import PointStruct

        points = []
        for chunk in chunks:
            vector = chunk.embedding if chunk.embedding is not None else [0.0] * self._chunk_dim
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
                    },
                )
            )
        if points:
            self._client.upsert(_COLLECTION_CHUNKS, points)
        return len(chunks)

    def all_chunks(self, kb: str | None = None) -> list[StoredChunk]:
        from qdrant_client.models import FieldCondition, Filter, MatchValue

        flt = Filter(must=[FieldCondition(key="kb", match=MatchValue(value=kb))]) if kb else None
        chunks, _offset = self._client.scroll(_COLLECTION_CHUNKS, scroll_filter=flt, limit=10000, with_vectors=True)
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
                )
            )
        return out

    def get_chunk(self, chunk_id: str) -> StoredChunk | None:
        from qdrant_client.models import FieldCondition, Filter, MatchValue

        points = self._client.scroll(
            _COLLECTION_CHUNKS,
            scroll_filter=Filter(must=[FieldCondition(key="chunk_id", match=MatchValue(value=chunk_id))]),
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
        )

    def update_embedding(self, chunk_id: str, embedding: np.ndarray) -> None:
        chunk = self.get_chunk(chunk_id)
        if chunk is None:
            return
        chunk.embedding = np.asarray(embedding, dtype=np.float32)
        self.add_chunks([chunk])

    def dim_histogram(self, kb: str | None = None) -> dict[int, int]:
        histogram: dict[int, int] = defaultdict(int)
        for chunk in self.all_chunks(kb):
            histogram[_norm_dim(chunk.embedding)] += 1
        return dict(histogram)

    def stats(self, kb: str | None = None) -> dict[str, int]:
        docs = len(self.list_documents(kb))
        chunks = len(self.all_chunks(kb))
        return {"documents": docs, "chunks": chunks}


__all__ = ["QdrantVectorStore"]
