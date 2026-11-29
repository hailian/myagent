"""Scenario 4 — 自动化办公：邮件草稿与日程创建（写操作确认后执行）。

Run:  python examples/office.py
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


async def main() -> None:
    settings = Settings(_env_file=None)
    state = build_state(settings)
    await startup(state)  # creates the DB schema
    principal = Principal.from_roles("office-user", ["editor"])
    session = await state.runner.create_session("office-user", "office", title="办公助手")
    question = "帮客户 service@acme.cn 写一封售后回执邮件，告知退款已受理，3 个工作日内到账；再帮我创建一个明天上午 10 点的退款复盘会议日程（30 分钟）"
    print(f"用户> {question}\n")
    run = await state.runner.start_run(session.id, question, principal=principal, agent="office")
    deadline = time.monotonic() + 180  # run 卡死时不再无限等待（审计 examples）
    while run.status in (RunStatus.RUNNING, RunStatus.WAITING_APPROVAL) and time.monotonic() < deadline:
        if run.pending_call is not None:
            print(f"  [人工审批] {run.pending_call.name} → 批准（演示）")
            await state.runner.decide_approval(run.id, "approve")
        run = await state.runner.get_run(run.id) or run
        await asyncio.sleep(0.05)
    print(f"助手> {run.output or run.error}")
    await state.services.aclose()


if __name__ == "__main__":
    asyncio.run(main())
