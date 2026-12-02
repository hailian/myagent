"""LangGraph adapter: run the platform's ReAct agent as a LangGraph StateGraph.

This is the "framework interop" seam: the same LoopServices (models, tool
registry, guardrails, budget) drive both the built-in loop and a LangGraph
graph, so teams can benchmark the engines or migrate incrementally. The graph
is the canonical ReAct topology — ``model`` node → conditional edge →
``tools`` node → back to ``model`` → ``END`` — with streaming tokens surfaced
through LangGraph's ``stream`` API.
"""

from __future__ import annotations

import asyncio
import operator
import time
from collections.abc import AsyncIterator
from dataclasses import asdict, is_dataclass
from typing import Annotated, Any, TypedDict

from ..core.agents.loops import LoopServices
from ..core.agents.spec import AgentSpec
from ..errors import ApprovalRequired, LLMBudgetExceededError
from ..core.llm.base import ChatParams, StreamAccumulator
from ..core.tools.base import ToolContext, ToolResult
from ..core.types import Message, Role, Usage, tool_message
from ..security.permissions import Principal
from ..utils import extract_json, truncate_text


class AgentState(TypedDict, total=False):
    messages: Annotated[list[Message], operator.add]
    tool_trace: Annotated[list[dict[str, Any]], operator.add]
    usage: Usage
    steps: int
    error: str | None


class LangGraphReActAgent:
    """A LangGraph implementation of the platform ReAct loop."""

    def __init__(
        self, services: LoopServices, spec: AgentSpec, *, principal: Principal | None = None, max_steps: int | None = None
    ) -> None:
        try:
            from langgraph.graph import END, StateGraph
        except ImportError as exc:  # 可选依赖缺失给可操作报错（审计 P2）
            raise RuntimeError("LangGraph 未安装：请 `pip install -e \".[langgraph]\"` 或改用内置 ReAct 循环") from exc

        if not services.router:
            raise ValueError("LangGraphReActAgent needs LoopServices with a model router")
        self.services = services
        self.spec = spec
        self.principal = principal or Principal.from_roles("langgraph", ["editor"])
        self.max_steps = max_steps or spec.max_steps
        self.usage = Usage()
        graph = StateGraph(AgentState)
        graph.add_node("model", self._model_node)
        graph.add_node("tools", self._tools_node)
        graph.set_entry_point("model")
        graph.add_conditional_edges("model", self._route, {"tools": "tools", END: END})
        graph.add_edge("tools", "model")
        self.graph = graph.compile()
        self._approved: set[str] = set()  # run(approved=…) 经实例透传给 _tools_node

    # ───────────────────────── nodes ─────────────────────────
    def _system_messages(self) -> list[Message]:
        parts = [self.spec.system_prompt or "你是一个乐于助人的智能助手。"]
        parts.append("你可以调用上面列出的工具（若有）。工具报错时阅读错误信息并修正参数重试；得到足够信息后直接给出最终回答。")
        return [Message(role=Role.SYSTEM, content="\n\n".join(parts))]

    async def _model_node(self, state: AgentState) -> AgentState:
        messages = [*self._system_messages(), *state["messages"]]
        decision = self.services.router.select(model=self.spec.model) if self.spec.model else self.services.router.select()
        llm = decision.llm
        params = llm.params()
        if llm.supports_tools:
            params = params.merge(_params_with_tools(self.services.registry.to_openai(self.principal, self.spec.tools)))
        accumulator = StreamAccumulator()
        # 只取最后一次 usage（全库核对六 低项，与 loops.call_model 同口径）：逐帧
        # 累计回报的兼容层（Ollama/vLLM）原先按 chunk 数成倍计入（实测 10/3 记成
        # 30/9——token 与成本双倍）。每次模型调用只加一份。
        final_usage = Usage()
        async for chunk in llm.stream(messages, params):
            if chunk.usage:
                final_usage = chunk.usage
            accumulator.add(chunk)
        self.usage = self.usage + final_usage
        message = accumulator.message(agent=self.spec.name)
        message.metadata["usage"] = final_usage
        return {"messages": [message], "steps": state.get("steps", 0) + 1, "usage": self.usage}

    async def _tools_node(self, state: AgentState) -> AgentState:
        last = state["messages"][-1]
        if not last.tool_calls:
            return {"tool_trace": state.get("tool_trace", [])}
        ctx = ToolContext(principal=self.principal, agent=self.spec.name, services=self.services.container)
        ctx.approved = set(self._approved)  # run(approved=…) 透传（全库核对六 低项：原先无效）
        trace: list[dict[str, Any]] = []
        for call in last.tool_calls:
            try:
                result = await self.services.registry.invoke(call, ctx=ctx)
            except ApprovalRequired as exc:
                # 对照原生循环：LangGraph 拓扑无审批停车/恢复通道——降级为失败结果
                # 回传模型自行解释（原实现 ApprovalRequired 击穿整图、run 直接炸）
                result = ToolResult.failed(f"approval required: {exc}")
            trace.append({"tool": call.name, "success": result.success, "output": result.output[:500]})
            state["messages"].append(tool_message(call.id, result.output, name=call.name, success=result.success))
        return {"messages": [], "tool_trace": trace}

    def _route(self, state: AgentState) -> str:
        last = state["messages"][-1]
        if state.get("steps", 0) >= self.max_steps:
            return "__end__"
        return "tools" if last.is_tool_call_request else "__end__"

    # ───────────────────────── public API ─────────────────────────
    async def run(self, user_input: str, *, approved: set[str] | None = None) -> dict[str, Any]:
        """Run to completion; returns the final message and telemetry."""
        self._approved = set(approved or ())  # 透传给 _tools_node（原先参数被忽略）
        started = time.perf_counter()
        final_state = await self.graph.ainvoke(
            {
                "messages": [Message(role=Role.USER, content=user_input)],
                "tool_trace": [],
                "usage": Usage(),
                "steps": 0,
                "error": None,
            },
            config={"recursion_limit": self.max_steps * 2 + 6},
        )
        messages: list[Message] = final_state["messages"]
        final = next((m for m in reversed(messages) if m.role is Role.ASSISTANT and not m.is_tool_call_request), messages[-1])
        # 步数耗尽且没有最终回答（停在工具调用上）：对照原生循环抛预算错误——
        # 原先静默返回空 output，调用方无从区分"模型答了空话"与"预算截断"
        if final_state.get("steps", 0) >= self.max_steps and (
            final.is_tool_call_request or not final.content
        ):
            raise LLMBudgetExceededError(f"run exceeded the {self.max_steps}-step budget (langgraph adapter)")
        return {
            "output": final.content,
            "messages": messages,
            "tool_trace": final_state.get("tool_trace", []),
            "usage": self.usage,
            "steps": final_state.get("steps", 0),
            "latency_ms": (time.perf_counter() - started) * 1000,
        }

    async def stream_events(self, user_input: str) -> AsyncIterator[dict[str, Any]]:
        """Stream LangGraph node transitions (model/tools) as JSON events."""

        # langgraph >= 1.2 yields bare {node: update} dicts for a single stream mode.
        async for chunk in self.graph.astream(
            {"messages": [Message(role=Role.USER, content=user_input)], "tool_trace": [], "usage": Usage(), "steps": 0},
            config={"recursion_limit": self.max_steps * 2 + 6},
            stream_mode="updates",
        ):
            for node, update in _as_items(chunk):
                yield {"node": node, "update": _jsonable(update)}


def _as_items(chunk: Any) -> list[tuple[str, Any]]:
    """updates mode → {node: update}; other shapes degrade to a single item."""
    if isinstance(chunk, dict) and all(isinstance(key, str) for key in chunk) and len(chunk) <= 3:
        return list(chunk.items())
    return [("graph", chunk)]


def _jsonable(value: Any) -> Any:
    """Best-effort conversion of a LangGraph update chunk into plain JSON data."""
    import json

    def convert(node: Any) -> Any:
        if is_dataclass(node):
            return asdict(node)
        if hasattr(node, "model_dump"):
            return node.model_dump(mode="json")
        if isinstance(node, dict):
            return {key: convert(item) for key, item in node.items()}
        if isinstance(node, (list, tuple)):
            return [convert(item) for item in node]
        if isinstance(node, (str, int, float, bool)) or node is None:
            return node
        return str(node)

    return json.loads(json.dumps(convert(value), ensure_ascii=False, default=str))


def _params_with_tools(schemas: list[dict[str, Any]]):
    from ..core.llm.base import ChatParams

    return ChatParams(tools=schemas, tool_choice="auto") if schemas else ChatParams()


__all__ = ["AgentState", "LangGraphReActAgent", "LangGraphSupervisorAgent", "SupervisorState"]


class SupervisorState(TypedDict, total=False):
    goal: str
    decision: dict[str, Any]
    reports: Annotated[list[dict[str, Any]], operator.add]
    handoffs: Annotated[list[dict[str, Any]], operator.add]
    usage: Usage
    final: str
    steps: int


class LangGraphSupervisorAgent:
    """LangGraph 版多智能体编排：supervisor → (parallel) experts → integrate → END.

    与内置 SupervisorLoop 同一 LoopServices/子代理规格；拓扑：
    ``supervisor_decide`` 条件边 → ``expert_<name>``（并行 fan-out 时由
    supervisor_fanout 节点内部 gather）→ ``integrate`` → END。
    """

    def __init__(
        self,
        services: LoopServices,
        spec: AgentSpec,
        subagents: dict[str, AgentSpec],
        *,
        principal: Principal | None = None,
        max_handoffs: int = 3,
    ) -> None:
        try:
            from langgraph.graph import END, StateGraph
        except ImportError as exc:  # 可选依赖缺失给可操作报错（审计 P2）
            raise RuntimeError("LangGraph 未安装：请 `pip install -e \".[langgraph]\"` 或改用内置 SupervisorLoop") from exc

        if not subagents:
            raise ValueError("supervisor topology needs at least one sub-agent")
        self.services = services
        self.spec = spec
        self.subagents = subagents
        self.principal = principal or Principal.from_roles("langgraph-supervisor", ["editor"])
        self.max_handoffs = max_handoffs
        self.usage = Usage()
        graph = StateGraph(SupervisorState)
        graph.add_node("supervisor_decide", self._decide_node)
        graph.add_node("supervisor_fanout", self._fanout_node)
        for name, sub_spec in subagents.items():
            graph.add_node(f"expert_{name}", self._make_expert_node(name, sub_spec))
        graph.add_node("integrate", self._integrate_node)
        graph.set_entry_point("supervisor_decide")
        graph.add_conditional_edges(
            "supervisor_decide",
            self._route_after_decide,
            {
                "fanout": "supervisor_fanout",
                **{f"handoff_{name}": f"expert_{name}" for name in subagents},
                "integrate": "integrate",
                END: "integrate",
            },
        )
        graph.add_edge("supervisor_fanout", "integrate")
        for name in subagents:
            graph.add_edge(f"expert_{name}", "integrate")
        graph.add_edge("integrate", END)
        self.graph = graph.compile()

    # ───────────────────────── nodes ─────────────────────────
    async def _decide_node(self, state: SupervisorState) -> SupervisorState:
        from ..core.agents.loops import PERSONA_FALLBACK

        reports = state.get("reports", [])
        goal = state["goal"]
        llm = self.services.router.select().llm
        roster = "\n".join(
            f"- {s.name}: {s.description or (s.system_prompt.splitlines() or [''])[0][:60]}" for s in self.subagents.values()
        )
        system = (
            f"{self.spec.system_prompt or PERSONA_FALLBACK}\n\n可用子代理：\n{roster}\n\n"
            "请输出 JSON（三选一）：\n"
            '1. 单专家转交：{"agent": "名", "instruction": "任务"}\n'
            '2. 并行派发：{"fanout": [{"agent": "名", "instruction": "任务"}, ...]}\n'
            '3. 报告已足够：{"final": true}\n只输出 JSON。'
        )
        conversation = "\n\n".join(f"[{r['agent']} 的报告]\n{truncate_text(r['report'], 600)}" for r in reports) or "（尚无报告）"
        messages = [
            Message(role=Role.SYSTEM, content=system),
            Message(role=Role.USER, content=f"用户请求：{goal}\n\n已收到的报告：\n{conversation}"),
        ]
        decision: dict[str, Any] = {"final": True}
        for _attempt in (1, 2):
            message = await llm.chat(messages, ChatParams(temperature=0.2))
            data = extract_json(message.content)
            if isinstance(data, dict):
                if data.get("final"):
                    decision = {"final": True}
                    break
                fanout = data.get("fanout")
                if isinstance(fanout, list) and any(
                    isinstance(i, dict) and str(i.get("agent", "")) in self.subagents for i in fanout
                ):
                    decision = data
                    break
                if str(data.get("agent", "")) in self.subagents:
                    decision = data
                    break
            messages.append(Message(role=Role.USER, content='输出必须是 JSON：{"agent":...} / {"fanout":[...]} / {"final":true}'))
        return {"decision": decision, "steps": state.get("steps", 0)}

    async def _fanout_node(self, state: SupervisorState) -> SupervisorState:
        decision = state.get("decision", {})
        items = [i for i in decision.get("fanout", []) if isinstance(i, dict) and str(i.get("agent", "")) in self.subagents]
        reports, handoffs = [], []

        async def run_one(name: str, instruction: str) -> tuple[dict[str, Any], dict[str, Any]]:
            agent = LangGraphReActAgent(
                self.services, self.subagents[name], principal=self.principal, max_steps=self.subagents[name].max_steps
            )
            try:
                result = await agent.run(instruction or state["goal"])
            except Exception as exc:  # noqa: BLE001 - 对照原生 fanout：单专家失败降级为错误报告，不拖垮整批
                report = {"agent": name, "report": f"（{name} 执行失败：{exc}）", "citations": []}
                return report, {"to": name, "round": 1, "parallel": True}
            report = {"agent": name, "report": result["output"], "citations": []}
            handoff = {"to": name, "round": 1, "parallel": True}
            return report, handoff

        pairs = await asyncio.gather(*(run_one(str(i["agent"]), str(i.get("instruction", ""))) for i in items))
        for report, handoff in pairs:
            reports.append(report)
            handoffs.append(handoff)
        return {"reports": reports, "handoffs": handoffs}

    def _make_expert_node(self, name: str, sub_spec: AgentSpec):
        async def _expert_node(state: SupervisorState) -> SupervisorState:
            decision = state.get("decision", {})
            instruction = str(decision.get("instruction", "")) or state["goal"]
            agent = LangGraphReActAgent(self.services, sub_spec, principal=self.principal, max_steps=sub_spec.max_steps)
            result = await agent.run(instruction)
            return {
                "reports": [{"agent": name, "report": result["output"], "citations": []}],
                "handoffs": [{"to": name, "round": 1}],
            }

        return _expert_node

    async def _integrate_node(self, state: SupervisorState) -> SupervisorState:
        from ..core.agents.loops import PERSONA_FALLBACK

        reports = state.get("reports", [])
        llm = self.services.router.select().llm
        if not reports:
            messages = [
                Message(role=Role.SYSTEM, content=self.spec.system_prompt or PERSONA_FALLBACK),
                Message(role=Role.USER, content=state["goal"]),
            ]
            response = await llm.chat(messages)
            return {"final": response.content}
        digest = "\n\n".join(f"【{r['agent']}】{r['report']}" for r in reports)
        messages = [
            Message(
                role=Role.SYSTEM,
                content=(
                    f"{self.spec.system_prompt or PERSONA_FALLBACK}\n\n"
                    "整合规则：以用户视角直接回答，不要提及'子代理'或'报告'等内部过程。"
                ),
            ),
            Message(role=Role.USER, content=f"用户请求：{state['goal']}\n\n专家结果：\n{digest}\n\n请给出最终回答。"),
        ]
        response = await llm.chat(messages, ChatParams(temperature=0.2))
        return {"final": response.content}

    def _route_after_decide(self, state: SupervisorState) -> str:
        decision = state.get("decision", {})
        if decision.get("fanout"):
            return "fanout"
        name = str(decision.get("agent", ""))
        if name in self.subagents:
            return f"handoff_{name}"
        return "integrate"

    async def run(self, user_input: str) -> dict[str, Any]:
        started = time.perf_counter()
        state = await self.graph.ainvoke(
            {"goal": user_input, "reports": [], "handoffs": [], "usage": Usage(), "steps": 0},
            config={"recursion_limit": self.max_handoffs * 8 + 10},
        )
        return {
            "output": state.get("final", ""),
            "reports": state.get("reports", []),
            "handoffs": state.get("handoffs", []),
            "usage": self.usage,
            "latency_ms": (time.perf_counter() - started) * 1000,
        }
