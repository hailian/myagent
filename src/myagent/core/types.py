"""Core data types shared by the agent kernel, providers and persistence."""

from __future__ import annotations

import time
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, Field, field_validator

from ..utils import json_dumps, new_id, parse_tool_arguments


class Role(StrEnum):
    SYSTEM = "system"
    USER = "user"
    ASSISTANT = "assistant"
    TOOL = "tool"


class Usage(BaseModel):
    input_tokens: int = 0
    output_tokens: int = 0
    reasoning_tokens: int = 0  # part of output_tokens
    cached_tokens: int = 0  # part of input_tokens
    cost: float = 0.0

    @property
    def total_tokens(self) -> int:
        return self.input_tokens + self.output_tokens

    def __add__(self, other: Usage) -> Usage:
        return Usage(
            input_tokens=self.input_tokens + other.input_tokens,
            output_tokens=self.output_tokens + other.output_tokens,
            reasoning_tokens=self.reasoning_tokens + other.reasoning_tokens,
            cached_tokens=self.cached_tokens + other.cached_tokens,
            cost=self.cost + other.cost,
        )

    def is_empty(self) -> bool:
        return self.total_tokens == 0 and self.cost == 0

    @classmethod
    def from_openai(cls, usage: Any) -> Usage:
        """Normalize an OpenAI-style usage object (attribute or dict shaped)."""
        prompt_details = _get(usage, "prompt_tokens_details")
        completion_details = _get(usage, "completion_tokens_details")
        return cls(
            input_tokens=int(_get(usage, "prompt_tokens") or 0),
            output_tokens=int(_get(usage, "completion_tokens") or 0),
            reasoning_tokens=int(_get(completion_details, "reasoning_tokens") or 0),
            cached_tokens=int(_get(prompt_details, "cached_tokens") or 0),
        )


class ToolCall(BaseModel):
    id: str = Field(default_factory=lambda: new_id("call"))
    name: str
    arguments: dict[str, Any] = Field(default_factory=dict)
    raw_arguments: str | None = None  # exactly what the model emitted (may be malformed)

    @field_validator("arguments", mode="before")
    @classmethod
    def _none_to_dict(cls, value: Any) -> Any:
        return {} if value is None else value

    @property
    def canonical_arguments(self) -> str:
        """Arguments serialized the way they are echoed back to the model."""
        if self.raw_arguments is not None:
            parsed = parse_tool_arguments(self.raw_arguments)
            # Keep the model's own text unless it was unparseable garbage.
            return self.raw_arguments if parsed is not None else json_dumps(self.arguments)
        return json_dumps(self.arguments)

    def to_openai(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "type": "function",
            "function": {"name": self.name, "arguments": self.canonical_arguments},
        }


class Citation(BaseModel):
    """A source that supports part of an answer (RAG provenance).

    扩展字段由证据台账（core/provenance.py::EvidencePool）产出：kind 区分 kb/web，
    cited/spans/support 由正文引用解析回填，四个各腿分数沿用 RetrievedChunk。
    全部带默认值——旧格式（缓存条目、持久化行）的 dict 仍可 model_validate。
    """

    index: int
    document_id: str = ""
    title: str = ""
    source: str = ""
    page: int | None = None
    chunk_id: str = ""
    score: float = 0.0
    snippet: str = ""
    kind: str = "kb"  # kb | web
    cited: bool = False
    spans: list[list[int]] = Field(default_factory=list)
    support: float | None = None
    vector_score: float | None = None
    lexical_score: float | None = None
    fused_score: float | None = None
    rerank_score: float | None = None


class Message(BaseModel):
    id: str = Field(default_factory=lambda: new_id("msg"))
    role: Role
    content: str = ""
    tool_calls: list[ToolCall] = Field(default_factory=list)
    tool_call_id: str | None = None
    name: str | None = None
    reasoning: str | None = None  # chain-of-thought; shown to users, never replayed to the model
    agent: str | None = None  # name of the agent that produced it
    created_at: float = Field(default_factory=time.time)
    metadata: dict[str, Any] = Field(default_factory=dict)

    @property
    def is_tool_call_request(self) -> bool:
        return self.role is Role.ASSISTANT and bool(self.tool_calls)

    @property
    def usage(self) -> Usage:
        raw = self.metadata.get("usage")
        return Usage.model_validate(raw) if isinstance(raw, dict) else Usage()

    @property
    def citations(self) -> list[Citation]:
        raw = self.metadata.get("citations") or []
        return [Citation.model_validate(item) for item in raw if isinstance(item, dict)]

    def to_openai(self) -> dict[str, Any]:
        payload: dict[str, Any] = {"role": self.role.value, "content": self.content}
        if self.is_tool_call_request:
            payload["tool_calls"] = [call.to_openai() for call in self.tool_calls]
        if self.role is Role.TOOL:
            payload["tool_call_id"] = self.tool_call_id
            if self.name:
                payload["name"] = self.name
        return payload

    def to_public_dict(self) -> dict[str, Any]:
        """Serialization used by the API (iso timestamp, camel-free keys)."""
        data = self.model_dump(mode="json")
        data["created_at"] = _iso(self.created_at)
        return data


def _get(obj: Any, name: str, default: Any = None) -> Any:
    """Read ``name`` from either an object attribute or a dict key."""
    if obj is None:
        return default
    if isinstance(obj, dict):
        return obj.get(name, default)
    return getattr(obj, name, default)


def _iso(ts: float) -> str:
    from datetime import UTC, datetime

    return datetime.fromtimestamp(ts, tz=UTC).isoformat()


def user_message(content: str, **metadata: Any) -> Message:
    return Message(role=Role.USER, content=content, metadata=dict(metadata))


def assistant_message(content: str, *, agent: str | None = None, **metadata: Any) -> Message:
    return Message(role=Role.ASSISTANT, content=content, agent=agent, metadata=dict(metadata))


def system_message(content: str, **metadata: Any) -> Message:
    return Message(role=Role.SYSTEM, content=content, metadata=dict(metadata))


def tool_message(tool_call_id: str, content: str, *, name: str | None = None, **metadata: Any) -> Message:
    return Message(role=Role.TOOL, content=content, tool_call_id=tool_call_id, name=name, metadata=dict(metadata))
