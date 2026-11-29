"""KnowledgeService: the RAG facade used by agents, tools and the API.

Ingestion: parse → chunk → embed → persist, with the BM25 index updated in the
same transaction. Search: embed query → hybrid (BM25 + vectors) fused with RRF
→ optional LLM rerank → :class:`RetrievedChunk` results carrying citation
fields (document, page, heading). Access control follows the caller's
principal: ``kb:read`` to search, ``kb:write`` to ingest/delete.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from ..errors import PermissionDeniedError, RetrievalError
from ..security.permissions import Principal, has_permission
from ..utils import new_id
from .chunking import chunk_with_metadata
from .parsers import guess_title, parse_bytes, parse_file
from .retriever import BM25Index, HybridRetriever, LLMReranker, RetrievedChunk
from .store import Document, StoredChunk, VectorStore, _to_thread


class KnowledgeService:
    def __init__(
        self,
        store: VectorStore,
        embedder: Any,
        *,
        reranker: Any | None = None,
        metrics: Any | None = None,
        vector_weight: float = 1.0,
        lexical_weight: float = 1.0,
        ocr: Any | None = None,
    ) -> None:
        self.ocr = ocr
        self.store = store
        self.embedder = embedder
        self.retriever = HybridRetriever(metrics=metrics, vector_weight=vector_weight, lexical_weight=lexical_weight)
        self.reranker = reranker
        self.metrics = metrics
        self._index_by_kb: dict[str, BM25Index] = {}
        self._indexed: set[str] = set()

    # ───────────────────────── index management ─────────────────────────
    def _kb_index(self, kb: str) -> BM25Index:
        index = self._index_by_kb.get(kb)
        if index is None:
            index = BM25Index()
            self._index_by_kb[kb] = index
        return index

    async def _ensure_index(self, kb: str) -> BM25Index:
        """Build the BM25 index for a KB on first use (later adds are incremental)."""
        index = self._kb_index(kb)
        if kb not in self._indexed:
            chunks = await _to_thread(self.store.all_chunks, kb)
            for chunk in chunks:
                index.add(chunk.id, chunk.text)
            self._indexed.add(kb)
        return index

    # ───────────────────────── ingestion ─────────────────────────
    async def ingest_text(
        self,
        text: str,
        *,
        title: str = "",
        kb: str = "default",
        source: str = "",
        chunk_size: int = 500,
        chunk_overlap: int = 80,
        metadata: dict[str, Any] | None = None,
        principal: Principal | None = None,
        replace_existing: bool = True,
    ) -> Document:
        self._require_write(principal)
        if not text or not text.strip():
            raise RetrievalError("cannot ingest empty text")
        title = title or "未命名文档"
        if replace_existing:
            await self._delete_same_title(kb, title, principal=principal)
        document_id = new_id("doc")
        page_map = None
        chunks = chunk_with_metadata(text, size=chunk_size, overlap=chunk_overlap, title=title, page_map=page_map)
        vectors = await self.embedder.embed([c["text"] for c in chunks])
        stored = [
            StoredChunk(
                id=f"{document_id}:{c['index']}",
                document_id=document_id,
                kb=kb,
                index=c["index"],
                text=c["text"],
                embedding=vectors[i],
                page=c.get("page"),
                heading=c.get("heading", ""),
            )
            for i, c in enumerate(chunks)
        ]
        document = Document(
            id=document_id,
            kb=kb,
            title=title,
            source=source,
            chunk_count=len(stored),
            metadata=metadata or {},
        )
        await _to_thread(self.store.add_document, document)
        await _to_thread(self.store.add_chunks, stored)
        index = await self._ensure_index(kb)
        for chunk in stored:
            index.add(chunk.id, chunk.text)
        if self.metrics is not None:
            self.metrics.incr("kb_documents_total", {"kb": kb, "event": "ingested"})
        return document

    async def ingest_file(
        self,
        path: Path | str,
        *,
        kb: str = "default",
        title: str = "",
        chunk_size: int = 500,
        chunk_overlap: int = 80,
        principal: Principal | None = None,
        replace_existing: bool = True,
    ) -> Document:
        self._require_write(principal)
        path = Path(path)
        text, page_map = await _to_thread(parse_file, path, self.ocr)
        if not text.strip():
            raise RetrievalError(f"'{path.name}' contains no extractable text")
        resolved_title = title or guess_title(path, text)
        if replace_existing:
            await self._delete_same_title(kb, resolved_title, principal=principal)
        chunks = chunk_with_metadata(text, size=chunk_size, overlap=chunk_overlap, title=resolved_title, page_map=page_map)
        document_id = new_id("doc")
        vectors = await self.embedder.embed([c["text"] for c in chunks])
        stored = [
            StoredChunk(
                id=f"{document_id}:{c['index']}",
                document_id=document_id,
                kb=kb,
                index=c["index"],
                text=c["text"],
                embedding=vectors[i],
                page=c.get("page"),
                heading=c.get("heading", ""),
            )
            for i, c in enumerate(chunks)
        ]
        document = Document(
            id=document_id,
            kb=kb,
            title=resolved_title,
            source=str(path),
            chunk_count=len(stored),
            metadata={"filename": path.name},
        )
        await _to_thread(self.store.add_document, document)
        await _to_thread(self.store.add_chunks, stored)
        index = await self._ensure_index(kb)
        for chunk in stored:
            index.add(chunk.id, chunk.text)
        return document

    async def ingest_bytes(
        self,
        data: bytes,
        filename: str,
        *,
        kb: str = "default",
        title: str = "",
        principal: Principal | None = None,
        replace_existing: bool = True,
    ) -> Document:
        self._require_write(principal)
        text, page_map = await _to_thread(parse_bytes, data, filename, self.ocr)
        if not text.strip():
            raise RetrievalError(f"'{filename}' contains no extractable text")
        resolved_title = title or guess_title(filename, text)
        return await self.ingest_text(
            text,
            title=resolved_title,
            kb=kb,
            source=filename,
            metadata={"filename": filename},
            principal=principal,
            replace_existing=replace_existing,
        )

    async def delete_document(self, document_id: str, *, principal: Principal | None = None) -> bool:
        self._require_write(principal)
        document = await _to_thread(self.store.get_document, document_id)
        if document is None:
            return False
        await _to_thread(self.store.delete_document, document_id)
        index = self._index_by_kb.get(document.kb)
        if index is not None:
            for chunk_id in [cid for cid in index.ids() if cid.startswith(f"{document_id}:")]:
                index.remove(chunk_id)
        if self.metrics is not None:
            self.metrics.incr("kb_documents_total", {"kb": document.kb, "event": "deleted"})
        return True

    async def _delete_same_title(self, kb: str, title: str, *, principal: Principal | None = None) -> int:
        """同知识库同标题的旧文档视为同一份内容的更新版本：入库前删除。

        避免重复入库污染知识库（同 title = 同一份文档的更新版本）；
        replace_existing=False 可恢复旧行为（追加为新文档）。
        """
        removed = 0
        for document in await self.list_documents(kb):
            if document.title == title and await self.delete_document(document.id, principal=principal):
                removed += 1
        if removed and self.metrics is not None:
            self.metrics.incr("kb_documents_total", {"kb": kb, "event": "replaced"}, removed)
        return removed

    # ───────────────────────── search ─────────────────────────
    async def search(
        self,
        query: str,
        *,
        principal: Principal | None = None,
        top_k: int = 5,
        kb: str | None = None,
        rerank: bool | None = None,
    ) -> list[RetrievedChunk]:
        self._require_read(principal)
        if not query.strip():
            return []
        started = time.perf_counter()
        await self._ensure_index(kb) if kb else None
        kbs = [kb] if kb else await self._all_kbs()
        chunks: list[StoredChunk] = []
        for name in kbs:
            chunks.extend(await _to_thread(self.store.all_chunks, name))
        if not chunks:
            return []
        query_vec = await self.embedder.embed_one(query)
        hits = self.retriever.search(query, chunks, query_vec, top_k=max(top_k, 8))
        # resolve document titles/sources
        documents: dict[str, Document] = {}
        for hit in hits:
            if hit.document_id not in documents:
                doc = await _to_thread(self.store.get_document, hit.document_id)
                documents[hit.document_id] = doc  # type: ignore[assignment]
            doc = documents[hit.document_id]
            if doc is not None:
                hit.title, hit.source = doc.title, doc.source or doc.metadata.get("filename", "")
            else:
                hit.title, hit.source = "(已删除文档)", ""
        results = hits[:top_k] if self.reranker is None or rerank is False else await self._maybe_rerank(query, hits, top_k)
        if self.metrics is not None:
            self.metrics.observe("retrieval_latency_seconds", {"kb": kb or "all"}, time.perf_counter() - started)
        return results

    async def _maybe_rerank(self, query: str, hits: list[RetrievedChunk], top_k: int) -> list[RetrievedChunk]:
        reranker = self.reranker
        if isinstance(reranker, LLMReranker):
            hits = await reranker.rerank(query, hits)
        return hits[:top_k]

    async def _all_kbs(self) -> list[str]:
        def _kbs() -> list[str]:
            return sorted({doc.kb for doc in self.store.list_documents()})

        return await _to_thread(_kbs)

    # ───────────────────────── admin ─────────────────────────
    async def reembed_mismatched(
        self,
        *,
        kb: str | None = None,
        batch_size: int = 32,
        principal: Principal | None = None,
    ) -> dict[str, Any]:
        """Re-embed chunks whose vector dimension differs from the current model.

        切换 embedding 模型后旧向量维度不匹配（检索时会按维度过滤、静默降级
        BM25），本方法用块内已存的文本原地重算向量——分块结构与 BM25 索引
        保持不变，源文档无需重新解析。
        """
        self._require_write(principal)
        dims = await _to_thread(self.store.dim_histogram, kb)
        probe = (await self.embedder.embed(["dimension probe"]))[0]
        current_dim = int(probe.shape[0])
        mismatched_bytes = sum(count for dim, count in dims.items() if dim != 0 and dim != current_dim)
        report: dict[str, Any] = {
            "current_dim": current_dim,
            "dim_histogram": dims,
            "mismatched": mismatched_bytes,
            "re_embedded": 0,
            "kbs": sorted(await self._all_kbs()) if kb is None else [kb],
        }
        if mismatched_bytes == 0:
            return report
        chunks: list[StoredChunk] = []
        for name in report["kbs"]:
            for chunk in await _to_thread(self.store.all_chunks, name):
                emb = chunk.embedding
                if emb is not None and int(emb.shape[0]) != current_dim:
                    chunks.append(chunk)
        for start in range(0, len(chunks), batch_size):
            batch = chunks[start : start + batch_size]
            vectors = await self.embedder.embed([chunk.text for chunk in batch])
            for chunk, vector in zip(batch, vectors, strict=False):
                await _to_thread(self.store.update_embedding, chunk.id, vector)
            report["re_embedded"] += len(batch)
        if self.metrics is not None:
            self.metrics.incr("kb_reembed_total", {"dim": current_dim}, report["re_embedded"])
        return report

    async def list_chunks(self, kb: str | None = None) -> list[StoredChunk]:
        return await _to_thread(self.store.all_chunks, kb)

    async def list_documents(self, kb: str | None = None) -> list[Document]:
        return await _to_thread(self.store.list_documents, kb)

    async def stats(self, kb: str | None = None) -> dict[str, Any]:
        return await _to_thread(self.store.stats, kb)

    @staticmethod
    def _require_read(principal: Principal | None) -> None:
        if principal is not None and not has_permission(principal, "kb:read"):
            raise PermissionDeniedError("knowledge search requires 'kb:read'")

    @staticmethod
    def _require_write(principal: Principal | None) -> None:
        if principal is not None and not has_permission(principal, "kb:write"):
            raise PermissionDeniedError("knowledge ingestion requires 'kb:write'")


def ocr_settings(settings: Any) -> Any:
    """OCRSettings with model_dir defaulted to <data_dir>/models/ppocrv6."""
    ocr = settings.ocr
    if getattr(ocr, "model_dir", None) is None:
        ocr.model_dir = Path(settings.data_dir) / "models" / "ppocrv6"
    return ocr


def build_vector_store(settings: Any) -> Any:
    """按 settings.vector_store 选择存储后端（sqlite 默认 / qdrant）。"""
    backend = getattr(settings, "vector_store", None)
    backend_kind = getattr(backend, "backend", "sqlite") if backend else "sqlite"
    if backend_kind == "qdrant":
        from .qdrant_store import QdrantVectorStore

        path = getattr(backend, "path", None) or str(Path(settings.data_dir) / "qdrant")
        return QdrantVectorStore(path)
    return VectorStore(Path(settings.data_dir) / "knowledge.db")


def build_knowledge(settings: Any, embedder: Any, llm: Callable[..., Any] | None = None) -> KnowledgeService:
    """Assemble the service from Settings (SQLite store under data_dir)."""
    store = build_vector_store(settings)
    reranker = LLMReranker(llm) if (llm is not None and settings.rerank.enabled) else None
    return KnowledgeService(
        store,
        embedder,
        reranker=reranker,
        vector_weight=1.0,
        lexical_weight=1.0,
        ocr=ocr_settings(settings),
    )


__all__ = ["KnowledgeService", "build_knowledge"]
