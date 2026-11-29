"""Scenario 5 — 多智能体协作：Supervisor 按需转交专家子代理。

Run:  python examples/supervisor.py
"""

from __future__ import annotations

import asyncio
import time
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from myagent.config import Settings
from myagent.core.runtime.runner import RunStatus
from myagent.rag.service import build_knowledge
from myagent.security.permissions import Principal
from myagent.server.state import build_state, startup

KB_DOC = """# 退款政策
自签收之日起 7 天内可无理由退货；质量问题 15 天内可退，运费商家承担。
退款 1-3 个工作日原路退回。定制商品不支持无理由退货。"""


async def main() -> None:
    settings = Settings(_env_file=None)
    state = build_state(settings)
    await startup(state)  # creates the DB schema
    principal = Principal.from_roles("supervisor-user", ["editor"])

    # 给 kb_qa 子代理一个真实可检索的知识库
    knowledge = build_knowledge(settings, state.services.embedder)
    await knowledge.ingest_text(KB_DOC, title="退款政策", kb="support", chunk_size=120, principal=principal)
    state.services.knowledge = knowledge
    state.runner.services.knowledge = knowledge

    session = await state.runner.create_session("supervisor-user", "supervisor", title="多智能体")
    question = "我想退掉上周买的耳机（订单 ORD20240001，有质量问题），先告诉我政策允不允许，再帮我查一下订单状态"
    print(f"用户> {question}\n")
    run = await state.runner.start_run(session.id, question, principal=principal, agent="supervisor")
    seen_handoffs: set[int] = set()
    deadline = time.monotonic() + 180  # run 卡死时不再无限等待（审计 examples）
    while run.status in (RunStatus.RUNNING, RunStatus.WAITING_APPROVAL) and time.monotonic() < deadline:
        if run.pending_call is not None:
            print(f"  [人工审批] {run.pending_call.name} → 批准（演示）")
            await state.runner.decide_approval(run.id, "approve")
        for event in run.events:
            if event.type == "handoff" and event.seq not in seen_handoffs:
                seen_handoffs.add(event.seq)
                print(f"  [转交] → {event.data['to']}：{event.data.get('instruction', '')[:50]}")
        run = await state.runner.get_run(run.id) or run
        await asyncio.sleep(0.05)
    print(f"\n主管> {run.output or run.error}")
    if run.handoffs:
        print(f"[协作路径] {' → '.join(h['to'] for h in run.handoffs)}")
    await state.services.aclose()


if __name__ == "__main__":
    asyncio.run(main())
