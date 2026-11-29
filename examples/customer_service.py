"""Scenario 1 — 智能客服：订单查询、政策引用、退款人工审批。

Run:  python examples/customer_service.py
（无 API key 时使用离线演示模型，完整走通工具调用与审批链路。）
"""

from __future__ import annotations

import asyncio
import time
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from myagent.config import Settings
from myagent.core.runtime.runner import RunStatus
from myagent.security.permissions import Principal
from myagent.server.state import build_state, startup


async def run_turn(state, subject: str, agent: str, question: str, auto_approve: bool = True) -> None:
    session = await state.runner.create_session(subject, agent, title="客服会话")
    principal = Principal.from_roles(subject, ["editor"])
    print(f"\n{'=' * 62}\n用户> {question}")
    run = await state.runner.start_run(session.id, question, principal=principal, agent=agent)
    deadline = time.monotonic() + 180  # run 卡死时不再无限等待（审计 examples）
    while run.status in (RunStatus.RUNNING, RunStatus.WAITING_APPROVAL) and time.monotonic() < deadline:
        if run.pending_call is not None:
            print(f"  [人工审批] {run.pending_call.name} {run.pending_call.arguments} → {'批准' if auto_approve else '拒绝'}")
            await state.runner.decide_approval(run.id, "approve" if auto_approve else "deny")
        run = await state.runner.get_run(run.id) or run
        await asyncio.sleep(0.05)
    if run.citations:
        for citation in run.citations:
            print(f"  [来源 {citation['index']}] {citation['title']} ({citation.get('source', '')})")
    print(f"客服> {run.output or run.error}")
    print(f"  [steps={run.usage.get('steps')} tools={run.usage.get('tool_calls')} cost=${run.usage.get('cost', 0):.4f}]")


async def main() -> None:
    settings = Settings(_env_file=None)
    state = build_state(settings)
    await startup(state)  # creates the DB schema
    await run_turn(state, "alice", "customer_service", "我的订单 ORD20240001 到哪了？")
    await run_turn(state, "alice", "customer_service", "耳机有质量问题想退款，订单 ORD20240001，退 1299 元")
    await state.services.aclose()


if __name__ == "__main__":
    asyncio.run(main())
