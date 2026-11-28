"""Streaming event protocol emitted by agent runs.

The same events are (1) pushed to SSE subscribers, (2) persisted to the
``run_events`` table for replay (``Last-Event-ID``), and (3) consumed by the
evaluator to compute tool/latency/cost metrics.
"""

from __future__ import annotations

import time
from collections.abc import Awaitable, Callable, Iterable
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, Field, field_validator

from ..utils import json_dumps


class EventType(StrEnum):
    RUN_STARTED = "run.started"
    STEP_STARTED = "step.started"
    REASONING_DELTA = "reasoning.delta"
    MESSAGE_DELTA = "message.delta"
    MESSAGE_COMPLETED = "message.completed"
    TOOL_CALL = "tool.call"
    TOOL_RESULT = "tool.result"
    APPROVAL_REQUIRED = "approval.required"
    PLAN_CREATED = "plan.created"
    PLAN_UPDATED = "plan.updated"
    RETRIEVAL = "retrieval"
    MEMORY_RECALLED = "memory.recalled"
    MEMORY_SAVED = "memory.saved"
    HANDOFF = "handoff"
    AGENT_STARTED = "agent.started"
    AGENT_COMPLETED = "agent.completed"
    GUARDRAIL_BLOCKED = "guardrail.blocked"
    CACHE_HIT = "cache.hit"
    LOG = "log"
    ERROR = "error"
    RUN_COMPLETED = "run.completed"
    RUN_FAILED = "run.failed"
    RUN_CANCELLED = "run.cancelled"


class AgentEvent(BaseModel):
    type: str
    seq: int = 0
    run_id: str = ""
    agent: str | None = None
    timestamp: float = Field(default_factory=time.time)
    data: dict[str, Any] = Field(default_factory=dict)

    @field_validator("type", mode="before")
    @classmethod
    def _accept_enum(cls, value: Any) -> Any:
        return str(value)

    @property
    def id(self) -> str:
        return f"{self.run_id or 'evt'}:{self.seq}"

    def sse_frame(self) -> str:
        data = self.model_dump(mode="json")
        data.pop("run_id", None)
        return f"id: {self.id}\nevent: {self.type}\ndata: {json_dumps(data)}\n\n"


EventSink = Callable[[AgentEvent], Awaitable[None]] | Callable[[AgentEvent], None]


class EventEmitter:
    """Fan-out of ordered events to sinks; keeps a bounded in-memory copy."""

    def __init__(self, run_id: str = "", *, sinks: Iterable[EventSink] = (), keep: int = 1000) -> None:
        self.run_id = run_id
        self.seq = 0
        self.keep = keep
        self.events: list[AgentEvent] = []
        self._sinks: list[EventSink] = list(sinks)

    def subscribe(self, sink: EventSink) -> Callable[[], None]:
        self._sinks.append(sink)

        def _unsubscribe() -> None:
            if sink in self._sinks:
                self._sinks.remove(sink)

        return _unsubscribe

    async def emit(self, type: EventType | str, data: dict[str, Any] | None = None, *, agent: str | None = None) -> AgentEvent:
        self.seq += 1
        event = AgentEvent(
            type=str(type),
            seq=self.seq,
            run_id=self.run_id,
            agent=agent,
            data=data or {},
        )
        self.events.append(event)
        if len(self.events) > self.keep:
            del self.events[: len(self.events) - self.keep]
        for sink in list(self._sinks):
            result = sink(event)
            if result is not None and hasattr(result, "__await__"):
                await result
        return event

    def of_type(self, *types: str) -> list[AgentEvent]:
        wanted = {str(t) for t in types}
        return [event for event in self.events if event.type in wanted]

    def first(self, *types: str) -> AgentEvent | None:
        events = self.of_type(*types)
        return events[0] if events else None
