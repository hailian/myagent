"""Scenario 2 — 知识库问答：导入文档 → 检索引用回答。

Run:  python examples/kb_qa.py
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

SEED_DOCS = {
    "售后政策": """# 售后政策
## 退货政策
自签收之日起 7 天内，商品未使用且包装完好，可申请无理由退货；定制类商品除外。
退货运费由买家承担，质量问题除外。质量问题请在签收后 48 小时内拍照反馈。
## 退款说明
退款审核通过后 1-3 个工作日原路退回；使用优惠券的订单按实付金额退款。
## 保修政策
数码类产品保修 12 个月；保修期内非人为损坏免费维修，往返运费由商家承担。""",
    "会员权益": """# 会员权益
## 积分规则
每消费 1 元累计 1 积分，积分有效期 12 个月；积分可抵扣现金（100 积分 = 1 元）。
## 会员等级
普通会员 → 白银（年消费 2000 元）→ 黄金（年消费 8000 元）；
黄金会员享免运费与专属客服通道。""",
}


async def main() -> None:
    settings = Settings(_env_file=None)
    state = build_state(settings)
    await startup(state)  # creates the DB schema
    principal = Principal.from_roles("kb-admin", ["editor"])
    knowledge = build_knowledge(settings, state.services.embedder)
    for title, text in SEED_DOCS.items():
        document = await knowledge.ingest_text(text, title=title, kb="support", chunk_size=120, chunk_overlap=30, principal=principal)
        print(f"已导入: {title}（{document.chunk_count} 块）")

    # Make the agent's knowledge_search tool hit the freshly built store.
    state.services.knowledge = knowledge
    state.services.registry.get("knowledge_search").__class__  # noqa: B018 - ensure registered
    state.runner.services.knowledge = knowledge

    session = await state.runner.create_session("alice", "kb_qa", title="知识库问答")
    question = "退货政策具体是怎么规定的？保修多久？"
    print(f"\n用户> {question}")
    run = await state.runner.start_run(session.id, question, principal=principal, agent="kb_qa")
    deadline = time.monotonic() + 180  # run 卡死时不再无限等待（审计 examples）
    while run.status is RunStatus.RUNNING and time.monotonic() < deadline:
        run = await state.runner.get_run(run.id) or run
        await asyncio.sleep(0.05)
    for citation in run.citations:
        marker = "" if citation.get("cited") else "（未被正文引用）"
        print(f"  [来源 {citation['index']}] {citation['title']} (score={citation['score']}){marker}")
    print(f"助手> {run.output}")
    await state.services.aclose()


if __name__ == "__main__":
    asyncio.run(main())
