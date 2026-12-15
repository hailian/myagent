"""LLM provider abstraction and the streaming accumulator shared by all providers."""

from __future__ import annotations

import asyncio
import time
from abc import ABC, abstractmethod
from collections.abc import AsyncIterator
from typing import Any

from pydantic import BaseModel, Field

from ...utils import new_id, parse_tool_arguments
from ..types import Message, Role, ToolCall, Usage, tool_message
from .pricing import Pricing

__all__ = [
    "BaseLLM",
    "ChatParams",
    "LLMChunk",
    "LLMResponse",
    "StreamAccumulator",
    "ThinkTagSplitter",
    "ToolCallDelta",
    "messages_to_openai",
    "sanitize_for_provider",
]


class ToolCallDelta(BaseModel):
    index: int = 0
    id: str | None = None
    name: str | None = None
    arguments: str = ""  # JSON fragment


class LLMChunk(BaseModel):
    delta_content: str = ""
    delta_reasoning: str = ""
    tool_calls: list[ToolCallDelta] = Field(default_factory=list)
    finish_reason: str | None = None
    usage: Usage | None = None
    model: str | None = None


class ChatParams(BaseModel):
    """Per-call request options; ``None`` means "use the provider default"."""

    temperature: float | None = None
    max_tokens: int | None = None
    top_p: float | None = None
    stop: list[str] | str | None = None
    tools: list[dict[str, Any]] | None = None
    tool_choice: str | dict[str, Any] | None = None
    response_format: dict[str, Any] | None = None
    extra_body: dict[str, Any] = Field(default_factory=dict)
    # 前缀缓存（面试缺口 #13）：True 时给系统提示/工具定义加 cache_control 断点
    # （Anthropic 风格）——同前缀的重复调用命中 KV 缓存降本。None = 跟随模型级默认。
    prompt_cache: bool | None = None
    # 随机种子（面试缺口 #19）：固定 seed 后同输入同参数可复现（#17 输入快照 +
    # seed = 完整复现条件）。None = 端点默认随机。
    seed: int | None = None

    def merge(self, overrides: ChatParams | None) -> ChatParams:
        """Layer ``overrides`` on top of ``self``.

        ``None`` fields fall back to the defaults; ``extra_body`` dictionaries are
        merged (provider options set at model level survive per-call overrides).
        """
        if overrides is None:
            return self.model_copy()
        data = self.model_dump(exclude_none=True)
        for key, value in overrides.model_dump(exclude_none=True).items():
            if key == "extra_body" and isinstance(value, dict):
                data[key] = {**data.get("extra_body", {}), **value}
            else:
                data[key] = value
        return ChatParams.model_validate(data)


class LLMResponse(BaseModel):
    message: Message
    usage: Usage = Field(default_factory=Usage)
    finish_reason: str | None = None
    model: str | None = None
    provider: str | None = None
    latency_ms: float = 0.0
    ttft_ms: float | None = None
    # 批量推理（面试缺口 #14）：chat_batch 中的失败请求以此承载——
    # 正常 chat 路径恒为 None（pydantic 不能直接存异常对象，存 str）
    error: str | None = None

    @property
    def tool_calls(self) -> list[ToolCall]:
        return list(self.message.tool_calls)

    @property
    def content(self) -> str:
        return self.message.content


class StreamAccumulator:
    """Folds streamed chunks into a complete message.

    Tool calls arrive as fragments: id/name usually come once in the first chunk
    of an index while ``arguments`` is streamed in pieces, so they are buffered
    per ``index`` and concatenated at the end.
    """

    def __init__(self) -> None:
        self.started = time.perf_counter()
        self.first_at: float | None = None
        self.content_parts: list[str] = []
        self.reasoning_parts: list[str] = []
        self._tool_calls: dict[int, dict[str, Any]] = {}
        self.finish_reason: str | None = None
        self.usage: Usage | None = None
        self.model: str | None = None

    def add(self, chunk: LLMChunk) -> None:
        if self.first_at is None and (chunk.delta_content or chunk.delta_reasoning or chunk.tool_calls):
            self.first_at = time.perf_counter()
        if chunk.delta_content:
            self.content_parts.append(chunk.delta_content)
        if chunk.delta_reasoning:
            self.reasoning_parts.append(chunk.delta_reasoning)
        for delta in chunk.tool_calls:
            slot = self._tool_calls.setdefault(delta.index, {"id": None, "name_parts": [], "arguments": []})
            # Some providers repeat the id/name on every chunk; others send it once.
            if delta.id and not slot["id"]:
                slot["id"] = delta.id
            if delta.name and delta.name not in slot["name_parts"]:
                slot["name_parts"].append(delta.name)
            if delta.arguments:
                slot["arguments"].append(delta.arguments)
        if chunk.finish_reason:
            self.finish_reason = chunk.finish_reason
        if chunk.usage:
            # 只取最后一次（全库核对六 低项，与 loops.call_model 同口径）：逐帧
            # 累计回报 usage 的兼容层（Ollama/vLLM）首帧是部分值——"首帧即锁定"
            # 让 metrics/缓存的 usage 永远偏小（实测 10/3 → 记成 10/1）。
            self.usage = chunk.usage
        if chunk.model:
            self.model = chunk.model

    @property
    def ttft_ms(self) -> float | None:
        return (self.first_at - self.started) * 1000 if self.first_at else None

    @property
    def latency_ms(self) -> float:
        return (time.perf_counter() - self.started) * 1000

    def tool_calls(self) -> list[ToolCall]:
        calls: list[ToolCall] = []
        for index in sorted(self._tool_calls):
            slot = self._tool_calls[index]
            raw = "".join(slot["arguments"])
            calls.append(
                ToolCall(
                    id=slot["id"] or new_id("call"),
                    name="".join(slot["name_parts"]),
                    arguments=parse_tool_arguments(raw) or {},
                    raw_arguments=raw,
                )
            )
        return calls

    def message(self, *, agent: str | None = None, **metadata: Any) -> Message:
        return Message(
            role=Role.ASSISTANT,
            content="".join(self.content_parts),
            tool_calls=self.tool_calls(),
            reasoning="".join(self.reasoning_parts) or None,
            agent=agent,
            metadata={"model": self.model, "finish_reason": self.finish_reason, **metadata},
        )

    def response(self, *, provider: str | None = None, agent: str | None = None) -> LLMResponse:
        message = self.message(agent=agent)
        return LLMResponse(
            message=message,
            usage=self.usage or Usage(),
            finish_reason=self.finish_reason or ("tool_calls" if message.tool_calls else "stop"),
            model=self.model,
            provider=provider,
            latency_ms=self.latency_ms,
            ttft_ms=self.ttft_ms,
        )


class ThinkTagSplitter:
    """Separate ``<think>…</think>`` blocks emitted inside ``content``.

    Reasoning models served through OpenAI-compatible shims (vLLM, Ollama, some
    Qwen/DeepSeek distills) inline their chain of thought instead of using the
    ``reasoning_content`` field. This state machine splits a live token stream
    without buffering the whole answer.
    """

    OPEN, CLOSE = "<think>", "</think>"

    def __init__(self) -> None:
        self.mode = "detect"  # detect -> think -> content
        self.buf = ""

    def feed(self, text: str) -> tuple[str, str]:
        """Return ``(content_delta, reasoning_delta)`` for the incoming text."""
        if not text:
            return "", ""
        self.buf += text
        content: list[str] = []
        reasoning: list[str] = []
        while self.buf:
            if self.mode == "detect":
                if self.buf.startswith(self.OPEN):
                    self.mode, self.buf = "think", self.buf[len(self.OPEN) :]
                    continue
                if self.OPEN.startswith(self.buf):
                    break  # still could become an opening tag
                self.mode = "content"
            elif self.mode == "think":
                pos = self.buf.find(self.CLOSE)
                if pos >= 0:
                    reasoning.append(self.buf[:pos])
                    self.mode, self.buf = "content", self.buf[pos + len(self.CLOSE) :]
                else:
                    keep = _partial_suffix(self.buf, self.CLOSE)
                    cut = len(self.buf) - keep
                    reasoning.append(self.buf[:cut])
                    self.buf = self.buf[cut:]
                    break
            else:
                content.append(self.buf)
                self.buf = ""
        return "".join(content), "".join(reasoning)

    def flush(self) -> tuple[str, str]:
        pending, self.buf = self.buf, ""
        return ("", pending) if self.mode == "think" else (pending, "")


def _partial_suffix(text: str, tag: str) -> int:
    """Length of the longest suffix of ``text`` that is a proper prefix of ``tag``."""
    for length in range(min(len(text), len(tag) - 1), 0, -1):
        if tag.startswith(text[-length:]):
            return length
    return 0


def sanitize_for_provider(messages: list[Message]) -> list[Message]:
    """Make a history protocol-valid before sending it to the model.

    Context trimming, human-in-the-loop pauses and cancelled runs can leave an
    assistant message with tool calls that has no matching ``tool`` reply, or a
    ``tool`` reply whose request was dropped; strict OpenAI-compatible endpoints
    reject both with a 400.

    结果按 tool_call_id **全历史配对**（全库核对三 中-6）：原实现只认紧邻——
    同会话并发 run 交错后，审批恢复追加的真实结果落在历史尾部，会被当"孤儿"
    整条丢弃并在请求旁合成 "(tool result unavailable)" 假结果，模型被告知调用
    未完成（已批准的退款可能被再次发起）。现在先把全部结果按 id 索引，重排到
    各自请求的紧随位置；全程找不到请求的结果才按孤儿丢弃，找不到结果的请求
    才补合成占位结果。
    """
    results: dict[str, Message] = {}
    for message in messages:
        if message.role is Role.TOOL and message.tool_call_id:
            results.setdefault(message.tool_call_id, message)  # 同 id 多条取第一条

    cleaned: list[Message] = []
    for message in messages:
        if message.role is Role.TOOL:
            continue  # 结果在下方按请求就近重排
        cleaned.append(message)
        if message.is_tool_call_request:
            for call in message.tool_calls:
                matched = results.get(call.id)
                cleaned.append(
                    matched
                    or tool_message(
                        call.id,
                        "(tool result unavailable: the run was interrupted before this call completed)",
                    )
                )
    return cleaned


def messages_to_openai(messages: list[Message]) -> list[dict[str, Any]]:
    return [message.to_openai() for message in sanitize_for_provider(messages)]


class BaseLLM(ABC):
    """A callable chat model. Subclasses implement :meth:`stream`; :meth:`chat`
    consumes the stream unless a provider overrides it with a cheaper request."""

    kind = "base"

    def __init__(
        self,
        *,
        model: str,
        name: str | None = None,
        pricing: Pricing | None = None,
        context_window: int = 128_000,
        max_output_tokens: int = 4096,
        capabilities: set[str] | None = None,
        default_params: ChatParams | None = None,
    ) -> None:
        self.model = model
        self.name = name or model
        self.pricing = pricing
        self.context_window = context_window
        self.max_output_tokens = max_output_tokens
        # 显式空集尊重为"无能力"（全库核对六 低项）：原 `capabilities or {"tools"}`
        # 把 capabilities=set() 静默变成 {"tools"}——不支持工具的模型照发工具。
        self.capabilities = set(capabilities) if capabilities is not None else {"tools"}
        self.default_params = default_params or ChatParams()

    @property
    def id(self) -> str:
        return f"{self.kind}:{self.model}"

    @property
    def supports_tools(self) -> bool:
        return "tools" in self.capabilities

    def cost(self, usage: Usage) -> float:
        if self.pricing is None:
            return 0.0
        return self.pricing.cost(
            input_tokens=usage.input_tokens,
            output_tokens=usage.output_tokens,
            cached_tokens=usage.cached_tokens,
        )

    def params(self, overrides: ChatParams | None = None) -> ChatParams:
        return self.default_params.merge(overrides)

    @abstractmethod
    def stream(self, messages: list[Message], params: ChatParams | None = None) -> AsyncIterator[LLMChunk]:
        """Yield incremental chunks for one assistant turn."""

    async def chat(self, messages: list[Message], params: ChatParams | None = None) -> LLMResponse:
        accumulator = StreamAccumulator()
        async for chunk in self.stream(messages, params):
            accumulator.add(chunk)
        response = accumulator.response(provider=self.kind)
        response.usage.cost = self.cost(response.usage)
        return response

    async def chat_batch(self, requests: list[tuple[list[Message], ChatParams | None]]) -> list[LLMResponse]:
        """批量推理（面试缺口 #14）：并发执行多个独立 chat 请求。

        用 asyncio.gather 并发——多个独立调用（评测多用例、supervisor fanout
        子代理）共享同一 HTTP 连接池，降低单位请求延迟与连接开销。各请求
        独立成败（return_exceptions=True），失败的以 LLMError 占位而非中断整批。
        """
        if not requests:
            return []
        results = await asyncio.gather(*(self.chat(msgs, params) for msgs, params in requests), return_exceptions=True)
        outputs: list[LLMResponse] = []
        for result in results:
            if isinstance(result, BaseException):
                # 失败请求以 error 字段承载（str——pydantic 不直接存异常对象），
                # 成功请求原样；不中断整批
                outputs.append(
                    LLMResponse(
                        message=Message(role=Role.ASSISTANT, content="(batch request failed)"),
                        provider=self.kind,
                        error=f"{result.__class__.__name__}: {result}",
                    )
                )
            else:
                outputs.append(result)
        return outputs

    def close(self) -> None:  # noqa: B027 - optional hook, not a required protocol
        """Release underlying clients (override when needed)."""
