"""Scenario 3 — 数据分析：Plan-and-Execute + 只读 SQL。

Run:  python examples/data_analysis.py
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
from myagent.tools.business import seed_demo_sqlite


async def main() -> None:
    settings = Settings(_env_file=None)
    db_path = Path(settings.data_dir) / "sales_demo.db"
    seed_demo_sqlite(db_path)
    settings.tools.sql_databases = {"default": str(db_path)}
    state = build_state(settings)  # rebuilt so tool settings pick up the database
    state.settings.tools.sql_databases = {"default": str(db_path)}
    await startup(state)  # creates the DB schema（全库核对四 中-18：缺 startup 时全新环境 no such table: sessions）

    session = await state.runner.create_session("analyst", "data_analyst", title="销售分析")
    question = "统计每个商品类别的销量和销售额，找出卖得最好的类别"
    print(f"用户> {question}\n")
    principal = Principal.from_roles("analyst", ["editor"])
    run = await state.runner.start_run(session.id, question, principal=principal, agent="data_analyst")
    deadline = time.monotonic() + 180  # run 卡死时不再无限等待（审计 examples）
    while run.status in (RunStatus.RUNNING, RunStatus.WAITING_APPROVAL) and time.monotonic() < deadline:
        for event in run.events:
            if event.type == "plan.created" and event.data.get("steps"):
                print("计划:", " → ".join(f"{s['title']}" for s in event.data["steps"]))
        run = await state.runner.get_run(run.id) or run
        await asyncio.sleep(0.05)
    print(f"\n分析师> {run.output or run.error}")
    if run.plan:
        print("步骤执行:")
        for step in run.plan:
            print(f"  [{step['status']}] {step['title']}: {step['result'][:80]}")
    await state.services.aclose()


if __name__ == "__main__":
    asyncio.run(main())
