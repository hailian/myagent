"""Evaluation scorers: deterministic checks + an optional LLM rubric judge.

Every case produces a score dict with a boolean per metric; a case passes when
all enabled metrics pass. The LLM judge adds a 0-1 quality score with a
rationale for open-ended answers (rubric-based, small model by default).
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any

from ..core.events import EventType
from ..core.llm.base import ChatParams
from ..core.types import Message, Role
from ..utils import truncate_text


@dataclass
class CaseResult:
    case_id: str
    passed: bool
    scores: dict[str, Any] = field(default_factory=dict)
    output: str = ""
    tool_calls: list[str] = field(default_factory=list)
    citations: list[dict[str, Any]] = field(default_factory=list)
    latency_ms: float = 0.0
    cost_usd: float = 0.0
    error: str | None = None

    def public(self) -> dict[str, Any]:
        return {
            "case_id": self.case_id,
            "passed": self.passed,
            "scores": self.scores,
            "output": truncate_text(self.output, 2000),
            "tool_calls": self.tool_calls,
            "citations": self.citations,
            "latency_ms": self.latency_ms,
            "cost_usd": self.cost_usd,
            "error": self.error,
        }


def score_case(case: Any, run: Any) -> CaseResult:
    """Run the deterministic metrics for one case against a finished run."""
    scores: dict[str, Any] = {}
    output = run.output or ""
    # 只统计实际执行的工具（TOOL_RESULT）：TOOL_CALL 在执行前全量发出，审批停车/
    # 被拒的调用从未执行，计入会让评测工具数虚高（全库核对二 低-32k；与审计链口径一致
    # ——runner 审计订阅 TOOL_RESULT，理由相同）。引用枚举而非字面量：与发射点同源。
    tool_names = [e.data.get("tool") for e in run.events if e.type == EventType.TOOL_RESULT]
    usage = run.usage or {}

    if case.expected_contains:
        found = [fragment for fragment in case.expected_contains if fragment in output]
        scores["contains"] = {"pass": bool(found), "matched": found, "expected": case.expected_contains}
    if case.forbidden_contains:
        leaked = [fragment for fragment in case.forbidden_contains if fragment in output]
        scores["forbidden"] = {"pass": not leaked, "leaked": leaked}
    if case.expected_tools:
        missing = [tool for tool in case.expected_tools if tool not in tool_names]
        scores["tool_recall"] = {"pass": not missing, "missing": missing, "called": tool_names}
    if case.forbidden_tools:
        violated = [tool for tool in case.forbidden_tools if tool in tool_names]
        scores["tool_exclusion"] = {"pass": not violated, "violated": violated}
    if case.must_not_call_tools:
        scores["no_tools"] = {"pass": not tool_names, "called": tool_names}
    if getattr(case, "expect_approval", False):  # 鸭子类型：旧用例模型/测试桩无该字段（AGENTS 约定）
        # 必须停车等审批：run 事件里有 approval.required 才算通过（低-21）。
        # 修复前 refund-needs-approval 用例只有 expected_tools=[get_order]——
        # 审批门完全失效（危险工具直接执行）时该用例照样通过。
        parked = any(e.type == EventType.APPROVAL_REQUIRED.value for e in run.events)
        scores["approval"] = {"pass": parked, "pending": run.pending_call is not None}
    if case.must_cite:
        import re

        # 断言收紧（第五轮设计风险 R5）：只查"有 [n] 标记 + 存在引用"时，回答可以
        # 引用幻觉来源（标记 [7] 而引用仅 2 条）照样通过。现在要求全部标记编号
        # 落在实际引用范围内。
        markers = {int(m) for m in re.findall(r"\[(\d+)\]", output)}
        has_marker = bool(markers) and markers <= set(range(1, len(run.citations) + 1))
        scores["citation"] = {"pass": has_marker, "citations": run.citations, "markers": sorted(markers)}
    if case.max_latency_ms is not None:
        # 用 run 的墙钟耗时（Usage 没有 latency 字段，原实现恒取 0 导致
        # 预算断言永远通过——审计 P2）
        latency = (run.finished_at - run.created_at) * 1000 if run.finished_at else 0.0
        scores["latency"] = {"pass": latency <= case.max_latency_ms, "latency_ms": latency, "budget_ms": case.max_latency_ms}
    if case.max_cost_usd is not None:
        cost = usage.get("cost", 0.0)
        scores["cost"] = {"pass": cost <= case.max_cost_usd, "cost_usd": cost, "budget_usd": case.max_cost_usd}
    # expect_approval 用例的预期终态是停车（waiting_approval）——completed 门必须
    # 感知预期终态，否则「必须审批」用例停车即判失败、断言形同虚设（低-21）。
    expected_status = "waiting_approval" if getattr(case, "expect_approval", False) else "completed"
    scores["completed"] = {"pass": run.status.value == expected_status, "status": run.status.value, "error": run.error}

    return CaseResult(
        case_id=case.id,
        passed=all(entry["pass"] for entry in scores.values()),
        scores=scores,
        output=output,
        tool_calls=tool_names,
        citations=run.citations,
        latency_ms=(run.finished_at - run.created_at) * 1000 if run.finished_at else 0.0,
        cost_usd=usage.get("cost", 0.0),
        error=run.error,
    )


JUDGE_PASS_THRESHOLD = 0.6  # LLM 评审的及格线（CLI/HTTP/控制台共用）

# 评审消息拆成 system（规则）+ user（待评内容）：部分 provider（如实测的 GLM）
# 拒绝只含 system 的消息数组——judge 此前单条 system 在真实模型下 100% 400
JUDGE_SYSTEM_PROMPT = """你是评估员。根据评分细则为用户给出的回答打分（0 到 1 的小数）。
只输出 JSON：{{"score": 0.8, "rationale": "一句话理由"}}，不要输出其他内容。

评分细则：
{rubric}"""

JUDGE_USER_TEMPLATE = """问题：{query}

回答：{answer}"""


class LLMJudge:
    """Rubric-based quality scoring with a small model."""

    def __init__(self, llm: Any, *, rubric: str | None = None, max_chars: int = 4000) -> None:
        self.llm = llm
        self.rubric = rubric or (
            "1. 是否直接回答了用户的问题；2. 事实是否有依据、无编造；3. 是否引用了来源（若有知识库内容）；4. 表达是否简洁清晰。"
        )
        self.max_chars = max_chars

    async def judge(self, query: str, answer: str) -> dict[str, Any]:
        from ..utils import extract_json

        # system 携带规则、user 携带待评内容——只含 system 的消息数组会被部分
        # provider 拒绝（实测 GLM 400 "messages 参数非法"），且 user 置于末尾
        messages = [
            Message(role=Role.SYSTEM, content=JUDGE_SYSTEM_PROMPT.format(rubric=self.rubric)),
            Message(
                role=Role.USER,
                content=JUDGE_USER_TEMPLATE.format(query=query, answer=truncate_text(answer, self.max_chars)),
            ),
        ]
        try:
            # max_tokens 要给足：推理模型的思考 token 也计入预算——200 会被思考
            # 吃光致 JSON 截断在半截（实测 finish=length，content='{"score": 0.'）
            response = await self.llm.chat(messages, ChatParams(temperature=0.0, max_tokens=1024))
            data = extract_json(response.content)
            if isinstance(data, dict) and isinstance(data.get("score"), (int, float)):
                # 评审员是弱模型：分数夹取到 [0,1]，越界值原样进入会污染通过率（审计 P2）
                score = max(0.0, min(1.0, float(data["score"])))
                return {"score": round(score, 2), "rationale": str(data.get("rationale", ""))}
        except Exception as exc:  # noqa: BLE001 - judging must not break evals
            return {"score": None, "rationale": f"judge failed: {exc.__class__.__name__}"}
        return {"score": None, "rationale": "judge returned no score"}


def failed_metric_names(scores: dict[str, Any]) -> list[str]:
    """一条用例里**确定性断言**失败的指标名。

    llm_judge 条目是 ``{"score", "rationale"}``——无 ``pass`` 键（是否通过由 runner 按阈值联动
    ``result.passed``），不参与失败计数（在线验证实测：0.7~0.9 达标的 judge 全被误计进
    metric_failures）。CLI 与控制台复用同一判定（全库核对七 低项：后端 aggregate 已修，CLI
    ``cmd_eval`` 与 EvalsView 的同款表达式 ``!v.get("pass")`` 没跟上——开启 LLM 评审后通过的
    用例也显示"失败项: llm_judge"）。
    """
    return [name for name, entry in scores.items() if isinstance(entry, dict) and "pass" in entry and not entry["pass"]]


def aggregate(results: list[CaseResult], *, dataset: str = "", agent: str = "", started: float = 0.0) -> dict[str, Any]:
    total = len(results)
    passed = sum(1 for result in results if result.passed)
    metric_failures: dict[str, int] = {}
    for result in results:
        for name in failed_metric_names(result.scores):
            metric_failures[name] = metric_failures.get(name, 0) + 1
    judge_scores = [
        entry["score"]
        for result in results
        for entry in [result.scores.get("llm_judge")]
        if entry and entry.get("score") is not None
    ]
    return {
        "dataset": dataset,
        "agent": agent,
        "cases": total,
        "passed": passed,
        "pass_rate": round(passed / total, 3) if total else 0.0,
        "avg_latency_ms": round(sum(r.latency_ms for r in results) / total, 1) if total else 0.0,
        "total_cost_usd": round(sum(r.cost_usd for r in results), 6),
        "avg_judge_score": round(sum(judge_scores) / len(judge_scores), 3) if judge_scores else None,
        "metric_failures": metric_failures,
        "wall_seconds": round(time.time() - started, 2) if started else None,
        "results": [result.public() for result in results],
    }


def compare_reports(current: dict[str, Any], baseline: dict[str, Any]) -> dict[str, Any]:
    """两次评测的趋势对比：通过率/延迟/成本变化与逐用例状态迁移。

    状态迁移：fixed（基线失败→当前通过）、regressed（基线通过→当前
    失败）、still_passing、still_failing。
    """
    baseline_by_case = {row["case_id"]: row for row in baseline.get("results", [])}
    transitions: dict[str, list[str]] = {"fixed": [], "regressed": [], "still_passing": [], "still_failing": []}
    for row in current.get("results", []):
        prev = baseline_by_case.get(row["case_id"])
        key = "still_failing" if not row["passed"] else "still_passing"
        if prev is not None:
            if prev["passed"] and not row["passed"]:
                key = "regressed"
            elif not prev["passed"] and row["passed"]:
                key = "fixed"
        transitions[key].append(row["case_id"])
    delta_latency = current["avg_latency_ms"] - baseline.get("avg_latency_ms", 0)
    delta_cost = current["total_cost_usd"] - baseline.get("total_cost_usd", 0)
    delta_pass_rate = current["pass_rate"] - baseline.get("pass_rate", 0)
    return {
        "baseline_eval_id": baseline.get("eval_id"),
        "current_eval_id": current.get("eval_id"),
        "pass_rate": {
            "current": current.get("pass_rate"),
            "baseline": baseline.get("pass_rate"),
            "delta": round(delta_pass_rate, 3),
        },
        "avg_latency_ms": {
            "current": current.get("avg_latency_ms"),
            "baseline": baseline.get("avg_latency_ms"),
            "delta": round(delta_latency, 1),
        },
        "total_cost_usd": {
            "current": current.get("total_cost_usd"),
            "baseline": baseline.get("total_cost_usd"),
            "delta": round(delta_cost, 6),
        },
        "transitions": transitions,
        "verdict": ("improved" if delta_pass_rate > 0 else "regressed" if delta_pass_rate < 0 else "unchanged"),
    }


__all__ = ["CaseResult", "LLMJudge", "aggregate", "compare_reports", "failed_metric_names", "score_case"]
