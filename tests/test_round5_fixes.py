"""第五轮全库核对回归测试（条目编号对应 list.md，2026-12-01）。

每条对应第五轮清单一个编号；复现口径与该轮审查脚本一致，全部离线。
"""

from __future__ import annotations

from myagent.core.agents.spec import AgentSpec
from myagent.core.events import EventType
from myagent.core.llm.base import LLMChunk, ToolCallDelta, Usage, messages_to_openai
from myagent.core.llm.fake import ScriptedLLM, turn
from myagent.core.runtime.runner import RunStatus

from .test_agent_kernel import REACT_SPEC, make_kernel

# ───────────────────────── 高-1：审批恢复不得放行历史 tool_call id ─────────────────────────


class _IdReusingLLM(ScriptedLLM):
    """每轮工具调用 id 都从 call_0_0 起号（弱模型/本地解析器常见行为）。"""

    async def stream(self, messages: list, params=None):  # noqa: ANN001, ANN202
        self.call_no_offset = -self._cursor
        async for chunk in super().stream(messages, params):
            yield chunk


async def test_resume_does_not_preapprove_historical_call_ids(settings):
    """停车→批准恢复后，模型复用旧 id 的新危险调用必须再次停车而不是静默执行。

    修复前：_execute_resumed 把历史全部 tool_call id 放进 ctx.approved——id 复用
    的模型在 1 次批准后即可免审批再次执行退款（实测执行 2 次、run completed、
    approval.required 只有 1 条）。修复后与唯一 id 行为一致：第二次停车。
    """
    script = [
        turn(tool_calls=[("process_refund", {"order_id": "ORD-1", "amount": 1.0})]),
        turn(tool_calls=[("process_refund", {"order_id": "ORD-2", "amount": 2.0})]),
        turn(content="done"),
    ]
    runner, _ = make_kernel([], settings, specs=[REACT_SPEC])
    runner.services.router.llm_instance = _IdReusingLLM(script)
    executed: list[dict] = []
    tool_obj = runner.services.registry.get("process_refund")
    original_fn = tool_obj.fn
    tool_obj.fn = lambda **kw: (executed.append(kw), original_fn(**kw))[1]

    session = await runner.create_session("alice", "cs")
    run = await runner.start_run(session.id, "退款", wait=True)
    assert run.status is RunStatus.WAITING_APPROVAL and not executed
    await runner.decide_approval(run.id, "approve")
    await runner.wait_for_run(run.id)
    run = await runner.get_run(run.id)
    approvals = [e for e in run.events if e.type == EventType.APPROVAL_REQUIRED.value]
    # 关键断言：复用的 id 不得放行——第二次退款必须停车等审批、只真实执行过一次
    assert len(executed) == 1, executed
    assert len(approvals) == 2, [e.data for e in approvals]
    assert run.status is RunStatus.WAITING_APPROVAL

# ───────────────────────── 高-2# ：截断的工具参数回传模型自纠错 ─────────────────────────


class _TruncatedArgsLLM(ScriptedLLM):
    """第 1 轮工具参数被截断成非法 JSON（finish_reason=length）；第 2 轮自纠错重发。"""

    async def stream(self, messages: list, params=None):  # noqa: ANN001, ANN202
        self.calls.append(messages_to_openai(messages))
        self._cursor += 1
        if len(self.calls) == 1:
            yield LLMChunk(tool_calls=[ToolCallDelta(index=0, id="call_t0", name="get_order")])
            yield LLMChunk(tool_calls=[ToolCallDelta(index=0, arguments='{"order_id": "ORD2024')])
            yield LLMChunk(finish_reason="length", usage=Usage(input_tokens=10, output_tokens=5))
        elif len(self.calls) == 2:
            yield LLMChunk(tool_calls=[ToolCallDelta(index=0, id="call_t1", name="get_order")])
            yield LLMChunk(tool_calls=[ToolCallDelta(index=0, arguments='{"order_id": "ORD20240001"}')])
            yield LLMChunk(finish_reason="tool_calls", usage=Usage(input_tokens=10, output_tokens=5))
        else:
            yield LLMChunk(delta_content="已发货")
            yield LLMChunk(finish_reason="stop", usage=Usage(input_tokens=10, output_tokens=5))


async def test_malformed_tool_arguments_become_model_visible_failures(settings):
    """参数不是合法 JSON 时返回 failed 工具结果让模型自纠错，而不是整个 run 失败。

    修复前：registry.invoke 对 raw_arguments 解析失败 raise ValueError（不在
    except 元组里），穿透 run_tools 让 run 直接 failed——模型零自纠错机会（实测
    模型只被调用 1 次、0 条 tool.result）。
    """
    runner, _ = make_kernel([], settings, specs=[REACT_SPEC])
    llm = _TruncatedArgsLLM([])
    runner.services.router.llm_instance = llm
    session = await runner.create_session("alice", "cs")
    run = await runner.start_run(session.id, "查订单", wait=True)
    assert run.status is RunStatus.COMPLETED, run.error
    assert run.output == "已发货"
    assert len(llm.calls) == 3  # 截断轮 → 自纠错轮 → 最终回答轮
    results = [e for e in run.events if e.type == EventType.TOOL_RESULT.value]
    assert len(results) == 2
    assert results[0].data["success"] is False
    assert "JSON" in results[0].data["output"]
    assert results[1].data["success"] is True

# ───────────────────────── 高-3# ：子代理配置错误快速失败 ─────────────────────────


async def test_unknown_subagent_fails_before_run_creation(settings):
    """supervisor spec 引用不存在的子代理名：start_run 在落 run 行之前抛错。

    修复前：create_run + 用户消息先落库、子代理解析在后——KeyError 让任务在
    后台死亡，留下永久 running 的孤儿 run（3 次后会话 429 且无法取消）。
    """
    bad = AgentSpec(name="sup", mode="supervisor", subagents=["ghost_agent"], use_memory=False, use_knowledge=False)
    runner, _ = make_kernel([turn(content="x")], settings, specs=[bad])
    session = await runner.create_session("alice", "sup")
    for i in range(3):
        try:
            await runner.start_run(session.id, f"hi {i}")
        except ValueError as exc:
            assert "ghost_agent" in str(exc)
    runs = await runner.list_runs(session.id)
    assert runs == [], "配置错误的 run 不得留下孤儿行"
    assert len((await runner.get_session(session.id)).messages) == 0  # 用户消息也不落库（本轮对话从未开始）


async def test_refresh_assets_rejects_unknown_subagents(settings, tmp_path, caplog):
    """agents.yaml 把 supervisor 的 subagents 改成不存在的名字：覆盖被拒绝并告警，
    而不是静默注入会让每次 /chat 挂起的配置。"""
    import logging

    from myagent.core.agents.spec import AgentRegistry, build_registry

    asset = tmp_path / "agents.yaml"
    asset.write_text("agents:\n  supervisor:\n    subagents: [ghost_agent]\n", encoding="utf-8")
    registry: AgentRegistry = build_registry(assets_path=asset)
    with caplog.at_level(logging.WARNING, logger="myagent.core.agents.spec"):
        registry.refresh_assets()
    assert registry.get("supervisor").subagents != ["ghost_agent"]
    assert "ghost_agent" in caplog.text
