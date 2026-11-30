"""第二轮全库核对（list.md）核心层修复回归测试。

测试归属：runner / loops / resilient / redact / router 等核心条目，
与第一轮既有测试（test_agent_kernel / test_llm / test_platform）互补。
"""

import asyncio

import pytest

from myagent.core.events import EventType
from myagent.core.runtime.runner import RunStatus
from tests.test_agent_kernel import REACT_SPEC, make_kernel, turn


async def _wait_park(runner, run_id: str):
    """轮询直到 run 停车（waiting_approval）。"""
    for _ in range(200):
        run = await runner.get_run(run_id)
        if run.status is RunStatus.WAITING_APPROVAL:
            return run
        await asyncio.sleep(0.02)
    raise AssertionError(f"run 未停车：{run.status}")


async def _wait_terminal(runner, run_id: str):
    for _ in range(200):
        run = await runner.get_run(run_id)
        if run.status in (RunStatus.COMPLETED, RunStatus.FAILED):
            return run
        await asyncio.sleep(0.02)
    raise AssertionError(f"run 未终态：{run.status}")


async def test_stale_tool_call_id_does_not_wedge_run(settings):
    """list.md 高-3：错误的 tool_call_id 必须在原子认领**之前**被拒绝——run 保持
    waiting_approval 可继续审批，而不是卡死 running、占死并发 slot。"""
    runner, _llm = make_kernel(
        [
            turn(tool_calls=[("process_refund", {"order_id": "ORD20240001", "amount": 99})]),
            turn(content="退款已完成，99 元将在 1-3 个工作日内到账。"),
        ],
        settings,
        specs=[REACT_SPEC],
    )
    session = await runner.create_session("alice", "cs")
    run = await runner.start_run(session.id, "退款", wait=False)
    run = await _wait_park(runner, run.id)
    correct_id = run.pending_call.id

    with pytest.raises(ValueError, match="tool_call_id"):
        await runner.decide_approval(run.id, "approve", tool_call_id="call_stale_9_9")
    run = await runner.get_run(run.id)
    assert run.status is RunStatus.WAITING_APPROVAL, f"stale id 楔死了 run：{run.status}"
    assert run.pending_call is not None and run.pending_call.id == correct_id

    # 正确 id 随后仍可正常审批并执行（危险工具恰好执行一次）
    run = await runner.decide_approval(run.id, "approve", tool_call_id=correct_id)
    run = await _wait_terminal(runner, run.id)
    assert run.status is RunStatus.COMPLETED, run.error
    assert EventType.RUN_COMPLETED.value in [e.type for e in run.events]
