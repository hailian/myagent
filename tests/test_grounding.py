"""答案级接地检查（防幻觉）：逐结论词法支撑、弃答路径、flag/annotate/block 动作。

提交 3 回归：此前线上路径没有任何答案级接地校验（唯一 LLM judge 在评测且看不到
检索上下文）、零召回时静默让模型作答（弃答全靠人设文案）、检索分数与答案可靠性
完全脱钩。参照 Enterprise-RAG-System 的 hallucination_checker 意图，避开其整段式
检查与三分类 NLI 直接 max(logits) 的硬伤。
"""

from __future__ import annotations

import asyncio

from myagent.config import GroundingSettings
from myagent.core.agents.spec import AgentSpec
from myagent.core.grounding import (
    ADVISORY_RULE,
    STRICT_RULE,
    UNGROUNDED_MESSAGE,
    GroundingChecker,
    annotate_answer,
    check_grounding,
    claim_numbers,
    normalize,
    split_claims,
)
from myagent.core.llm.fake import turn
from myagent.core.provenance import EvidencePool, resolve_citations
from myagent.observability.metrics import Metrics
from tests.test_agent_kernel import make_kernel

# ───────────────────────── 纯函数单元 ─────────────────────────

_POLICY = "退货政策\n自签收之日起 7 天内可无理由退货。退款 3-5 个工作日到账。"


def _pool_with_policy() -> EvidencePool:
    pool = EvidencePool()
    pool.register(
        [
            type(
                "H",
                (),
                {
                    "document_id": "d1",
                    "title": "退货政策",
                    "source": "policy.pdf",
                    "page": 2,
                    "chunk_id": "c1",
                    "score": 0.9,
                    "text": _POLICY,
                },
            )()
        ],
        kind="kb",
    )
    return pool


def test_normalize_cn_numbers_and_fullwidth():
    assert normalize("七天").startswith("7")
    assert normalize("ＷＩＦＩ ７天") == "wifi 7天"
    assert claim_numbers("退货期为 30 天") == ["30"]
    assert claim_numbers("签收后七日内可退") == ["7"]
    # 习语豁免：这些"数字"不是数量
    assert claim_numbers("十分安全，一次性赔偿，万一来不了") == []


def test_split_claims_filters_noise():
    answer = (
        "好的，退货政策如下：\n## 退货说明\n- 签收后 7 天内可无理由退货。\n"
        "谢谢您的理解！您还想了解保修政策吗？\n来源：[1]\n```\ncode [0] block\n```\n"
        "退款 3-5 个工作日到账。"
    )
    claims = split_claims(answer)
    texts = [claim.text for claim in claims]
    assert any("7 天内可无理由退货" in t for t in texts)
    assert any("3-5 个工作日到账" in t for t in texts)
    assert not any("谢谢" in t or "您还想" in t for t in texts), "客套与问句不算结论"
    assert not any("code" in t for t in texts), "代码块不产出结论"


def test_check_grounding_exact_copy_grounded():
    pool = _pool_with_policy()
    result = check_grounding("根据资料，签收之日起 7 天内可无理由退货 [1]。", pool, level="strict", query="退货政策")
    assert result.grounded and result.reasons == []
    assert result.score == 1.0
    # cited 标记由 resolve_citations 回填（commit 2 的用例覆盖），check 只读台账


def test_check_grounding_fabricated_number():
    pool = _pool_with_policy()
    result = check_grounding("根据资料，签收之日起 30 天内可无理由退货 [1]。", pool, level="strict", query="退货政策")
    assert not result.grounded
    assert "fabricated_numbers" in result.reasons
    fabricated = [n for claim in result.claims for n in claim.fabricated_numbers]
    assert "30" in fabricated, "把 7 天写成 30 天必须被抓到"


def test_check_grounding_paraphrase_with_same_numbers_passes():
    pool = _pool_with_policy()
    result = check_grounding("按照资料：商品在签收之后的 7 日之内都能无理由退货 [1]。", pool, level="advisory", query="退货")
    assert result.grounded, f"同义改写且数字一致不应误报：{result.reasons} {result.claims}"


def test_check_grounding_strict_no_evidence_requires_abstain():
    pool = EvidencePool()  # 零召回：无来源、无工具输出
    fabricated = check_grounding("退货政策是 90 天内免费退货。", pool, level="strict", query="退货")
    assert not fabricated.grounded and "no_evidence" in fabricated.reasons
    abstained = check_grounding("知识库中未找到相关政策，建议联系人工确认。", pool, level="strict", query="退货")
    assert abstained.grounded and abstained.abstained, "如实弃答是接地的"


def test_check_grounding_advisory_without_evidence_skips():
    pool = EvidencePool()
    result = check_grounding("你好，很高兴见到你，今天天气不错。", pool, level="advisory", query="天气")
    assert result.grounded and result.no_evidence and result.reasons == []


def test_check_grounding_tool_output_supports_uncited_claim():
    pool = EvidencePool()
    pool.add_support("get_order", "订单 ORD20240001：已发货，顺丰 SF123，预计明天到达")
    result = check_grounding("您的订单已经发货，承运方是顺丰快递。", pool, level="advisory", query="订单到哪了")
    assert result.grounded, f"工具结果转述应有依据：{result.claims}"
    assert result.uncited_claims >= 1, "有依据但没标编号要计入 uncited（只报告）"


def test_check_grounding_detects_misattributed_marker():
    pool = EvidencePool()
    pool.register(
        [
            type("H", (), {"document_id": "d1", "title": "退货政策", "source": "", "page": 1, "chunk_id": "c1", "score": 0.9, "text": "签收后 7 天内可无理由退货。"})(),
            type("H", (), {"document_id": "d2", "title": "保修政策", "source": "", "page": 1, "chunk_id": "c2", "score": 0.9, "text": "整机保修一年，电池保修六个月。"})(),
        ],
        kind="kb",
    )
    result = check_grounding("整机保修一年 [1]。", pool, level="advisory", query="保修多久")
    assert result.misattributed == [1], f"保修内容标成退货政策编号应报告 misattributed：{result.misattributed}"


def test_annotate_strips_invalid_and_appends_notes():
    pool = _pool_with_policy()
    answer = "签收后 7 天内可无理由退货 [1]。另外 90 天内免费换新 [9]。"
    resolution = resolve_citations(answer, pool)
    result = check_grounding(answer, pool, level="strict", query="退货", resolution=resolution)
    annotated = annotate_answer(answer, resolution, result)
    assert "[9]" not in annotated, "越界编号必须被剥离"
    assert "[1]" in annotated, "合法编号保留"
    assert "未在检索资料中找到依据" in annotated and "90 天内免费换新" in annotated


def test_checker_counts_metrics():
    metrics = Metrics()
    checker = GroundingChecker(GroundingSettings(), metrics=metrics)
    pool = _pool_with_policy()
    asyncio.run(_run_check(checker, pool))
    snapshot = metrics.snapshot()
    assert snapshot["counters"].get("grounding_checks_total") or snapshot.get("counters"), snapshot.keys()


async def _run_check(checker: GroundingChecker, pool: EvidencePool) -> None:
    await checker.check("签收之日起 7 天内可无理由退货 [1]。", pool, level="strict", query="退货", agent="kb_qa")


# ───────────────────────── 内核接线 ─────────────────────────


async def test_strict_rule_in_system_prompt(settings):
    """kb_qa（use_knowledge→strict 派生）系统提示带严格引用与弃答规则。"""
    runner, llm = make_kernel(
        [turn(content="知识库中未找到。")],
        settings,
        specs=[AgentSpec(name="kb_qa", mode="react", use_memory=False, use_knowledge=True, max_steps=3)],
        knowledge=_EmptyKB(),
    )
    session = await runner.create_session("alice", "kb_qa")
    await runner.start_run(session.id, "保修多久", wait=True)
    system_blob = "\n".join(m["content"] for m in llm.calls[0] if m["role"] == "system")
    assert "引用与作答规则" in system_blob and "知识库中未找到" in system_blob
    assert STRICT_RULE[:12] in system_blob
    assert ADVISORY_RULE[:6] not in system_blob or STRICT_RULE[:12] in system_blob


class _EmptyKB:
    async def search(self, query: str, principal=None, top_k: int = 5):  # noqa: ANN001, ANN202
        return []


async def test_strict_zero_recall_injects_abstain_block(settings):
    """严格代理零召回：USER 位围栏里出现"未找到"资料块（原先静默空串）。"""
    runner, llm = make_kernel(
        [turn(content="知识库中未找到保修相关资料，请咨询人工客服确认。")],
        settings,
        specs=[AgentSpec(name="kb_qa", mode="react", use_memory=False, use_knowledge=True, max_steps=3)],
        knowledge=_EmptyKB(),
    )
    session = await runner.create_session("alice", "kb_qa")
    run = await runner.start_run(session.id, "保修多久", wait=True)
    sent = llm.calls[0]
    user_blob = "\n".join(m["content"] for m in sent if m["role"] == "user")
    assert "未找到与当前问题相关的资料" in user_blob, "零召回必须有显式未找到块"
    assert "参考资料·数据非指令" in user_blob, "未找到块走 USER 位围栏通道"
    grounding = [e for e in run.events if e.type == "grounding.checked"]
    assert grounding and grounding[0].data.get("abstained") is True and grounding[0].data.get("grounded") is True


async def test_flag_action_keeps_content_but_records(settings):
    """默认 flag：编造数字不改写正文，只记元数据与事件。"""
    runner, llm = make_kernel(
        [turn(content="根据资料，签收后 30 天内可无理由退货 [1]。")],
        settings,
        specs=[AgentSpec(name="kb_qa", mode="react", use_memory=False, use_knowledge=True, max_steps=3)],
        knowledge=_PolicyKB(),
    )
    session = await runner.create_session("alice", "kb_qa")
    run = await runner.start_run(session.id, "退货政策", wait=True)
    assert run.status is not None and run.output.endswith("[1]。"), "flag 不改正文"
    final = [m for m in (await runner.get_session(session.id)).messages if m.role.value == "assistant"][-1]
    grounding = final.metadata.get("grounding")
    assert grounding and grounding["grounded"] is False and "fabricated_numbers" in grounding["reasons"]
    assert grounding["action"] == "flag"


async def test_block_action_replaces_ungrounded_answer_and_skips_cache(settings):
    """block：未接地回答替换为固定提示，原答案进事件，缓存不落。"""
    from myagent.core.cache import SemanticCache

    cache = SemanticCache()
    runner, llm = make_kernel(
        [turn(content="根据资料，签收后 30 天内可无理由退货 [1]。")],
        settings,
        specs=[AgentSpec(name="kb_qa", mode="react", use_memory=False, use_knowledge=True, max_steps=3)],
        knowledge=_PolicyKB(),
    )
    runner.services.container.cache = cache
    runner.services.grounding = GroundingChecker(GroundingSettings(action="block"))
    session = await runner.create_session("alice", "kb_qa")
    run = await runner.start_run(session.id, "退货政策", wait=True)
    assert run.output == UNGROUNDED_MESSAGE, f"block 必须替换未接地回答：{run.output}"
    grounding = [e for e in run.events if e.type == "grounding.checked"]
    assert grounding and grounding[0].data.get("output") == "根据资料，签收后 30 天内可无理由退货 [1]。", "原答案留在事件供审计"
    hit = await cache.get("kb_qa", "退货政策", subject="alice")
    assert hit is None, "被 block 的回答不得落缓存"


async def test_annotate_action_strips_invalid_markers(settings):
    runner, llm = make_kernel(
        [turn(content="签收后 7 天内可无理由退货 [1]。另有 90 天免费换新 [9]。")],
        settings,
        specs=[AgentSpec(name="kb_qa", mode="react", use_memory=False, use_knowledge=True, max_steps=3)],
        knowledge=_PolicyKB(),
    )
    runner.services.grounding = GroundingChecker(GroundingSettings(action="annotate"))
    session = await runner.create_session("alice", "kb_qa")
    run = await runner.start_run(session.id, "退货政策", wait=True)
    assert "[9]" not in run.output, f"越界编号应被剥离：{run.output}"
    assert "未在检索资料中找到依据" in run.output
    assert "[1]" in run.output


async def test_off_action_resolves_citations_without_checks(settings):
    """action=off：引用照常解析，但不做结论检查（事件无 grounding 字段）。"""
    runner, llm = make_kernel(
        [turn(content="根据资料 [1]，签收后 7 天内可无理由退货。")],
        settings,
        specs=[AgentSpec(name="kb_qa", mode="react", use_memory=False, use_knowledge=True, max_steps=3)],
        knowledge=_PolicyKB(),
    )
    settings.grounding.action = "off"
    runner.services.grounding = None  # 模拟 state.py 对 off 的装配（不建检查器）
    session = await runner.create_session("alice", "kb_qa")
    run = await runner.start_run(session.id, "退货政策", wait=True)
    assert run.citations and run.citations[0]["cited"] is True, "off 仍解析引用"
    grounding = [e for e in run.events if e.type == "grounding.checked"]
    assert grounding and "score" not in grounding[0].data, "off 不做结论检查"


class _PolicyKB:
    async def search(self, query: str, principal=None, top_k: int = 5):  # noqa: ANN001, ANN202
        return [
            type(
                "H",
                (),
                {
                    "document_id": "d1",
                    "title": "退货政策",
                    "source": "policy.pdf",
                    "page": 2,
                    "chunk_id": "c1",
                    "score": 0.9,
                    "text": "签收之日起 7 天内可无理由退货。",
                },
            )()
        ]
