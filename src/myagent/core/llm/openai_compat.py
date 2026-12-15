"""OpenAI-compatible chat provider.

One implementation covers OpenAI, Azure OpenAI, DeepSeek, Zhipu GLM, Alibaba
DashScope (compatible mode), Moonshot, vLLM, Ollama, LiteLLM proxies, ... —
anything exposing ``POST /chat/completions``. Provider quirks handled here:

* tool calls streamed as fragments (``index``/``id``/``name`` + ``arguments``);
* reasoning models: ``reasoning_content`` (DeepSeek/GLM) or inline ``<think>``
  tags (vLLM/Ollama-served distills) are surfaced on a separate channel;
* ``stream_options={"include_usage": true}`` is disabled automatically when an
  endpoint rejects it, so token accounting still works without it;
* context-window overflow is classified distinctly so callers can compress.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator
from typing import Any

from ...errors import (
    LLMContextLengthError,
    LLMError,
    LLMParseError,
    LLMRateLimitError,
    LLMTimeoutError,
    LLMUnsupportedParamError,
)
from ...utils import estimate_tokens, new_id, parse_tool_arguments
from ..types import Message, Role, ToolCall, Usage
from .base import (
    BaseLLM,
    ChatParams,
    LLMChunk,
    LLMResponse,
    ThinkTagSplitter,
    ToolCallDelta,
    messages_to_openai,
)
from .pricing import Pricing

_CONTEXT_OVERFLOW_MARKERS = (
    "context length",
    "context window",
    "context_length_exceeded",
    "maximum context",
    "prompt is too long",
    "too many tokens",
    "reduce the length",
    # vLLM: "longest prompt ... is larger than the maximum model length"（全库核对五
    # 低-9：原用裸 "max_tokens" 兜底——OpenAI 推理模型对 max_tokens 参数的报错
    # "Use 'max_completion_tokens' instead of 'max_tokens'" 也含该词，会被误判成
    # 上下文溢出、触发无意义的压缩重试）
    "maximum model length",
)


def _reasoning_of(obj: Any) -> str:
    extra = getattr(obj, "model_extra", None) or {}
    value = (
        extra.get("reasoning_content")
        or extra.get("reasoning")
        or getattr(obj, "reasoning_content", None)
        or getattr(obj, "reasoning", None)
    )
    return value if isinstance(value, str) else ""


def _error_body(exc: Exception) -> dict[str, Any]:
    body = getattr(exc, "body", None)
    if isinstance(body, dict):
        inner = body.get("error", body)
        if isinstance(inner, dict):
            return {k: v for k, v in inner.items() if k in ("message", "type", "code", "param")}
    return {}


def _looks_like_context_overflow(message: str) -> bool:
    lowered = message.lower()
    return any(marker in lowered for marker in _CONTEXT_OVERFLOW_MARKERS)


def _tool_delta(call: Any) -> ToolCallDelta:
    fn = getattr(call, "function", None)
    return ToolCallDelta(
        index=int(getattr(call, "index", 0) or 0),
        id=getattr(call, "id", None),
        name=getattr(fn, "name", None) if fn else None,
        arguments=(getattr(fn, "arguments", None) or "") if fn else "",
    )


def classify_provider_error(exc: Exception, *, provider: str, model: str) -> LLMError:
    """Normalize SDK/transport exceptions into the project's LLM error family."""
    import openai

    if isinstance(exc, LLMError):
        return exc
    if isinstance(exc, openai.APITimeoutError | asyncio.TimeoutError | TimeoutError):
        return LLMTimeoutError(str(exc) or "request timed out", provider=provider, model=model)
    if isinstance(exc, openai.RateLimitError):
        return LLMRateLimitError(str(exc), provider=provider, model=model)
    if isinstance(exc, openai.APIConnectionError | openai.InternalServerError):
        return LLMError(str(exc), provider=provider, model=model, retryable=True)
    if isinstance(exc, openai.APIStatusError):
        status = int(getattr(exc, "status_code", 0) or 0)
        body = _error_body(exc)
        message = str(body.get("message") or exc)
        if status == 400 and "stream_options" in message.lower():
            return LLMUnsupportedParamError(message, provider=provider, model=model, details={"param": "stream_options"})
        if status == 400 and _looks_like_context_overflow(message):
            return LLMContextLengthError(message, provider=provider, model=model, details=body)
        return LLMError(
            message,
            provider=provider,
            model=model,
            retryable=status in (408, 409, 425),
            details={"status_code": status, **body},
        )
    return LLMError(str(exc) or exc.__class__.__name__, provider=provider, model=model)


class OpenAICompatLLM(BaseLLM):
    kind = "openai"

    def __init__(
        self,
        *,
        model: str,
        api_key: str,
        base_url: str | None = None,
        organization: str | None = None,
        provider: str = "openai",
        name: str | None = None,
        timeout: float = 120.0,
        max_retries: int = 0,  # retries belong to ResilientLLM, which also owns fallbacks
        default_params: ChatParams | None = None,
        pricing: Pricing | None = None,
        context_window: int = 128_000,
        max_output_tokens: int = 4096,
        capabilities: set[str] | None = None,
        stream_usage: bool = True,
        parse_think_tags: bool = True,
        max_tokens_field: str = "max_tokens",  # "max_completion_tokens" for OpenAI reasoning models
        http_client: Any | None = None,
        prompt_cache: bool = False,  # 前缀缓存断点（面试缺口 #13）：系统前缀加 cache_control
    ) -> None:
        super().__init__(
            model=model,
            name=name,
            pricing=pricing,
            context_window=context_window,
            max_output_tokens=max_output_tokens,
            capabilities=capabilities,
            default_params=default_params,
        )
        from openai import AsyncOpenAI

        self.provider = provider
        self._stream_usage = stream_usage
        self._parse_think_tags = parse_think_tags
        self._max_tokens_field = max_tokens_field
        self._prompt_cache = prompt_cache
        self._owns_client = http_client is None
        self._client = AsyncOpenAI(
            api_key=api_key or "EMPTY",  # local runtimes (Ollama/vLLM) accept any value
            base_url=base_url,
            organization=organization,
            timeout=timeout,
            max_retries=max_retries,
            http_client=http_client,
        )

    # ───────────────────────── request building ─────────────────────────
    def _request_kwargs(self, messages: list[Message], params: ChatParams | None, *, stream: bool) -> dict[str, Any]:
        merged = self.params(params)
        # 消息只转换一次：缓存断点直接标记在这个列表上（两次转换会得到两个
        # 独立列表——标记第二个不会反映到请求体里）
        openai_messages = messages_to_openai(messages)
        kwargs: dict[str, Any] = {
            "model": self.model,
            "messages": openai_messages,
            "stream": stream,
        }
        # 前缀缓存断点（面试缺口 #13）：给**最后一条系统消息**加 cache_control——
        # 系统提示 + 工具定义是每 run 前缀里最稳定最长的一段（persona/规则/工具
        # schema），多轮对话里它逐字节重复，标记后命中 KV 缓存（Anthropic 语义，
        # 经 OpenAI 兼容网关同样生效；不支持的端点忽略该字段）。
        if self._prompt_cache or merged.prompt_cache:
            system_msgs = [m for m in openai_messages if m.get("role") == "system"]
            if system_msgs:
                system_msgs[-1]["cache_control"] = {"type": "ephemeral"}
        for key in ("temperature", "top_p", "stop", "tool_choice"):
            if (value := getattr(merged, key)) is not None:
                kwargs[key] = value
        # 随机种子（面试缺口 #19）：固定 seed 后同输入同参数可复现——与 #17
        # 输入快照组合成完整复现条件（拿快照 + seed 离线重放）
        if merged.seed is not None:
            kwargs["seed"] = merged.seed
        if max_tokens := merged.max_tokens or self.max_output_tokens:
            kwargs[self._max_tokens_field] = max_tokens
        if merged.tools:
            kwargs["tools"] = merged.tools
            kwargs.setdefault("tool_choice", "auto")
        if merged.response_format:
            kwargs["response_format"] = merged.response_format
        if merged.extra_body:
            # extra_body 走 openai SDK 的 extra_body 参数（全库核对五 中-10）：
            # 原先 kwargs.update 摊到 create() 顶层——SDK 签名不接受未知关键字，
            # GLM "thinking"、DeepSeek "thinking" 等厂商专属参数直接
            # LLMError: unexpected keyword argument（实测）。SDK 的 extra_body
            # 语义就是把键并入请求体顶层，这才是厂商文档要的形状。
            kwargs["extra_body"] = {**merged.extra_body}
        if stream and self._stream_usage:
            kwargs["stream_options"] = {"include_usage": True}
        return kwargs

    # ───────────────────────── streaming ─────────────────────────
    async def stream(self, messages: list[Message], params: ChatParams | None = None) -> AsyncIterator[LLMChunk]:
        kwargs = self._request_kwargs(messages, params, stream=True)
        try:
            source = await self._client.chat.completions.create(**kwargs)
        except Exception as exc:
            error = classify_provider_error(exc, provider=self.provider, model=self.model)
            if not isinstance(error, LLMUnsupportedParamError) or not self._stream_usage:
                raise error from exc
            # Endpoint does not implement stream_options: drop it and continue
            # (usage is then estimated from the text by the caller).
            self._stream_usage = False
            kwargs.pop("stream_options", None)
            try:
                source = await self._client.chat.completions.create(**kwargs)
            except Exception as retry_exc:
                raise classify_provider_error(retry_exc, provider=self.provider, model=self.model) from retry_exc

        splitter = ThinkTagSplitter() if self._parse_think_tags else None
        try:
            async for chunk in source:
                chunk_usage = None
                if chunk.usage:
                    # 流式同样计价（全库核对一 高-6：Usage.from_openai 只填 token 不填 cost，
                    # 原实现成本预算对真实流式路径恒为 0）
                    chunk_usage = Usage.from_openai(chunk.usage)
                    chunk_usage.cost = self.cost(chunk_usage)
                if not chunk.choices:
                    # Trailing chunk that only carries usage.
                    if chunk_usage is not None:
                        yield LLMChunk(usage=chunk_usage, model=chunk.model)
                    continue
                choice = chunk.choices[0]
                delta = choice.delta
                if delta is None:
                    # 个别兼容层发 "delta": null 的帧（全库核对六 低项）：按空 delta
                    # 处理而不是 AttributeError('NoneType' has no attribute 'content')
                    # ——那会把已收完的正常流判成失败。帧上携带的 finish_reason/usage
                    # 必须保留（质量复查）：该帧常是末帧，丢掉 finish_reason="length"
                    # 会让截断输出被当成正常结束。
                    yield LLMChunk(
                        delta_content="",
                        delta_reasoning="",
                        tool_calls=[],
                        finish_reason=choice.finish_reason,
                        usage=chunk_usage,
                        model=chunk.model,
                    )
                    continue
                content = delta.content or ""
                reasoning = _reasoning_of(delta)
                if splitter and content:
                    content, from_tags = splitter.feed(content)
                    reasoning += from_tags
                tool_deltas = [_tool_delta(call) for call in (delta.tool_calls or [])]
                yield LLMChunk(
                    delta_content=content,
                    delta_reasoning=reasoning,
                    tool_calls=tool_deltas,
                    finish_reason=choice.finish_reason,
                    usage=chunk_usage,
                    model=chunk.model,
                )
            if splitter:
                content, reasoning = splitter.flush()
                if content or reasoning:
                    yield LLMChunk(delta_content=content, delta_reasoning=reasoning)
        except Exception as exc:
            raise classify_provider_error(exc, provider=self.provider, model=self.model) from exc

    # ───────────────────────── non-streaming ─────────────────────────
    async def chat(self, messages: list[Message], params: ChatParams | None = None) -> LLMResponse:
        kwargs = self._request_kwargs(messages, params, stream=False)
        started = time.perf_counter()
        try:
            completion = await self._client.chat.completions.create(**kwargs)
        except Exception as exc:
            raise classify_provider_error(exc, provider=self.provider, model=self.model) from exc
        if not completion.choices:
            raise LLMParseError("the model returned an empty completion", provider=self.provider, model=self.model)
        choice = completion.choices[0]
        payload = choice.message
        content = payload.content or ""
        reasoning = _reasoning_of(payload)
        if self._parse_think_tags and content:
            splitter = ThinkTagSplitter()
            head, from_tags = splitter.feed(content)
            tail, tail_reasoning = splitter.flush()
            content, reasoning = head + tail, reasoning + from_tags + tail_reasoning

        tool_calls: list[ToolCall] = []
        for call in getattr(payload, "tool_calls", None) or []:
            if call.function is None:
                continue
            raw = getattr(call.function, "arguments", None) or "{}"
            tool_calls.append(
                ToolCall(
                    id=getattr(call, "id", None) or new_id("call"),
                    name=call.function.name,
                    arguments=parse_tool_arguments(raw) or {},
                    raw_arguments=raw,
                )
            )
        if completion.usage:
            usage = Usage.from_openai(completion.usage)
        else:
            usage = Usage(
                input_tokens=estimate_tokens(" ".join(m.content for m in messages)),
                output_tokens=estimate_tokens(content) + sum(estimate_tokens(c.raw_arguments or "") for c in tool_calls),
            )
        usage.cost = self.cost(usage)
        latency_ms = (time.perf_counter() - started) * 1000
        return LLMResponse(
            message=Message(
                role=Role.ASSISTANT,
                content=content,
                tool_calls=tool_calls,
                reasoning=reasoning or None,
                metadata={
                    "model": completion.model,
                    "provider": self.provider,
                    "finish_reason": choice.finish_reason,
                    "latency_ms": latency_ms,
                },
            ),
            usage=usage,
            finish_reason=choice.finish_reason,
            model=completion.model,
            provider=self.provider,
            latency_ms=latency_ms,
            ttft_ms=latency_ms,
        )

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.close()
