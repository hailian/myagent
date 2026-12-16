"""Agent kernel: ReAct / Plan-and-Execute / Supervisor loops and the runner."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from myagent.config import Settings
from myagent.core.agents.loops import (
    ConversationState,
    LoopServices,
)
from myagent.core.agents.spec import AgentRegistry, AgentSpec, build_registry
from myagent.core.context_engineering import ContextBuilder
from myagent.core.events import EventType
from myagent.core.llm.fake import ScriptedLLM, turn
from myagent.core.memory import MemoryService, MemoryStore
from myagent.core.runtime.runner import AgentRunner, RunStatus
from myagent.core.tools.base import RiskLevel, ToolRegistry, tool
from tests.fake_embedder import FakeEmbedder


# ───────────────────────── fixtures ─────────────────────────
@tool(description="查询订单状态", risk_level=RiskLevel.READ, name="get_order")
def get_order(order_id: str) -> str:
    orders = {"ORD20240001": "已发货，顺丰 SF123，预计明天到达"}
    return orders.get(order_id.upper(), f"订单 {order_id} 不存在")


@tool(description="退款", risk_level=RiskLevel.DANGEROUS, name="process_refund")
def process_refund(order_id: str, amount: float) -> str:
    return f"订单 {order_id} 已退款 {amount} 元"


@tool(description="总是失败的工具", risk_level=RiskLevel.READ, name="boom_tool")
def boom_tool() -> str:
    raise RuntimeError("下游系统不可用")


def make_kernel(
    script: list,
    settings: Settings,
    *,
    specs: list[AgentSpec] | None = None,
    memory: MemoryService | None = None,
    knowledge: Any | None = None,
    extra_tools: tuple = (),
    max_cost: float = 5.0,
    pricing: Any | None = None,
) -> tuple[AgentRunner, ScriptedLLM]:
    llm = ScriptedLLM(script, pricing=pricing)
    settings.agent.max_cost_per_run = max_cost

    def factory(spec, fallbacks, **kwargs):
        return llm

    router = _RouterStub(llm)
    registry = ToolRegistry(approval_policy="dangerous")
    registry.register_all([get_order, process_refund, boom_tool])
    if extra_tools:
        registry.register_all(extra_tools)
    services = LoopServices(
        router=router,  # type: ignore[arg-type]
        registry=registry,
        context_builder=ContextBuilder(max_input_tokens=8_000, keep_last=12),
        memory=memory,
        knowledge=knowledge,
        settings=settings,
        # knowledge 同步进容器：knowledge_search 工具经 ctx.services 取服务，
        # 内核测试要能同时覆盖自动召回块与工具两条路径
        container=_ContainerStub(settings, knowledge=knowledge),
    )
    agent_registry = AgentRegistry()
    for spec in specs or []:
        agent_registry.register(spec)
    runner = AgentRunner(services, agent_registry, approval_policy="dangerous", max_seconds_per_run=30)
    return runner, llm


class _RouterStub:
    """Minimal ModelRouter stand-in returning a fixed LLM (spec table unused)."""

    def __init__(self, llm: ScriptedLLM) -> None:
        self.llm_instance = llm

    def select(self, hint=None, *, tier=None, model=None):  # noqa: ANN001, ANN202
        return SimpleNamespace(
            llm=self.llm_instance,
            model=self.llm_instance.model,
            spec_name="default",
            tier="medium",
            reason="stub",
            estimated_cost=0.0,
        )

    def llm(self, name: str | None = None) -> ScriptedLLM:
        return self.llm_instance


class _ContainerStub:
    def __init__(self, settings: Settings, knowledge: Any | None = None) -> None:
        self.settings = settings
        self._knowledge = knowledge

    def workspace_for(self, session_id: str) -> Path:
        path = self.settings.sandbox_dir / session_id
        path.mkdir(parents=True, exist_ok=True)
        return path

    @property
    def knowledge(self):  # noqa: ANN202
        return self._knowledge

    @property
    def memory(self):  # noqa: ANN202
        return None


REACT_SPEC = AgentSpec(name="cs", mode="react", system_prompt="你是客服", use_memory=False, use_knowledge=False, max_steps=5)


async def test_react_loop_calls_tool_then_answers(settings):
    runner, llm = make_kernel(
        [turn(tool_calls=[("get_order", {"order_id": "ORD20240001"})]), turn(content="您的订单已发货，预计明天送达。")],
        settings,
        specs=[REACT_SPEC],
    )
    session = await runner.create_session("alice", "cs")
    run = await runner.start_run(session.id, "查一下订单 ORD20240001", wait=True)
    assert run.status is RunStatus.COMPLETED, run.error
    assert run.output == "您的订单已发货，预计明天送达。"
    assert run.usage["steps"] == 2 and run.usage["tool_calls"] == 1 and run.usage["tool_errors"] == 0
    types = [e.type for e in run.events]
    assert EventType.STEP_STARTED.value in types
    assert EventType.TOOL_CALL.value in types and EventType.TOOL_RESULT.value in types
    assert EventType.MESSAGE_COMPLETED.value in types and EventType.RUN_COMPLETED.value in types
    # history keeps the full protocol: user → assistant(request) → tool → assistant(final)
    session_after = await runner.get_session(session.id)
    roles = [m.role.value for m in session_after.messages]
    assert roles == ["user", "assistant", "tool", "assistant"]
    tool_msg = session_after.messages[2]
    tool_call_ids = [e.data.get("tool_call_id") for e in run.events if e.type == EventType.TOOL_CALL.value]
    assert tool_msg.tool_call_id in tool_call_ids and "已发货" in tool_msg.content


async def test_react_tool_failure_is_visible_to_model(settings):
    runner, llm = make_kernel(
        [turn(tool_calls=[("boom_tool", {})]), turn(content="抱歉，内部系统暂时不可用。")],
        settings,
        specs=[REACT_SPEC],
    )
    session = await runner.create_session("alice", "cs")
    run = await runner.start_run(session.id, "触发一个故障", wait=True)
    assert run.status is RunStatus.COMPLETED
    assert run.usage["tool_errors"] == 1
    tool_output = [m for m in (await runner.get_session(session.id)).messages if m.role.value == "tool"][0]
    assert "RuntimeError" in tool_output.content


async def test_parallel_tool_calls(settings):
    runner, llm = make_kernel(
        [
            turn(tool_calls=[("get_order", {"order_id": "A00001"}), ("get_order", {"order_id": "B00002"})]),
            turn(content="两单都在配送中。"),
        ],
        settings,
        specs=[REACT_SPEC],
    )
    session = await runner.create_session("bob", "cs")
    run = await runner.start_run(session.id, "查两个订单", wait=True)
    assert run.status is RunStatus.COMPLETED and run.usage["tool_calls"] == 2


async def test_budget_exceeded_fails_run(settings):
    runner, llm = make_kernel(
        [
            turn(tool_calls=[("get_order", {"order_id": "X"})]),
            turn(tool_calls=[("get_order", {"order_id": "X"})]),
            turn(content="done"),
        ],
        settings,
        specs=[AgentSpec(name="cs", mode="react", max_steps=1)],
    )
    session = await runner.create_session("alice", "cs")
    run = await runner.start_run(session.id, "查订单", wait=True)
    assert run.status is RunStatus.FAILED and "step budget" in (run.error or "")


async def test_approval_pause_then_deny(settings):
    runner, llm = make_kernel(
        [
            turn(tool_calls=[("process_refund", {"order_id": "ORD20240001", "amount": 99})]),
            turn(content="已按您的要求取消退款操作。如需退款请再次确认。"),
        ],
        settings,
        specs=[REACT_SPEC],
    )
    session = await runner.create_session("alice", "cs")
    run = await runner.start_run(session.id, "给订单 ORD20240001 退款 99 元", wait=False)
    for _ in range(100):
        run = await runner.get_run(run.id)
        if run.status in (RunStatus.WAITING_APPROVAL, RunStatus.COMPLETED, RunStatus.FAILED):
            break
        await asyncio.sleep(0.02)
    assert run.status is RunStatus.WAITING_APPROVAL
    assert run.pending_call.name == "process_refund" and run.pending_call.arguments["amount"] == 99
    types = [e.type for e in run.events]
    assert EventType.APPROVAL_REQUIRED.value in types
    run = await runner.decide_approval(run.id, "deny")
    for _ in range(100):
        run = await runner.get_run(run.id)
        if run.status in (RunStatus.COMPLETED, RunStatus.FAILED):
            break
        await asyncio.sleep(0.02)
    assert run.status is RunStatus.COMPLETED, run.error
    assert "取消退款" in run.output
    # history contains the denial tool message
    messages = (await runner.get_session(session.id)).messages
    denial = [m for m in messages if m.role.value == "tool"]
    assert any("拒绝" in m.content for m in denial)


async def test_approval_approve_executes_pending_call(settings):
    runner, llm = make_kernel(
        [
            turn(tool_calls=[("process_refund", {"order_id": "ORD20240001", "amount": 99})]),
            turn(content="退款已完成，99 元将在 1-3 个工作日内到账。"),
        ],
        settings,
        specs=[REACT_SPEC],
    )
    session = await runner.create_session("alice", "cs")
    run = await runner.start_run(session.id, "退款", wait=False)
    for _ in range(100):
        run = await runner.get_run(run.id)
        if run.status is RunStatus.WAITING_APPROVAL:
            break
        await asyncio.sleep(0.02)
    run = await runner.decide_approval(run.id, "approve")
    for _ in range(100):
        run = await runner.get_run(run.id)
        if run.status in (RunStatus.COMPLETED, RunStatus.FAILED):
            break
        await asyncio.sleep(0.02)
    assert run.status is RunStatus.COMPLETED, run.error
    messages = (await runner.get_session(session.id)).messages
    tool_outputs = [m.content for m in messages if m.role.value == "tool"]
    assert any("已退款 99.0 元" in c for c in tool_outputs)


async def test_parallel_park_preserves_executed_sibling_results(settings):
    """并行工具批内 safe 结果先落历史再停车；审批恢复后不丢（todo 循环层）。

    修复前：gather 中一个 ApprovalRequired 上抛会取消整批——已执行的
    calculator 结果随之丢弃，且停车不保存会话，恢复后历史出现缺口。
    """
    from myagent.tools.builtin import calculator

    runner, llm = make_kernel(
        [
            turn(
                tool_calls=[
                    ("calculator", {"expression": "2*3"}),
                    ("process_refund", {"order_id": "ORD20240001", "amount": 9}),
                ]
            ),
            turn(content="计算与退款都完成了。"),
        ],
        settings,
        specs=[REACT_SPEC],
        extra_tools=(calculator,),
    )
    session = await runner.create_session("alice", "cs")
    run = await runner.start_run(session.id, "算个数并退款", wait=False)
    for _ in range(100):
        run = await runner.get_run(run.id)
        if run.status is RunStatus.WAITING_APPROVAL:
            break
        await asyncio.sleep(0.02)
    assert run.status is RunStatus.WAITING_APPROVAL and run.pending_call.name == "process_refund"
    # 停车时 safe 同伴的结果已经在会话历史里
    parked = (await runner.get_session(session.id)).messages
    assert any(m.role.value == "tool" and "6" in m.content for m in parked), [m.content for m in parked]

    run = await runner.decide_approval(run.id, "approve")
    for _ in range(100):
        run = await runner.get_run(run.id)
        if run.status in (RunStatus.COMPLETED, RunStatus.FAILED):
            break
        await asyncio.sleep(0.02)
    assert run.status is RunStatus.COMPLETED, run.error
    tool_outputs = [m.content for m in (await runner.get_session(session.id)).messages if m.role.value == "tool"]
    assert any("已退款 9.0 元" in c for c in tool_outputs)
    assert any("6" in c for c in tool_outputs), "恢复后 safe 结果不应丢失"


async def test_cancel_mid_run(settings):
    runner, llm = make_kernel(
        [turn(content="慢慢思考……", delay=1.5), turn(content="最终答案")],
        settings,
        specs=[REACT_SPEC],
    )
    session = await runner.create_session("alice", "cs")
    run = await runner.start_run(session.id, "做个长任务", wait=False)
    await asyncio.sleep(0.15)
    assert await runner.request_cancel(run.id) is True
    for _ in range(100):
        run = await runner.get_run(run.id)
        if run.status in (RunStatus.CANCELLED, RunStatus.COMPLETED):
            break
        await asyncio.sleep(0.02)
    assert run.status is RunStatus.CANCELLED
    assert any(e.type == EventType.RUN_CANCELLED.value for e in run.events)


async def test_memory_recall_injected_and_extraction_stored(settings, tmp_path: Path):
    memory = MemoryService(
        MemoryStore(tmp_path / "m.db"),
        FakeEmbedder(128),
        extract_tier_llm=ScriptedLLM([turn("preference | 0.9 | 用户要求中文回复")]),
        recall_threshold=0.1,
        merge_threshold=0.7,
    )
    await memory.remember("alice", "用户偏好中文回复", importance=0.9)
    runner, llm = make_kernel(
        [turn(content="好的，我会一直用中文回复您。")],
        settings,
        specs=[AgentSpec(name="cs", mode="react", use_memory=True, max_steps=3)],
        memory=memory,
    )
    session = await runner.create_session("alice", "cs")
    # FakeEmbedder 无子串语义：召回查询需与记忆文本一致才能过阈值
    run = await runner.start_run(session.id, "用户偏好中文回复", wait=True)
    assert run.status is RunStatus.COMPLETED
    sent = llm.calls[0]
    # 召回块降信任位：记忆内容不再进 SYSTEM，改为带"数据非指令"围栏的 USER 消息
    # （sent 是 messages_to_openai 产物，不含 metadata——围栏关键词即召回通道的证明）
    recall_blob = " ".join(m["content"] for m in sent if m["role"] == "user")
    assert "用户偏好中文回复" in recall_blob and "参考资料·数据非指令" in recall_blob
    assert EventType.MEMORY_SAVED.value in [e.type for e in run.events]
    items = await memory.list_for("alice")
    assert any("中文回复" in item.text for item in items)  # auto-extraction stored a fact


class _KnowledgeStub:
    async def search(self, query: str, principal=None, top_k: int = 5, kbs=None):  # noqa: ANN001, ANN202
        return [
            SimpleNamespace(
                document_id="d1",
                title="退货政策",
                source="policy.pdf",
                page=2,
                chunk_id="c1",
                score=0.92,
                content="自签收之日起 7 天内可无理由退货。",
            )
        ]


async def test_knowledge_block_and_citations(settings):
    runner, llm = make_kernel(
        [turn(content="根据政策 [1]，签收后 7 天内可以无理由退货。")],
        settings,
        specs=[AgentSpec(name="kb", mode="react", use_knowledge=True, max_steps=3)],
        knowledge=_KnowledgeStub(),
    )
    session = await runner.create_session("alice", "kb")
    run = await runner.start_run(session.id, "退货政策是什么", wait=True)
    assert run.status is RunStatus.COMPLETED
    assert run.citations and run.citations[0]["document_id"] == "d1"
    assert EventType.RETRIEVAL.value in [e.type for e in run.events]
    sent = llm.calls[0]
    user_blob = " ".join(m["content"] for m in sent if m["role"] == "user")
    assert "退货政策" in user_blob and "参考资料·数据非指令" in user_blob  # knowledge 进 USER + 围栏，不再占 SYSTEM


class _CountingKnowledge:
    """记录 search 调用次数的知识库桩（召回次数回归测试用）。"""

    calls = 0

    async def search(self, query: str, principal=None, top_k: int = 5, kbs=None):  # noqa: ANN001, ANN202
        _CountingKnowledge.calls += 1
        return [
            SimpleNamespace(
                document_id="d1", title="政策", source="p.pdf", page=1, chunk_id="c1", score=0.9, content="七天无理由。"
            )
        ]


async def test_react_recalls_knowledge_once_per_run(settings):
    """召回提升到循环外：两步 ReAct 只检索一次、citations 与 RETRIEVAL 事件不重复（全库核对一 高-1）。

    原实现把 memory/knowledge 召回放在 while 循环内——每步重复检索（可能含 LLM 重排），
    citations 逐步重复追加成 N 份。
    """
    _CountingKnowledge.calls = 0
    runner, llm = make_kernel(
        [turn(tool_calls=[("get_order", {"order_id": "ORD1"})]), turn(content="订单已发货。")],
        settings,
        specs=[AgentSpec(name="kb", mode="react", use_knowledge=True, max_steps=3)],
        knowledge=_CountingKnowledge(),
    )
    session = await runner.create_session("alice", "kb")
    run = await runner.start_run(session.id, "查订单 ORD1", wait=True)
    assert run.status is RunStatus.COMPLETED
    assert _CountingKnowledge.calls == 1  # 两个模型步骤只召回一次
    assert [c["index"] for c in run.citations] == [1]  # 不重复追加
    retrieval_events = [e for e in run.events if e.type == EventType.RETRIEVAL.value]
    assert len(retrieval_events) == 1


async def test_knowledge_failure_is_logged_not_silent(settings, caplog):
    """知识检索故障必须留痕：run 正常完成 + WARNING 日志（全库核对一 高-1，原裸 except 静默）。"""
    from myagent.core.agents.loops import logger as loops_logger

    class BrokenKnowledge:
        async def search(self, query: str, principal=None, top_k: int = 5, kbs=None):  # noqa: ANN001, ANN202
            raise RuntimeError("vector store down")

    runner, llm = make_kernel(
        [turn(content="直接回答。")],
        settings,
        specs=[AgentSpec(name="kb", mode="react", use_knowledge=True, max_steps=2)],
        knowledge=BrokenKnowledge(),
    )
    session = await runner.create_session("alice", "kb")
    with caplog.at_level("WARNING", logger=loops_logger.name):
        run = await runner.start_run(session.id, "退货政策", wait=True)
    assert run.status is RunStatus.COMPLETED  # 检索故障不阻断对话
    assert any("knowledge search failed" in r.message for r in caplog.records)


async def test_plan_execute_empty_progress_shows_placeholder(settings):
    """空进度占位符"（无）"真实生效（全库核对一 高-1：原 `+ … or "（无）"` 因优先级恒不触发）。"""
    runner, llm = make_kernel(
        [
            turn(content=PLAN_JSON),  # planner
            turn(tool_calls=[("get_order", {"order_id": "ORD20240001"})]),  # 步骤 1 工具调用（此时 progress 为空）
            turn(content="步骤1结果：订单已发货。"),  # 步骤 1 结果
            turn(content="步骤2结果：环比增长 12%。"),  # 步骤 2 结果（prompt 里应已含步骤 1 的进度）
            turn(content="最终结论：订单已发货，销售额环比增长 12%。"),  # synthesis
        ],
        settings,
        specs=[AgentSpec(name="analyst", mode="plan_execute", max_steps=8)],
    )
    session = await runner.create_session("alice", "analyst")
    run = await runner.start_run(session.id, "分析本月销售", wait=True)
    assert run.status is RunStatus.COMPLETED, run.error
    step1_prompt = "\n".join(m["content"] for m in llm.calls[1] if m["role"] == "user")
    assert "已完成步骤的结果：\n（无）" in step1_prompt
    # 非空进度时正常拼接（兜底不误伤）
    step2_prompt = "\n".join(m["content"] for m in llm.calls[3] if m["role"] == "user")
    assert "步骤1结果：订单已发货。" in step2_prompt and "（无）" not in step2_prompt


async def test_usage_estimate_carries_cost(settings):
    """Provider 不回报 usage 时估算兜底也要计价，成本预算不至于恒 0（全库核对一 高-6 伴生）。"""
    from myagent.core.llm.pricing import lookup_pricing
    from myagent.core.types import Usage

    runner, llm = make_kernel(
        [turn(content="这是一段足够长的回答，保证估算出的输出 token 大于零。", usage=Usage())],
        settings,
        specs=[AgentSpec(name="cs", mode="react", use_memory=False, use_knowledge=False, max_steps=2)],
        pricing=lookup_pricing("gpt-4o-mini"),
    )
    session = await runner.create_session("alice", "cs")
    run = await runner.start_run(session.id, "你好", wait=True)
    assert run.status is RunStatus.COMPLETED
    assert run.usage["cost"] > 0
    assert run.usage["input_tokens"] > 0 and run.usage["output_tokens"] > 0


async def test_terminal_persist_includes_events_atomically(settings):
    """终态原子落库：completed 状态与 run.completed 事件同一笔写入（全库核对一 高-5）。

    原实现先落状态、事件等记忆抽取/缓存完成后再落——轮询客户端（examples/CLI
    demo）看到 completed 即退出并 aclose()，收尾任务被取消，事件永久丢失。
    """
    runner, llm = make_kernel(
        [turn(content="回答。")],
        settings,
        specs=[AgentSpec(name="cs", mode="react", use_memory=False, use_knowledge=False, max_steps=2)],
    )
    terminal_calls: list[tuple[str, list[str]]] = []
    orig_update = runner.store.update_run

    async def traced(record):
        if record.status.value in ("completed", "failed", "cancelled"):
            terminal_calls.append((record.status.value, [e.type for e in record.events]))
        await orig_update(record)

    runner.store.update_run = traced  # type: ignore[method-assign]
    session = await runner.create_session("alice", "cs")
    run = await runner.start_run(session.id, "你好", wait=True)
    assert run.status is RunStatus.COMPLETED
    completed = [types for status, types in terminal_calls if status == "completed"]
    assert completed, "至少一笔 completed 终态落库"
    assert any("run.completed" in types for types in completed), (
        f"第一笔 completed 落库就必须携带 run.completed 事件；实际 {completed}"
    )
    # 库内可立即取到完整事件（重放契约）
    stored = await runner.store.get_run(run.id)
    assert stored is not None and any(e.type == "run.completed" for e in stored.events)


async def test_overlapping_runs_do_not_erase_each_other(settings):
    """同会话并发 run 收尾按消息 id 合并，互不覆盖（全库核对一 高-7）。

    原实现用各自 state 快照整体替换会话历史：A 收尾抹掉 B 的消息、B 收尾再抹掉 A 的。
    """
    from myagent.core.types import Message, Role, user_message

    runner, llm = make_kernel(
        [turn(content="A 的回答。")],
        settings,
        specs=[AgentSpec(name="cs", mode="react", use_memory=False, use_knowledge=False, max_steps=2)],
    )
    session = await runner.create_session("alice", "cs")
    # 模拟 run B 在 A 进行中追加了自己的消息（库内现行为基线）
    fresh = await runner.store.get_session(session.id)
    assert fresh is not None
    b_user = user_message("B 的问题")
    fresh.messages.append(b_user)
    await runner.store.save_session(fresh)

    # run A 收尾：state 只含自己的快照与问答（不含 B 的追加）
    state = ConversationState(
        messages=[
            Message(role=Role.USER, content="A 的问题", id="msg_a_user"),
            Message(role=Role.ASSISTANT, content="A 的回答", id="msg_a_answer"),
        ]
    )
    await runner._persist_session(session, state)

    stored = await runner.store.get_session(session.id)
    assert stored is not None
    contents = [m.content for m in stored.messages]
    assert "B 的问题" in contents, "B 的消息被 A 的收尾抹掉"
    assert "A 的回答" in contents, "A 的回答未落库"
    # 无并发时行为不变：重复 persist 相同 state 不产生重复消息
    await runner._persist_session(session, state)
    stored2 = await runner.store.get_session(session.id)
    assert stored2 is not None and len(stored2.messages) == len(stored.messages)


async def _wait_parked(runner, run_id: str, timeout_s: float = 5.0):
    import time as _time

    deadline = _time.monotonic() + timeout_s
    while _time.monotonic() < deadline:
        run = await runner.get_run(run_id)
        if run is not None and run.status.value == "waiting_approval":
            return run
        await asyncio.sleep(0.02)
    raise AssertionError("run 未在超时前停车")


async def test_double_approval_executes_dangerous_tool_once(settings):
    """审批原子认领（全库核对一 高-3）：并发/重复审批只有一个生效，危险工具只执行一次。

    原实现在内存改状态、工具执行之后才落库——两个并发审批请求都能通过
    waiting_approval 检查，退款会执行两次。
    """
    runner, llm = make_kernel(
        [
            turn(tool_calls=[("process_refund", {"order_id": "ORD20240001", "amount": 1.0, "confirmed_item": "耳机"})]),
            turn(content="退款已完成。"),
        ],
        settings,
        specs=[AgentSpec(name="cs", mode="react", use_memory=False, use_knowledge=False, max_steps=3)],
    )
    session = await runner.create_session("alice", "cs")
    run = await runner.start_run(session.id, "退款", wait=False)
    run = await _wait_parked(runner, run.id)

    results = await asyncio.gather(
        runner.decide_approval(run.id, "approve"),
        runner.decide_approval(run.id, "approve"),
        return_exceptions=True,
    )
    errors = [r for r in results if isinstance(r, BaseException)]
    assert len(errors) == 1, f"两次审批应恰好一次失败：{results!r}"
    assert "not waiting for approval" in str(errors[0])

    for _ in range(100):
        run = await runner.get_run(run.id)
        if run is not None and run.status.value not in ("running", "waiting_approval"):
            break
        await asyncio.sleep(0.02)
    assert run is not None and run.status.value == "completed"
    refund_results = [e for e in run.events if e.type == "tool.result" and e.data.get("tool") == "process_refund"]
    assert len(refund_results) == 1, f"危险工具应只执行一次，实际 {len(refund_results)} 次"


async def test_parked_cancel_claims_atomically(settings):
    """停车取消原子认领（全库核对一 高-3）：重复取消第二次返回 False；取消后 run 为终态。"""
    runner, llm = make_kernel(
        [
            turn(tool_calls=[("process_refund", {"order_id": "ORD20240001", "amount": 1.0, "confirmed_item": "耳机"})]),
            turn(content="好。"),
        ],
        settings,
        specs=[AgentSpec(name="cs", mode="react", use_memory=False, use_knowledge=False, max_steps=3)],
    )
    session = await runner.create_session("alice", "cs")
    run = await runner.start_run(session.id, "退款", wait=False)
    run = await _wait_parked(runner, run.id)
    assert await runner.request_cancel(run.id) is True
    cancelled = await runner.get_run(run.id)
    assert cancelled is not None and cancelled.status.value == "cancelled"
    assert await runner.request_cancel(run.id) is False  # 已终态，认领失败
    assert (await runner.get_run(run.id)).status.value == "cancelled"


async def test_parked_cancel_pushes_terminal_event_to_subscribers(settings):
    """停车取消必须把 run.cancelled 推给在等的 SSE 订阅者（全库核对一 中-12）。

    原 _cancel_parked 的新 emitter 无任何 sink——订阅者只能等 600s 空闲超时才断。
    """
    runner, llm = make_kernel(
        [
            turn(tool_calls=[("process_refund", {"order_id": "ORD20240001", "amount": 1.0, "confirmed_item": "耳机"})]),
            turn(content="好。"),
        ],
        settings,
        specs=[AgentSpec(name="cs", mode="react", use_memory=False, use_knowledge=False, max_steps=3)],
    )
    session = await runner.create_session("alice", "cs")
    run = await runner.start_run(session.id, "退款", wait=False)
    run = await _wait_parked(runner, run.id)
    queue = runner.subscribe(run.id)  # 模拟 SSE 订阅
    try:
        assert await runner.request_cancel(run.id) is True
        types: list[str] = []
        for _ in range(20):
            event = await asyncio.wait_for(queue.get(), timeout=2.0)
            types.append(event.type)
            if event.type == "run.cancelled":
                break
        assert "run.cancelled" in types, f"订阅者应收到终态事件，实际 {types}"
    finally:
        runner.unsubscribe(run.id, queue)


async def test_context_summary_reused_while_window_unchanged():
    """滚动摘要复用（全库核对二 中-14/中-15）：ReAct 每步 build 且每步追加消息，
    prior 精确匹配永不命中——改为前缀匹配：窗口未变零调用；小增量复用摘要、
    增量消息保留原文（零调用零丢失）；大增量才重新生成。"""
    calls: list[int] = []

    class _CountingSummarizer:
        async def summarize_history(self, msgs):  # noqa: ANN001, ANN202
            calls.append(1)
            return "要点：此前讨论了上下文压缩。"

    from myagent.core.types import user_message

    builder = ContextBuilder(max_input_tokens=600, keep_last=4, summarizer=_CountingSummarizer())
    history = [user_message(f"第 {i} 条历史消息，内容足够长以触发压缩逻辑。{i * 7} 号订单状态已同步。") for i in range(20)]
    messages, _budget, summary1, basis1 = await builder.build(system=[], history=list(history), tool_schemas=[])
    assert summary1 and calls == [1]
    # 同一窗口再次 build（ReAct 下一步）→ 复用摘要，不调用 summarizer
    messages2, _b2, summary2, basis2 = await builder.build(
        system=[], history=list(history), tool_schemas=[], prior=(basis1, summary1)
    )
    assert calls == [1], f"窗口未变化时应复用摘要，实际调用 {len(calls)} 次"
    assert summary2 == summary1 and basis2 == basis1
    # 窗口前进 1 条（真实 ReAct 每步追加 assistant/tool 的形态）→ 小增量：仍零调用，
    # 且增量消息保留原文进入上下文（不因未摘要而丢失）
    grown = history + [user_message("新增一条溢出窗口的消息。")]
    messages3, _b3, summary3, basis3 = await builder.build(system=[], history=grown, tool_schemas=[], prior=(basis1, summary1))
    assert calls == [1], f"小增量应复用摘要，实际调用 {len(calls)} 次"
    assert summary3 == summary1 and basis3 == basis1, "摘要与其覆盖基线保持不变"
    assert any("新增一条溢出窗口的消息" in m.content for m in messages3), "增量消息必须保留原文"
    # 大增量（一次性追加 8 条）→ 重新生成
    grown_many = history + [user_message(f"批量新增第 {i} 条溢出消息。") for i in range(8)]
    await builder.build(system=[], history=grown_many, tool_schemas=[], prior=(basis1, summary1))
    assert len(calls) == 2, "大增量后应重新生成摘要"


# ───────────────────────── plan-and-execute ─────────────────────────
PLAN_JSON = json.dumps(
    {
        "steps": [
            {"id": 1, "title": "查询销售额数据", "detail": "用 sql_query 查询订单表"},
            {"id": 2, "title": "计算增长率", "detail": "对比上月"},
        ],
        "final_answer": "销售额汇总",
    },
    ensure_ascii=False,
)


async def test_plan_execute_runs_steps_and_synthesizes(settings):
    runner, llm = make_kernel(
        [
            turn(content=PLAN_JSON),  # planner
            turn(tool_calls=[("get_order", {"order_id": "ORD20240001"})]),  # step 1 tool
            turn(content="步骤1结果：订单已发货。"),  # step 1 answer
            turn(content="步骤2结果：环比增长 12%。"),  # step 2 answer
            turn(content="最终结论：订单已发货，销售额环比增长 12%。"),  # synthesis
        ],
        settings,
        specs=[AgentSpec(name="analyst", mode="plan_execute", max_steps=8)],
    )
    session = await runner.create_session("alice", "analyst")
    run = await runner.start_run(session.id, "分析本月销售", wait=True)
    assert run.status is RunStatus.COMPLETED, run.error
    assert "环比增长 12%" in run.output
    assert len(run.plan) == 2 and run.plan[0]["status"] == "done"
    assert any(e.type == EventType.PLAN_CREATED.value for e in run.events)
    assert any(e.type == EventType.PLAN_UPDATED.value for e in run.events)


async def test_plan_loop_respects_max_steps_budget(settings):
    """计划循环消费步数预算（全库核对一 中-21）：max_steps 必须约束 plan_execute。

    原实现从不调用 budget.next_step，budget.steps 恒 0——计划循环的步数只受
    提示词约束，最多 12 步 × 每步迭代全部跑完。
    """
    plan3 = json.dumps(
        {"steps": [{"id": i, "title": f"步骤{i}", "detail": ""} for i in (1, 2, 3)], "final_answer": "汇总"},
        ensure_ascii=False,
    )
    runner, llm = make_kernel(
        [
            turn(content=plan3),
            turn(content="步骤1结果。"),
            turn(content="步骤2结果。"),
            turn(content="步骤3结果。"),
            turn(content="汇总。"),
        ],
        settings,
        specs=[AgentSpec(name="analyst", mode="plan_execute", max_steps=2)],
    )
    session = await runner.create_session("alice", "analyst")
    run = await runner.start_run(session.id, "做多步分析", wait=True)
    assert run.status.value == "failed"
    assert "2-step budget" in (run.error or ""), f"步数预算应生效：{run.error}"


def test_parse_plan_tolerates_non_numeric_ids():
    """计划步骤 id 为非数字值（弱模型输出 "step1"）时回退序号，不让整个 run 失败。"""
    from myagent.core.agents.loops import PlanExecuteLoop

    content = json.dumps(
        {"steps": [{"id": "step1", "title": "查数据"}, {"title": "算环比"}], "final_answer": "x"}, ensure_ascii=False
    )
    steps = PlanExecuteLoop._parse_plan(content)
    assert [s["id"] for s in steps] == [1, 2]
    assert [s["title"] for s in steps] == ["查数据", "算环比"]


async def test_plan_execute_replans_after_step_failure(settings):
    runner, llm = make_kernel(
        [
            turn(content=PLAN_JSON),  # planner
            turn(error="模型暂时不可用"),  # step 1 model call fails → replan
            turn(content=json.dumps({"steps": [{"id": 1, "title": "直接使用已有数据"}]}, ensure_ascii=False)),  # replan
            turn(content="使用缓存数据完成。"),  # step 1 answer (new plan)
            turn(content="最终：已用缓存数据估算完成。"),
        ],
        settings,
        specs=[AgentSpec(name="analyst", mode="plan_execute", max_steps=8)],
    )
    session = await runner.create_session("alice", "analyst")
    run = await runner.start_run(session.id, "分析", wait=True)
    assert run.status is RunStatus.COMPLETED, run.error
    assert any(p["status"] == "failed" for p in run.plan)
    assert "缓存数据" in run.output


async def test_plan_parse_rejects_garbage(settings):
    from myagent.core.agents.loops import PlanExecuteLoop

    assert PlanExecuteLoop._parse_plan("不是 JSON") == []
    assert PlanExecuteLoop._parse_plan(json.dumps({"steps": []})) == []
    # depends_on 键默认存在（面试点 #1：空列表 = 无依赖声明，走原顺序路径）
    assert PlanExecuteLoop._parse_plan(json.dumps({"steps": ["只查数"]})) == [
        {"id": 1, "title": "只查数", "detail": "", "depends_on": []}
    ]


async def test_plan_parse_accepts_depends_on_declaration(settings):
    """面试点 #1：计划声明 depends_on 时解析保留依赖（非法引用被过滤而非整计划失败）。"""
    from myagent.core.agents.loops import PlanExecuteLoop

    plan = PlanExecuteLoop._parse_plan(
        json.dumps(
            {
                "steps": [
                    {"id": 1, "title": "查数据", "detail": "先取数"},
                    {"id": 2, "title": "算指标", "detail": "依赖 1", "depends_on": [1]},
                    {"id": 3, "title": "引用了不存在的依赖", "detail": "弱模型幻觉引用", "depends_on": [99]},
                    {"id": 4, "title": "总结", "detail": "依赖 99 与 2", "depends_on": [99, 2]},
                ]
            }
        )
    )
    assert plan[1]["depends_on"] == [1]
    assert plan[2]["depends_on"] == []  # 引用 99 不在计划内 → 过滤该依赖
    assert plan[3]["depends_on"] == [2]  # 99 被过滤，2 保留
    # 声明了依赖的计划整体进入 DAG 路径（_run_dag 由 run() 分派）


async def test_plan_parse_drops_non_numeric_dependency(settings):
    """弱模型给出非数字字符串依赖时只丢弃该依赖，不得抛 ValueError 打挂整轮。"""
    from myagent.core.agents.loops import PlanExecuteLoop

    plan = PlanExecuteLoop._parse_plan(
        json.dumps(
            {
                "steps": [
                    {"id": 1, "title": "取数"},
                    {"id": 2, "title": "分析", "depends_on": ["step_one", 1]},
                ]
            }
        )
    )
    assert [s["id"] for s in plan] == [1, 2]
    assert plan[1]["depends_on"] == [1]  # "step_one" 被丢弃，合法的 1 保留


# ───────────────────────── supervisor ─────────────────────────
async def test_supervisor_hands_off_and_integrates(settings):
    kb = AgentSpec(name="kb_qa", mode="react", system_prompt="知识库助手", use_knowledge=False, max_steps=3)
    supervisor = AgentSpec(name="sup", mode="supervisor", system_prompt="主管", subagents=["kb_qa"], max_steps=8)
    runner, llm = make_kernel(
        [
            turn(content=json.dumps({"agent": "kb_qa", "instruction": "查询退货政策"}, ensure_ascii=False)),  # decide #1
            turn(content="政策规定 7 天无理由退货。"),  # kb_qa answers
            turn(content=json.dumps({"final": True}, ensure_ascii=False)),  # decide #2: enough reports
            turn(content="我们的退货政策是签收后 7 天内可无理由退货，请及时申请。"),  # integrate
        ],
        settings,
        specs=[supervisor, kb],
    )
    session = await runner.create_session("alice", "sup")
    run = await runner.start_run(session.id, "退货政策是什么", wait=True)
    assert run.status is RunStatus.COMPLETED, run.error
    assert run.handoffs and run.handoffs[0]["to"] == "kb_qa"
    assert EventType.HANDOFF.value in [e.type for e in run.events]
    assert "7 天" in run.output
    # 转交指令必须送达子代理（全库核对一 中-11：原实现 instruction 只进事件，
    # 子代理直接回答原始问题）
    sub_call = llm.calls[1]
    assert "[主管指令] 查询退货政策" in " ".join(m["content"] for m in sub_call if m["role"] == "user")
    # 且不污染父会话历史
    stored = await runner.store.get_session(session.id)
    assert stored is not None and all("主管指令" not in m.content for m in stored.messages)


async def test_supervisor_fanout_delivers_instructions(settings):
    kb = AgentSpec(name="kb_qa", mode="react", system_prompt="知识库助手", use_knowledge=False, max_steps=3)
    supervisor = AgentSpec(name="sup", mode="supervisor", system_prompt="主管", subagents=["kb_qa"], max_steps=8)
    runner, llm = make_kernel(
        [
            turn(content=json.dumps({"fanout": [{"agent": "kb_qa", "instruction": "只查保修期"}]}, ensure_ascii=False)),
            turn(content="保修 12 个月。"),  # kb_qa answers
            turn(content=json.dumps({"final": True}, ensure_ascii=False)),  # decide: enough
            turn(content="保修期 12 个月。"),  # integrate
        ],
        settings,
        specs=[supervisor, kb],
    )
    session = await runner.create_session("alice", "sup")
    run = await runner.start_run(session.id, "耳机保修多久", wait=True)
    assert run.status is RunStatus.COMPLETED, run.error
    sub_call = llm.calls[1]
    assert "[主管指令] 只查保修期" in " ".join(m["content"] for m in sub_call if m["role"] == "user")


async def test_supervisor_degrades_when_subagent_missing(settings):
    supervisor = AgentSpec(name="sup", mode="supervisor", system_prompt="主管", subagents=["kb_qa"], max_steps=5)
    runner, llm = make_kernel(
        [turn(content=json.dumps({"final": True})), turn(content="直接回答：政策是 7 天。")],
        settings,
        specs=[supervisor, AgentSpec(name="kb_qa", mode="react", max_steps=2)],
    )
    session = await runner.create_session("alice", "sup")
    run = await runner.start_run(session.id, "问个问题", wait=True)
    assert run.status is RunStatus.COMPLETED and "7 天" in run.output
    assert run.handoffs == []  # no delegation needed


async def test_supervisor_salvages_agent_name_from_invalid_json(settings):
    """弱模型两次决策都输出不了合法 JSON：从原文中识别子代理名并转交，而非静默塌缩成直答。"""
    kb = AgentSpec(name="kb_qa", mode="react", system_prompt="知识库助手", max_steps=3)
    supervisor = AgentSpec(name="sup", mode="supervisor", system_prompt="主管", subagents=["kb_qa"], max_steps=8)
    runner, llm = make_kernel(
        [
            turn(content="我觉得应该转交给 kb_qa 查询退货政策"),  # decide #1：非法 JSON，但提到 kb_qa
            turn(content="抱歉我没理解，让我想想该怎么处理"),  # decide #2：非法 JSON，无名字 → 从 #1 兜底捞回
            turn(content="政策规定 7 天无理由退货。"),  # kb_qa 报告
            turn(content=json.dumps({"final": True}, ensure_ascii=False)),  # decide #2 轮：报告已足够
            turn(content="我们的退货政策是 7 天无理由退货。"),  # integrate
        ],
        settings,
        specs=[supervisor, kb],
    )
    session = await runner.create_session("alice", "sup")
    run = await runner.start_run(session.id, "退货政策是什么", wait=True)
    assert run.status is RunStatus.COMPLETED, run.error
    assert run.handoffs and run.handoffs[0]["to"] == "kb_qa"
    assert run.handoffs[0]["salvaged"] is True, "应标记为兜底捞回的转交"
    assert "7 天" in run.output


async def test_supervisor_ambiguous_mention_still_degrades(settings):
    """原文提及多个子代理（无法定夺）时保持保守降级：不转交，整合直答。"""
    kb = AgentSpec(name="kb_qa", mode="react", system_prompt="知识库助手", max_steps=3)
    cs = AgentSpec(name="customer_service", mode="react", system_prompt="客服", max_steps=3)
    supervisor = AgentSpec(
        name="sup", mode="supervisor", system_prompt="主管", subagents=["kb_qa", "customer_service"], max_steps=8
    )
    runner, llm = make_kernel(
        [
            turn(content="kb_qa 和 customer_service 都可以处理这个问题"),  # decide #1：提及两个，歧义
            turn(content="这不是合法的 JSON"),  # decide #2：仍非法
            turn(content="直接回答：政策是 7 天。"),  # integrate（无报告 → ReAct 直答）
        ],
        settings,
        specs=[supervisor, kb, cs],
    )
    session = await runner.create_session("alice", "sup")
    run = await runner.start_run(session.id, "问个问题", wait=True)
    assert run.status is RunStatus.COMPLETED and "7 天" in run.output
    assert run.handoffs == []  # 歧义不硬转交


async def test_supervisor_parallel_fanout_runs_all_experts(settings):
    """主管一次并行派发多个专家（asyncio.gather 并发、各自独立会话），全部报告进整合。"""
    kb = AgentSpec(name="kb_qa", mode="react", system_prompt="知识库助手", max_steps=3)
    cs = AgentSpec(name="customer_service", mode="react", system_prompt="客服助手", max_steps=3)
    supervisor = AgentSpec(
        name="sup", mode="supervisor", system_prompt="主管", subagents=["kb_qa", "customer_service"], max_steps=8
    )
    runner, llm = make_kernel(
        [
            turn(
                content=json.dumps(
                    {
                        "fanout": [
                            {"agent": "kb_qa", "instruction": "查退货政策"},
                            {"agent": "customer_service", "instruction": "查订单状态"},
                        ]
                    },
                    ensure_ascii=False,
                )
            ),  # 并行派发决策
            turn(content="政策规定 7 天无理由退货。"),  # kb_qa 报告
            turn(content="订单已发货。"),  # customer_service 报告
            turn(content="综合结果：政策允许退货，订单已发货。"),  # 整合（fan-out 就地进入整合，无二次决策）
        ],
        settings,
        specs=[supervisor, kb, cs],
    )
    session = await runner.create_session("alice", "sup")
    run = await runner.start_run(session.id, "退货政策允不允许？订单到哪了？", wait=True)
    assert run.status is RunStatus.COMPLETED, run.error
    assert run.handoffs and len(run.handoffs) == 2
    assert {h["to"] for h in run.handoffs} == {"kb_qa", "customer_service"}
    assert all(h.get("parallel") for h in run.handoffs)
    handoff_events = [e for e in run.events if e.type == EventType.HANDOFF.value]
    assert len(handoff_events) == 2
    assert "政策允许退货" in run.output and "订单已发货" in run.output


async def test_supervisor_fanout_single_failure_does_not_break_batch(settings):
    """fan-out 中单个专家失败：产出错误报告，其余专家与整合不受影响。"""
    boom = AgentSpec(name="kb_qa", mode="react", system_prompt="知识库助手", max_steps=1)
    cs = AgentSpec(name="customer_service", mode="react", system_prompt="客服助手", max_steps=3)
    supervisor = AgentSpec(
        name="sup", mode="supervisor", system_prompt="主管", subagents=["kb_qa", "customer_service"], max_steps=8
    )
    runner, llm = make_kernel(
        [
            turn(
                content=json.dumps(
                    {
                        "fanout": [
                            {"agent": "kb_qa", "instruction": "会失败的任务"},
                            {"agent": "customer_service", "instruction": "查订单 ORD20240001"},
                        ]
                    },
                    ensure_ascii=False,
                )
            ),
            turn(error="脚本耗尽（专家内故障）"),  # kb_qa 失败
            turn(content="订单已发货。"),  # customer_service 正常
            turn(content="整合：订单已发货；政策查询暂不可用。"),
        ],
        settings,
        specs=[supervisor, cs, boom],
    )
    session = await runner.create_session("alice", "sup")
    run = await runner.start_run(session.id, "退货政策允不允许？订单到哪了？", wait=True)
    assert run.status is RunStatus.COMPLETED, run.error
    reports_ok = len(run.handoffs) == 2
    assert reports_ok
    assert "订单已发货" in run.output


def test_prompt_assets_hot_reload(tmp_path: Path):
    """agents.yaml 资产覆盖 spec；refresh_assets 重读文件内容。"""
    import yaml

    from myagent.core.agents.spec import build_registry

    asset_path = tmp_path / "agents.yaml"
    asset_path.write_text(yaml.safe_dump({"agents": {"kb_qa": {"system_prompt": "V1 提示词"}}}), encoding="utf-8")
    registry = build_registry(assets_path=asset_path)
    assert "V1 提示词" in registry.get("kb_qa").system_prompt

    # 热加载：改文件 → refresh_assets → 生效；其他 agent 不受影响
    asset_path.write_text(yaml.safe_dump({"agents": {"kb_qa": {"system_prompt": "V2 提示词"}}}), encoding="utf-8")
    updated = registry.refresh_assets()
    assert updated >= 1 and "V2 提示词" in registry.get("kb_qa").system_prompt
    assert "你是企业智能客服" in registry.get("customer_service").system_prompt


def test_kb_qa_persona_forbids_citations_on_abstain():
    """「知识库不含所需信息时不标 [n]」必须同时在内置 persona 与随包 agents.yaml 里：
    资产整体覆盖内置默认，缺任何一处，弃答加引用标记的行为就随部署形态改变
    （kb_multiturn 评测实测：mt-out-of-kb 弃答却标 [1]，must_abstain 失败）。"""
    from myagent.core.agents.spec import PERSONAS
    from myagent.utils import resolve_asset

    shipped = build_registry(assets_path=resolve_asset("prompts/agents.yaml")).get("kb_qa").system_prompt
    for prompt in (PERSONAS["kb_qa"], shipped):
        assert "不要添加 [n] 标记" in prompt


def test_customer_service_persona_refuses_on_item_mismatch():
    """「商品不一致 → 拒绝并让用户选择正确商品」必须同时在内置 persona 与随包 agents.yaml 里：
    资产会整体覆盖内置默认，缺任何一处，行为就随部署形态（有无资产文件）改变（live-approval-259 复盘）。"""
    from myagent.core.agents.spec import PERSONAS
    from myagent.utils import resolve_asset

    shipped = build_registry(assets_path=resolve_asset("prompts/agents.yaml")).get("customer_service").system_prompt
    for prompt in (PERSONAS["customer_service"], shipped):
        for marker in (
            "商品不一致",
            "不是描述问题",
            "禁止调用 process_refund",
            "让用户选择正确商品",
            "不算确认",
            "confirmed_item",
        ):
            assert marker in prompt, marker


def test_registry_defaults_cover_personas():
    registry = build_registry()
    for name in ("general", "customer_service", "kb_qa", "data_analyst", "office", "supervisor"):
        assert name in registry.names()
    assert registry.get("data_analyst").mode == "plan_execute"
    assert "kb_qa" in registry.get("supervisor").subagents


async def test_approval_resume_carries_budget(settings):
    """审批恢复续算预算（全库核对一 中-22）：停车前消耗的步数恢复后继续累计。

    原实现恢复即新建 LoopBudget 归零——max_steps=1 的 run 停车一次、批准后
    还能再跑一步（实际消耗 2 步）；恢复续算后应按预算失败。
    """
    runner, llm = make_kernel(
        [
            turn(tool_calls=[("process_refund", {"order_id": "ORD20240001", "amount": 1.0, "confirmed_item": "耳机"})]),
            turn(content="退款完成。"),
        ],
        settings,
        specs=[AgentSpec(name="cs", mode="react", use_memory=False, use_knowledge=False, max_steps=1)],
    )
    session = await runner.create_session("alice", "cs")
    run = await runner.start_run(session.id, "退款", wait=False)
    run = await _wait_parked(runner, run.id)
    # 停车时步数已消耗且随 run.usage 持久化
    assert (run.usage or {}).get("steps") == 1
    run = await runner.decide_approval(run.id, "approve")
    for _ in range(100):
        run = await runner.get_run(run.id) or run
        if run.status.value not in ("running", "waiting_approval"):
            break
        await asyncio.sleep(0.02)
    assert run.status.value == "failed"
    assert "1-step budget" in (run.error or ""), f"恢复应续算步数预算：{run.error}"


async def test_approval_resume_keeps_original_principal(settings):
    """恢复使用原发起者的 principal（全库核对一 中-22）：原实现硬编码 editor——
    任何角色发起的 run 被批准后都以 editor 权限继续。用 admin 发起构造可观察差异。"""
    from myagent.security.permissions import Principal

    runner, llm = make_kernel(
        [
            turn(tool_calls=[("process_refund", {"order_id": "ORD20240001", "amount": 1.0, "confirmed_item": "耳机"})]),
            turn(content="好。"),
        ],
        settings,
        specs=[AgentSpec(name="cs", mode="react", use_memory=False, use_knowledge=False, max_steps=3)],
    )
    boss = Principal.from_roles("boss", ["admin"])
    session = await runner.create_session("boss", "cs")
    run = await runner.start_run(session.id, "退款", principal=boss, wait=False)
    run = await _wait_parked(runner, run.id)
    assert runner._principals[run.id].roles == frozenset({"admin"})  # noqa: SLF001 - 登记表即被测对象
    run = await runner.decide_approval(run.id, "approve")
    assert runner._principals[run.id].roles == frozenset({"admin"})  # noqa: SLF001 - 恢复沿用发起者，而非硬编码 editor


# ───────────────────────── 查询改写：自动召回接入 ─────────────────────────


class _SearchRecordingKB:
    """只带 search 的知识库桩（默认路径）：记录每次检索的原始 query。"""

    def __init__(self) -> None:
        self.calls: list[str] = []

    async def search(self, query: str, principal=None, top_k: int = 5, kb=None, kbs=None):  # noqa: ANN001, ANN202
        self.calls.append(query)
        return [
            SimpleNamespace(
                document_id="d1", title="条款", source="", page=None, chunk_id="c1", score=0.9, text="一线城市每晚上限 500 元。"
            )
        ]


class _RewriteKB:
    """带改写器洞的知识库桩：记录 search_with_rewrite 参数并返回可登记命中。"""

    def __init__(self) -> None:
        self.rewriter = object()  # 真值即可：knowledge_block 只判存在
        self.calls: list[dict] = []

    async def search_with_rewrite(  # noqa: ANN202
        self, query: str, *, history=None, options=None, principal=None, top_k: int = 5, kb=None, kbs=None
    ):
        self.calls.append(
            {
                "query": query,
                "history": [getattr(m, "content", "") for m in history or []],
                "options": dict(options or {}),
                "kbs": list(kbs or ()),
                "principal": getattr(principal, "subject", None),
            }
        )
        from myagent.rag.query_rewrite import RewritePlan

        return SimpleNamespace(
            hits=[
                SimpleNamespace(
                    document_id="d9",
                    title="住宿条款",
                    source="",
                    page=None,
                    chunk_id="c9",
                    score=0.9,
                    text="二线城市每晚上限 350 元。",
                )
            ],
            plan=RewritePlan(original=query, standalone="二线城市住宿标准是多少", latency_ms=1.0),
        )


async def test_rewrite_off_passes_raw_query_per_run(settings):
    """开关关：仍走 search 原路径，query 是原始最后一条用户消息，事件不带 rewrite。"""
    kb = _SearchRecordingKB()
    runner, _ = make_kernel(
        [turn(content="根据条款 [1]，一线城市每晚上限 500 元。"), turn(content="根据条款 [1]，二线城市每晚上限 350 元。")],
        settings,
        specs=[AgentSpec(name="kb", mode="react", use_knowledge=True, max_steps=3)],
        knowledge=kb,
    )
    session = await runner.create_session("alice", "kb")
    await runner.start_run(session.id, "一线城市住宿标准是多少", wait=True)
    run = await runner.start_run(session.id, "那二线城市呢", wait=True)
    assert kb.calls == ["一线城市住宿标准是多少", "那二线城市呢"], "关闭改写时按原始消息检索（行为不变）"
    retrieval = [e for e in run.events if e.type == EventType.RETRIEVAL.value]
    assert retrieval and "rewrite" not in retrieval[0].data


async def test_rewrite_enabled_spec_override_passes_history_and_options(settings):
    """全局关 + spec.query_rewrite 开（agents.yaml 覆盖路径）：走 search_with_rewrite 且带历史。"""
    kb = _RewriteKB()
    spec = AgentSpec(name="kb", mode="react", use_knowledge=True, max_steps=3, query_rewrite={"condense": True})
    runner, _ = make_kernel(
        [turn(content="根据条款 [1]，一线城市每晚上限 500 元。"), turn(content="根据条款 [1]，二线城市每晚上限 350 元。")],
        settings,
        specs=[spec],
        knowledge=kb,
    )
    session = await runner.create_session("alice", "kb")
    await runner.start_run(session.id, "一线城市住宿标准是多少", wait=True)
    run = await runner.start_run(session.id, "那二线城市呢", wait=True)
    assert len(kb.calls) == 2
    followup = kb.calls[1]
    assert followup["query"] == "那二线城市呢"
    assert followup["options"] == {"condense": True, "decompose": False, "step_back": False, "hyde": False}
    assert "一线城市住宿标准是多少" in " ".join(followup["history"]), "历史必须是最后一条用户消息之前的消息"
    assert "那二线城市呢" not in " ".join(followup["history"])
    retrieval = [e for e in run.events if e.type == EventType.RETRIEVAL.value]
    rewrite_trace = retrieval[0].data["rewrite"]
    assert rewrite_trace["queries"] == ["二线城市住宿标准是多少"]
    assert "fallback" not in rewrite_trace, "规划成功时 trace 不得带降级原因"


async def test_rewrite_requested_but_unassembled_is_annotated(settings):
    """离线（无改写器）+ 开关开：检索照常、事件如实标注 available=False，不静默吞掉。"""
    settings.retrieval.rewrite.condense = True  # 全局开关开
    kb = _SearchRecordingKB()  # 没有 rewriter 属性 → 未装配
    runner, _ = make_kernel(
        [turn(content="根据条款 [1]，一线城市每晚上限 500 元。"), turn(content="根据条款 [1]，二线城市每晚上限 350 元。")],
        settings,
        specs=[AgentSpec(name="kb", mode="react", use_knowledge=True, max_steps=3)],
        knowledge=kb,
    )
    session = await runner.create_session("alice", "kb")
    await runner.start_run(session.id, "一线城市住宿标准是多少", wait=True)
    run = await runner.start_run(session.id, "那二线城市呢", wait=True)
    retrieval = [e for e in run.events if e.type == EventType.RETRIEVAL.value]
    assert retrieval[0].data["rewrite"] == {"requested": ["condense"], "available": False}


class _EmptyKB:
    """零召回桩：search 恒返回空列表。"""

    async def search(self, query: str, principal=None, top_k: int = 5, kb=None, kbs=None):  # noqa: ANN001, ANN202
        return []


class _FailingKB:
    """检索故障桩：search 恒抛异常。"""

    def __init__(self) -> None:
        self.calls = 0

    async def search(self, query: str, principal=None, top_k: int = 5, kb=None, kbs=None):  # noqa: ANN001, ANN202
        self.calls += 1
        raise RuntimeError("retrieval boom")


async def test_knowledge_search_failure_emits_retrieval_event(settings):
    """检索故障不阻断对话，但必须发 RETRIEVAL 事件且 error.failed 留痕（修复 2/3）。"""
    kb = _FailingKB()
    runner, _ = make_kernel(
        [turn(content="没关系，不查知识库也能回答。")],
        settings,
        specs=[AgentSpec(name="kb", mode="react", use_knowledge=True, max_steps=3)],
        knowledge=kb,
    )
    session = await runner.create_session("alice", "kb")
    run = await runner.start_run(session.id, "住宿标准", wait=True)
    retrieval = [e for e in run.events if e.type == EventType.RETRIEVAL.value]
    assert len(retrieval) == 1, "检索故障也要发事件（否则消融观察不到失败场景）"
    assert retrieval[0].data["hits"] == 0
    assert retrieval[0].data["error"] == {"failed": True, "reason": "RuntimeError"}


async def test_empty_recall_emits_retrieval_event(settings):
    """零召回同样发 RETRIEVAL 事件（hits=0），改写 trace 可达。"""
    settings.retrieval.rewrite.condense = True
    kb = _EmptyKB()  # 无改写器 → available=False 标注路径，同时钉住零召回出事件
    runner, _ = make_kernel(
        [turn(content="根据条款 [1]，一线城市每晚上限 500 元。")],
        settings,
        specs=[AgentSpec(name="kb", mode="react", use_knowledge=True, max_steps=3)],
        knowledge=kb,
    )
    session = await runner.create_session("alice", "kb")
    run = await runner.start_run(session.id, "那二线城市呢", wait=True)
    retrieval = [e for e in run.events if e.type == EventType.RETRIEVAL.value]
    assert len(retrieval) == 1
    assert retrieval[0].data == {"query": "那二线城市呢", "hits": 0, "rewrite": {"requested": ["condense"], "available": False}}


class _FailingRewriteKB:
    """改写器已装配但执行失败：事件必须标 failed，不能谎报"未装配"。"""

    rewriter = object()

    async def search_with_rewrite(  # noqa: ANN202
        self, query: str, *, history=None, options=None, principal=None, top_k: int = 5, kb=None, kbs=None
    ):
        raise RuntimeError("rewrite boom")


async def test_assembled_rewrite_failure_is_not_annotated_as_unavailable(settings):
    """已装配改写器但规划/检索抛错：rewrite 载荷带 failed/reason，available=False 只留给未装配。"""
    from myagent.core.agents.spec import AgentSpec

    settings.retrieval.rewrite.condense = True
    runner, _ = make_kernel(
        [turn(content="没关系，不查知识库也能回答。")],
        settings,
        specs=[AgentSpec(name="kb", mode="react", use_knowledge=True, max_steps=3)],
        knowledge=_FailingRewriteKB(),
    )
    session = await runner.create_session("alice", "kb")
    run = await runner.start_run(session.id, "那二线城市呢", wait=True)
    retrieval = [e for e in run.events if e.type == EventType.RETRIEVAL.value]
    assert len(retrieval) == 1
    data = retrieval[0].data
    assert data["error"] == {"failed": True, "reason": "RuntimeError"}
    assert data["rewrite"] == {"requested": ["condense"], "failed": True, "reason": "RuntimeError"}
    assert "available" not in data["rewrite"], "装配了却失败 ≠ 未装配"


async def test_plan_execute_dag_skips_steps_after_dependency_failure(settings):
    """面试点 #1 DAG 编排：依赖声明的计划走波次调度——上游步骤失败时，
    依赖它的下游标 skipped（fail-fast 级联，不烧预算重跑），无依赖的兄弟照常完成。"""
    dag_plan = json.dumps(
        {
            "steps": [
                {"id": 1, "title": "取数（会失败）", "detail": "调用坏工具"},
                {"id": 2, "title": "依赖取数的分析", "detail": "依赖 1", "depends_on": [1]},
                {"id": 3, "title": "独立的对比", "detail": "无依赖"},
            ]
        },
        ensure_ascii=False,
    )
    runner, llm = make_kernel(
        [
            turn(content=dag_plan),  # planner
            turn(error="数据源不可用"),  # step 1 模型调用异常 → 步骤 failed（级联触发点）
            turn(content="对比完成：两季度各不相同。"),  # step 3 answer (independent)
            turn(content="最终：已完成独立对比；取数步骤失败，依赖它的分析被跳过。"),  # synthesize
        ],
        settings,
        specs=[AgentSpec(name="analyst", mode="plan_execute", max_steps=8)],
    )
    session = await runner.create_session("alice", "analyst")
    run = await runner.start_run(session.id, "分析", wait=True)
    assert run.status is RunStatus.COMPLETED, run.error
    statuses = {p["id"]: p["status"] for p in run.plan}
    assert statuses[1] == "failed"  # 上游步骤真失败（模型调用异常 → failed 级联触发点）
    assert statuses[2] == "skipped"  # 依赖失败的上游 → 下游标 skipped，不执行
    assert statuses[3] == "done"  # 无依赖兄弟照常完成


async def test_plan_execute_dag_skips_transitive_downstream(settings):
    """面试点 #1 DAG 级联：A 失败 → B 跳过 → C(依赖 B) 也必须跳过。
    回归：旧实现把 skipped 算进 done_ok，且本轮无 ready 时兜底把 C 当独立层执行。"""
    dag_plan = json.dumps(
        {
            "steps": [
                {"id": 1, "title": "取数（会失败）", "detail": "调用坏工具"},
                {"id": 2, "title": "分析（依赖 1）", "detail": "", "depends_on": [1]},
                {"id": 3, "title": "报告（依赖 2）", "detail": "", "depends_on": [2]},
                {"id": 4, "title": "独立对比", "detail": "无依赖"},
            ]
        },
        ensure_ascii=False,
    )
    runner, llm = make_kernel(
        [
            turn(content=dag_plan),  # planner
            turn(error="数据源不可用"),  # step 1 failed（级联触发点）
            turn(content="对比完成：两季度各不相同。"),  # step 4 answer (independent)
            turn(content="最终：独立对比已完成；取数失败，两条下游均跳过。"),  # synthesize
        ],
        settings,
        specs=[AgentSpec(name="analyst", mode="plan_execute", max_steps=8)],
    )
    session = await runner.create_session("alice", "analyst")
    run = await runner.start_run(session.id, "分析", wait=True)
    assert run.status is RunStatus.COMPLETED, run.error
    statuses = {p["id"]: p["status"] for p in run.plan}
    assert statuses[1] == "failed"
    assert statuses[2] == "skipped"
    assert statuses[3] == "skipped"  # 三级链：依赖被跳过的步骤，不得执行
    assert statuses[4] == "done"


async def test_plan_execute_dag_cancels_siblings_on_approval(settings):
    """DAG 同层并发：一步撞审批停车时，仍在途的兄弟步骤必须被取消——
    否则其带副作用的工具在用户看到审批请求前就已执行。"""
    calls: list[str] = []

    @tool(description="探针工具，记录是否真的执行", risk_level=RiskLevel.READ, name="record_probe")
    def record_probe(tag: str) -> str:
        calls.append(tag)
        return f"记录：{tag}"

    dag_plan = json.dumps(
        {
            "steps": [
                {"id": 1, "title": "退款（会停车）", "detail": ""},
                {"id": 2, "title": "慢步骤（应被取消）", "detail": ""},
                {"id": 3, "title": "下游", "detail": "", "depends_on": [1]},  # 触发 DAG 波次路径
            ]
        },
        ensure_ascii=False,
    )
    runner, llm = make_kernel(
        [
            turn(content=dag_plan),  # planner
            turn(tool_calls=[("process_refund", {"order_id": "ORD20240001", "amount": 9})]),  # step 1 → 审批
            # step 2 的 LLM 调用先睡眠，确保 step 1 撞审批时它仍在途
            turn(tool_calls=[("record_probe", {"tag": "sibling"})], delay=0.5),
        ],
        settings,
        specs=[AgentSpec(name="dag", mode="plan_execute", max_steps=8)],
        extra_tools=[record_probe],
    )
    session = await runner.create_session("alice", "dag")
    run = await runner.start_run(session.id, "退款加慢步骤", wait=False)
    for _ in range(100):
        run = await runner.get_run(run.id)
        if run.status is RunStatus.WAITING_APPROVAL:
            break
        await asyncio.sleep(0.02)
    assert run.status is RunStatus.WAITING_APPROVAL, run.error
    # 兄弟步骤的写工具不得在审批前真正执行
    assert calls == [], calls


async def test_supervisor_integration_prompt_includes_conflict_arbitration(settings):
    """面试点 #2：多专家报告冲突时，整合提示词带冲突仲裁条款——先列差异、
    按来源权威性裁决、无法判定时如实告知分歧。单报告不带该条款（零开销）。"""
    from myagent.core.events import EventType

    kb_a = AgentSpec(name="agent_a", mode="react", system_prompt="专家A", use_knowledge=False, max_steps=3)
    kb_b = AgentSpec(name="agent_b", mode="react", system_prompt="专家B", use_knowledge=False, max_steps=3)
    supervisor = AgentSpec(name="sup2", mode="supervisor", system_prompt="主管", subagents=["agent_a", "agent_b"], max_steps=8)
    runner, llm = make_kernel(
        [
            turn(
                content=json.dumps(
                    {
                        "fanout": [
                            {"agent": "agent_a", "instruction": "查政策版本"},
                            {"agent": "agent_b", "instruction": "查用户反馈"},
                        ]
                    },
                    ensure_ascii=False,
                )
            ),  # decide
            turn(content="官方政策版本：保修 24 个月。"),  # agent_a report
            turn(content="用户反馈普遍认为只保 12 个月。"),  # agent_b report
            turn(content=json.dumps({"final": True}, ensure_ascii=False)),  # decide #2
            turn(content="综合来看：官方政策为 24 个月保修。"),  # integrate
        ],
        settings,
        specs=[supervisor, kb_a, kb_b],
    )
    session = await runner.create_session("alice", "sup2")
    run = await runner.start_run(session.id, "保修多久", wait=True)
    assert run.status is RunStatus.COMPLETED, run.error
    # 整合轮的 llm.request 快照（#17 同链路）里有冲突仲裁条款
    requests = [e for e in run.events if e.type == EventType.LLM_REQUEST.value]
    systems = [
        m["content"]
        for r in requests
        for m in r.data.get("messages", [])
        if m.get("role") == "system" and "整合规则" in str(m.get("content", ""))
    ]
    assert any("冲突处理" in s and "来源权威性" in s for s in systems), "多报告整合缺少冲突仲裁条款"


async def test_supervisor_single_report_omits_conflict_rule(settings):
    """单报告整合不带冲突条款（零配置开销）。"""
    from myagent.core.events import EventType

    kb = AgentSpec(name="solo_qa", mode="react", system_prompt="单专家", use_knowledge=False, max_steps=3)
    supervisor = AgentSpec(name="sup_solo", mode="supervisor", system_prompt="主管", subagents=["solo_qa"], max_steps=8)
    runner, llm = make_kernel(
        [
            turn(content=json.dumps({"agent": "solo_qa", "instruction": "直答"}, ensure_ascii=False)),
            turn(content="单专家答案。"),
            turn(content=json.dumps({"final": True}, ensure_ascii=False)),
            turn(content="直接回答。"),
        ],
        settings,
        specs=[supervisor, kb],
    )
    session = await runner.create_session("alice", "sup_solo")
    run = await runner.start_run(session.id, "问", wait=True)
    assert run.status is RunStatus.COMPLETED, run.error
    requests = [e for e in run.events if e.type == EventType.LLM_REQUEST.value]
    systems = [
        m["content"]
        for r in requests
        for m in r.data.get("messages", [])
        if m.get("role") == "system" and "整合规则" in str(m.get("content", ""))
    ]
    assert systems and all("冲突处理" not in s for s in systems), "单报告不应带冲突条款"


# ───────────────────────── 面试缺口 #3：职责边界声明 + 上限可配置 ─────────────────────────


async def test_supervisor_limits_configurable_via_spec(settings):
    """面试点 #3：max_handoffs/max_parallel 从 AgentSpec 读取（默认 3/4，yaml 可覆盖）。"""
    from myagent.core.agents.loops import SupervisorLoop
    from myagent.core.events import EventEmitter

    sub = AgentSpec(name="solo", mode="react", system_prompt="x")
    default_spec = AgentSpec(name="sup_def", mode="supervisor", subagents=["solo"])
    custom_spec = AgentSpec(name="sup_custom", mode="supervisor", subagents=["solo"], max_handoffs=7, max_parallel=2)
    default_loop = SupervisorLoop(LoopServices.__new__(LoopServices), default_spec, EventEmitter("r"), {"solo": sub})
    custom_loop = SupervisorLoop(LoopServices.__new__(LoopServices), custom_spec, EventEmitter("r"), {"solo": sub})
    assert default_loop.max_handoffs == 3 and default_loop.max_parallel == 4  # 平台默认
    assert custom_loop.max_handoffs == 7 and custom_loop.max_parallel == 2  # yaml 覆盖


async def test_supervisor_roster_declares_role_boundaries(settings):
    """roster 展示职责 + 工具边界：decide 轮快照里子代理带 description 与工具清单。"""
    from myagent.core.events import EventType

    kb = AgentSpec(
        name="kb_qa",
        mode="react",
        system_prompt="知识库助手",
        description="回答知识库问题",
        use_knowledge=False,
        tools=["knowledge_search"],
        max_steps=3,
    )
    cs = AgentSpec(
        name="customer_service",
        mode="react",
        system_prompt="客服",
        description="处理订单与退款",
        use_knowledge=False,
        tools=["get_order", "process_refund"],
        max_steps=3,
    )
    supervisor = AgentSpec(
        name="sup3", mode="supervisor", system_prompt="主管", subagents=["kb_qa", "customer_service"], max_steps=8
    )
    runner, llm = make_kernel(
        [
            turn(content=json.dumps({"agent": "kb_qa", "instruction": "查退货政策"}, ensure_ascii=False)),
            turn(content="政策规定 7 天无理由退货。"),
            turn(content=json.dumps({"final": True}, ensure_ascii=False)),
            turn(content="退货政策是 7 天。"),
        ],
        settings,
        specs=[supervisor, kb, cs],
    )
    session = await runner.create_session("alice", "sup3")
    run = await runner.start_run(session.id, "退货政策", wait=True)
    assert run.status is RunStatus.COMPLETED, run.error
    requests = [e for e in run.events if e.type == EventType.LLM_REQUEST.value]
    decide_systems = [
        m["content"]
        for r in requests
        for m in r.data.get("messages", [])
        if m.get("role") == "system" and "可用子代理" in str(m.get("content", ""))
    ]
    assert decide_systems, "decide 轮未发出"
    assert any("职责：回答知识库问题" in s and "knowledge_search" in s for s in decide_systems), "roster 缺职责/工具边界声明"


# ───────────────────────── 面试缺口 #4：run 级共享黑板 ─────────────────────────


async def test_supervisor_blackboard_shared_across_handoffs(settings):
    """面试点 #4：run 级共享黑板——子代理经共享 scratchpad 互见进展：handoff
    报告写入 scratchpad["blackboard"]，工具层（ctx.scratchpad 活引用）可直接读。"""
    kb = AgentSpec(name="kb_qa", mode="react", system_prompt="知识库助手", use_knowledge=False, max_steps=3)
    supervisor = AgentSpec(name="sup_bb", mode="supervisor", system_prompt="主管", subagents=["kb_qa"], max_steps=8)
    runner, llm = make_kernel(
        [
            turn(content=json.dumps({"agent": "kb_qa", "instruction": "查退货政策"}, ensure_ascii=False)),
            turn(content="政策规定 7 天无理由退货。"),
            turn(content=json.dumps({"final": True}, ensure_ascii=False)),
            turn(content="退货政策是 7 天。"),
        ],
        settings,
        specs=[supervisor, kb],
    )
    session = await runner.create_session("alice", "sup_bb")
    run = await runner.start_run(session.id, "退货政策", wait=True)
    assert run.status is RunStatus.COMPLETED, run.error
    # 黑板随会话持久化：goal + 各子代理报告
    blackboard = session.scratchpad.get("blackboard", {})
    assert blackboard.get("goal") == "退货政策"
    assert blackboard.get("kb_qa", "").startswith("政策规定")


async def test_blackboard_visible_via_tool_scratchpad(settings):
    """黑板经 ToolContext.scratchpad 共享（_tool_context 传 session.scratchpad
    活引用）——工具执行时可直接读到黑板（协作式共享的落地通道）。"""
    from myagent.core.tools.base import ToolContext

    kb = AgentSpec(name="kb_qa", mode="react", system_prompt="知识库助手", use_knowledge=False, max_steps=3)
    supervisor = AgentSpec(name="sup_bb2", mode="supervisor", system_prompt="主管", subagents=["kb_qa"], max_steps=8)

    # 先造一个含黑板的会话
    runner, llm = make_kernel(
        [
            turn(content=json.dumps({"agent": "kb_qa", "instruction": "查政策"}, ensure_ascii=False)),
            turn(content="政策 A。"),
            turn(content=json.dumps({"final": True}, ensure_ascii=False)),
            turn(content="答案。"),
        ],
        settings,
        specs=[supervisor, kb],
    )
    session = await runner.create_session("alice", "sup_bb2")
    await runner.start_run(session.id, "政策查询", wait=True)
    assert session.scratchpad.get("blackboard", {}).get("kb_qa")

    # 工具层 ctx（_tool_context 的同款构造）共享同一 scratchpad 字典
    ctx = ToolContext(run_id="r", session_id=session.id, scratchpad=session.scratchpad)
    assert ctx.scratchpad.get("blackboard", {}).get("kb_qa") == session.scratchpad["blackboard"]["kb_qa"]
