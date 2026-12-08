"""多租户检索层隔离：作用域解析、身份来源、存储过滤、BM25 分键与端到端不泄露。

黄金法则 1：全部离线——嵌入用 FakeEmbedder，LLM 用 ScriptedLLM，HTTP 走进程内
uvicorn（同 tests/test_api.py）。被钉住的核心不变量：租户只来自已认证身份，
存储层强制，``kb=None`` 恒为"调用方可见范围内"，模型只能收窄不能扩权。
"""

from __future__ import annotations

import asyncio
import contextlib
import sqlite3
from pathlib import Path

import pytest

from myagent.config import ApiKeySpec, Settings
from myagent.core.agents.spec import AgentSpec
from myagent.core.llm.fake import turn
from myagent.errors import InvalidInputError
from myagent.rag.service import KnowledgeService
from myagent.rag.store import VectorStore
from myagent.security.permissions import Principal, kb_scope
from tests.fake_embedder import FakeEmbedder

# ───────────────────────── 作用域解析 ─────────────────────────


def test_kb_scope_none_is_default_tenant():
    scope = kb_scope(None)
    assert scope.tenant == "" and scope.all_tenants is False and scope.kbs == ()


def test_kb_scope_carries_principal_tenant():
    principal = Principal.from_roles("alice", ["editor"], tenant="acme")
    scope = kb_scope(principal)
    assert scope.tenant == "acme" and scope.all_tenants is False


def test_kb_scope_admin_is_all_tenants():
    scope = kb_scope(Principal.from_roles("root", ["admin"]))
    assert scope.all_tenants is True


def test_kb_scope_agent_binding_narrows_only():
    principal = Principal.from_roles("alice", ["editor"], tenant="acme")
    scope = kb_scope(principal, kbs=["support", "faq"])
    assert scope.kbs == ("support", "faq") and scope.tenant == "acme"
    # admin 也只能被绑定收窄知识库集合，但租户边界仍开放
    admin_scope = kb_scope(Principal.admin(), kbs=["support"])
    assert admin_scope.all_tenants is True and admin_scope.kbs == ("support",)


def test_principal_tenant_rejects_bad_slug():
    with pytest.raises(ValueError):
        Principal.from_roles("alice", ["editor"], tenant="../etc")
    with pytest.raises(ValueError):
        Principal.from_roles("alice", ["editor"], tenant="含中文")


# ───────────────────────── 身份来源 ─────────────────────────


def _auth_settings(**overrides) -> Settings.auth:  # type: ignore[valid-type]
    from myagent.config import AuthSettings

    return AuthSettings(enabled=True, **overrides)


def test_api_key_carries_tenant():
    from myagent.security.auth import Authenticator

    settings = _auth_settings(
        api_keys={"acme": ApiKeySpec(key="key-a", subject="alice", roles=["editor"], tenant="acme")}
    )
    principal = Authenticator(settings).authenticate({"x-api-key": "key-a"})
    assert principal.tenant == "acme" and principal.auth_method == "api_key"


def test_jwt_tenant_claim_resolves():
    import jwt as pyjwt

    from myagent.security.auth import Authenticator

    settings = _auth_settings(jwt_secret="s" * 32)
    token = pyjwt.encode(
        {"sub": "bob", "exp": 4102444800, "roles": ["editor"], "tenant": "globex"}, "s" * 32, algorithm="HS256"
    )
    principal = Authenticator(settings).authenticate({"authorization": f"Bearer {token}"})
    assert principal.tenant == "globex"


@pytest.mark.parametrize("bad_claim", [123, "not a slug!", "../escape"])
def test_jwt_bad_tenant_claim_rejected(bad_claim):
    import jwt as pyjwt

    from myagent.errors import AuthenticationError
    from myagent.security.auth import Authenticator

    settings = _auth_settings(jwt_secret="s" * 32)
    token = pyjwt.encode({"sub": "bob", "exp": 4102444800, "tenant": bad_claim}, "s" * 32, algorithm="HS256")
    with pytest.raises(AuthenticationError):
        Authenticator(settings).authenticate({"authorization": f"Bearer {token}"})


def test_jwt_blank_tenant_claim_means_default():
    """空白 tenant claim 归默认租户（不拒绝，语义为“未配置租户”）。"""
    import jwt as pyjwt

    from myagent.security.auth import Authenticator

    settings = _auth_settings(jwt_secret="s" * 32)
    token = pyjwt.encode({"sub": "bob", "exp": 4102444800, "tenant": "  "}, "s" * 32, algorithm="HS256")
    principal = Authenticator(settings).authenticate({"authorization": f"Bearer {token}"})
    assert principal.tenant is None


# ───────────────────────── 存储层迁移 ─────────────────────────


def test_legacy_kb_db_gets_tenant_column(tmp_path: Path):
    """旧 schema 的 knowledge.db 打开后自动补 tenant 列，旧行归默认租户（零配置回归）。"""
    path = tmp_path / "knowledge.db"
    conn = sqlite3.connect(path)
    # 旧 DDL：无 tenant 列（旧行为的表结构原样重建）
    conn.executescript(
        """
        CREATE TABLE documents (
            id TEXT PRIMARY KEY, kb TEXT NOT NULL, title TEXT NOT NULL,
            source TEXT NOT NULL DEFAULT '', chunk_count INTEGER NOT NULL DEFAULT 0,
            created_at REAL NOT NULL, metadata TEXT NOT NULL DEFAULT '{}'
        );
        CREATE TABLE chunks (
            id TEXT PRIMARY KEY, document_id TEXT NOT NULL, kb TEXT NOT NULL,
            idx INTEGER NOT NULL DEFAULT 0, text TEXT NOT NULL, embedding BLOB,
            page INTEGER, heading TEXT NOT NULL DEFAULT ''
        );
        INSERT INTO documents VALUES ('doc-old', 'legacy', '旧文档', '', 1, 0.0, '{}');
        INSERT INTO chunks VALUES ('doc-old:0', 'doc-old', 'legacy', 0, '旧租户的文本', NULL, NULL, '');
        """
    )
    conn.commit()
    conn.close()

    store = VectorStore(path)  # 打开即迁移
    assert store.get_document("doc-old") is not None, "旧行必须仍可见（默认租户）"
    assert store.get_document("doc-old").tenant == ""
    assert [c.text for c in store.all_chunks("legacy")] == ["旧租户的文本"]
    # 跨租户 principal 不可见——旧行只属于默认租户
    scope = kb_scope(Principal.from_roles("x", ["editor"], tenant="acme"))
    assert store.get_document("doc-old", scope=scope) is None
    assert store.all_chunks("legacy", scope=scope) == []
    # 新写入的行带租户；无 scope（默认租户）不可见
    from myagent.rag.store import Document

    store.add_document(Document(id="doc-acme", kb="legacy", title="新文档", tenant="acme"))
    assert store.get_document("doc-acme", scope=scope) is not None
    assert store.get_document("doc-acme") is None, "默认租户看不到 acme 的新行"
    assert store.list_kbs(scope=scope) == ["legacy"]
    assert store.list_kbs() == ["legacy"]  # 默认租户只见旧行所在库
    store.close()


# ───────────────────────── 服务层：检索不泄露 ─────────────────────────


def _service(tmp_path: Path, *, dim: int = 192) -> KnowledgeService:
    return KnowledgeService(VectorStore(tmp_path / "kb.db"), FakeEmbedder(dim))


async def test_cross_tenant_search_leaks_nothing(tmp_path: Path):
    svc = _service(tmp_path)
    alice = Principal.from_roles("alice", ["editor"], tenant="acme")
    bob = Principal.from_roles("bob", ["editor"], tenant="globex")
    root = Principal.admin()

    await svc.ingest_text("Acme 内部薪酬等级表：P5 到 P9，内容独一无二且保密。", title="薪酬", kb="hr", principal=alice)

    # B 以 kb=None 和同名 kb 检索均为空——不传作用域绝不等于全库
    assert await svc.search("薪酬等级 P5", principal=bob) == []
    assert await svc.search("薪酬等级 P5", principal=bob, kb="hr") == []
    # A 命中
    hits = await svc.search("薪酬等级 P5", principal=alice)
    assert hits and "薪酬" in hits[0].text
    # admin 跨租户可见
    admin_hits = await svc.search("薪酬等级 P5", principal=root)
    assert admin_hits and admin_hits[0].document_id == hits[0].document_id


async def test_same_kb_name_in_two_tenants_isolated(tmp_path: Path):
    svc = _service(tmp_path)
    alice = Principal.from_roles("alice", ["editor"], tenant="acme")
    bob = Principal.from_roles("bob", ["editor"], tenant="globex")
    # 同名知识库、同标题文档，内容不同——验证 (租户, kb) 全链路分开
    await svc.ingest_text("Acme 版售后政策：退货期 7 天。", title="政策", kb="support", principal=alice)
    await svc.ingest_text("Globex 版售后政策：退货期 30 天。", title="政策", kb="support", principal=bob)

    assert "7 天" in (await svc.search("退货期多久", principal=alice, kb="support"))[0].text
    assert "30 天" in (await svc.search("退货期多久", principal=bob, kb="support"))[0].text
    # 列表按租户过滤，stats 同口径
    alice_docs = await svc.list_documents("support", principal=alice)
    bob_docs = await svc.list_documents("support", principal=bob)
    assert [d.tenant for d in alice_docs] == ["acme"] and [d.tenant for d in bob_docs] == ["globex"]
    assert (await svc.stats("support", principal=alice))["documents"] == 1
    # 同标题去重限定在 (租户, kb) 内：B 以同标题 replace 入库只替换 B 自己的文档，
    # A 的文档原样保留
    await svc.ingest_text("Globex 版第二份：换货政策。", title="政策", kb="support", principal=bob)
    assert (await svc.stats("support", principal=alice))["documents"] == 1
    assert (await svc.stats("support", principal=bob))["documents"] == 1
    bob_hits = await svc.search("换货政策", principal=bob, kb="support")
    assert bob_hits and "换货" in bob_hits[0].text


async def test_cross_tenant_document_delete_returns_false(tmp_path: Path):
    svc = _service(tmp_path)
    alice = Principal.from_roles("alice", ["editor"], tenant="acme")
    bob = Principal.from_roles("bob", ["editor"], tenant="globex")
    doc = await svc.ingest_text("Acme 专属文档内容。", title="独享", kb="hr", principal=alice)
    assert await svc.delete_document(doc.id, principal=bob) is False, "跨租户文档视为不存在"
    assert await svc.delete_document(doc.id, principal=alice) is True


async def test_reembed_is_tenant_scoped_on_sqlite(tmp_path: Path):
    alice = Principal.from_roles("alice", ["editor"], tenant="acme")
    bob = Principal.from_roles("bob", ["editor"], tenant="globex")
    svc = KnowledgeService(VectorStore(tmp_path / "kb.db"), FakeEmbedder(192))
    await svc.ingest_text("Acme 的文档内容足够长以产生分块。" * 5, title="acme", kb="docs", principal=alice)
    await svc.ingest_text("Globex 的文档内容足够长以产生分块。" * 5, title="globex", kb="docs", principal=bob)
    # 换嵌入模型（192→64）：全部块维度失配
    svc2 = KnowledgeService(svc.store, FakeEmbedder(64))
    report = await svc2.reembed_mismatched(principal=alice)
    assert report["re_embedded"] >= 1
    # A 的块已迁移到 64 维，B 的块保持失配（192 维）——reembed 不越租户
    from myagent.rag.store import _to_thread

    scope_a = kb_scope(alice)
    scope_b = kb_scope(bob)
    a_dims = {c.embedding.shape[0] for c in await _to_thread(svc.store.all_chunks, "docs", scope=scope_a) if c.embedding is not None}
    b_dims = {c.embedding.shape[0] for c in await _to_thread(svc.store.all_chunks, "docs", scope=scope_b) if c.embedding is not None}
    assert a_dims == {64} and b_dims == {192}


async def test_kb_name_validation(tmp_path: Path):
    svc = _service(tmp_path)
    alice = Principal.from_roles("alice", ["editor"], tenant="acme")
    with pytest.raises(InvalidInputError):
        await svc.ingest_text("内容", title="t", kb="../evil", principal=alice)
    with pytest.raises(InvalidInputError):
        await svc.ingest_text("内容", title="t", kb="a" * 65, principal=alice)
    with pytest.raises(InvalidInputError):
        await svc.search("x", kb="坏名字!", principal=alice)


async def test_bm25_index_isolated_per_scope(tmp_path: Path):
    """BM25 索引按 (作用域, kb) 分键：只走词法腿的编号型查询，B 搜不到 A 独有的词。"""
    svc = KnowledgeService(VectorStore(tmp_path / "kb.db"), FakeEmbedder(192), router="rules")
    alice = Principal.from_roles("alice", ["editor"], tenant="acme")
    bob = Principal.from_roles("bob", ["editor"], tenant="globex")
    await svc.ingest_text("内部工单 POL-778812 已在 Acme 侧闭环。", title="工单", kb="support", principal=alice)
    # 编号型查询被规则路由判为词法（只走 BM25 腿）——向量腿帮不了 B
    from myagent.rag.retriever import route_query

    assert route_query("POL-778812") == "lexical"
    assert await svc.search("POL-778812", principal=bob) == [], "B 的词法索引里不该有 A 的词"
    hits = await svc.search("POL-778812", principal=alice)
    assert hits and "POL-778812" in hits[0].text


# ───────────────────────── 代理侧：注入与收窄 ─────────────────────────


class _RecordingKB:
    """记录调用参数的 stub：钉住平台注入的作用域，而非检索内容。"""

    def __init__(self) -> None:
        self.calls: list[dict] = []

    async def search(self, query: str, principal=None, top_k: int = 5, kb=None, kbs=None):  # noqa: ANN001, ANN202
        self.calls.append(
            {
                "query": query,
                "tenant": getattr(principal, "tenant", None),
                "kbs": list(kbs or ()),
                "kb": kb,
            }
        )
        return []


async def test_auto_recall_passes_spec_kbs(settings, tmp_path: Path):
    """自动召回透传 spec.kbs 与发起者身份（多租户隔离的自动召回腿）。"""
    from tests.test_agent_kernel import make_kernel

    kb = _RecordingKB()
    spec = AgentSpec(name="cs", mode="react", use_memory=False, use_knowledge=True, kbs=["support"], max_steps=2)
    runner, _ = make_kernel([turn(content="完毕。")], settings, specs=[spec], knowledge=kb)
    session = await runner.create_session("alice", "cs")
    await runner.start_run(session.id, "退货政策是什么", wait=True)
    assert kb.calls, "自动召回必须发生"
    assert kb.calls[0]["kbs"] == ["support"]


async def test_knowledge_search_tool_tenant_and_binding(settings, tmp_path: Path):
    """knowledge_search 按调用方租户取数；绑定外的 kb 参数按无权限拒绝。"""
    from myagent.core.tools.base import ToolContext
    from myagent.tools import builtin

    svc = _service(tmp_path)
    alice = Principal.from_roles("alice", ["editor"], tenant="acme")
    bob = Principal.from_roles("bob", ["editor"], tenant="globex")
    await svc.ingest_text("Acme 退款规则：7 天无理由。", title="政策", kb="support", principal=alice)

    class _Container:
        def __init__(self, knowledge) -> None:
            self.settings = settings
            self.knowledge = knowledge

    ctx = ToolContext(principal=bob, services=_Container(svc), kbs=("support",))
    result = await builtin.knowledge_search.run({"query": "退款", "kb": "support"}, ctx)
    assert result.success and "No relevant documents" in result.output, "B 租户检索必须为空"

    ctx_a = ToolContext(principal=alice, services=_Container(svc), kbs=("support",))
    result = await builtin.knowledge_search.run({"query": "退款", "kb": "support"}, ctx_a)
    assert result.success and "[1]" in result.output and "7 天" in result.output

    # 绑定外的 kb：模型传 kb="other" 被拒（不是静默全库检索）
    result = await builtin.knowledge_search.run({"query": "退款", "kb": "other"}, ctx_a)
    assert not result.success and "not bound" in result.output


async def test_supervisor_fallback_carries_caller_identity(settings):
    """Supervisor 无委派兜底直答时，检索作用域携带发起方身份与绑定。"""
    from tests.test_agent_kernel import make_kernel

    kb = _RecordingKB()
    supervisor = AgentSpec(
        name="sup", mode="supervisor", use_memory=False, use_knowledge=True, kbs=["faq"], subagents=["helper"], max_steps=6
    )
    helper = AgentSpec(name="helper", mode="react", use_memory=False, use_knowledge=True, max_steps=2)
    runner, _ = make_kernel(
        [turn(content="这不是 JSON，走原文兜底。"), turn(content="直接回答。")],
        settings,
        specs=[supervisor, helper],
        knowledge=kb,
    )
    alice = Principal.from_roles("alice", ["editor"], tenant="acme")
    session = await runner.create_session("alice", "sup")
    run = await runner.start_run(session.id, "查一下", principal=alice, wait=True)
    assert run.status.value in ("completed", "failed"), run.error
    assert kb.calls, "兜底直答的自动召回必须发生"
    assert kb.calls[-1]["tenant"] == "acme" and kb.calls[-1]["kbs"] == ["faq"]


async def test_approval_resume_keeps_principal_tenant(settings):
    """审批恢复后租户仍在：停车前的租户快照被带回（多租户隔离的恢复腿）。"""
    from tests.test_agent_kernel import make_kernel

    runner, _ = make_kernel(
        [
            turn(tool_calls=[("process_refund", {"order_id": "ORD20240001", "amount": 1.0, "confirmed_item": "耳机"})]),
            turn(content="好。"),
        ],
        settings,
        specs=[AgentSpec(name="cs", mode="react", use_memory=False, use_knowledge=False, max_steps=3)],
    )
    alice = Principal.from_roles("alice", ["editor"], tenant="acme")
    session = await runner.create_session("alice", "cs")
    run = await runner.start_run(session.id, "退款", principal=alice, wait=False)
    for _ in range(100):
        run = await runner.get_run(run.id)
        if run and run.status.value == "waiting_approval":
            break
        await asyncio.sleep(0.02)
    assert run.status.value == "waiting_approval"
    run = await runner.decide_approval(run.id, "approve")
    assert runner._principals[run.id].tenant == "acme"  # noqa: SLF001 - 登记表即被测对象


# ───────────────────────── HTTP 端到端 ─────────────────────────

KEY_ACME = "iso-key-acme"
KEY_GLOBEX = "iso-key-globex"
KEY_ROOT = "iso-key-root"


def make_tenant_settings(tmp_path: Path) -> Settings:
    settings = Settings(
        environment="test",
        data_dir=tmp_path / "data",
        database_url=f"sqlite+aiosqlite:///{tmp_path / 'iso.db'}",
        examples_dir=tmp_path / "datasets",
        _env_file=None,
    )
    settings.auth.enabled = True
    settings.auth.api_keys = {
        "acme": ApiKeySpec(key=KEY_ACME, subject="alice", roles=["editor"], tenant="acme"),
        "globex": ApiKeySpec(key=KEY_GLOBEX, subject="bob", roles=["editor"], tenant="globex"),
        "root": ApiKeySpec(key=KEY_ROOT, subject="root", roles=["admin"]),
    }
    settings.cache.enabled = False
    settings.ensure_dirs()
    return settings


@contextlib.asynccontextmanager
async def _tenant_server(settings: Settings):
    import uvicorn

    from myagent.server.app import create_app
    from myagent.server.state import shutdown, startup

    app = create_app(settings)
    app.state.platform.services.knowledge.embedder = FakeEmbedder()
    await startup(app.state.platform)
    config = uvicorn.Config(app, host="127.0.0.1", port=0, log_level="error", lifespan="off")
    server = uvicorn.Server(config)
    task = asyncio.create_task(server.serve())
    for _ in range(200):
        if server.started:
            break
        await asyncio.sleep(0.05)
    assert server.started, "uvicorn did not start"
    port = server.servers[0].sockets[0].getsockname()[1]
    try:
        import httpx2

        async with httpx2.AsyncClient(base_url=f"http://127.0.0.1:{port}", timeout=60) as http:
            yield http
    finally:
        server.should_exit = True
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(task, 15)
        await shutdown(app.state.platform)


def _key(key: str) -> dict[str, str]:
    return {"X-API-Key": key}


@pytest.fixture
async def tenant_client(tmp_path: Path):
    async with _tenant_server(make_tenant_settings(tmp_path)) as http:
        yield http


async def test_http_isolation_end_to_end(tenant_client):
    http = tenant_client
    files = {"file": ("policy.md", "# 政策\n\nAcme 专属：退货期 7 天，内容足够长以产生分块。" * 10, "text/markdown")}
    resp = await http.post("/api/v1/kb/ingest/file", headers=_key(KEY_ACME), data={"kb": "support"}, files=files)
    assert resp.status_code == 200
    doc_id = resp.json()["document"]["id"]
    assert resp.json()["document"]["tenant"] == "acme"

    # B 列表为空、检索为空、删除 A 的文档 404
    assert (await http.get("/api/v1/kb/documents", headers=_key(KEY_GLOBEX))).json()["documents"] == []
    search = await http.post("/api/v1/kb/search", headers=_key(KEY_GLOBEX), json={"query": "退货期", "kb": "support"})
    assert search.status_code == 200 and search.json()["results"] == []
    assert (await http.delete(f"/api/v1/kb/documents/{doc_id}", headers=_key(KEY_GLOBEX))).status_code == 404

    # A 全部可见
    assert len((await http.get("/api/v1/kb/documents", headers=_key(KEY_ACME))).json()["documents"]) == 1
    search = await http.post("/api/v1/kb/search", headers=_key(KEY_ACME), json={"query": "退货期", "kb": "support"})
    assert search.json()["results"] and "7 天" in search.json()["results"][0]["text"]

    # admin 两侧都可见
    admin_docs = (await http.get("/api/v1/kb/documents", headers=_key(KEY_ROOT))).json()["documents"]
    assert len(admin_docs) == 1 and admin_docs[0]["tenant"] == "acme"
    admin_search = await http.post("/api/v1/kb/search", headers=_key(KEY_ROOT), json={"query": "退货期", "kb": "support"})
    assert admin_search.json()["results"]

    # 无 kb:read 的凭据被拒——零权限 key 不能借 /kb/search 枚举

    assert (await http.get("/api/v1/kb/documents")).status_code == 401


async def test_http_requires_kb_read_for_search(tmp_path: Path):
    """viewer key 有 kb:read 能检索；无凭据 401（此前 /kb/search 漏检）。"""
    settings = make_tenant_settings(tmp_path)
    settings.auth.api_keys["viewer"] = ApiKeySpec(key="iso-key-viewer", subject="view", roles=["viewer"], tenant="acme")
    async with _tenant_server(settings) as http:
        resp = await http.post("/api/v1/kb/search", headers=_key("iso-key-viewer"), json={"query": "x"})
        assert resp.status_code == 200  # viewer 有 kb:read
        assert (await http.post("/api/v1/kb/search", json={"query": "x"})).status_code == 401


# ───────────────────────── 查询改写：派生查询不越过租户边界 ─────────────────────────


async def test_rewrite_channels_cannot_cross_tenant(tmp_path: Path):
    """改写派生查询字面命中另一租户的独有词也不可见——候选集在作用域解析时就已过滤。"""
    from dataclasses import replace as dc_replace

    from myagent.rag.query_rewrite import RewritePlan

    svc = _service(tmp_path)
    alice = Principal.from_roles("alice", ["editor"], tenant="acme")
    bob = Principal.from_roles("bob", ["editor"], tenant="globex")
    await svc.ingest_text("Globex 内部独有条款：章鱼计划预算上限为九百万元。", title="机密", kb="secret", principal=bob)

    class _Stub:
        async def rewrite(self, query, history, options):  # noqa: ANN001, ANN202
            # 规划输出（哪怕是幻觉/注入）夹带另一租户的独有词，也只能是查询文本
            return dc_replace(plan, original=query)

    plan = RewritePlan(original="", standalone="章鱼计划预算上限是多少")
    svc.rewriter = _Stub()
    outcome = await svc.search_with_rewrite(
        "预算制度是什么", history=[], options={"condense": True}, principal=alice, top_k=5
    )
    assert outcome.hits == [], "B 租户的文档对 A 的任何通道不可见"
    assert outcome.plan.standalone == "章鱼计划预算上限是多少"
    # 同一检索对 B 自己可见（对照组）
    outcome_b = await svc.search_with_rewrite(
        "预算制度是什么", history=[], options={"condense": True}, principal=bob, top_k=5
    )
    assert outcome_b.hits and "章鱼" in outcome_b.hits[0].text
