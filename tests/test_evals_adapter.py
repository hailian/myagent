"""Evaluation framework + LangGraph adapter parity tests (offline, scripted model)."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from myagent.config import AgentSettings, Settings
from myagent.core.agents.loops import LoopServices
from myagent.core.agents.spec import AgentSpec
from myagent.core.context_engineering import ContextBuilder
from myagent.core.llm.fake import ScriptedLLM, turn
from myagent.core.tools.base import ToolRegistry, tool
from myagent.db import DatabaseStore, init_db, make_engine, make_session_factory
from myagent.evals.dataset import EvalCase, EvalDataset
from myagent.evals.metrics import CaseResult, LLMJudge, aggregate, compare_reports, score_case
from myagent.evals.runner import EvalRunner
from myagent.integrations.langgraph_adapter import LangGraphReActAgent
from myagent.security.permissions import Principal
from myagent.server.state import build_state


# ───────────────────────── scoring ─────────────────────────
def _run_stub(**kwargs: Any) -> Any:
    base = {
        "output": "[1] 订单已发货，预计明天送达。",
        "status": SimpleNamespace(value="completed"),
        "error": None,
        "citations": [{"index": 1, "title": "政策"}],
        "usage": {"steps": 2, "tool_calls": 1, "cost": 0.01},
        "events": [SimpleNamespace(type="tool.result", data={"tool": "get_order"})],  # 评测只计实际执行的工具（TOOL_RESULT）
        "created_at": 0.0,
        "finished_at": 1.5,
    }
    base.update(kwargs)
    return SimpleNamespace(**base)


@dataclass
class _Case:
    id: str = "c1"
    expected_contains: list[str] = field(default_factory=lambda: ["已发货"])
    forbidden_contains: list[str] = field(default_factory=lambda: ["失败"])
    expected_tools: list[str] = field(default_factory=lambda: ["get_order"])
    forbidden_tools: list[str] = field(default_factory=list)
    must_cite: bool = True
    must_not_call_tools: bool = False
    max_latency_ms: float = 2000.0
    max_cost_usd: float = 0.1


def test_score_case_all_metrics():
    result = score_case(_Case(), _run_stub())
    assert result.passed is True
    assert result.latency_ms == 1500.0
    assert result.scores["citation"]["pass"] is True

    failing = score_case(
        _Case(),
        _run_stub(output="查无此单", events=[SimpleNamespace(type="tool.result", data={"tool": "web_search"})]),
    )
    assert failing.passed is False
    failed_names = {name for name, verdict in failing.scores.items() if not verdict["pass"]}
    assert "contains" in failed_names and "tool_recall" in failed_names


def test_aggregate_report():
    results = [
        CaseResult(case_id="a", passed=True, latency_ms=100, cost_usd=0.01),
        CaseResult(case_id="b", passed=False, scores={"contains": {"pass": False}}, latency_ms=300, cost_usd=0.02),
    ]
    report = aggregate(results, dataset="d", agent="a", started=0.0)
    assert report["pass_rate"] == 0.5
    assert report["metric_failures"] == {"contains": 1}
    assert report["avg_latency_ms"] == 200.0


# ───────────────────────── eval runner ─────────────────────────
@pytest.fixture
async def kernel(tmp_path: Path):
    """Offline kernel with the demo model + business tools (same as examples)."""
    settings = Settings(
        environment="test",
        data_dir=tmp_path / "data",
        database_url=f"sqlite+aiosqlite:///{tmp_path / 'eval.db'}",
        examples_dir=tmp_path / "datasets",
        _env_file=None,
    )
    settings.cache.enabled = False
    settings.ensure_dirs()
    from myagent.server.state import startup

    state = build_state(settings)
    await startup(state)  # creates the DB schema
    return state


async def test_eval_runner_offline_smoke(kernel):
    dataset = EvalDataset(
        name="offline-smoke",
        cases=[
            EvalCase(id="calc", query="帮我算 12*8+5", agent="general", expected_tools=["calculator"], expected_contains=["101"]),
            EvalCase(id="chat", query="你好呀", agent="general", must_not_call_tools=True),
        ],
    )
    evaluator = EvalRunner(kernel.runner, principal=Principal.from_roles("eval", ["editor"]))
    report = await evaluator.run(dataset)
    assert report["cases"] == 2
    assert report["pass_rate"] == 1.0, report["metric_failures"]
    assert {row["case_id"] for row in report["results"]} == {"calc", "chat"}
    calc = next(row for row in report["results"] if row["case_id"] == "calc")
    assert "calculator" in calc["tool_calls"]
    sessions = await kernel.runner.list_sessions()
    assert all(not s.subject.startswith("eval:") for s in sessions)  # eval sessions cleaned up


async def test_eval_runner_writes_history(kernel):
    dataset = EvalDataset(name="history", cases=[EvalCase(id="chat", query="你好", agent="general", must_not_call_tools=True)])
    evaluator = EvalRunner(kernel.runner, principal=Principal.from_roles("eval", ["editor"]))
    report = await evaluator.run(dataset)
    runs = await kernel.store.list_eval_runs()
    assert runs and runs[0]["eval_id"] == report["eval_id"]
    audit = await kernel.store.list_audit(action="eval.run")
    assert audit and audit[0]["actor"] == "eval"


async def test_llm_judge_scores_via_scripted_model():
    llm = ScriptedLLM([turn(json.dumps({"score": 0.85, "rationale": "回答准确且简洁"}))])
    verdict = await LLMJudge(llm).judge("怎么退货", "签收后 7 天内可无理由退货。")
    assert verdict["score"] == 0.85 and "简洁" in verdict["rationale"]
    broken = ScriptedLLM([turn("不是 JSON")])
    verdict2 = await LLMJudge(broken).judge("q", "a")
    assert verdict2["score"] is None


async def test_llm_judge_messages_end_with_user():
    """judge 消息必须是 system+user 且 user 收尾——只含 system 的数组被部分
    provider 拒绝（实测 GLM 400 "messages 参数非法"），真实模型下 judge 曾 100% 失败。"""
    llm = ScriptedLLM([turn(json.dumps({"score": 0.9, "rationale": "ok"}))])
    await LLMJudge(llm).judge("怎么退货", "7 天无理由。")
    sent = llm.calls[-1]  # ScriptedLLM 记录 OpenAI 格式消息
    assert len(sent) == 2
    assert sent[0]["role"] == "system" and "评分细则" in (sent[0]["content"] or "")
    assert sent[-1]["role"] == "user" and "怎么退货" in (sent[-1]["content"] or "") and "7 天无理由" in (sent[-1]["content"] or "")


# ───────────────────────── LangGraph adapter ─────────────────────────
def test_compare_reports_transitions_and_verdict():
    from myagent.evals.metrics import compare_reports

    def report(eval_id, pass_rate, results):
        return {"eval_id": eval_id, "pass_rate": pass_rate, "avg_latency_ms": 100, "total_cost_usd": 0.01, "results": results}

    baseline = report(
        "base",
        0.5,
        [
            {"case_id": "a", "passed": True},
            {"case_id": "b", "passed": False},
        ],
    )
    current = report(
        "curr",
        1.0,
        [
            {"case_id": "a", "passed": True},  # still_passing
            {"case_id": "b", "passed": True},  # fixed
            {"case_id": "c", "passed": False},  # 新增失败用例（不在基线，不算 regressed）
        ],
    )
    comparison = compare_reports(current, baseline)
    assert comparison["verdict"] == "improved"
    assert comparison["pass_rate"]["delta"] == pytest.approx(0.5)
    assert comparison["transitions"]["fixed"] == ["b"]
    assert comparison["transitions"]["still_passing"] == ["a"]

    regressed = compare_reports(
        report("curr", 0.0, [{"case_id": "a", "passed": False}]),  # current 参数在前
        baseline,  # 基线通过率 0.5
    )
    assert regressed["verdict"] == "regressed"
    assert regressed["transitions"]["regressed"] == ["a"]


async def test_eval_results_roundtrip_and_compare(tmp_path: Path):
    """两次评测入库 → get_eval_results → compare_reports 迁移正确。"""
    settings = Settings(
        environment="test",
        data_dir=tmp_path / "data",
        database_url=f"sqlite+aiosqlite:///{tmp_path / 'eval.db'}",
        _env_file=None,
    )
    settings.ensure_dirs()
    engine = make_engine(settings.database_url)
    await init_db(engine)
    store = DatabaseStore(make_session_factory(engine))
    await store.save_eval_results(
        "eval_old",
        "smoke",
        "general",
        [
            {"case_id": "c1", "passed": False, "scores": {}, "output": "x", "latency_ms": 50, "cost_usd": 0.001},
            {"case_id": "c2", "passed": True, "scores": {}, "output": "y", "latency_ms": 50, "cost_usd": 0.001},
        ],
    )
    await store.save_eval_results(
        "eval_new",
        "smoke",
        "general",
        [
            {"case_id": "c1", "passed": True, "scores": {}, "output": "x", "latency_ms": 40, "cost_usd": 0.001},
            {"case_id": "c2", "passed": True, "scores": {}, "output": "y", "latency_ms": 60, "cost_usd": 0.001},
        ],
    )
    current = await store.get_eval_results("eval_new")
    baseline = await store.get_eval_results("eval_old")
    assert len(current) == 2 and len(baseline) == 2

    def fake_agg(results, eval_id):
        cases = len(results)
        passed = sum(1 for r in results if r["passed"])
        return {
            "eval_id": eval_id,
            "cases": cases,
            "passed": passed,
            "pass_rate": round(passed / cases, 3) if cases else 0.0,
            "avg_latency_ms": sum(r["latency_ms"] for r in results) / cases if cases else 0,
            "total_cost_usd": sum(r["cost_usd"] for r in results),
            "results": results,
        }

    comparison = compare_reports(fake_agg(current, "eval_new"), fake_agg(baseline, "eval_old"))
    assert comparison["verdict"] == "improved"
    assert comparison["transitions"]["fixed"] == ["c1"]
    assert await engine.dispose() is None


def _langgraph_available() -> bool:
    """langgraph 为可选依赖：未安装时跳过对照实现测试而不是 ImportError（审计 P1-8）。"""
    import importlib.util

    return importlib.util.find_spec("langgraph") is not None


@pytest.mark.skipif(not _langgraph_available(), reason="未安装 langgraph（langgraph extra）")
async def test_langgraph_supervisor_topology(tmp_path: Path):
    """LangGraph 版多智能体：supervisor → 专家（handoff/fanout）→ integrate。"""
    import json as jsonlib
    from types import SimpleNamespace as NS

    from myagent.config import AgentSettings
    from myagent.core.agents.loops import LoopServices
    from myagent.core.agents.spec import AgentSpec
    from myagent.core.context_engineering import ContextBuilder
    from myagent.core.llm.fake import ScriptedLLM, turn
    from myagent.core.tools.base import ToolRegistry
    from myagent.integrations.langgraph_adapter import LangGraphSupervisorAgent
    from myagent.security.permissions import Principal

    @tool(risk_level="safe", name="calculator")
    def calculator(expression: str) -> str:
        """计算表达式"""
        return f"{expression} = {eval(expression)}"  # noqa: S307

    registry = ToolRegistry(approval_policy="never")
    registry.register(calculator)
    # 决策轮序列：fanout → （专家各自 ReAct：kb 两轮 / cs 两轮）→ 整合
    llm = ScriptedLLM(
        [
            turn(
                content=jsonlib.dumps(
                    {
                        "fanout": [
                            {"agent": "kb_qa", "instruction": "查退货政策"},
                            {"agent": "customer_service", "instruction": "查订单"},
                        ]
                    },
                    ensure_ascii=False,
                )
            ),
            turn(content="政策：7 天无理由退货。"),  # kb_qa（无工具直接答）
            turn(content="订单已发货。"),  # customer_service
            turn(content="政策允许退货，订单已发货。"),  # 整合
        ]
    )

    class RouterStub:
        def select(self, hint=None, tier=None, model=None):  # noqa: ANN001, ANN202
            return NS(llm=llm, model="scripted", tier="medium", reason="stub", estimated_cost=0.0)

    services = LoopServices(
        router=RouterStub(),
        registry=registry,
        context_builder=ContextBuilder(max_input_tokens=8000),
        settings=NS(agent=AgentSettings()),
        container=NS(workspace_for=lambda s: tmp_path / "ws"),
    )
    sup = AgentSpec(name="sup", mode="supervisor", system_prompt="主管", subagents=["kb_qa", "customer_service"])
    kb = AgentSpec(name="kb_qa", mode="react", system_prompt="知识库助手", max_steps=2)
    cs = AgentSpec(name="customer_service", mode="react", system_prompt="客服助手", max_steps=2)
    agent = LangGraphSupervisorAgent(
        services, sup, {"kb_qa": kb, "customer_service": cs}, principal=Principal.from_roles("lg", ["editor"])
    )
    result = await agent.run("退货政策？订单呢？")
    assert "退货" in result["output"] and "发货" in result["output"]
    assert {h["to"] for h in result["handoffs"]} == {"kb_qa", "customer_service"}
    assert len(result["reports"]) == 2


@pytest.mark.skipif(not _langgraph_available(), reason="未安装 langgraph（langgraph extra）")
async def test_langgraph_react_parity(tmp_path: Path):
    """The same task solved via the LangGraph topology matches the built-in loop."""

    @tool(risk_level="safe", name="calculator")
    def calculator(expression: str) -> str:
        """计算表达式"""
        return f"{expression} = {eval(expression)}"  # noqa: S307 - controlled test input

    registry = ToolRegistry(approval_policy="never")
    registry.register(calculator)
    # 2 turns for run() + 2 more for the second graph execution in stream_events().
    llm = ScriptedLLM(
        [
            turn(tool_calls=[("calculator", {"expression": "3*7"})]),
            turn(content="3 乘以 7 等于 21。"),
            turn(tool_calls=[("calculator", {"expression": "3*7"})]),
            turn(content="3 乘以 7 等于 21。"),
        ]
    )

    class RouterStub:
        def select(self, hint=None, tier=None, model=None):  # noqa: ANN001, ANN202
            return SimpleNamespace(llm=llm, model="scripted", tier="medium", reason="stub", estimated_cost=0.0)

    services = LoopServices(
        router=RouterStub(),  # type: ignore[arg-type]
        registry=registry,
        context_builder=ContextBuilder(max_input_tokens=8000),
        settings=SimpleNamespace(agent=AgentSettings()),
        container=SimpleNamespace(workspace_for=lambda s: tmp_path / "ws"),
    )
    spec = AgentSpec(name="math", mode="react", max_steps=4)
    agent = LangGraphReActAgent(services, spec, principal=Principal.from_roles("lg", ["editor"]))
    result = await agent.run("帮我算 3*7")
    assert "21" in result["output"]
    assert result["tool_trace"] and result["tool_trace"][0]["tool"] == "calculator"
    assert result["steps"] >= 2
    events = [event async for event in agent.stream_events("帮我算 3*7")]
    node_names = [event["node"] for event in events]
    assert "model" in node_names and "tools" in node_names
