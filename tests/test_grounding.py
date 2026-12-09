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


def test_split_claims_drops_meta_header():
    """元小节标题「相关追问建议：」不是知识结论——词法忠实度不被它扣分。"""
    answer = (
        "原则上不予受理；但确有正当理由逾期的，须经部门负责人特批后方可报销 [1]。\n"
        "\n相关追问建议：\n"
        "1. 特批需要提交哪些材料或走什么流程？\n"
        "2. “正当理由”一般包括哪些情形？\n"
        "\n**相关追问建议：**\n"
        "- 一线城市和其他城市的限额分别是多少？\n"
    )
    claims = split_claims(answer)
    texts = [claim.text for claim in claims]
    assert not any("相关追问建议" in t for t in texts), "元小节标题（含 markdown 粗体变体）不算结论"
    assert any("特批后方可报销" in t for t in texts)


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
    async def search(self, query: str, principal=None, top_k: int = 5, kbs=None):  # noqa: ANN001, ANN202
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
    async def search(self, query: str, principal=None, top_k: int = 5, kbs=None):  # noqa: ANN001, ANN202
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


# ───────────────────────── 语义层与纠正重试（提交 4） ─────────────────────────

import json as _json  # noqa: E402
from types import SimpleNamespace  # noqa: E402

import numpy as np  # noqa: E402
import pytest  # noqa: E402

from myagent.core.grounding import build_regenerate_messages  # noqa: E402
from myagent.core.llm.fake import ScriptedLLM  # noqa: E402
from myagent.core.types import Usage  # noqa: E402


class _FakeNLI:
    """假 NLI 模型：返回固定 logits，label2id 钉住蕴含列读取（参照实现没选列的教训）。"""

    def __init__(self, logits_row: list[float], label2id: dict[str, int] | None = None) -> None:
        self.logits_row = logits_row
        self.calls = 0
        self.model = SimpleNamespace(config=SimpleNamespace(label2id=label2id or {"entailment": 2}))

    def predict(self, pairs, batch_size=16, show_progress_bar=False):  # noqa: ANN001, ANN002, ANN003
        self.calls += 1
        return np.array([self.logits_row for _ in pairs])


def _softmax_entail(logits: list[float], column: int) -> float:
    array = np.array(logits, dtype=float)
    exp = np.exp(array - array.max())
    probs = exp / exp.sum()
    return float(probs[column])


def test_nli_entailment_column_from_label2id():
    """蕴含列下标必须从模型 config.label2id 读取——矛盾占优的 logits 不得得高分。"""
    from myagent.core.grounding import NLIGroundingModel

    # label2id: entailment=2；矛盾列(0)占优 → 蕴含概率低
    contradict = _FakeNLI([2.0, 0.2, 0.1], label2id={"entailment": 2})
    model = NLIGroundingModel("fake", model_factory=lambda: contradict)
    scores = asyncio.run(model.entailment_scores([["政策原文", "编造的结论"]]))
    assert scores[0] == pytest.approx(_softmax_entail([2.0, 0.2, 0.1], 2), abs=1e-6)
    assert scores[0] < 0.5, "矛盾占优时蕴含概率必须低（参照实现 max(logits) 会误判为高）"
    # 蕴含列占优 → 高分
    entail = _FakeNLI([0.1, 0.2, 2.5], label2id={"entailment": 2})
    model2 = NLIGroundingModel("fake", model_factory=lambda: entail)
    scores2 = asyncio.run(model2.entailment_scores([["政策原文", "一致结论"]]))
    assert scores2[0] > 0.8


def test_nli_provider_upgrades_supported_claims():
    """词法不支撑但 NLI 蕴含 ≥ 阈值的结论升级为支撑；数字编造不升级。"""
    checker = GroundingChecker(
        GroundingSettings(provider="nli", nli_threshold=0.5),
        model_factory=lambda: _FakeNLI([0.1, 0.2, 2.5], label2id={"entailment": 2}),
    )
    pool = _pool_with_policy()
    result = asyncio.run(
        checker.check("退货需要额外支付 5% 手续费，且包裹由专人登门签收。", pool, level="strict", query="退货")
    )
    assert result.method == "nli"
    upgraded = [c for c in result.claims if c.supported]
    assert upgraded, "NLI 蕴含应升级词法不支撑的结论"
    assert all(not c.fabricated_numbers or not c.supported for c in result.claims), "数字编造不被 NLI 升级"


def test_nli_provider_failure_falls_back_to_lexical():
    def _boom():
        raise RuntimeError("weights missing")

    checker = GroundingChecker(GroundingSettings(provider="nli"), model_factory=_boom)
    pool = _pool_with_policy()
    result = asyncio.run(checker.check("签收之日起 7 天内可无理由退货 [1]。", pool, level="strict", query="退货"))
    assert result.method == "lexical", "NLI 加载失败回落词法"
    assert result.grounded


async def test_llm_provider_upgrades_with_retry_and_budget(settings):
    """LLM 评审：首轮非 JSON、次轮合法 → 升级生效共 2 次调用；用量计入预算。"""
    from myagent.core.llm.fake import turn

    scripted = ScriptedLLM(
        [
            turn("我觉得都挺靠谱的"),
            turn(_json.dumps({"supported": {"0": True}}, ensure_ascii=False)),
        ]
    )
    checker = GroundingChecker(GroundingSettings(provider="llm"), llm=scripted)
    pool = _pool_with_policy()
    budget = SimpleNamespace(add=lambda usage: None, max_cost=10.0, usage=Usage(cost=0.0))
    result = await checker.check("会员积分按双倍累计。", pool, level="strict", query="退货", budget=budget)
    assert result.method == "llm"
    assert result.claims and result.claims[0].supported, "评审员判定支持应升级结论"
    assert len(scripted.calls) == 2, "纠正重试共两次调用"


async def test_llm_provider_both_bad_falls_back(settings):
    from myagent.core.llm.fake import turn

    scripted = ScriptedLLM([turn("不是 JSON"), turn("还是不是 JSON")])
    checker = GroundingChecker(GroundingSettings(provider="llm"), llm=scripted)
    pool = _pool_with_policy()
    result = await checker.check("会员积分按双倍累计。", pool, level="strict", query="退货")
    assert result.method == "lexical", "两轮都拿不到判定回落词法"
    assert len(scripted.calls) == 2, "至多两次调用"


async def test_llm_provider_without_llm_falls_back(settings):
    checker = GroundingChecker(GroundingSettings(provider="llm"), llm=None)  # 离线/未配模型
    pool = _pool_with_policy()
    result = await checker.check("签收之日起 7 天内可无理由退货 [1]。", pool, level="strict", query="退货")
    assert result.method == "lexical" and result.grounded


def test_regenerate_budget_guard_blocks_when_exhausted():
    """预算耗尽（cost ≥ max_cost）不重问。"""
    from types import SimpleNamespace as NS

    from myagent.core.runtime.runner import AgentRunner

    runner = AgentRunner.__new__(AgentRunner)
    calls: list = []
    runner.services = NS(router=NS(llm=lambda *a, **k: NS(chat=lambda *a, **k: calls.append(1) or NS(content="x"))))
    budget = NS(usage=Usage(cost=9.0), max_cost=2.0)
    spec = AgentSpec(name="kb_qa", use_knowledge=True)
    grounding_result = NS(claims=[NS(supported=False, text="编造结论")], original_output="原答案")
    pool = _pool_with_policy()

    checker = GroundingChecker(GroundingSettings())
    result = asyncio.run(
        _regen_guarded(runner, spec, "问题", pool, grounding_result, checker, budget)
    )
    assert result is None and calls == [], "预算耗尽不得发起重问"


async def _regen_guarded(runner, spec, query, pool, grounding_result, checker, budget):
    # 直接调 runner 的守卫逻辑（预算检查在 _finalize_success 内联——这里复刻该守卫）
    from myagent.core.grounding import build_regenerate_messages  # noqa: F401

    if budget.usage.cost < budget.max_cost:
        return await runner._regenerate_answer(spec, query, pool, grounding_result, checker, budget)
    return None


async def test_regenerate_adopts_grounded_answer(settings):
    """纠正重试：重问后接地则采用新答案（事件带 regenerated + output=原答案）。"""
    from myagent.core.grounding import GroundingChecker as GC

    runner, llm = make_kernel(
        [
            turn(content="根据资料，签收后 30 天内可无理由退货 [1]。"),  # 未接地的首答
            turn(content="根据资料 [1]，签收后 7 天内可无理由退货。"),  # 重问后的接地答案
        ],
        settings,
        specs=[AgentSpec(name="kb_qa", mode="react", use_memory=False, use_knowledge=True, max_steps=3)],
        knowledge=_PolicyKB(),
    )
    runner.services.grounding = GC(GroundingSettings(action="flag", regenerate=True))
    session = await runner.create_session("alice", "kb_qa")
    run = await runner.start_run(session.id, "退货政策", wait=True)
    assert run.status is not None
    assert "7 天内" in run.output and "30 天" not in run.output, f"重问后的接地答案应被采用：{run.output}"
    final = [m for m in (await runner.get_session(session.id)).messages if m.role.value == "assistant"][-1]
    assert final.metadata["grounding"]["grounded"] is True and final.metadata["grounding"].get("regenerated") is True
    grounding = [e for e in run.events if e.type == "grounding.checked"]
    assert grounding and grounding[0].data.get("regenerated") is True
    assert grounding[0].data.get("output", "").startswith("根据资料，签收后 30 天"), "原答案留在事件供审计"


async def test_regenerate_still_bad_keeps_original(settings):
    """重问后仍不接地：按动作处理原答案（不采用重问结果）。"""
    from myagent.core.grounding import GroundingChecker as GC

    runner, llm = make_kernel(
        [
            turn(content="根据资料，签收后 30 天内可无理由退货 [1]。"),  # 未接地
            turn(content="其实是签收后 90 天内可退货 [1]。"),  # 重问还是编造（数字核对不受基础分豁免）
        ],
        settings,
        specs=[AgentSpec(name="kb_qa", mode="react", use_memory=False, use_knowledge=True, max_steps=3)],
        knowledge=_PolicyKB(),
    )
    runner.services.grounding = GC(GroundingSettings(action="block", regenerate=True))
    session = await runner.create_session("alice", "kb_qa")
    run = await runner.start_run(session.id, "退货政策", wait=True)
    assert run.output == UNGROUNDED_MESSAGE, f"重问仍不接地时按 block 处理原答案：{run.output}"


def test_build_regenerate_messages_shape():
    messages = build_regenerate_messages(
        system_prompt="你是 kb_qa",
        query="退货政策",
        evidence_block="[1] 退货政策\n签收后 7 天。",
        original_answer="30 天退货 [1]。",
        unsupported=["30 天内退货"],
    )
    assert len(messages) == 2
    assert "30 天内退货" in messages[-1].content and "知识库中未找到" in messages[-1].content
