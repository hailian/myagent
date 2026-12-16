"""seed 随机种子 + 一等指标（list.md 面试缺口 #19）。"""

from __future__ import annotations

from myagent.core.llm.base import ChatParams
from myagent.core.llm.openai_compat import OpenAICompatLLM
from myagent.core.types import Message, Role
from myagent.observability.metrics import Metrics

# ───────────────────────── seed 透传 ─────────────────────────


def _llm() -> OpenAICompatLLM:
    return OpenAICompatLLM(
        model="test-model",
        api_key="test-key",
        base_url="http://127.0.0.1:1/v1",
    )


def test_seed_in_request_when_set():
    """seed 非 None 时进入请求体——与 #17 输入快照组合成完整复现条件。"""
    llm = _llm()
    kwargs = llm._request_kwargs(
        [Message(role=Role.USER, content="q")],
        ChatParams(seed=42),
        stream=False,
    )
    assert kwargs["seed"] == 42


def test_seed_absent_by_default():
    """默认 None：不发 seed 字段（端点默认随机，零配置行为不变）。"""
    llm = _llm()
    kwargs = llm._request_kwargs(
        [Message(role=Role.USER, content="q")],
        None,
        stream=False,
    )
    assert "seed" not in kwargs


def test_seed_zero_is_sent():
    """seed=0 是合法种子（非 None 判断而非真值判断）。"""
    llm = _llm()
    kwargs = llm._request_kwargs(
        [Message(role=Role.USER, content="q")],
        ChatParams(seed=0),
        stream=False,
    )
    assert kwargs["seed"] == 0


def test_seed_merges_with_defaults():
    """模型级默认 seed + 调用级覆盖（merge 语义同其他参数）。"""
    llm = _llm()
    base = ChatParams(seed=7)
    kwargs = llm._request_kwargs([Message(role=Role.USER, content="q")], base, stream=False)
    assert kwargs["seed"] == 7


# ───────────────────────── 一等指标 ─────────────────────────


def test_tool_failure_rate():
    """工具失败率 = error 计数 / 全部计数（带 tool 标签单工具口径）。"""
    metrics = Metrics()
    metrics.incr("tool_calls_total", {"tool": "calculator", "status": "ok"})
    metrics.incr("tool_calls_total", {"tool": "calculator", "status": "ok"})
    metrics.incr("tool_calls_total", {"tool": "calculator", "status": "error"})
    assert metrics.tool_failure_rate({"tool": "calculator"}) == 1 / 3
    # 全部工具聚合口径（labels 为空）
    metrics.incr("tool_calls_total", {"tool": "http_request", "status": "error"})
    assert metrics.tool_failure_rate() == 2 / 4


def test_tool_failure_rate_zero_when_no_data():
    """无数据时返回 0（不告警空转）。"""
    metrics = Metrics()
    assert metrics.tool_failure_rate() == 0.0


def test_citation_hit_rate():
    """引用命中率 = cited / (cited + uncited)。"""
    metrics = Metrics()
    metrics.incr("kb_citations_total", {"agent": "kb_qa", "cited": "true"})
    metrics.incr("kb_citations_total", {"agent": "kb_qa", "cited": "true"})
    metrics.incr("kb_citations_total", {"agent": "kb_qa", "cited": "false"})
    assert metrics.citation_hit_rate({"agent": "kb_qa"}) == 2 / 3
    assert metrics.citation_hit_rate() == 2 / 3


def test_rate_renders_in_exposition():
    """基础计数器与聚合比率都随 /metrics 文本导出——告警规则可直接引用比率，
    不必消费方各自用 PromQL 重算口径。"""
    metrics = Metrics()
    metrics.incr("tool_calls_total", {"tool": "calculator", "status": "error"})
    metrics.incr("tool_calls_total", {"tool": "calculator", "status": "ok"})
    metrics.incr("kb_citations_total", {"cited": "true"})
    metrics.incr("kb_citations_total", {"cited": "false"})
    text = metrics.render()
    assert "myagent_tool_calls_total" in text
    assert 'status="error"' in text
    assert "myagent_tool_failure_rate 0.5" in text
    assert "myagent_citation_hit_rate 0.5" in text
    assert metrics.snapshot()["rates"] == {"tool_failure_rate": 0.5, "citation_hit_rate": 0.5}
