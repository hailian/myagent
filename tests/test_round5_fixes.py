"""第五轮全库核对回归测试（条目编号对应 list.md，2026-12-01）。

每条对应第五轮清单一个编号；复现口径与该轮审查脚本一致，全部离线。
"""

from __future__ import annotations

from myagent.core.events import EventType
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
