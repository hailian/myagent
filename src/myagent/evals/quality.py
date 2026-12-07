"""Claim-level faithfulness / recall metrics for evals（RAGAS 风格，默认零模型调用）。

对照 Enterprise-RAG-System 的 EvaluationEngine（faithfulness/recall 整段一个数的
LLM 裁判、无标准答案、无论点拆解）：这里论点级——

- 忠实度（faithfulness）：复用运行期接地检查的逐结论判定（同一套拆句/数字核对/
  词法支撑公式，经 :func:`core.grounding.check_grounding`，**query 传空**——运行期
  把用户提问算作依据会垫高词面召回，评测口径必须只看检索来源与工具输出）；
- 召回（answer/context recall）：标准答案 ``expected_answer`` 拆要点，逐要点用同一
  词法公式核对——答案召回量生成侧遗漏，上下文召回量检索侧缺失（前者低而后者高
  = 生成遗漏；两者同低 = 检索缺失）；
- 来源/引用召回（source/citation recall）：黄金来源 ``expected_sources`` 对照引用
  清单（被引用读 ``cited`` 回填，不另写标记正则）。

语义复核 :class:`ClaimVerifier`（use_judge 时同一条 LLM）：运行期语义层只把词法
未支撑的结论上调、从不反判（防误拦），评测口径必须能下调才可信——全部结论送审，
LLM 判定可升可降（编造数字的结论不翻案）；召回仅对词法未覆盖的要点申诉。两轮拿
不到判定保留词法判定并标 ``verifier="unavailable"``（指标级降级，不像参照实现
整 run 失败）。

产出条目默认**只报分不判失败**（无 ``pass`` 键，不计入 failed_metric_names，
同 llm_judge）；仅当用例设了质量阈值才成为断言，N/A（弃答/无证据/无标准答案）
遇阈值判失败并写明原因——静默放过会让断言形同虚设（同 min_grounding_score 的教训）。
"""

from __future__ import annotations

import json
import re
from typing import Any

from ..core.grounding import (
    ABSTAIN_PATTERNS,
    LLM_VERIFIER_SYSTEM,
    ClaimCheck,
    check_grounding,
    claim_evidence_texts,
    content_tokens,
    lexical_support,
    split_claims,
)
from ..core.provenance import EvidencePool

# 质量指标键（报告 quality 聚合与前端标签共用；有顺序：忠实度在前）
QUALITY_KEYS = ("faithfulness", "answer_recall", "context_recall", "source_recall", "citation_recall")


def _covered(point: str, texts: list[str], min_support: float) -> bool:
    """一个要点是否被一组文本覆盖（与接地判定同款：score 达线且数字一个不缺）。"""
    score, missing = lexical_support(point, texts)
    return score >= min_support and not missing


def _source_hit(citation: Any, needle: str) -> bool:
    """黄金来源是否命中一条引用（document_id/chunk_id/标题/URL 去空白小写子串匹配）。"""
    normalized = re.sub(r"\s+", "", needle).lower()
    if not normalized:
        return False
    if not isinstance(citation, dict):
        return False
    haystack = re.sub(
        r"\s+", "", " ".join(str(citation.get(key) or "") for key in ("document_id", "chunk_id", "title", "source"))
    ).lower()
    return normalized in haystack


def _threshold(entry: dict[str, Any], required: Any) -> None:
    """给报告条目补阈值断言：N/A（score=None）判失败，score 不达标判失败并写明差多少。"""
    if required is None or "pass" in entry:
        return
    score = entry.get("score")
    entry["pass"] = score is not None and score >= float(required)
    if not entry["pass"] and score is not None:
        entry["reason"] = f"score {score} < {required}"


def _recall_entry(points: list[str], coverage: list[bool]) -> tuple[dict[str, Any], list[str]]:
    missing = [point for point, ok in zip(points, coverage, strict=True) if not ok]
    entry: dict[str, Any] = {
        "score": round(sum(1 for ok in coverage if ok) / len(points), 3) if points else None,
        "points": len(points),
        "missing": [point[:60] for point in missing[:3]],
    }
    return entry, missing


class ClaimVerifier:
    """论点级语义复核（评测专用）：复用接地检查 LLM 层的契约与降级路径。

    同款 ``LLM_VERIFIER_SYSTEM`` + ``{"supported": {"i": bool}}`` JSON 契约 +
    ``extract_json`` + 一次纠正重试（与 ``GroundingChecker._upgrade_with_llm`` 一致）；
    区别在评测可**下调**词法判定（运行期只上调防误拦）。异常/两轮无判定返回 None。
    """

    def __init__(self, llm: Any) -> None:
        self.llm = llm

    async def _verdict(self, items: list[dict[str, Any]]) -> dict[str, bool] | None:
        from ..core.llm.base import ChatParams
        from ..core.types import Message, Role
        from ..utils import extract_json

        messages = [
            Message(role=Role.SYSTEM, content=LLM_VERIFIER_SYSTEM),
            Message(role=Role.USER, content=json.dumps(items, ensure_ascii=False)),
        ]
        for _attempt in (1, 2):
            try:
                response = await self.llm.chat(messages, ChatParams(temperature=0.0, max_tokens=1024))
            except Exception:  # noqa: BLE001 - 复核是增强，失败降级为词法判定
                return None
            data = extract_json(response.content or "")
            if isinstance(data, dict) and isinstance(data.get("supported"), dict):
                return data["supported"]
            # 纠正轮带上模型上一轮原文（与 GroundingChecker / SupervisorLoop._decide 同款）
            messages.append(Message(role=Role.ASSISTANT, content=response.content or "（空输出）"))
            messages.append(
                Message(role=Role.USER, content='输出必须是 JSON：{"supported": {"0": true}}，键是结论编号，无法判断为 false。')
            )
        return None

    async def review_faithfulness(self, claims: list[ClaimCheck], pool: EvidencePool) -> dict[str, bool] | None:
        """全部结论送审（可升可降）；键为结论序号字符串，缺项保留词法判定。"""
        items = []
        for index, claim in enumerate(claims):
            texts = claim_evidence_texts(pool, claim, text_cap=300)
            if not texts:
                continue
            items.append({"i": str(index), "claim": claim.text[:200], "evidence": texts[:3]})
        if not items:
            return None
        return await self._verdict(items)

    async def appeal_point(self, point: str, pool: EvidencePool, *, top_sources: int = 3) -> bool | None:
        """单要点申诉（召回救回）：取词法重叠最高的前几条来源让模型复核同义改写。"""
        point_tokens = content_tokens(point)
        scored: list[tuple[float, str]] = []
        for source in pool.sources():
            if not source.text:
                continue
            tokens = content_tokens(f"{source.title}\n{source.text}")
            overlap = len(point_tokens & tokens) / len(point_tokens) if point_tokens else 0.0
            scored.append((overlap, f"{source.title}：{source.text}"[:300]))
        scored.sort(key=lambda item: item[0], reverse=True)
        texts = [text for _score, text in scored[:top_sources]]
        if not texts:
            return None
        verdict = await self._verdict([{"i": "0", "claim": point[:200], "evidence": texts}])
        return verdict.get("0") is True if verdict is not None else None


async def assess_quality(
    case: Any,
    *,
    output: str,
    pool: EvidencePool | None,
    citations: list[dict[str, Any]],
    min_support: float = 0.45,
    verifier: ClaimVerifier | None = None,
) -> dict[str, Any]:
    """逐用例质量条目：忠实度 + 各召回（键见 ``QUALITY_KEYS``；无产出的键不出现）。

    ``pool`` 为 None 或台账无证据时不产出忠实度（缓存命中 run 无台账、审批停车未
    收尾——与运行期「命中不重接地」边界一致）；弃答产出 ``score=None``（对错由
    must_abstain 断言判）。所有键默认只报分；用例设了 ``min_*`` 阈值才带 ``pass``。
    """
    quality: dict[str, Any] = {}
    has_evidence = bool(pool is not None and pool.evidence_texts())
    evidence_texts = pool.evidence_texts() if has_evidence else []

    # ───────────────────────── faithfulness ─────────────────────────
    required_faithfulness = getattr(case, "min_faithfulness", None)
    faithfulness: dict[str, Any] | None = None
    abstained = any(pattern.search(output) for pattern in ABSTAIN_PATTERNS)
    if abstained:
        # 弃答不评忠实度（没有可核对的结论）；对错由 must_abstain 断言判
        faithfulness = {"score": None, "reason": "abstained"}
    elif not has_evidence:
        if required_faithfulness is not None:
            faithfulness = {"score": None, "pass": False, "reason": "no_evidence"}
        # 无阈值且无证据：不产出（无可核对依据不等于不忠实）
    else:
        result = check_grounding(output, pool, level="advisory", query="", min_support=min_support)
        claims = result.claims
        total = len(claims)
        verifier_state = ""
        if verifier is not None and claims:
            verdicts = await verifier.review_faithfulness(claims, pool)
            if verdicts is None:
                verifier_state = "unavailable"
            else:
                verifier_state = "llm"
                for index, claim in enumerate(claims):
                    ok = verdicts.get(str(index))
                    if ok is None or claim.fabricated_numbers:
                        continue  # 缺项保留词法判定；编造数字的结论不翻案
                    claim.supported = bool(ok)
        supported_count = sum(1 for claim in claims if claim.supported)
        faithfulness = {
            "score": round(supported_count / total, 3) if total else 1.0,
            "claims": total,
            "unsupported": [claim.text[:80] for claim in claims if not claim.supported][:3],
            # method 指的是产出当前分数的口径：复核降级时分数仍是词法的
            "method": "llm" if verifier_state == "llm" else "lexical",
        }
        if verifier_state == "unavailable":
            faithfulness["verifier"] = "unavailable"
    if faithfulness is not None:
        _threshold(faithfulness, required_faithfulness)
        quality["faithfulness"] = faithfulness

    # ───────────────────────── recalls over expected_answer ─────────────────────────
    expected_answer = str(getattr(case, "expected_answer", "") or "").strip()
    required_answer_recall = getattr(case, "min_answer_recall", None)
    required_context = getattr(case, "min_context_recall", None)
    if not expected_answer:
        # 设了召回阈值却没给标准答案：N/A 必须显式判失败（静默放过 = 断言形同虚设）
        if required_answer_recall is not None:
            quality["answer_recall"] = {"score": None, "pass": False, "reason": "no expected_answer"}
        if required_context is not None:
            quality["context_recall"] = {"score": None, "pass": False, "reason": "no expected_answer"}
    else:
        points = [claim.text for claim in split_claims(expected_answer, max_claims=20)]
        if not points:
            points = [expected_answer]  # 短标准答案切不出要点：整段算一个

        # 答案召回（生成侧）：要点被答案覆盖
        answer_coverage = [_covered(point, [output], min_support) for point in points]
        answer_entry, _ = _recall_entry(points, answer_coverage)
        _threshold(answer_entry, required_answer_recall)
        quality["answer_recall"] = answer_entry

        # 上下文召回（检索侧）：要点被检索依据覆盖；无证据不产出（阈值则判失败）
        if has_evidence:
            context_coverage = [_covered(point, evidence_texts, min_support) for point in points]
            context_missing = [point for point, ok in zip(points, context_coverage, strict=True) if not ok]
            appealed = 0
            if verifier is not None and context_missing:
                # 申诉仅救词法漏判的同义改写（检索侧）；LLM 说没有就是没有
                for point in context_missing:
                    if await verifier.appeal_point(point, pool):
                        index = points.index(point)
                        context_coverage[index] = True
                        appealed += 1
            context_entry, _ = _recall_entry(points, context_coverage)
            if appealed:
                context_entry["appealed"] = appealed
            _threshold(context_entry, required_context)
            quality["context_recall"] = context_entry
        elif required_context is not None:
            quality["context_recall"] = {"score": None, "pass": False, "reason": "no_evidence"}

    # ───────────────────────── source / citation recall ─────────────────────────
    expected_sources = [str(item).strip() for item in getattr(case, "expected_sources", None) or [] if str(item).strip()]
    if expected_sources:
        cited = [item for item in citations if isinstance(item, dict) and item.get("cited")]
        source_matched = [needle for needle in expected_sources if any(_source_hit(item, needle) for item in citations)]
        citation_matched = [needle for needle in expected_sources if any(_source_hit(item, needle) for item in cited)]
        quality["source_recall"] = {
            "score": round(len(source_matched) / len(expected_sources), 3),
            "matched": len(source_matched),
            "expected": len(expected_sources),
        }
        quality["citation_recall"] = {
            "score": round(len(citation_matched) / len(expected_sources), 3),
            "matched": len(citation_matched),
            "expected": len(expected_sources),
        }
    return quality


def quality_pass_failed(quality: dict[str, Any]) -> bool:
    """质量条目里带 ``pass`` 键的断言是否全部通过（无断言条目不参与）。"""
    return all(entry["pass"] for entry in quality.values() if isinstance(entry, dict) and "pass" in entry)


__all__ = ["QUALITY_KEYS", "ClaimVerifier", "assess_quality", "quality_pass_failed"]
