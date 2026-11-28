"""LangGraph adapter: run the platform's ReAct agent as a LangGraph StateGraph.

This is the "framework interop" seam: the same LoopServices (models, tool
registry, guardrails, budget) drive both the built-in loop and a LangGraph
graph, so teams can benchmark the engines or migrate incrementally. The graph
is the canonical ReAct topology — ``model`` node → conditional edge →
``tools`` node → back to ``model`` → ``END`` — with streaming tokens surfaced
through LangGraph's ``stream`` API.
"""

from __future__ import annotations

import operator
import time
from collections.abc import AsyncIterator
from dataclasses import asdict, is_dataclass
from typing import Annotated, Any, TypedDict

from ..core.agents.loops import LoopServices
from ..core.agents.spec import AgentSpec
from ..core.llm.base import StreamAccumulator
from ..core.tools.base import ToolContext
from ..core.types import Message, Role, Usage, tool_message
from ..security.permissions import Principal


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
        from langgraph.graph import END, StateGraph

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
        async for chunk in llm.stream(messages, params):
            self.usage = self.usage + (chunk.usage or Usage())
            accumulator.add(chunk)
        message = accumulator.message(agent=self.spec.name)
        message.metadata["usage"] = message.usage
        return {"messages": [message], "steps": state.get("steps", 0) + 1, "usage": self.usage}

    async def _tools_node(self, state: AgentState) -> AgentState:
        last = state["messages"][-1]
        if not last.tool_calls:
            return {"tool_trace": state.get("tool_trace", [])}
        ctx = ToolContext(principal=self.principal, agent=self.spec.name, services=self.services.container)
        trace: list[dict[str, Any]] = []
        for call in last.tool_calls:
            result = await self.services.registry.invoke(call, ctx=ctx)
            trace.append({"tool": call.name, "success": result.success, "output": result.output[:500]})
            state["messages"].append(tool_message(call.id, result.output, name=call.name))
        return {"messages": [], "tool_trace": trace}

    def _route(self, state: AgentState) -> str:
        last = state["messages"][-1]
        if state.get("steps", 0) >= self.max_steps:
            return "__end__"
        return "tools" if last.is_tool_call_request else "__end__"

    # ───────────────────────── public API ─────────────────────────
    async def run(self, user_input: str, *, approved: set[str] | None = None) -> dict[str, Any]:
        """Run to completion; returns the final message and telemetry."""
        ctx = ToolContext(principal=self.principal, agent=self.spec.name, services=self.services.container)
        ctx.approved = approved or set()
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


__all__ = ["AgentState", "LangGraphReActAgent"]
