"""全库核对第三轮（list.md）修复回归测试。

每条对应 list.md 的编号；标签说明见 todo.md「全库核对」两节同款口径。
"""

import asyncio

from myagent.core.agents.spec import AgentSpec
from myagent.core.events import EventType
from myagent.core.runtime.runner import RunStatus
from tests.test_agent_kernel import make_kernel, turn

_PLAN_JSON_V1 = '{"steps":[{"id":1,"title":"退款ORD-1","detail":"调用退款工具"},{"id":2,"title":"汇总","detail":"总结结果"}]}'
_PLAN_JSON_V2 = '{"steps":[{"id":1,"title":"新任务第一步"}]}'


async def _wait_park(runner, run_id: str):
    for _ in range(300):
        run = await runner.get_run(run_id)
        if run.status is RunStatus.WAITING_APPROVAL:
            return run
        await asyncio.sleep(0.02)
    raise AssertionError(f"run 未停车：{run.status} {run.error}")


async def _wait_terminal(runner, run_id: str):
    for _ in range(500):
        run = await runner.get_run(run_id)
        if run.status not in (RunStatus.RUNNING,):
            return run
        await asyncio.sleep(0.02)
    raise AssertionError("run 未到终态")


async def test_cancelled_plan_run_clears_recovery_snapshot(settings):
    """高-1：plan_execute 停车 run 被取消后，恢复快照必须清掉——同会话下一个
    不相关 run 不得误入恢复分支（原实现会拿旧退款计划续跑新任务）。"""
    runner, llm = make_kernel(
        [
            turn(content=_PLAN_JSON_V1),  # run1: 规划
            turn(tool_calls=[("process_refund", {"order_id": "ORD-1", "amount": 99})]),  # run1: 步骤1 → 停车
            turn(content=_PLAN_JSON_V2),  # 若 run2 被劫持进"恢复"则不会消费这条
            turn(content="新任务步骤完成"),
            turn(content="新任务最终答复"),
        ],
        settings,
        specs=[AgentSpec(name="analyst", mode="plan_execute", max_steps=8)],
    )
    session = await runner.create_session("alice", "analyst")
    run1 = await runner.start_run(session.id, "把订单 ORD-1 退款 99 元", run_id="run-r3-1")
    run1 = await _wait_park(runner, run1.id)
    assert await runner.request_cancel(run1.id) is True
    run1 = await _wait_terminal(runner, run1.id)
    assert run1.status is RunStatus.CANCELLED

    stored = await runner.get_session(session.id)
    assert "plan_execute" not in (stored.scratchpad or {}), "取消后恢复快照应被清理"

    run2 = await runner.start_run(session.id, "今天天气怎么样？", run_id="run-r3-2")
    run2 = await _wait_terminal(runner, run2.id)
    assert run2.status is RunStatus.COMPLETED, run2.error
    types = [e.type for e in run2.events]
    assert EventType.PLAN_CREATED.value in types, "新任务必须重新规划（不得误入恢复分支）"
    assert EventType.APPROVAL_REQUIRED.value not in types, "新任务不得再触达旧退款步骤"
    assert run2.output == "新任务最终答复"


async def test_cancelled_supervisor_run_clears_recovery_snapshot(settings):
    """高-1（supervisor 变体）：停车取消后 scratchpad 不残留 inflight 子代理快照。"""
    supervisor_spec = AgentSpec(
        name="sup",
        mode="supervisor",
        system_prompt="主管",
        use_memory=False,
        use_knowledge=False,
        subagents=["helper"],
        max_steps=8,
    )
    helper_spec = AgentSpec(name="helper", mode="react", system_prompt="专家", use_memory=False, use_knowledge=False)
    runner, _llm = make_kernel(
        [
            turn(content='{"agent": "helper", "instruction": "处理退款"}'),  # decide → handoff
            turn(tool_calls=[("process_refund", {"order_id": "ORD-9", "amount": 50})]),  # 子代理 → 停车
            turn(content='{"final": true}'),  # （取消后）新 run 的主管决策
            turn(content="整合后的最终答复"),
        ],
        settings,
        specs=[supervisor_spec, helper_spec],
    )
    session = await runner.create_session("alice", "sup")
    run1 = await runner.start_run(session.id, "退款", run_id="run-r3-sup1")
    run1 = await _wait_park(runner, run1.id)
    assert await runner.request_cancel(run1.id) is True
    run1 = await _wait_terminal(runner, run1.id)
    assert run1.status is RunStatus.CANCELLED

    stored = await runner.get_session(session.id)
    assert "supervisor" not in (stored.scratchpad or {}), "取消后 inflight 快照应被清理"

    run2 = await runner.start_run(session.id, "随便聊聊天气", run_id="run-r3-sup2")
    run2 = await _wait_terminal(runner, run2.id)
    assert run2.status is RunStatus.COMPLETED, run2.error
    types = [e.type for e in run2.events]
    assert EventType.APPROVAL_REQUIRED.value not in types, "新任务不得再触达旧退款调用"
    assert run2.output == "整合后的最终答复", "新任务必须重新走主管决策（快照残留时会直接续跑旧子代理）"
