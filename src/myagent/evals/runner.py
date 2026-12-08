"""Evaluation runner: dataset + runner → scored report.

Each case runs in a fresh session against the real runner (same code path as
production, including tools/approval/guardrails), then deterministic scorers
(and optionally the LLM judge) grade it. Results persist through the store so
trends show in the console.
"""

from __future__ import annotations

import time
import uuid
from typing import Any

from ..core.runtime.runner import AgentRunner
from ..core.types import assistant_message, user_message
from ..errors import InvalidInputError
from ..security.permissions import Principal
from ..utils import new_id
from .dataset import EvalDataset, HistoryTurn
from .metrics import JUDGE_PASS_THRESHOLD, CaseResult, LLMJudge, aggregate, score_case
from .quality import ClaimVerifier, assess_quality, quality_pass_failed


class EvalRunner:
    def __init__(self, runner: AgentRunner, *, judge: LLMJudge | None = None, principal: Principal | None = None) -> None:
        self.runner = runner
        self.judge = judge
        self.principal = principal

    async def run(
        self,
        dataset: EvalDataset,
        *,
        agent: str | None = None,
        tags: list[str] | None = None,
        use_judge: bool = False,
    ) -> dict[str, Any]:
        started = time.time()
        eval_id = f"eval_{uuid.uuid4().hex[:10]}"
        results: list[CaseResult] = []
        for case in dataset.filter(tags=tags, agent=agent):
            agent_name = agent or case.agent
            # 用例级 agent 预检（全库核对四 低-28）：未知 agent 原先直传
            # create_session → spec KeyError 未捕获 → 500（与三高-5 对 /chat 的
            # 同类修复不一致）。坏数据集是调用方输入，422 快速失败。
            if agent_name not in self.runner.agents.names():
                raise InvalidInputError(
                    f"dataset case '{case.id}' references unknown agent '{agent_name}'",
                    details={"known": self.runner.agents.names()},
                )
            session = await self.runner.create_session(f"eval:{eval_id}", agent_name, title=f"eval {case.id}")
            if case.history:
                # 多轮用例预置历史（查询改写 condense 的消融入口）：run 启动前把
                # 本轮 query 之前的轮次写进会话——自动召回的 history 通道才能拿到
                await self._seed_history(session, case.history)
            run_id = new_id("run")
            try:
                # extract_memory=False（全库核对六 低项）：评测以一次性 eval:<id> 为主体，
                # 自动抽取的长期记忆没有清理通道、按评测次在 memory.db 里累积（实测
                # delete_session 后仍残留 1 条/次）。评测也不该被记忆注入影响可复现性。
                # 评测取证预登记 + run_id 显式传入：收尾时截留证据台账全文（引用 dict 只带
                # snippet），忠实度复核需要来源正文；finally 取走，异常路径也不残留。
                self.runner.keep_evidence(run_id)
                run = await self.runner.start_run(
                    session.id,
                    case.query,
                    principal=self.principal,
                    agent=agent_name,
                    wait=True,
                    extract_memory=False,
                    run_id=run_id,
                )
                result = score_case(case, run)
                pool = self.runner.take_evidence(run_id)
                # 论点级质量条目（faithfulness/各召回）并入 scores：随 score_json 落库，
                # 历史与对比接口可见；默认只报分，设了 min_* 阈值的条目联动 passed。
                # 顺序固定：忠实度复核 → 召回申诉 → 下方既有 rubric 评审（每用例最多多 2 次调用）。
                grounding_settings = getattr(getattr(self.runner.services, "settings", None), "grounding", None)
                min_support = float(getattr(grounding_settings, "min_support", 0.45))
                verifier = ClaimVerifier(self.judge.llm) if use_judge and self.judge is not None else None
                quality = await assess_quality(
                    case,
                    output=result.output,
                    pool=pool,
                    citations=result.citations,
                    min_support=min_support,
                    verifier=verifier,
                )
                if quality:
                    result.scores.update(quality)
                    result.passed = result.passed and quality_pass_failed(quality)
                if use_judge and self.judge is not None:
                    # 评审员带被引来源片段：rubric"事实是否有依据"才有依据可查
                    # （被引优先；引用无 cited 字段的旧 run 退回全部引用）
                    citation_items = [c for c in result.citations if isinstance(c, dict)]
                    cited = [c for c in citation_items if c.get("cited")] or citation_items
                    context = "\n---\n".join(
                        f"[{c.get('index')}] {c.get('title', '')}：{c.get('snippet', '')}" for c in cited[:3]
                    )
                    result.scores["llm_judge"] = await self.judge.judge(case.query, result.output, context)
                    if result.scores["llm_judge"].get("score") is not None:
                        result.passed = result.passed and result.scores["llm_judge"]["score"] >= JUDGE_PASS_THRESHOLD
                results.append(result)
            finally:
                # start_run/打分抛错也要清理取证登记与会话，避免 run_id/eval:* 残留（审计 P2）
                self.runner.take_evidence(run_id)
                await self.runner.delete_session(session.id)  # keep eval data out of session lists
        report = aggregate(results, dataset=dataset.name, agent=agent or "mixed", started=started)
        report["eval_id"] = eval_id
        report["tags"] = tags or []
        report["use_judge"] = use_judge
        store = self.runner.store
        if hasattr(store, "save_eval_results"):
            await store.save_eval_results(eval_id, dataset.name, agent or "mixed", report["results"])
        if hasattr(store, "audit"):
            await store.audit(
                actor="eval",
                action="eval.run",
                outcome="ok",
                detail={"eval_id": eval_id, "dataset": dataset.name, "pass_rate": report["pass_rate"]},
            )
        return report

    async def _seed_history(self, session: Any, history: list[HistoryTurn]) -> None:
        """把用例的 history 轮次追加进会话消息（run 启动后自动召回从其前文取历史）。

        必须显式落库：AgentRunner.prepare_run 从 store 重新读取会话（DB 后端返回
        全新 SessionRecord），只在本地对象 append 会让历史在 CLI/生产评测中全部丢失。
        """
        changed = False
        for turn in history:
            content = turn.content.strip()
            if not content:
                continue
            message = user_message(content) if turn.role == "user" else assistant_message(content)
            session.messages.append(message)
            changed = True
        if changed:
            await self.runner.store.save_session(session)


__all__ = ["EvalRunner"]
