"""论点级评测质量（faithfulness/召回）：evals/quality.py 单元 + 聚合/落库往返 + EvalRunner 接线。

对照 Enterprise-RAG-System 的评估体系（整段一个数的 LLM 裁判）：这里钉住论点级口径——
忠实度与运行期接地检查同一公式（提问不垫分）、召回拆检索侧/生成侧、LLM 复核可降级可下调。
全部离线：LLM 复核用 ScriptedLLM，检索证据用 EvidencePool 直注。
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from myagent.config import Settings
from myagent.core.grounding import ClaimCheck, lexical_support
from myagent.core.llm.fake import ScriptedLLM, turn
from myagent.core.provenance import EvidencePool
from myagent.evals.dataset import EvalCase, EvalDataset
from myagent.evals.metrics import aggregate, compare_reports, quality_means
from myagent.evals.quality import ClaimVerifier, assess_quality
from myagent.security.permissions import Principal

# ───────────────────────── fixtures ─────────────────────────

_POLICY = "退货政策\n自签收之日起 7 天内可无理由退货。退款 3-5 个工作日到账。"
_WARRANTY = "保修政策\n数码类产品保修 12 个月。"


def _pool(*items: tuple[str, str]) -> EvidencePool:
    pool = EvidencePool()
    for i, (title, text) in enumerate(items, 1):
        pool.register(
            [
                SimpleNamespace(
                    document_id=f"d{i}", title=title, source="doc.md", page=None, chunk_id=f"c{i}", score=0.9, text=text
                )
            ],
            kind="kb",
        )
    return pool


def _case(**kwargs: Any) -> SimpleNamespace:
    base: dict[str, Any] = {
        "id": "c",
        "expected_answer": "",
        "expected_sources": [],
        "min_faithfulness": None,
        "min_answer_recall": None,
        "min_context_recall": None,
    }
    base.update(kwargs)
    return SimpleNamespace(**base)


# ───────────────────────── 词法支撑公开入口 ─────────────────────────


def test_lexical_support_public_formula():
    texts = ["自签收之日起 7 天内可无理由退货。"]
    # 归一化包含 → 1.0（与运行期 _lexical_support 同一公式）
    assert lexical_support("签收之日起 7 天内可无理由退货", texts)[0] == 1.0
    score, missing = lexical_support("签收之日起 30 天内可无理由退货", texts)
    assert "30" in missing and score < 1.0, "证据里没有的数字必须报缺失"


# ───────────────────────── 忠实度 ─────────────────────────


async def test_faithfulness_exact_copy_and_fabrication():
    pool = _pool(("退货政策", _POLICY))
    good = await assess_quality(_case(), output="签收之日起 7 天内可无理由退货 [1]。", pool=pool, citations=[])
    assert good["faithfulness"]["score"] == 1.0 and good["faithfulness"]["method"] == "lexical"
    bad = await assess_quality(_case(), output="签收之日起 30 天内可无理由退货 [1]。", pool=pool, citations=[])
    entry = bad["faithfulness"]
    assert entry["score"] == 0.0 and entry["unsupported"], "编造数字的结论必须进 unsupported"


async def test_faithfulness_query_words_do_not_pad():
    """评测口径与运行期不同：用户提问不算依据（提问词会垫高词面召回）。"""
    pool = _pool(("退货政策", _POLICY))
    fabricated = "会员积分永久有效，可抵扣现金。"
    entry = (await assess_quality(_case(), output=fabricated, pool=pool, citations=[]))["faithfulness"]
    assert entry["unsupported"], "只看检索/工具依据时，纯编造结论不得被判有支撑"
    # 对照：把提问混入依据（运行期 _build_evidence 的做法）恰好过线——评测侧必须剔除
    padded_score, _ = lexical_support(fabricated, [*pool.evidence_texts(), "会员积分怎么算"])
    assert padded_score >= 0.45


async def test_faithfulness_abstained_is_none():
    pool = _pool(("退货政策", _POLICY))
    entry = (await assess_quality(_case(), output="知识库中未找到相关资料。", pool=pool, citations=[]))["faithfulness"]
    assert entry["score"] is None and entry["reason"] == "abstained"


async def test_faithfulness_no_evidence_skipped_or_failed():
    empty = EvidencePool()
    quality = await assess_quality(_case(), output="随便聊一聊今天的天气情况。", pool=empty, citations=[])
    assert "faithfulness" not in quality, "无证据且无阈值：不产出（无可核对依据不等于不忠实）"
    with_threshold = await assess_quality(_case(min_faithfulness=0.6), output="随便聊一聊今天的天气情况。", pool=None, citations=[])
    entry = with_threshold["faithfulness"]
    assert entry["pass"] is False and entry["score"] is None and entry["reason"] == "no_evidence"


async def test_faithfulness_threshold_pass_and_fail():
    pool = _pool(("退货政策", _POLICY))
    ok = (
        await assess_quality(_case(min_faithfulness=0.9), output="签收之日起 7 天内可无理由退货 [1]。", pool=pool, citations=[])
    )["faithfulness"]
    assert ok["pass"] is True
    low = (
        await assess_quality(_case(min_faithfulness=0.9), output="签收之日起 30 天内可无理由退货。", pool=pool, citations=[])
    )["faithfulness"]
    assert low["pass"] is False and low["score"] is not None and "reason" in low


# ───────────────────────── LLM 双向复核 ─────────────────────────


async def test_verifier_downgrades_lexical_supported_claim():
    """运行期语义层只上调防误拦；评测复核必须能下调词法假阳性。"""
    pool = _pool(("退货政策", _POLICY))
    llm = ScriptedLLM([turn(json.dumps({"supported": {"0": False}}))])
    entry = (
        await assess_quality(
            _case(), output="签收之日起 7 天内可无理由退货 [1]。", pool=pool, citations=[], verifier=ClaimVerifier(llm)
        )
    )["faithfulness"]
    assert entry["method"] == "llm" and entry["score"] == 0.0 and entry["unsupported"]


async def test_verifier_unavailable_keeps_lexical():
    """两轮拿不到判定：保留词法分并标 verifier=unavailable（指标级降级，不整 run 失败）。"""
    pool = _pool(("退货政策", _POLICY))
    llm = ScriptedLLM([turn("不是 JSON"), turn("还不是 JSON")])
    entry = (
        await assess_quality(
            _case(), output="签收之日起 7 天内可无理由退货。", pool=pool, citations=[], verifier=ClaimVerifier(llm)
        )
    )["faithfulness"]
    assert entry["verifier"] == "unavailable" and entry["score"] == 1.0 and entry["method"] == "lexical"


async def test_verifier_cannot_revive_fabricated_numbers():
    pool = _pool(("退货政策", _POLICY))
    llm = ScriptedLLM([turn(json.dumps({"supported": {"0": True}}))])
    entry = (
        await assess_quality(
            _case(), output="签收之日起 30 天内可无理由退货。", pool=pool, citations=[], verifier=ClaimVerifier(llm)
        )
    )["faithfulness"]
    assert entry["score"] == 0.0 and entry["unsupported"], "编造数字的结论不因 LLM 说支持而翻案"


async def test_verifier_messages_end_with_user_and_carry_evidence():
    pool = _pool(("退货政策", _POLICY))
    llm = ScriptedLLM([turn(json.dumps({"supported": {"0": True}}))])
    claims = [ClaimCheck(text="签收后 7 天内可无理由退货", start=0, end=15)]
    verdict = await ClaimVerifier(llm).review_faithfulness(claims, pool)
    assert verdict == {"0": True}
    sent = llm.calls[-1]  # ScriptedLLM 记录 OpenAI 格式消息
    assert len(sent) == 2
    assert "事实核对员" in (sent[0]["content"] or "")
    assert sent[-1]["role"] == "user" and "签收后 7 天内可无理由退货" in (sent[-1]["content"] or "")


# ───────────────────────── 召回 ─────────────────────────


async def test_answer_and_context_recall_generation_gap():
    """context_recall 高而 answer_recall 低 = 生成遗漏（检索侧没有问题）。"""
    pool = _pool(("退货政策", _POLICY))
    expected = "签收后 7 天内可无理由退货。退款 3-5 个工作日到账。"
    full = await assess_quality(
        _case(expected_answer=expected),
        output="签收之日起 7 天内可无理由退货 [1]，退款 3-5 个工作日到账。",
        pool=pool,
        citations=[],
    )
    assert full["answer_recall"]["score"] == 1.0
    assert full["context_recall"]["score"] == 1.0
    partial = await assess_quality(
        _case(expected_answer=expected), output="签收之日起 7 天内可无理由退货。", pool=pool, citations=[]
    )
    assert partial["answer_recall"]["score"] == 0.5, "生成侧漏掉第二要点"
    assert partial["answer_recall"]["missing"]
    assert partial["context_recall"]["score"] == 1.0, "检索侧其实有该要点"


async def test_context_recall_low_when_retrieval_misses():
    pool = _pool(("保修政策", _WARRANTY))  # 检索完全没召回退货内容
    quality = await assess_quality(
        _case(expected_answer="签收后 7 天内可无理由退货。"), output="数码类产品保修 12 个月。", pool=pool, citations=[]
    )
    assert quality["context_recall"]["score"] == 0.0


async def test_recall_appeal_rescues_paraphrase():
    """词法覆盖不住的强改写要点经 LLM 申诉救回（context 侧）。"""
    pool = _pool(("退货政策", "商品在签收之后的 7 日之内都能无理由退货。"))
    expected = "退货时商品需保持原包装完好且配件齐全赠品也需一并退回方可受理。"
    # 调用顺序固定：第 1 轮忠实度复核（答案只有一个结论），第 2 轮召回申诉
    llm = ScriptedLLM([turn(json.dumps({"supported": {"0": True}})), turn(json.dumps({"supported": {"0": True}}))])
    quality = await assess_quality(
        _case(expected_answer=expected), output="包装完好才行。", pool=pool, citations=[], verifier=ClaimVerifier(llm)
    )
    assert quality["context_recall"].get("appealed") == 1
    assert quality["context_recall"]["score"] == 1.0


async def test_source_and_citation_recall():
    citations = [
        {"index": 1, "title": "退货政策", "cited": True},
        {"index": 2, "title": "保修政策", "cited": False},
    ]
    quality = await assess_quality(
        _case(expected_sources=["退货政策", "保修政策"]), output="x", pool=None, citations=citations
    )
    assert quality["source_recall"]["score"] == 1.0
    assert quality["citation_recall"]["score"] == 0.5, "检索到但未被正文引用的黄金来源不算引用召回"


async def test_recall_threshold_without_expected_answer_fails():
    """设了召回阈值却没给标准答案：N/A 显式判失败，不静默放过。"""
    quality = await assess_quality(_case(min_answer_recall=0.8, min_context_recall=0.8), output="x", pool=None, citations=[])
    assert quality["answer_recall"]["pass"] is False and "expected_answer" in quality["answer_recall"]["reason"]
    assert quality["context_recall"]["pass"] is False


# ───────────────────────── 聚合 / 对比 / 落库往返 ─────────────────────────


def _rows(scores_list: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        {"case_id": f"c{i}", "passed": True, "scores": scores, "latency_ms": 1.0, "cost_usd": 0.0}
        for i, scores in enumerate(scores_list, 1)
    ]


def test_quality_means_aggregate_and_compare_delta():
    current_rows = _rows(
        [
            {"faithfulness": {"score": 1.0}, "answer_recall": {"score": 0.5}},
            {"faithfulness": {"score": 0.0}, "answer_recall": {"score": 1.0}},
            {"contains": {"pass": True}},  # 无质量条目的用例不参与
        ]
    )
    baseline_rows = _rows(
        [
            {"faithfulness": {"score": 0.0}, "answer_recall": {"score": 0.5}},
            {"faithfulness": {"score": 0.0}, "answer_recall": {"score": 0.5}},
        ]
    )
    means = quality_means(current_rows)
    assert means["faithfulness"] == {"avg": 0.5, "cases": 2}
    assert means["answer_recall"]["avg"] == 0.75

    def report(eval_id: str, rate: float, results_rows: list[dict[str, Any]]) -> dict[str, Any]:
        return {"eval_id": eval_id, "pass_rate": rate, "avg_latency_ms": 1.0, "total_cost_usd": 0.0, "results": results_rows}

    comparison = compare_reports(report("cur", 1.0, current_rows), report("base", 1.0, baseline_rows))
    assert comparison["quality"]["faithfulness"] == {"current": 0.5, "baseline": 0.0, "delta": 0.5}
    assert comparison["quality"]["answer_recall"]["delta"] == 0.25
    assert comparison["verdict"] == "unchanged", "质量 delta 不改变 verdict 语义"


def test_aggregate_report_carries_quality():
    from myagent.evals.metrics import CaseResult

    results = [
        CaseResult(case_id="a", passed=True, scores={"faithfulness": {"score": 0.8, "claims": 2, "unsupported": []}}),
        CaseResult(case_id="b", passed=True),
    ]
    report = aggregate(results, dataset="d", agent="a", started=0.0)
    assert report["quality"]["faithfulness"] == {"avg": 0.8, "cases": 1}
    assert "answer_recall" not in report["quality"]


async def test_quality_roundtrip_through_db(tmp_path: Path):
    """质量条目随 score_json 落库（无需改表），历史行经 quality_means 与新报告同口径。"""
    from myagent.db import DatabaseStore, init_db, make_engine, make_session_factory

    settings = Settings(
        environment="test",
        data_dir=tmp_path / "data",
        database_url=f"sqlite+aiosqlite:///{tmp_path / 'quality.db'}",
        _env_file=None,
    )
    settings.ensure_dirs()
    engine = make_engine(settings.database_url)
    await init_db(engine)
    store = DatabaseStore(make_session_factory(engine))
    await store.save_eval_results(
        "eval_q",
        "smoke",
        "general",
        [
            {
                "case_id": "c1",
                "passed": True,
                "scores": {"faithfulness": {"score": 0.8, "claims": 2, "unsupported": []}},
                "output": "x",
                "latency_ms": 1.0,
                "cost_usd": 0.0,
            }
        ],
    )
    rows = await store.get_eval_results("eval_q")
    assert quality_means(rows)["faithfulness"]["avg"] == 0.8
    assert await engine.dispose() is None


# ───────────────────────── runner 取证钩子与 EvalRunner 接线 ─────────────────────────


def test_runner_keep_and_take_evidence():
    from myagent.core.agents.spec import AgentRegistry
    from myagent.core.runtime.runner import AgentRunner

    runner = AgentRunner(SimpleNamespace(registry=SimpleNamespace(approval_policy="dangerous"), memory=None), AgentRegistry())
    runner.keep_evidence("run_x")
    assert "run_x" in runner._evidence_keep
    assert runner.take_evidence("run_x") is None, "run 尚未收尾：无台账可取"
    assert "run_x" not in runner._evidence_keep, "取走即清，防残留"
    # 未登记的 run 取走也是无害 no-op
    assert runner.take_evidence("run_never_kept") is None


@pytest.fixture
async def kernel(tmp_path: Path):
    """Offline kernel with the demo model + business tools（与 test_evals_adapter 同款）。"""
    settings = Settings(
        environment="test",
        data_dir=tmp_path / "data",
        database_url=f"sqlite+aiosqlite:///{tmp_path / 'eval.db'}",
        examples_dir=tmp_path / "datasets",
        _env_file=None,
    )
    settings.cache.enabled = False
    settings.ensure_dirs()
    from myagent.server.state import build_state, startup

    state = build_state(settings)
    await startup(state)  # creates the DB schema
    return state


async def test_eval_runner_produces_faithfulness_for_tool_cases(kernel):
    """工具输出是证据：有证据的用例产出忠实度条目；无证据用例不产出；通过率不受只报分条目影响。"""
    from myagent.evals.runner import EvalRunner

    dataset = EvalDataset(
        name="quality",
        cases=[
            EvalCase(
                id="calc", query="帮我算 12*8+5", agent="general", expected_tools=["calculator"],
                expected_contains=["101"], expected_answer="12*8+5 = 101",
            ),
            EvalCase(id="chat", query="你好呀", agent="general", must_not_call_tools=True),
        ],
    )
    evaluator = EvalRunner(kernel.runner, principal=Principal.from_roles("eval", ["editor"]))
    report = await evaluator.run(dataset)
    assert report["pass_rate"] == 1.0, report["metric_failures"]
    rows = {row["case_id"]: row for row in report["results"]}
    assert "faithfulness" in rows["calc"]["scores"], "工具输出进了证据台账 → 忠实度产出"
    assert "answer_recall" in rows["calc"]["scores"], "有标准答案 → 召回产出"
    assert "faithfulness" not in rows["chat"]["scores"], "无证据不产出"
    assert report["quality"]["faithfulness"]["cases"] == 1
    assert report["quality"]["answer_recall"]["cases"] == 1


async def test_eval_runner_threshold_links_passed(kernel):
    """质量阈值联动 passed：N/A（无证据）判失败并计入 metric_failures。"""
    from myagent.evals.runner import EvalRunner

    dataset = EvalDataset(
        name="quality-threshold",
        cases=[
            EvalCase(
                id="calc-th", query="帮我算 12*8+5", agent="general", expected_tools=["calculator"],
                expected_contains=["101"], min_faithfulness=0.4,
            ),
            EvalCase(id="chat-th", query="你好呀", agent="general", must_not_call_tools=True, min_faithfulness=0.9),
        ],
    )
    evaluator = EvalRunner(kernel.runner, principal=Principal.from_roles("eval", ["editor"]))
    report = await evaluator.run(dataset)
    assert report["pass_rate"] == 0.5
    assert report["metric_failures"].get("faithfulness") == 1, "chat-th 因 no_evidence 判失败"


async def test_eval_runner_leaves_no_evidence_behind(kernel):
    """finally take_evidence：评测结束后 runner 不残留取证登记。"""
    from myagent.evals.runner import EvalRunner

    dataset = EvalDataset(name="cleanup", cases=[EvalCase(id="chat", query="你好呀", agent="general", must_not_call_tools=True)])
    evaluator = EvalRunner(kernel.runner, principal=Principal.from_roles("eval", ["editor"]))
    await evaluator.run(dataset)
    assert not kernel.runner._evidence_keep
    assert not kernel.runner._evidence


async def test_eval_runner_seeds_history_for_multiturn_cases(settings):
    """多轮用例 history 预置：run 启动前写进会话，模型收到的上下文含历史轮次。"""
    from myagent.core.agents.spec import AgentSpec
    from myagent.core.llm.fake import turn
    from myagent.evals.dataset import HistoryTurn
    from myagent.evals.runner import EvalRunner
    from tests.test_agent_kernel import make_kernel

    runner, llm = make_kernel(
        [turn(content="好的。")],
        settings,
        specs=[AgentSpec(name="general", mode="react", use_memory=False, max_steps=3)],
    )
    dataset = EvalDataset(
        name="multiturn",
        cases=[
            EvalCase(
                id="mt-followup",
                query="那二线城市呢",
                agent="general",
                history=[
                    HistoryTurn(role="user", content="一线城市住宿标准是多少"),
                    HistoryTurn(role="assistant", content="每晚上限 500 元。"),
                ],
            )
        ],
    )
    evaluator = EvalRunner(runner, principal=Principal.from_roles("eval", ["editor"]))
    report = await evaluator.run(dataset)
    assert report["pass_rate"] == 1.0, report["metric_failures"]
    # 历史轮次到达了模型：ScriptedLLM 记录的首条请求里含历史正文与本轮提问
    sent = llm.calls[0]
    blob = " ".join(str(m.get("content") or "") for m in sent)
    assert "一线城市住宿标准是多少" in blob and "500 元" in blob
    assert "那二线城市呢" in blob, "本轮提问也必须在场"


async def test_eval_runner_seeds_history_persisted_on_db_store(settings):
    """DB 后端：history 必须落库——prepare_run 从 store 重读会话，只 append 会丢。"""
    from myagent.core.agents.spec import AgentSpec
    from myagent.core.llm.fake import turn
    from myagent.db import DatabaseStore, init_db, make_engine, make_session_factory
    from myagent.evals.dataset import HistoryTurn
    from myagent.evals.runner import EvalRunner
    from tests.test_agent_kernel import make_kernel

    settings.ensure_dirs()
    engine = make_engine(settings.database_url)
    await init_db(engine)
    store = DatabaseStore(make_session_factory(engine))
    runner, _ = make_kernel(
        [turn(content="好的。")],
        settings,
        specs=[AgentSpec(name="general", mode="react", use_memory=False, max_steps=3)],
    )
    runner.store = store
    persisted_messages: list[list[str]] = []
    original_delete = runner.delete_session

    async def snapshot_before_delete(session_id: str) -> Any:
        # 评测收尾会删会话（keep eval data out of session lists）——删除前从 DB 取证
        session = await store.get_session(session_id)
        if session is not None:
            persisted_messages.append([m.content for m in session.messages])
        return await original_delete(session_id)

    runner.delete_session = snapshot_before_delete
    dataset = EvalDataset(
        name="multiturn-db",
        cases=[
            EvalCase(
                id="mt-db",
                query="那二线城市呢",
                agent="general",
                history=[HistoryTurn(role="user", content="一线城市住宿标准是多少")],
            )
        ],
    )
    evaluator = EvalRunner(runner, principal=Principal.from_roles("eval", ["editor"]))
    await evaluator.run(dataset)
    assert any("一线城市住宿标准是多少" in messages for messages in persisted_messages)
    await engine.dispose()
