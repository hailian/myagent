"""证据台账（EvidencePool）：召回块与工具来源共用一套编号，引用随消息持久化。

提交 1 回归：此前三套来源各自从 [1] 编号（召回块 / knowledge_search / web_search）、
工具路径引用是死数据（run_tools 不读 ToolResult.metadata）、持久化消息不带 citations、
PlanExecute 主回答恒无引用、Supervisor 聚合后多份 index=1 并存、审批停车后引用丢失。
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

from myagent.core.agents.spec import AgentSpec
from myagent.core.events import EventType
from myagent.core.llm.fake import turn
from myagent.core.provenance import EvidencePool
from myagent.core.runtime.runner import RunStatus
from myagent.core.tools.base import ToolContext
from myagent.core.types import Citation
from myagent.security.permissions import Principal
from myagent.tools import builtin
from tests.test_agent_kernel import make_kernel

_KB_TOOL = (builtin.knowledge_search,)

# ───────────────────────── EvidencePool 单元 ─────────────────────────


def _hit(document_id: str = "d1", chunk_id: str = "c1", title: str = "退货政策", score: float = 0.9) -> SimpleNamespace:
    hit = SimpleNamespace(
        document_id=document_id,
        title=title,
        source="policy.pdf",
        page=2,
        chunk_id=chunk_id,
        score=score,
        content="自签收之日起 7 天内可无理由退货。",
    )
    hit.to_dict = lambda: {"chunk_id": chunk_id}  # knowledge_search 的 data 字段调用（同 test_tools 桩）
    return hit


def test_pool_same_chunk_reuses_index_and_new_chunk_increments():
    pool = EvidencePool()
    first = pool.register([_hit()], kind="kb")
    assert first[0].index == 1
    again = pool.register([_hit()], kind="kb")  # 同一 chunk 再次检索命中
    assert again[0].index == 1
    second = pool.register([_hit(document_id="d2", chunk_id="c2", title="保修政策")], kind="kb")
    assert second[0].index == 2
    assert [c["index"] for c in pool.citations()] == [1, 2]


def test_pool_web_hits_dedup_by_url_and_fill_fields():
    pool = EvidencePool()
    hits = [
        SimpleNamespace(title="官方公告", url="https://example.com/a", snippet="全文如下", score=0.8),
        SimpleNamespace(title="官方公告", url="https://example.com/a", snippet="全文如下", score=0.8),
    ]
    sources = pool.register(hits, kind="web")
    assert [s.index for s in sources] == [1]
    citation = pool.citations()[0]
    assert citation["kind"] == "web" and citation["source"] == "https://example.com/a"
    assert citation["document_id"] == "" and citation["page"] is None


def test_pool_adopt_restores_indexes_and_continues_numbering():
    pool = EvidencePool()
    pool.register([_hit()], kind="kb")
    saved = pool.citations()
    restored = EvidencePool()
    restored.adopt(saved)
    assert [c["index"] for c in restored.citations()] == [1]
    nxt = restored.register([_hit(document_id="d2", chunk_id="c2")], kind="kb")
    assert nxt[0].index == 2  # 恢复后编号顺延，不与停车前冲突


def test_pool_add_support_and_evidence_texts():
    pool = EvidencePool()
    pool.register([_hit()], kind="kb")
    pool.add_support("get_order", "订单 ORD1 已发货")
    texts = pool.evidence_texts()
    assert any("已发货" in t for t in texts) and any("无理由退货" in t for t in texts)


def test_citation_model_roundtrips_new_and_old_dicts():
    pool = EvidencePool()
    pool.register([_hit()], kind="kb")
    rich = Citation.model_validate(pool.citations()[0])
    assert rich.kind == "kb" and rich.cited is False
    legacy = Citation.model_validate({"index": 1, "title": "旧数据"})  # 旧格式（缓存/持久化行）仍可读
    assert legacy.document_id == "" and legacy.cited is False


async def test_web_search_registers_hits_into_shared_pool():
    """web_search 命中进入台账（kind=web），编号与既有 KB 来源接续（旧码自起 [1] 且无引用）。"""
    from myagent.tools import builtin

    class _Backend:
        async def search(self, query: str, max_results: int = 5):
            return [builtin.SearchHit(title="官方公告", url="https://example.com/a", snippet="公告全文")]

    pool = EvidencePool()
    pool.register([_hit()], kind="kb")  # 已有 KB 来源占 1 号
    ctx = ToolContext(principal=Principal.admin(), evidence=pool)
    result = await builtin.web_search_tool(_Backend()).run({"query": "退货政策"}, ctx)
    assert result.success
    assert "[2]" in result.output, f"编号必须接续台账而非从 1 重起：{result.output}"
    citation = pool.citations()[-1]
    assert citation["index"] == 2 and citation["kind"] == "web" and citation["source"] == "https://example.com/a"
    assert result.metadata.get("citations"), "工具结果必须携带台账引用"


# ───────────────────────── 内核接线 ─────────────────────────


class _KB:
    """知识库桩：每次 search 返回预置 chunk。"""

    def __init__(self, *chunks: SimpleNamespace) -> None:
        self.chunks = list(chunks)

    async def search(self, query: str, principal=None, top_k: int = 5, kb=None, kbs=None):  # noqa: ANN001, ANN202
        return list(self.chunks)


async def test_kb_qa_auto_recall_and_tool_share_one_numbering(settings):
    """use_knowledge 召回块与 knowledge_search 工具命中同一 chunk 时编号一致（旧码：两套都从 [1] 起）。"""
    kb = _KB(_hit())
    spec = AgentSpec(
        name="kb_qa",
        mode="react",
        system_prompt="知识库问答",
        use_memory=False,
        use_knowledge=True,
        tools=["knowledge_search"],
        max_steps=4,
    )
    runner, llm = make_kernel(
        [
            turn(tool_calls=[("knowledge_search", {"query": "退货政策"})]),
            turn(content="根据 [1]，签收后 7 天内可无理由退货。"),
        ],
        settings,
        specs=[spec],
        knowledge=kb,
        extra_tools=_KB_TOOL,
    )
    session = await runner.create_session("alice", "kb_qa")
    run = await runner.start_run(session.id, "退货政策是什么", wait=True)
    assert run.status is RunStatus.COMPLETED, run.error
    assert [c["index"] for c in run.citations] == [1], f"同一 chunk 必须复用编号 1：{run.citations}"

    # 工具引用不再是死数据：tool 消息与 TOOL_RESULT 事件携带 citations
    tool_msgs = [m for m in (await runner.get_session(session.id)).messages if m.role.value == "tool"]
    assert tool_msgs and tool_msgs[0].metadata.get("citations"), "tool 消息必须携带引用（旧码永不读取）"
    result_events = [e for e in run.events if e.type == EventType.TOOL_RESULT.value]
    assert result_events and result_events[0].data.get("citations")

    # 引用随最终消息持久化：刷新/重开会话后引用仍在（旧码 metadata.citations 恒为空）
    final = [m for m in (await runner.get_session(session.id)).messages if m.role.value == "assistant"][-1]
    assert final.metadata.get("citations"), "最终 assistant 消息必须携带 citations"
    assert final.metadata["citations"][0]["title"] == "退货政策"


async def test_tool_call_indexes_do_not_collide_across_calls(settings):
    """两次 knowledge_search 命中不同 chunk：编号顺延且不重复（旧码：两次都叫 [1]）。"""

    class _SequentialKB:
        """每次 search 弹出一个 chunk（模拟两次检索命中不同内容）。"""

        def __init__(self, *chunks: SimpleNamespace) -> None:
            self.chunks = list(chunks)

        async def search(self, query: str, principal=None, top_k: int = 5, kb=None, kbs=None):  # noqa: ANN001, ANN202
            return [self.chunks.pop(0)] if self.chunks else []

    kb = _SequentialKB(_hit(), _hit(document_id="d2", chunk_id="c2", title="保修政策"))
    spec = AgentSpec(
        name="kb_qa", mode="react", use_memory=False, use_knowledge=False, tools=["knowledge_search"], max_steps=5
    )
    runner, llm = make_kernel(
        [
            turn(tool_calls=[("knowledge_search", {"query": "退货"})]),
            turn(tool_calls=[("knowledge_search", {"query": "保修"})]),
            turn(content="退货见 [1]，保修见 [2]。"),
        ],
        settings,
        specs=[spec],
        knowledge=kb,
        extra_tools=_KB_TOOL,
    )
    session = await runner.create_session("alice", "kb_qa")
    run = await runner.start_run(session.id, "退货和保修政策", wait=True)
    assert run.status is RunStatus.COMPLETED, run.error
    assert [c["index"] for c in run.citations] == [1, 2]
    tool_msgs = [m for m in (await runner.get_session(session.id)).messages if m.role.value == "tool"]
    first_call_indexes = [c["index"] for c in tool_msgs[0].metadata["citations"]]
    second_call_indexes = [c["index"] for c in tool_msgs[1].metadata["citations"]]
    assert first_call_indexes == [1] and second_call_indexes == [2], "每次调用的输出编号必须接续而非重复从 1 起"


async def test_plan_execute_final_answer_carries_citations(settings):
    """PlanExecute 主回答带引用（旧码恒空列表）。"""
    plan = json.dumps({"steps": [{"id": 1, "title": "查退货政策", "detail": "knowledge_search"}]}, ensure_ascii=False)
    spec = AgentSpec(
        name="analyst",
        mode="plan_execute",
        use_memory=False,
        use_knowledge=False,
        tools=["knowledge_search"],
        max_steps=8,
    )
    runner, llm = make_kernel(
        [
            turn(content=plan),  # 规划
            turn(tool_calls=[("knowledge_search", {"query": "退货"})]),  # 步骤工具调用
            turn(content="步骤结果：7 天无理由退货。"),  # 步骤结果
            turn(content="最终结论：根据 [1]，退货期为 7 天。"),  # 综合
        ],
        settings,
        specs=[spec],
        knowledge=_KB(_hit()),
        extra_tools=_KB_TOOL,
    )
    session = await runner.create_session("alice", "analyst")
    run = await runner.start_run(session.id, "查一下退货政策", wait=True)
    assert run.status is RunStatus.COMPLETED, run.error
    assert run.citations, "PlanExecute 主回答必须携带引用（旧码恒空）"
    assert run.citations[0]["document_id"] == "d1"


async def test_supervisor_fanout_indexes_unique_after_merge(settings):
    """两个子代理各自召回 [1]：共享台账后聚合编号唯一（旧码多份 index=1 并存）。"""
    fanout = json.dumps(
        {"fanout": [{"agent": "kb1", "instruction": "查退货"}, {"agent": "kb2", "instruction": "查保修"}]},
        ensure_ascii=False,
    )
    supervisor = AgentSpec(name="sup", mode="supervisor", use_memory=False, subagents=["kb1", "kb2"], max_steps=8)
    kb1 = AgentSpec(name="kb1", mode="react", use_memory=False, use_knowledge=True, max_steps=3)
    kb2 = AgentSpec(name="kb2", mode="react", use_memory=False, use_knowledge=True, max_steps=3)

    class _SplitKB:
        """按查询内容分流：指令并入最后一条用户消息后，kb1 只含「退货」、kb2 只含「保修」。"""

        async def search(self, query: str, principal=None, top_k: int = 5, kb=None, kbs=None):  # noqa: ANN001, ANN202
            if "保修" in query:
                return [_hit(document_id="d2", chunk_id="c2", title="保修政策")]
            return [_hit()]

    runner, llm = make_kernel(
        [
            turn(content=fanout),  # 主管决策：fanout（终止性派发）
            turn(content="退货：7 天无理由。"),  # kb1 报告
            turn(content="保修：一年。"),  # kb2 报告
            turn(content="综合：退货 7 天 [1]，保修一年 [2]。"),  # 整合
        ],
        settings,
        specs=[supervisor, kb1, kb2],
        knowledge=_SplitKB(),
    )
    session = await runner.create_session("alice", "sup")
    run = await runner.start_run(session.id, "帮我查一下这两个问题", wait=True)
    assert run.status is RunStatus.COMPLETED, run.error
    indexes = [c["index"] for c in run.citations]
    assert len(indexes) == len(set(indexes)), f"聚合后编号必须唯一：{run.citations}"
    assert sorted(indexes) == [1, 2], f"两个子代理的来源应各占一个编号：{run.citations}"


async def test_parking_persists_citations_and_resume_adopts_pool(settings):
    """审批停车时 run.citations 落库；批准恢复后台账接回，编号不变。"""
    spec = AgentSpec(
        name="cs",
        mode="react",
        system_prompt="你是客服",
        use_memory=False,
        use_knowledge=True,
        tools=["process_refund"],
        max_steps=6,
    )
    runner, llm = make_kernel(
        [
            turn(tool_calls=[("process_refund", {"order_id": "ORD20240001", "amount": 99})]),
            turn(content="退款已完成，政策见 [1]。"),
        ],
        settings,
        specs=[spec],
        knowledge=_KB(_hit()),
    )
    session = await runner.create_session("alice", "cs")
    run = await runner.start_run(session.id, "给订单 ORD20240001 退款 99 元", wait=False)
    for _ in range(100):
        run = await runner.get_run(run.id)
        if run.status in (RunStatus.WAITING_APPROVAL, RunStatus.COMPLETED, RunStatus.FAILED):
            break
        await asyncio.sleep(0.02)
    assert run.status is RunStatus.WAITING_APPROVAL
    assert run.citations, "停车时必须持久化当时的证据台账（旧码 citations 恒空）"
    assert run.citations[0]["index"] == 1

    run = await runner.decide_approval(run.id, "approve")
    for _ in range(100):
        run = await runner.get_run(run.id)
        if run.status in (RunStatus.COMPLETED, RunStatus.FAILED):
            break
        await asyncio.sleep(0.02)
    assert run.status is RunStatus.COMPLETED, run.error
    assert [c["index"] for c in run.citations] == [1], "恢复后台账必须接回原编号"
    final = [m for m in (await runner.get_session(session.id)).messages if m.role.value == "assistant"][-1]
    assert final.metadata.get("citations"), "恢复路径的最终消息同样要携带引用"


# ───────────────────────── 正文引用解析（提交 2） ─────────────────────────

from myagent.core.provenance import find_markers, resolve_citations  # noqa: E402


def test_find_markers_basic_ranges_and_fullwidth():
    text = "根据 [1] 与 [2, 3]；另有 [1-3]。全角 [４，５]。"
    assert [m.index for m in find_markers(text)] == [1, 2, 3, 1, 2, 3, 4, 5]


def test_find_markers_skips_links_and_code_regions():
    text = "参见 [1](https://example.com) 与 `arr[0]`，以及：\n```py\nv[2]\n```\n正文里的 [2] 算数。"
    assert [m.index for m in find_markers(text)] == [2]


def test_resolve_citations_marks_pool_and_collects_invalid():
    pool = EvidencePool()
    pool.register([_hit(), _hit(document_id="d2", chunk_id="c2", title="保修政策")], kind="kb")
    resolution = resolve_citations("退货期 7 天 [1]。保修另说 [7]", pool)
    assert resolution.cited_indexes == [1]
    assert resolution.invalid_markers == [7]
    assert pool.get(1).cited is True and pool.get(1).spans
    assert pool.get(2).cited is False  # 检索到但未被正文引用


def test_resolve_citations_sentence_attribution():
    pool = EvidencePool()
    pool.register([_hit()], kind="kb")
    text = "第一句有标记 [1]。第二句没有。\n第二段整段提到 [1] 的内容"
    resolve_citations(text, pool)
    spans = pool.get(1).spans
    assert spans[0] == [0, 11], f"句末标记归属该句：{spans}"
    assert spans[1][0] == text.index("第二段"), "段内标记归属所在句（换行即边界）"


def test_resolve_citations_trailing_sources_block_attributes_whole_text():
    pool = EvidencePool()
    pool.register([_hit()], kind="kb")
    text = "结论一。结论二。\n\n来源：[1]"
    resolution = resolve_citations(text, pool)
    assert resolution.inline is False
    assert pool.get(1).spans == [[0, len(text)]], "文末来源行：归属全文"


async def test_finalize_resolves_citations_and_emits_grounding_event(settings):
    spec = AgentSpec(name="kb_qa", mode="react", use_memory=False, use_knowledge=True, max_steps=3)
    runner, llm = make_kernel(
        [turn(content="根据 [1]，签收后 7 天内可无理由退货。")],
        settings,
        specs=[spec],
        knowledge=_KB(_hit()),
    )
    session = await runner.create_session("alice", "kb_qa")
    run = await runner.start_run(session.id, "退货政策是什么", wait=True)
    assert run.status is RunStatus.COMPLETED, run.error
    assert run.citations[0]["cited"] is True and run.citations[0]["spans"], "cited/spans 必须被解析回填"
    grounding = [e for e in run.events if e.type == "grounding.checked"]
    assert grounding and grounding[0].data["cited_indexes"] == [1] and grounding[0].data["invalid_markers"] == []
    final = [m for m in (await runner.get_session(session.id)).messages if m.role.value == "assistant"][-1]
    assert final.metadata["citations"][0]["cited"] is True, "持久化消息携带解析后的引用"


async def test_finalize_reports_invalid_markers(settings):
    spec = AgentSpec(name="kb_qa", mode="react", use_memory=False, use_knowledge=True, max_steps=3)
    runner, llm = make_kernel(
        [turn(content="根据 [3]，签收后 7 天内可无理由退货。")],
        settings,
        specs=[spec],
        knowledge=_KB(_hit()),
    )
    session = await runner.create_session("alice", "kb_qa")
    run = await runner.start_run(session.id, "退货政策是什么", wait=True)
    assert run.status is RunStatus.COMPLETED, run.error
    grounding = [e for e in run.events if e.type == "grounding.checked"]
    assert grounding and grounding[0].data["invalid_markers"] == [3], "越界编号必须可见（参照实现静默丢弃）"
    assert run.citations[0]["cited"] is False


async def test_cache_hit_replays_resolved_citations_and_reemits_event(settings):
    from myagent.core.cache import SemanticCache

    class KB:
        async def search(self, query, principal=None, top_k=5, kb=None, kbs=None):
            return [
                SimpleNamespace(
                    text="退货需在 7 天内申请", title="售后手册", page=1,
                    document_id="doc1", source="手册.pdf", chunk_id="c1", score=0.9,
                )
            ]

    cache = SemanticCache()  # 无 embedder：纯精确缓存
    spec = AgentSpec(name="kb_qa", mode="react", system_prompt="知识库问答", use_memory=False, use_knowledge=True, max_steps=3)
    runner, llm = make_kernel(
        [
            turn(content="根据 [1]，退货需在 7 天内申请。"),
            turn(content="unused"),
        ],
        settings,
        specs=[spec],
        knowledge=KB(),
    )
    runner.services.container.cache = cache
    s1 = await runner.create_session("alice", "kb_qa")
    r1 = await runner.start_run(s1.id, "退货政策是什么？", wait=True)
    assert r1.citations[0]["cited"] is True
    s2 = await runner.create_session("alice", "kb_qa")
    r2 = await runner.start_run(s2.id, "退货政策是什么？", wait=True)
    assert r2.usage.get("cache_hit") is True
    assert r2.citations and r2.citations[0]["cited"] is True, "缓存回放的引用带写入时的归属"
    grounding = [e for e in r2.events if e.type == "grounding.checked"]
    assert grounding and grounding[0].data.get("cached") is True and grounding[0].data["cited_indexes"] == [1]
