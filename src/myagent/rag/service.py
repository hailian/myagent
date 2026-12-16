"""KnowledgeService: the RAG facade used by agents, tools and the API.

Ingestion: parse → chunk → embed → persist, with the BM25 index updated in the
same transaction. Search: embed query → hybrid (BM25 + vectors) fused with RRF
→ optional LLM rerank → :class:`RetrievedChunk` results carrying citation
fields (document, page, heading). Access control follows the caller's
principal: ``kb:read`` to search, ``kb:write`` to ingest/delete.

多租户检索隔离：每个公开方法入口经 ``kb_scope`` 从 principal 解析作用域并下推
存储层（SQLite WHERE / Qdrant payload 过滤）——融合、重排、质量门都在已过滤的
候选集上工作。租户只来自已认证身份；``kb`` 参数只能收窄（代理绑定的知识库之外
一律拒绝）；``kb=None`` 表示"调用方可见范围内"的全部知识库，绝不是全库。
进程内 BM25 索引按 (租户, kb) 分键——同名知识库分属不同租户不共用词法索引。
"""

from __future__ import annotations

import asyncio
import functools
import hashlib
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from ..errors import InvalidDocumentError, InvalidInputError, PermissionDeniedError, RetrievalError
from ..security.permissions import TENANT_RE, KbScope, Principal, has_permission, kb_acl_allows, kb_scope
from ..utils import new_id
from .chunking import chunk_with_metadata
from .parsers import guess_title, parse_bytes, parse_file
from .query_rewrite import RewritePlan, normalize_options
from .retriever import BM25Index, HybridRetriever, LLMReranker, RetrievedChunk, rrf_fuse
from .store import Document, StoredChunk, VectorStore, _to_thread

logger = logging.getLogger(__name__)

# BM25 索引键的分隔与通配段（kb 名/租户名不允许 \x00，键无歧义）
_ALL_TENANTS_KEY = "\0all-tenants"  # admin 跨租户作用域的租户段
_ALL_KBS_KEY = "\0all-kbs"  # kb=None 合并视图的知识库段


@dataclass
class SearchOutcome:
    """search_with_rewrite 的结果：融合后的命中 + 改写过程信息（retrieval 事件/评测用）。"""

    hits: list[RetrievedChunk]
    plan: RewritePlan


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
        fusion: str = "rrf",
        rrf_k: float = 60.0,
        candidate_k: int = 30,
        bm25_k1: float = 1.5,
        bm25_b: float = 0.75,
        router: str = "off",
        rerank_top_n: int | None = None,
        min_score: float = 0.0,
        rewriter: Any | None = None,
        acl: Any | None = None,  # KbAclStore（面试点 #8：KB 级 ACL；None = 未启用租户共享语义）
    ) -> None:
        self.ocr = ocr
        self.store = store
        self.embedder = embedder
        self.retriever = HybridRetriever(
            metrics=metrics,
            vector_weight=vector_weight,
            lexical_weight=lexical_weight,
            fusion=fusion,
            rrf_k=rrf_k,
            candidate_k=candidate_k,
            router=router,
        )
        # BM25 参数下沉到索引构造（_kb_index/_ensure_all_index 共用）
        self._bm25_params: dict[str, float] = {"k1": bm25_k1, "b": bm25_b}
        # 重排后保留数上限（None = 跟随请求 top_k；来自 RerankSettings.top_n）
        self._rerank_top_n: int | None = rerank_top_n
        # 相关度质量门下限（0 = 关闭；来自 RetrievalSettings.min_score）
        self.min_score = min_score
        self.reranker = reranker
        # 查询改写器（rag/query_rewrite.py；None = 未装配，search_with_rewrite 回落单查询）
        self.rewriter = rewriter
        self.acl = acl  # KB 级 ACL（面试点 #8；None = 未启用，回退租户共享语义）
        self.metrics = metrics
        # BM25 索引按 (租户, kb) 复合键管理：每 KB 一份 + kb=None 的作用域合并视图
        # 统一存放——同名知识库分属不同租户绝不共用词法索引（多租户隔离）。
        self._bm25_by_key: dict[str, BM25Index] = {}
        self._bm25_ready: set[str] = set()
        # per-键 索引互斥（全库核对五 中-2）：并发首建各自全量 add 同一批块会把
        # df 翻倍（IDF 系统性低估、词法腿归零，重启前不自愈）；构建与增量维护
        # 串行化后重复 add 也不再可能。asyncio.Lock 不可重入——持锁期间不得再调
        # _ensure_scope_index。
        self._index_locks: dict[str, asyncio.Lock] = {}

    @staticmethod
    def _index_key(scope: KbScope, kb: str | None) -> str:
        """BM25 索引复合键：租户段 \\x00 知识库段（kb=None 为作用域合并视图）。"""
        tenant = _ALL_TENANTS_KEY if scope.all_tenants else scope.tenant
        return f"{tenant}\x00{kb or _ALL_KBS_KEY}"

    @staticmethod
    def _index_covers(key: str, tenant: str, kb: str) -> bool:
        """索引键是否包含 (tenant, kb) 的块（入库/删除的增量维护判定）。"""
        index_tenant, _, index_kb = key.partition("\x00")
        tenant_ok = index_tenant in (tenant, _ALL_TENANTS_KEY)
        kb_ok = index_kb in (kb, _ALL_KBS_KEY)
        return tenant_ok and kb_ok

    def _index_lock(self, key: str) -> asyncio.Lock:
        return self._index_locks.setdefault(key, asyncio.Lock())

    def _index_for_key(self, key: str) -> BM25Index:
        index = self._bm25_by_key.get(key)
        if index is None:
            index = BM25Index(**self._bm25_params)
            self._bm25_by_key[key] = index
        return index

    # ───────────────────────── index management ─────────────────────────
    async def _candidate_kbs(self, scope: KbScope, *, principal: Principal | None = None) -> list[str]:
        """kb=None 的候选知识库：代理绑定优先，否则该作用域内实际存在的知识库。

        KB 级 ACL（面试点 #8）：绑定只收窄候选，不能扩权——与显式 kb 路径同口径，
        绑定列表里的 KB 也要过属主/授权判定。否则同一用户经绑定可检索到无权 KB，
        而显式传 kb 却被拒（两种路径权限不一致），构成 ACL 绕过。
        """
        if scope.kbs:
            names = sorted(scope.kbs)
        else:
            names = await _to_thread(self.store.list_kbs, scope)
        if self.acl is None or scope.all_tenants:
            return names
        visible = []
        for name in names:
            acl = self.acl.get(name, scope.tenant)
            if acl is None:
                visible.append(name)  # 未启用 ACL 的 KB：租户共享语义（零配置兼容）
                continue
            if kb_acl_allows(principal, owner=acl.get("owner"), granted=acl.get("granted", [])):
                visible.append(name)
        return visible

    async def _ensure_scope_index(self, scope: KbScope, kb: str | None, *, principal: Principal | None = None) -> BM25Index:
        """按 (作用域, kb) 首建或取回词法索引；kb=None 为该作用域内的合并视图。"""
        key = self._index_key(scope, kb)
        async with self._index_lock(key):
            index = self._index_for_key(key)
            if key not in self._bm25_ready:
                if kb:
                    chunks = await _to_thread(self.store.all_chunks, kb, scope=scope)
                else:
                    chunks = []
                    for name in await self._candidate_kbs(scope, principal=principal):
                        chunks.extend(await _to_thread(self.store.all_chunks, name, scope=scope))

                def _build(idx: BM25Index = index, rows: list[StoredChunk] = chunks) -> None:
                    for chunk in rows:
                        idx.add(chunk.id, chunk.text)  # jieba 分词是 CPU 密集（全库核对二 低-32）

                await _to_thread(_build)
                self._bm25_ready.add(key)
            return index

    async def _index_add_chunks(self, tenant: str, kb: str, stored: list[StoredChunk]) -> None:
        """入库后增量维护：向所有已建且覆盖 (tenant, kb) 的索引 add。

        只有索引先前已建立时才增量 add——未建索引的首建走 _ensure_scope_index
        全量加载（此时新块已入库、随构建一起进来），无条件 add 会把新块的 df
        翻倍（全库核对一 高-8 伴生缺陷）。增量 add 走 _to_thread（全库核对四
        低-22）：jieba 分词是 CPU 密集，构建路径已离载而增量路径原先直跑在事件
        循环上。锁内 ready 判断与首建互斥（全库核对六 中-16 同款）：首建持锁期间
        写库的新块，要么已在首建的 store 快照里、要么等首建置 ready 后由本方法补
        add——两个路径恰好一次，且都发生在同一把键锁内。
        """

        def _add_all(idx: BM25Index, items: list[StoredChunk]) -> None:
            for chunk in items:
                idx.add(chunk.id, chunk.text)

        for key in [item for item in self._bm25_by_key if self._index_covers(item, tenant, kb)]:
            async with self._index_lock(key):
                if key not in self._bm25_ready:
                    continue
                await _to_thread(_add_all, self._bm25_by_key[key], stored)

    # ───────────────────────── ingestion ─────────────────────────
    @staticmethod
    def _validate_kb(kb: str) -> None:
        """kb 名与租户同规（短 slug）：它是存储过滤键与索引键的组成部分，坏值早失败。"""
        if not TENANT_RE.fullmatch(kb):
            raise InvalidInputError(f"invalid knowledge base name: {kb!r} (allowed: [A-Za-z0-9_.-]{{1,64}})")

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
        page_map: list[tuple[int, int, int]] | None = None,
    ) -> Document:
        self._require_write(principal)
        scope = kb_scope(principal)  # 写入恒落发起者自己的租户（admin 也不例外）
        self._validate_kb(kb)
        # KB 级 ACL 属主登记（面试点 #8）：首次入库者成为属主（幂等——已属主的
        # KB 不被第二次入库改写）；principal=None（进程内可信调用）不登记。
        if self.acl is not None and principal is not None:
            self.acl.register_owner(kb, scope.tenant, principal.subject)
        if not text or not text.strip():
            raise RetrievalError("cannot ingest empty text")
        title = title.strip() if title else ""
        if not title:
            # 空标题生成唯一标题（全库核对五 中-7）：固定字面量 + replace_existing
            # 默认 True = 第二次不填标题的入库静默替换第一份（实测两段不同内容
            # 只剩一篇「未命名文档」，第一份内容永久丢失）。
            title = f"未命名文档-{datetime.now():%Y%m%d-%H%M%S}-{new_id()[:8]}"
        document_id = new_id("doc")
        # page_map：解析器产出的"清洗后文本偏移 → 页码"映射。纯文本/API 直传为 None；
        # ingest_bytes（文件上传）路径取到映射后透传进来，否则 PDF 页码引用恒为空
        # （全库核对一 中-20：原实现硬编码 None，上传文件的引用全部丢页码）。
        # 分块离载事件循环（全库核对七 低项）：ingest_file 已把解析放在线程里，本路径却同步直跑——
        # 2M 字符实测 131ms 停顿，与 AGENTS「CPU 密集活走 run_sync」的约定不一致
        chunks = await _to_thread(
            functools.partial(chunk_with_metadata, text, size=chunk_size, overlap=chunk_overlap, title=title, page_map=page_map)
        )
        # 段落内容指纹（面试点 #9 增量同步）：未变的段落复用旧向量，省去重新嵌入
        for c in chunks:
            c["content_hash"] = hashlib.sha256(c["text"].encode("utf-8")).hexdigest()
        # 增量替换（面试点 #9）：同标题更新不再"删旧重插"——按 content_hash 段落级
        # diff：未变段落直接复用旧向量（省去嵌入调用）、新增/修改段落只嵌这些、
        # 被删段落 prune。旧文档行保留（同文档 id 重写元数据），检索的 chunk id
        # 因此稳定，外部引用不失效。无旧文档或旧库无指纹（升级前数据）时退回
        # 全文嵌入（保守安全，不猜）。
        existing = None
        if replace_existing:
            for doc in await self.list_documents(kb, principal=principal):
                if doc.title == title:
                    existing = doc
                    break
        document_id = existing.id if existing is not None else new_id("doc")
        reused_vectors: dict[int, Any] = {}
        if existing is not None:
            old_chunks = await _to_thread(self.store.get_chunks, existing.id, scope=scope)
            old_by_hash = {c.content_hash: c for c in old_chunks if c.content_hash}
            changed = [i for i, c in enumerate(chunks) if c["content_hash"] not in old_by_hash]
            if changed:
                new_vectors = await self.embedder.embed([chunks[i]["text"] for i in changed])
                for pos, i in enumerate(changed):
                    reused_vectors[i] = new_vectors[pos]
            for i, c in enumerate(chunks):
                old = old_by_hash.get(c["content_hash"])
                if old is not None:
                    reused_vectors[i] = old.embedding
            await _to_thread(self.store.prune_chunks, existing.id, {f"{document_id}:{c['index']}" for c in chunks}, scope=scope)
            # BM25 同步移除被删段落（delete_document 的索引清理同款口径）
            new_ids = {f"{document_id}:{c['index']}" for c in chunks}
            for key in [item for item in self._bm25_by_key if self._index_covers(item, scope.tenant, kb)]:
                async with self._index_lock(key):
                    index = self._bm25_by_key.get(key)
                    if index is None:
                        continue
                    for chunk_id in [cid for cid in index.ids() if cid.startswith(f"{document_id}:") and cid not in new_ids]:
                        index.remove(chunk_id)
        else:
            vectors = await self.embedder.embed([c["text"] for c in chunks])
        vectors = [reused_vectors.get(i, vectors[i] if existing is None else None) for i in range(len(chunks))]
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
                tenant=scope.tenant,
                content_hash=c["content_hash"],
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
            tenant=scope.tenant,
        )
        await _to_thread(self.store.add_document, document)
        await _to_thread(self.store.add_chunks, stored)
        await self._index_add_chunks(scope.tenant, kb, stored)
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
        scope = kb_scope(principal)
        self._validate_kb(kb)
        path = Path(path)
        text, page_map = await _to_thread(parse_file, path, self.ocr)
        if not text.strip():
            raise RetrievalError(f"'{path.name}' contains no extractable text")
        resolved_title = title or guess_title(path, text)
        chunks = await _to_thread(
            functools.partial(
                chunk_with_metadata, text, size=chunk_size, overlap=chunk_overlap, title=resolved_title, page_map=page_map
            )
        )
        document_id = new_id("doc")
        vectors = await self.embedder.embed([c["text"] for c in chunks])
        # 先嵌入、后删旧（全库核对六 中-3，与 ingest_text 同口径）：嵌入失败时旧文档原样保留
        if replace_existing:
            await self._delete_same_title(kb, resolved_title, principal=principal)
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
                tenant=scope.tenant,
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
            tenant=scope.tenant,
        )
        await _to_thread(self.store.add_document, document)
        await _to_thread(self.store.add_chunks, stored)
        await self._index_add_chunks(scope.tenant, kb, stored)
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
            raise InvalidDocumentError(f"'{filename}' contains no extractable text")
        resolved_title = title or guess_title(filename, text)
        return await self.ingest_text(
            text,
            title=resolved_title,
            kb=kb,
            source=filename,
            metadata={"filename": filename},
            principal=principal,
            replace_existing=replace_existing,
            page_map=page_map,
        )

    async def delete_document(self, document_id: str, *, principal: Principal | None = None) -> bool:
        self._require_write(principal)
        scope = kb_scope(principal)
        # 跨租户的文档 id 一律视为不存在（fail-closed，与会话属主 404 同口径）
        document = await _to_thread(self.store.get_document, document_id, scope=scope)
        if document is None:
            return False
        await _to_thread(self.store.delete_document, document_id, scope=scope)
        # 从所有覆盖 (tenant, kb) 的已建索引中同步移除（列表原样，避免跨索引陈旧命中）
        for key in [item for item in self._bm25_by_key if self._index_covers(item, document.tenant, document.kb)]:
            async with self._index_lock(key):
                index = self._bm25_by_key.get(key)
                if index is None:
                    continue
                for chunk_id in [cid for cid in index.ids() if cid.startswith(f"{document_id}:")]:
                    index.remove(chunk_id)
        if self.metrics is not None:
            self.metrics.incr("kb_documents_total", {"kb": document.kb, "event": "deleted"})
        return True

    async def _delete_same_title(self, kb: str, title: str, *, principal: Principal | None = None) -> int:
        """同知识库同标题的旧文档视为同一份内容的更新版本：入库前删除。

        避免重复入库污染知识库（同 title = 同一份文档的更新版本）；
        replace_existing=False 可恢复旧行为（追加为新文档）。列表按发起者
        作用域过滤——同标题去重只发生在同一租户的同一知识库内。
        """
        removed = 0
        for document in await self.list_documents(kb, principal=principal):
            if document.title == title and await self.delete_document(document.id, principal=principal):
                removed += 1
        if removed and self.metrics is not None:
            self.metrics.incr("kb_documents_total", {"kb": kb, "event": "replaced"}, removed)
        return removed

    # ───────────────────────── search ─────────────────────────
    async def _prepare(
        self, *, principal: Principal | None, kb: str | None, kbs: list[str] | None
    ) -> tuple[KbScope, list[StoredChunk], BM25Index]:
        """作用域/权限解析 + 候选加载（search 与 search_with_rewrite 共用）。

        租户只来自已认证 principal（黄金法则 7）；``kb`` 只能收窄。词法腿用与检索
        范围一致的 BM25 索引，按 (作用域, kb) 分键——租户 A 的编号型查询命中不了
        租户 B 同名知识库的词法索引。
        """
        self._require_read(principal)
        scope = kb_scope(principal, kbs=kbs)
        if kb is not None:
            self._validate_kb(kb)
            if scope.kbs and kb not in scope.kbs:
                # 绑定之外的知识库按无权限处理——不是"检索为空"（那会泄露其存在性）
                raise PermissionDeniedError(f"knowledge base '{kb}' is not bound to this principal's scope")
            if self.acl is not None and not scope.all_tenants:
                # KB 级 ACL（面试缺口 #8）：显式 kb 访问也过属主/授权判定
                acl = self.acl.get(kb, scope.tenant)
                if acl is not None and not kb_acl_allows(principal, owner=acl.get("owner"), granted=acl.get("granted", [])):
                    raise PermissionDeniedError(f"no access to knowledge base '{kb}' (owner-only or granted)")
        bm25_index = await self._ensure_scope_index(scope, kb, principal=principal)
        names = [kb] if kb else await self._candidate_kbs(scope, principal=principal)
        chunks: list[StoredChunk] = []
        for name in names:
            chunks.extend(await _to_thread(self.store.all_chunks, name, scope=scope))
        return scope, chunks, bm25_index

    async def _search_one(
        self,
        query: str,
        chunks: list[StoredChunk],
        bm25_index: BM25Index,
        *,
        pool: int,
        query_vec: Any = None,
        vector_only: bool = False,
    ) -> list[RetrievedChunk]:
        """单通道检索：``query_vec`` 由调用方预算（多通道共享一次批量嵌入）。"""
        if query_vec is None and not vector_only:
            # 规则路由先判：编号型查询只走词法腿（BM25 精确命中不被两腿都在场的
            # 常见词兄弟块反超），且省一次查询嵌入
            query_vec = None if self.retriever.route(query) == "lexical" else await self.embedder.embed_one(query)
        # BM25 全库打分 + 余弦矩阵是 CPU 密集（AGENTS 约定走离载，全库核对二 低-32）
        return await _to_thread(
            functools.partial(
                self.retriever.search, query, chunks, query_vec, top_k=pool, bm25=bm25_index, vector_only=vector_only
            )
        )

    async def _finalize(
        self,
        anchor: str,
        hits: list[RetrievedChunk],
        *,
        scope: KbScope,
        kb: str | None,
        top_k: int,
        will_rerank: bool,
        started: float,
    ) -> list[RetrievedChunk]:
        """标题解析 → 重排（至多一次，以 anchor 为查询）→ 质量门 → 截断 → 指标。"""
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
        # 质量门先于截断：不足 top_k 时由后续候选补位
        ranked = hits if not will_rerank else await self._maybe_rerank(anchor, hits)
        if self.min_score > 0:
            ranked = self._apply_min_score(ranked)
        limit = min(top_k, self._rerank_top_n) if (will_rerank and self._rerank_top_n) else top_k
        results = ranked[:limit]
        if self.metrics is not None:
            tenant_label = "all" if scope.all_tenants else scope.tenant or "default"
            self.metrics.observe(
                "retrieval_latency_seconds", {"kb": kb or "all", "tenant": tenant_label}, time.perf_counter() - started
            )
        return results

    async def search(
        self,
        query: str,
        *,
        principal: Principal | None = None,
        top_k: int = 5,
        kb: str | None = None,
        rerank: bool | None = None,
        kbs: list[str] | None = None,
    ) -> list[RetrievedChunk]:
        """混合检索。``kbs`` 为平台注入的代理绑定（模型只能在其中收窄）；
        ``kb`` 为调用方指定的进一步收窄，不在绑定内即拒绝。"""
        scope, chunks, bm25_index = await self._prepare(principal=principal, kb=kb, kbs=kbs)
        if not query.strip() or not chunks:
            return []
        started = time.perf_counter()
        will_rerank = self.reranker is not None and rerank is not False
        # 候选池与 top_k 解耦：重排器要看足够多的融合候选才有排序价值——原先检索
        # 池恒 max(top_k, 8)，top_k=5 时重排器只见 8 个候选、融合末位的优质块永远
        # 进不了重排视野。池大小 = max(top_k, reranker.max_candidates)。
        pool = self._candidate_pool(top_k, rerank=rerank)
        hits = await self._search_one(query, chunks, bm25_index, pool=pool)
        return await self._finalize(query, hits, scope=scope, kb=kb, top_k=top_k, will_rerank=will_rerank, started=started)

    async def search_with_rewrite(
        self,
        query: str,
        *,
        history: list[Any] | None = None,
        options: Any = None,
        principal: Principal | None = None,
        top_k: int = 5,
        kb: str | None = None,
        rerank: bool | None = None,
        kbs: list[str] | None = None,
    ) -> SearchOutcome:
        """多通道检索：原问题 + 改写派生查询并出检索，跨通道 RRF 融合去重。

        改写输出只是查询文本——作用域仍只解析一次、只来自 principal；规划结果里
        即使夹带 kb/tenant 字段也被忽略（黄金法则 7）。重排只做一次且以 anchor
        （standalone 或原问题）为查询，LLM 重排的调用数不随通道数放大。未装配
        改写器或开关未生效时与 ``search()`` 等价。
        """
        opts = normalize_options(options)
        plan = RewritePlan(original=query)
        if self.rewriter is None or not opts.enabled:
            # 未装配/未开启：与 search() 完全同路径（trace 里诚实标注请求未生效）
            if self.rewriter is None and opts.enabled:
                plan.fallback = "改写器未装配（离线部署或未配置规划模型）"
            hits = await self.search(query, principal=principal, top_k=top_k, kb=kb, rerank=rerank, kbs=kbs)
            return SearchOutcome(hits=hits, plan=plan)
        # 权限/作用域先解析、后规划：越权 kb 请求在烧规划 token 之前就被拒绝
        # （黄金法则 7 的执行顺序——规划输出只是查询文本，无权获取任何作用域信息）
        scope, chunks, bm25_index = await self._prepare(principal=principal, kb=kb, kbs=kbs)
        plan = await self.rewriter.rewrite(query, history, opts)
        if not query.strip() or not chunks or not plan.enabled:
            # 无候选或无派生通道：单查询收尾（与 search() 同一后续路径）
            hits: list[RetrievedChunk] = []
            if query.strip() and chunks:
                started = time.perf_counter()
                will_rerank = self.reranker is not None and rerank is not False
                pool = self._candidate_pool(top_k, rerank=rerank)
                hits = await self._search_one(query, chunks, bm25_index, pool=pool)
                hits = await self._finalize(
                    query, hits, scope=scope, kb=kb, top_k=top_k, will_rerank=will_rerank, started=started
                )
            self._observe_rewrite(plan)
            return SearchOutcome(hits=hits, plan=plan)
        started = time.perf_counter()
        will_rerank = self.reranker is not None and rerank is not False
        pool = max(top_k, getattr(self.reranker, "max_candidates", 0)) if will_rerank else top_k
        plan.channel_errors = 0  # 故障计数经 _multi_channel_search 累加，指标/trace 按最终值取
        merged = await self._multi_channel_search(plan, chunks, bm25_index, pool=pool)
        if plan.channel_errors:
            # 派生通道故障如实进 trace（检索仍按原问题/存活通道完成，不阻断）
            plan.fallback = (
                f"{plan.fallback}；派生通道 {plan.channel_errors} 个故障，已按存活通道检索"
                if plan.fallback
                else f"派生通道 {plan.channel_errors} 个故障，已按存活通道检索"
            )
        self._observe_rewrite(plan)  # 通道故障计数已累加：指标按最终值上报（ok/error）
        anchor = plan.standalone or query
        results = await self._finalize(anchor, merged, scope=scope, kb=kb, top_k=top_k, will_rerank=will_rerank, started=started)
        return SearchOutcome(hits=results, plan=plan)

    def _observe_rewrite(self, plan: RewritePlan) -> None:
        if self.metrics is None:
            return
        if plan.channel_errors:
            # 派生通道故障由检索阶段上报（规划调用本身成功）：指标如实标 error，
            # 不与 cached/ok 混算
            self.metrics.incr("query_rewrite_total", {"outcome": "error"})
        else:
            outcome = "cached" if plan.cached else ("ok" if plan.enabled else "skip")
            self.metrics.incr("query_rewrite_total", {"outcome": outcome})
        if plan.latency_ms:
            self.metrics.observe("query_rewrite_latency_seconds", {}, plan.latency_ms / 1000)

    def _candidate_pool(self, top_k: int, *, rerank: bool | None) -> int:
        """检索候选池 = max(top_k, reranker.max_candidates)（重排视野与 top_k 解耦）。"""
        will_rerank = self.reranker is not None and rerank is not False
        return max(top_k, getattr(self.reranker, "max_candidates", 0)) if will_rerank else top_k

    async def _multi_channel_search(
        self, plan: RewritePlan, chunks: list[StoredChunk], bm25_index: BM25Index, *, pool: int
    ) -> list[RetrievedChunk]:
        """原问题 + 派生通道并出检索 → 跨通道 RRF 融合去重 → 回填腿分与命中通道。

        非词法路由的通道共享一次批量嵌入；HyDE 通道纯向量腿。派生通道故障只丢弃
        该通道（检索永不因改写失败），原问题通道抛错则照常上抛。
        """
        channels: list[tuple[str, bool]] = [(text, False) for text in plan.mixed_queries()]
        if plan.hyde:
            channels.append((plan.hyde, True))
        # 一次批量嵌入：词法路由的通道不消耗嵌入（query_vec=None 走纯词法），
        # 其余通道（含 HyDE 纯向量腿）统一进入这一个 embed 调用
        need_vec = [i for i, (text, vector_only) in enumerate(channels) if vector_only or self.retriever.route(text) != "lexical"]
        vectors: dict[int, Any] = {}
        if need_vec:
            batch = await self.embedder.embed([channels[i][0] for i in need_vec])
            for row, i in enumerate(need_vec):
                vectors[i] = batch[row]
        outcomes = await asyncio.gather(
            *(
                _to_thread(
                    functools.partial(
                        self.retriever.search,
                        text,
                        chunks,
                        vectors.get(i),
                        top_k=pool,
                        bm25=bm25_index,
                        vector_only=vector_only,
                    )
                )
                for i, (text, vector_only) in enumerate(channels)
            ),
            return_exceptions=True,
        )
        if not outcomes:
            return []
        if isinstance(outcomes[0], BaseException):
            raise outcomes[0]  # 原问题通道失败 = 检索本身失败，照常上抛
        channel_hits: list[list[RetrievedChunk]] = [outcomes[0]]
        for i, outcome in enumerate(outcomes[1:], start=1):
            if isinstance(outcome, BaseException):
                logger.warning("rewrite channel %d (%.40s…) failed — dropped: %s", i, channels[i][0], outcome.__class__.__name__)
                plan.channel_errors += 1
                channel_hits.append([])
            else:
                channel_hits.append(outcome)
        if not any(channel_hits[1:]):
            return channel_hits[0]  # 无有效派生通道：原问题结果原样返回（单查询等价）
        return self._fuse_channels(channels, channel_hits)

    def _fuse_channels(self, channels: list[tuple[str, bool]], channel_hits: list[list[RetrievedChunk]]) -> list[RetrievedChunk]:
        """跨通道 RRF（复用 retriever.rrf_fuse）：去重合并、回填最优腿分与命中通道列表。

        融合后 score/fused_score 为跨通道 RRF 分（单通道融合分被覆盖，各腿分取该块
        在所有通道中的最优值）；matched_queries 记录命中本块的查询文本（含原问题）。
        """
        rankings = [[(hit.chunk_id, hit.score) for hit in hits] for hits in channel_hits]
        fused = rrf_fuse(*rankings, k=self.retriever.rrf_k)
        best: dict[str, RetrievedChunk] = {}
        vector_best: dict[str, float] = {}
        lexical_best: dict[str, float] = {}
        matched: dict[str, list[str]] = {}
        for (text, _vector_only), hits in zip(channels, channel_hits, strict=False):
            for hit in hits:
                current = best.get(hit.chunk_id)
                if current is None or hit.score > current.score:
                    best[hit.chunk_id] = hit  # 保留单通道表现最好的副本（页码/标题等元数据最全）
                if hit.vector_score is not None:
                    vector_best[hit.chunk_id] = max(vector_best.get(hit.chunk_id, 0.0), hit.vector_score)
                if hit.lexical_score is not None:
                    lexical_best[hit.chunk_id] = max(lexical_best.get(hit.chunk_id, 0.0), hit.lexical_score)
                entry = matched.setdefault(hit.chunk_id, [])
                if text not in entry:
                    entry.append(text)
        results: list[RetrievedChunk] = []
        for _rank, (chunk_id, score) in enumerate(fused):
            hit = best.get(chunk_id)
            if hit is None:
                continue
            hit.score = score
            hit.fused_score = score
            hit.vector_score = vector_best.get(chunk_id)
            hit.lexical_score = lexical_best.get(chunk_id)
            hit.matched_queries = matched.get(chunk_id, [])
            results.append(hit)
        return results

    def _apply_min_score(self, chunks: list[RetrievedChunk]) -> list[RetrievedChunk]:
        """相关度质量门：rerank_score（重排过）否则 vector_score 低于下限的命中剔除。

        两者皆无（词法路由的纯 BM25 命中）不过滤——BM25 分数量纲与余弦/重排分
        不可比，没有可靠的下限；宁可放行交给模型自行判断。
        """
        kept: list[RetrievedChunk] = []
        for chunk in chunks:
            reference = chunk.rerank_score if chunk.rerank_score is not None else chunk.vector_score
            if reference is None or reference >= self.min_score:
                kept.append(chunk)
        return kept

    async def _maybe_rerank(self, query: str, hits: list[RetrievedChunk]) -> list[RetrievedChunk]:
        """鸭子类型调用重排器（任何带 ``async rerank(query, chunks)`` 的对象）。"""
        if self.reranker is None:
            return hits
        return await self.reranker.rerank(query, hits)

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
        保持不变，源文档无需重新解析。SQLite 路径按发起者作用域过滤；Qdrant
        共享集合的重建物理上影响全部租户，仅 admin（``*``）可执行——维护路径
        不扩权。
        """
        self._require_write(principal)
        scope = kb_scope(principal)
        # Qdrant 类存储的维度重建删除并重建共享集合，物理上影响全部租户——操作本身
        # 仅 admin（无论当前是否存在失配块）；SQLite 路径按发起者作用域过滤
        if hasattr(self.store, "recreate_collection_for_dim") and not scope.all_tenants:
            raise PermissionDeniedError(
                "Qdrant 类存储的维度重建删除并重建共享集合，物理上影响全部租户——请以 admin（* 通配权限）执行 kb-reembed"
            )
        dims = await _to_thread(self.store.dim_histogram, kb, scope=scope)
        probe = (await self.embedder.embed(["dimension probe"]))[0]
        current_dim = int(probe.shape[0])
        mismatched_bytes = sum(count for dim, count in dims.items() if dim != 0 and dim != current_dim)
        report: dict[str, Any] = {
            "current_dim": current_dim,
            "dim_histogram": dims,
            "mismatched": mismatched_bytes,
            "re_embedded": 0,
            "kbs": sorted(await self._candidate_kbs(scope)) if kb is None else [kb],
        }
        if mismatched_bytes == 0:
            return report
        chunks: list[StoredChunk] = []
        for name in report["kbs"]:
            for chunk in await _to_thread(self.store.all_chunks, name, scope=scope):
                emb = chunk.embedding
                if emb is not None and int(emb.shape[0]) != current_dim:
                    chunks.append(chunk)
        if hasattr(self.store, "recreate_collection_for_dim"):
            # Qdrant 类存储：集合维度固定且**全库共享一个集合**——recreate 删的是
            # 整个集合，物理上影响所有 KB（全库核对二 高-7：原实现只回填选中 KB 的
            # 失配块，未选中 KB 的向量连同选中 KB 的已匹配块一起被静默清空，检索
            # 只剩 BM25 腿）。因此重建分支不受 kb 过滤限制：取全部块（必须在
            # recreate 之前——重建后旧点已不可读），凡维度不匹配当前模型的块一律
            # 重嵌，否则旧维度向量写入新集合直接失败。
            all_chunks: list[StoredChunk] = []
            for name in await self._candidate_kbs(scope):
                all_chunks.extend(await _to_thread(self.store.all_chunks, name, scope=scope))
            to_embed = [c for c in all_chunks if c.embedding is None or int(c.embedding.shape[0]) != current_dim]
            # recreate 删/建集合在远程模式是阻塞 HTTP（QdrantClient timeout=10s）——
            # 原实现直跑在事件循环上，重嵌入期间阻塞整个服务（全库核对四 低-25）
            await _to_thread(self.store.recreate_collection_for_dim, current_dim)
            for start in range(0, len(to_embed), batch_size):
                batch = to_embed[start : start + batch_size]
                vectors = await self.embedder.embed([chunk.text for chunk in batch])
                for chunk, vector in zip(batch, vectors, strict=False):
                    chunk.embedding = vector
                report["re_embedded"] += len(batch)
            await _to_thread(self.store.add_chunks, all_chunks)
            report["scope"] = "all-kbs (shared collection)"
            if self.metrics is not None:
                self.metrics.incr("kb_reembed_total", {"dim": current_dim}, report["re_embedded"])
            return report
        for start in range(0, len(chunks), batch_size):
            batch = chunks[start : start + batch_size]
            vectors = await self.embedder.embed([chunk.text for chunk in batch])
            for chunk, vector in zip(batch, vectors, strict=False):
                await _to_thread(self.store.update_embedding, chunk.id, vector, scope=scope)
            report["re_embedded"] += len(batch)
        if self.metrics is not None:
            self.metrics.incr("kb_reembed_total", {"dim": current_dim}, report["re_embedded"])
        return report

    async def aclose(self) -> None:
        """释放向量库连接（全库核对五 低-14）：AppServices.aclose 此前
        getattr(knowledge, "aclose") 拿到 None——SQLite 句柄拖到进程退出才回收。"""
        close = getattr(self.store, "close", None)
        if callable(close):
            await _to_thread(close)

    async def list_documents(self, kb: str | None = None, *, principal: Principal | None = None) -> list[Document]:
        """文档元数据按发起者作用域过滤（非 admin 只见本租户）。"""
        scope = kb_scope(principal)
        if kb is not None:
            self._validate_kb(kb)
            if scope.kbs and kb not in scope.kbs:
                raise PermissionDeniedError(f"knowledge base '{kb}' is not bound to this principal's scope")
        return await _to_thread(self.store.list_documents, kb, scope=scope)

    async def stats(self, kb: str | None = None, *, principal: Principal | None = None) -> dict[str, Any]:
        scope = kb_scope(principal)
        return await _to_thread(self.store.stats, kb, scope=scope)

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


def build_knowledge(
    settings: Any,
    embedder: Any,
    llm: Callable[..., Any] | None = None,
    metrics: Any | None = None,
    rewriter: Any | None = None,
) -> KnowledgeService:
    """Assemble the service from Settings (SQLite store under data_dir).

    ``metrics``：装配方传入的 Metrics——检索延迟/检索计数指标此前在生产装配下
    永不产生（全库核对一 低-4：KnowledgeService 构造时拿不到 metrics）。
    ``rewriter``：查询改写器（server/state.py 按 RewriteSettings 开关 + 非离线装配）。
    retrieval 参数经 getattr 鸭子读取（AGENTS 约定）：自造 Settings 缺 retrieval
    字段时回落历史硬编码值。
    """
    store = build_vector_store(settings)
    rerank_cfg = settings.rerank
    reranker = None
    if rerank_cfg.enabled:
        provider = getattr(rerank_cfg, "provider", "llm")
        if provider == "cross_encoder":
            from .retriever import CrossEncoderReranker, cross_encoder_available

            if not cross_encoder_available():
                from ..errors import RerankError

                raise RerankError(
                    "MYAGENT_RERANK__PROVIDER=cross_encoder 需要 sentence-transformers（当前未安装）。"
                    '请先 pip install -e ".[rerank]"（CPU 部署建议先装 CPU 版 torch），'
                    "或改回 MYAGENT_RERANK__PROVIDER=llm。"
                )
            cache_dir = getattr(rerank_cfg, "cache_dir", None)
            reranker = CrossEncoderReranker(
                getattr(rerank_cfg, "model", "BAAI/bge-reranker-base"),
                max_candidates=getattr(rerank_cfg, "max_candidates", 20),
                max_length=getattr(rerank_cfg, "max_length", 512),
                batch_size=getattr(rerank_cfg, "batch_size", 16),
                cache_dir=str(cache_dir) if cache_dir else str(Path(settings.data_dir) / "models" / "reranker"),
                metrics=metrics,
            )
        elif llm is not None:
            reranker = LLMReranker(llm, max_candidates=getattr(rerank_cfg, "max_candidates", 20))
    retrieval = getattr(settings, "retrieval", None)
    retrieval_kwargs = (
        {
            "fusion": retrieval.fusion,
            "rrf_k": retrieval.rrf_k,
            "vector_weight": retrieval.vector_weight,
            "lexical_weight": retrieval.lexical_weight,
            "candidate_k": retrieval.candidate_k,
            "bm25_k1": retrieval.bm25_k1,
            "bm25_b": retrieval.bm25_b,
            "router": getattr(retrieval, "router", "off"),
            "min_score": getattr(retrieval, "min_score", 0.0),
        }
        if retrieval is not None
        else {}
    )
    # KB 级 ACL（面试点 #8）：acl_enabled 时装配 sidecar 存储（双向量后端共用），
    # 关闭时 None——知识库维持租户共享语义（零配置行为不变）。
    acl = None
    acl_enabled = bool(getattr(retrieval, "acl_enabled", False)) if retrieval is not None else False
    if acl_enabled:
        from .kb_acl import KbAclStore

        acl = KbAclStore(Path(settings.data_dir) / "kb_acls.db")
    return KnowledgeService(
        store,
        embedder,
        reranker=reranker,
        metrics=metrics,
        ocr=ocr_settings(settings),
        rerank_top_n=getattr(rerank_cfg, "top_n", None),
        rewriter=rewriter,
        acl=acl,
        **retrieval_kwargs,
    )


__all__ = ["KnowledgeService", "SearchOutcome", "build_knowledge"]
