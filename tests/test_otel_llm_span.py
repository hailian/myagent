"""OTel LLM 子 span（list.md 面试缺口 #18）：llm.request ↔ message.completed
配对导出 llm.chat.* span（含 model 与 token 属性）。"""

from __future__ import annotations

from typing import Any

from myagent.core.events import AgentEvent, EventEmitter, EventType
from myagent.core.runtime.runner import RunRecord, RunStatus


class _FakeBridge:
    """记录导出调用的假桥（available=True，不依赖 opentelemetry 安装）。"""

    def __init__(self) -> None:
        self.spans: list[dict[str, Any]] = []
        self.available = True

    def export_finished_span(self, name, *, start_ts, end_ts, status="ok", attributes=None):
        self.spans.append(
            {"name": name, "start_ts": start_ts, "end_ts": end_ts, "status": status, "attributes": attributes or {}}
        )


class _Container:
    def __init__(self, bridge: _FakeBridge) -> None:
        self.extra = {"otel": bridge}


def _run(events: list[AgentEvent]) -> RunRecord:
    return RunRecord(id="run-otel", session_id="s1", agent="test", status=RunStatus.COMPLETED, finished_at=100.0)


def _events() -> list[AgentEvent]:
    # stage 是同步方法（stage → 不通知订阅者，仅供内存序列），emit 是 async——
    # 本测试无需订阅者，直接 stage 构造事件序列
    emitter = EventEmitter("run-otel")
    emitter.stage(EventType.RUN_STARTED, {"agent": "test"})
    emitter.stage(
        EventType.LLM_REQUEST, {"model": "glm-4-flash", "messages": [{"role": "user", "content": "hi"}], "tools_count": 0}
    )
    emitter.stage(
        EventType.MESSAGE_COMPLETED,
        {"content": "hello", "usage": {"input_tokens": 10, "output_tokens": 5, "cost": 0.001}},
    )
    emitter.stage(EventType.TOOL_CALL, {"tool": "calculator", "tool_call_id": "c1"})
    emitter.stage(EventType.TOOL_RESULT, {"tool": "calculator", "tool_call_id": "c1", "success": True, "output": "3"})
    emitter.stage(EventType.LLM_REQUEST, {"model": "glm-4-flash", "messages": [], "tools_count": 1})
    emitter.stage(
        EventType.MESSAGE_COMPLETED, {"content": "done", "usage": {"input_tokens": 20, "output_tokens": 8, "cost": 0.002}}
    )
    return list(emitter.events)


def test_llm_spans_exported_with_token_attributes():
    """每次模型调用导出 llm.chat.* span：model + input/output tokens + cost。"""
    from myagent.core.agents.loops import LoopServices

    bridge = _FakeBridge()
    container = _Container(bridge)
    services = LoopServices.__new__(LoopServices)
    services.container = container
    runner = AgentRunner.__new__(AgentRunner)
    runner.services = services

    runner._export_otel_spans(_run(_events()), _events())

    llm_spans = [s for s in bridge.spans if s["name"].startswith("llm.chat.")]
    assert len(llm_spans) == 2, f"应导出 2 个 LLM span，实际 {len(llm_spans)}"
    first, second = llm_spans
    assert first["attributes"]["model"] == "glm-4-flash"
    assert first["attributes"]["input_tokens"] == 10 and first["attributes"]["output_tokens"] == 5
    assert first["attributes"]["cost"] == 0.001
    assert second["attributes"]["input_tokens"] == 20 and second["attributes"]["output_tokens"] == 8
    # 时序：request 时间 → completed 时间
    assert first["start_ts"] < first["end_ts"]


def test_tool_and_run_spans_still_exported():
    """LLM span 接入不破坏既有 run/tool span。"""
    from myagent.core.agents.loops import LoopServices

    bridge = _FakeBridge()
    services = LoopServices.__new__(LoopServices)
    services.container = _Container(bridge)
    runner = AgentRunner.__new__(AgentRunner)
    runner.services = services

    runner._export_otel_spans(_run(_events()), _events())

    names = [s["name"] for s in bridge.spans]
    assert "agent.run.test" in names
    assert "tool.calculator" in names
    assert names.count("llm.chat.glm-4-flash") == 2


def test_unavailable_bridge_exports_nothing():
    """桥不可用（未配置 OTel）：零导出、零开销（原契约不变）。"""
    from myagent.core.agents.loops import LoopServices

    class _Unavailable:
        available = False

        def export_finished_span(self, *args, **kwargs):
            raise AssertionError("不可用时不应导出")

    services = LoopServices.__new__(LoopServices)
    services.container = _Container(_Unavailable())
    runner = AgentRunner.__new__(AgentRunner)
    runner.services = services

    runner._export_otel_spans(_run(_events()), _events())  # 不抛即通过


def test_llm_span_pairs_fifo_without_orphans():
    """无 message.completed 配对的 llm.request 不产出孤儿 span（防御）。"""
    from myagent.core.agents.loops import LoopServices

    bridge = _FakeBridge()
    services = LoopServices.__new__(LoopServices)
    services.container = _Container(bridge)
    runner = AgentRunner.__new__(AgentRunner)
    runner.services = services

    emitter = EventEmitter("run-otel")
    emitter.stage(EventType.LLM_REQUEST, {"model": "m", "messages": [], "tools_count": 0})
    emitter.stage(EventType.MESSAGE_COMPLETED, {"content": "x", "usage": {"input_tokens": 1, "output_tokens": 1}})
    emitter.stage(EventType.LLM_REQUEST, {"model": "m", "messages": [], "tools_count": 0})  # 无配对
    runner._export_otel_spans(_run(emitter.events), list(emitter.events))

    llm_spans = [s for s in bridge.spans if s["name"].startswith("llm.chat.")]
    assert len(llm_spans) == 1  # 孤儿 request 不产出 span


from myagent.core.runtime.runner import AgentRunner  # noqa: E402 - 测试底部导入避免循环
