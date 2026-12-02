"""Resilience around any :class:`BaseLLM`: retries with backoff, a circuit
breaker per backing model and a fallback chain.

Deliberate design points:

* **Retries are error-class aware.** 429/timeout/connection/5xx are retried
  with exponential backoff + jitter; 400/401/403 are surfaced immediately.
* **Streams retry only before the first chunk.** Once a token has been shown to
  the user a replay would duplicate output, so mid-stream failures are raised
  (the caller decides whether to degrade the answer).
* **Mid-stream stalls are bounded.** Each chunk wait is capped by
  ``stream_idle_timeout`` (``None`` disables): a provider that hangs after the
  first chunk fails the stream with a ``mid_stream`` marker instead of hanging
  the run until a client disconnects. A stall counts as a provider fault.
* **Fallbacks are last resort.** Each fallback model gets a single attempt so a
  run cannot multiply latency across an outage.
"""

from __future__ import annotations

import asyncio
import random
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import Any

from ...errors import LLMContextLengthError, LLMError, LLMUnsupportedParamError
from ..events import EventType
from ..types import Message, Usage
from .base import BaseLLM, ChatParams, LLMChunk, LLMResponse, StreamAccumulator

EventCallback = Callable[[str, dict[str, Any]], Awaitable[None] | None]


@dataclass
class RetryPolicy:
    max_attempts: int = 3
    base_delay: float = 0.5
    max_delay: float = 15.0
    jitter: float = 0.25

    def delay_for(self, attempt: int) -> float:
        """Backoff before retry number ``attempt`` (1-based), with full jitter."""
        backoff = min(self.max_delay, self.base_delay * (2 ** (attempt - 1)))
        spread = 1 + random.uniform(-self.jitter, self.jitter)
        return max(0.0, backoff * spread)


def _transport_error_types() -> tuple[type[BaseException], ...]:
    """从真实模块解析传输层异常类——按类型匹配而非类名字符串，SDK/HTTP 库重命名不再脆弱。"""
    try:
        import httpx2
    except ImportError:  # pragma: no cover - httpx2 是一等依赖，此处仅防御
        return (ConnectionError, TimeoutError)
    names = (
        "ConnectError",
        "ReadTimeout",
        "WriteTimeout",
        "PoolTimeout",
        "ConnectTimeout",
        "RemoteProtocolError",
        "ReadError",
        "WriteError",
        "TransportError",
    )
    candidates = (getattr(httpx2, name, None) for name in names)
    return tuple(t for t in candidates if isinstance(t, type) and issubclass(t, BaseException))


_TRANSPORT_ERRORS = _transport_error_types()


def _is_empty_chunk(chunk: Any) -> bool:
    """role-only 占位帧判定（全库核对六 低项）：无内容/无推理/无工具调用/
    无 finish/无 usage 的帧不构成"用户可见的首包"。"""
    return not (
        chunk.delta_content or chunk.delta_reasoning or chunk.tool_calls or chunk.finish_reason or chunk.usage
    )


def is_deterministic_failure(exc: BaseException) -> bool:
    """确定性失败（全库核对六 中-10）：请求本身有问题——超上下文、不支持的参数。

    同一请求原样重试必然再失败（`LLMContextLengthError.retryable=True` 的语义是
    「调用方压缩后可重试」，而韧性层只会原样重发）；把它计入熔断更糟——单个用户
    连发两条超长消息就让主模型熔断 60s、全站流量被切到 fallback（实测）。换模型
    （更大上下文/不同参数集）仍可能成功，故 fallback 语义保留，仅当前模型内不
    重试、不计熔断。
    """
    return isinstance(exc, LLMContextLengthError | LLMUnsupportedParamError)


def is_retryable(exc: BaseException) -> bool:
    if isinstance(exc, asyncio.CancelledError):
        return False
    if is_deterministic_failure(exc):
        return False
    if isinstance(exc, LLMError):
        return exc.retryable
    if isinstance(exc, asyncio.TimeoutError | TimeoutError | ConnectionError):
        return True
    return isinstance(exc, _TRANSPORT_ERRORS)


class CircuitBreaker:
    """Closed → open (``failure_threshold`` consecutive failures) → half-open
    (a single probe after ``reset_timeout``; concurrent callers wait for the
    next window) → closed/open."""

    def __init__(self, name: str, *, failure_threshold: int = 5, reset_timeout: float = 60.0) -> None:
        self.name = name
        self.failure_threshold = failure_threshold
        self.reset_timeout = reset_timeout
        self._state = "closed"
        self._failures = 0
        self._opened_at = 0.0
        self._probing = False  # half-open 单探针闸门：探针在途时其余调用不放行
        self.opened_count = 0

    @property
    def state(self) -> str:
        if self._state == "open" and time.monotonic() - self._opened_at >= self.reset_timeout:
            self._state = "half_open"
            self._probing = False
        return self._state

    @property
    def failures(self) -> int:
        return self._failures

    def allow(self) -> bool:
        state = self.state
        if state == "open":
            return False
        if state == "half_open":
            if self._probing:  # 已有探针在途——等下一次窗口，避免并发全量涌入
                return False
            self._probing = True
        return True

    def record_success(self) -> None:
        self._failures = 0
        self._state = "closed"
        self._probing = False

    def record_failure(self) -> None:
        self._failures += 1
        if self._state == "half_open" or self._failures >= self.failure_threshold:
            if self._state != "open":
                self.opened_count += 1
            self._state = "open"
            self._opened_at = time.monotonic()
        # 探针结束（成功或失败都会离开 half_open），下一个窗口重新放行单探针
        self._probing = False

    def record_aborted(self) -> None:
        """请求被消费者取消（用户"停止"/断连）：非提供方故障，不计成功也不计失败。

        仅复位 half-open 探针闸门，让下一个窗口重新放行探针。原实现消费者取消
        时 record_success/record_failure 都不调——探针在途被取消后 `_probing`
        永不复位，该模型被永久跳过（单模型部署从此全部 no model available，
        且无任何日志）（全库核对一 高-9）。
        """
        self._probing = False


def _breaker_for(llm: BaseLLM) -> CircuitBreaker:
    # Stored on the backing instance so every wrapper sharing a model shares its breaker.
    breaker = getattr(llm, "circuit_breaker", None)
    if breaker is None:
        breaker = CircuitBreaker(llm.id)
        llm.circuit_breaker = breaker  # type: ignore[attr-defined]
    return breaker


class ResilientLLM(BaseLLM):
    kind = "resilient"

    def __init__(
        self,
        inner: BaseLLM,
        *,
        fallbacks: Sequence[BaseLLM] = (),
        retry: RetryPolicy | None = None,
        timeout: float | None = None,
        stream_idle_timeout: float | None = None,
        metrics: Any | None = None,
        on_event: EventCallback | None = None,
    ) -> None:
        super().__init__(
            model=inner.model,
            name=inner.name,
            pricing=inner.pricing,
            context_window=inner.context_window,
            max_output_tokens=inner.max_output_tokens,
            capabilities=inner.capabilities,
            default_params=inner.default_params,
        )
        self.inner = inner
        self.fallbacks = list(fallbacks)
        self.retry = retry or RetryPolicy()
        self.timeout = timeout
        self.stream_idle_timeout = stream_idle_timeout
        self.metrics = metrics
        self.on_event = on_event
        self.provider = getattr(inner, "provider", inner.kind)

    # wrappers are transparent for code that wants the real provider
    def __getattr__(self, item: str) -> Any:
        # Guard against recursion while __init__ is still running.
        if item.startswith("_") or item in ("inner", "fallbacks"):
            raise AttributeError(item)
        return getattr(self.inner, item)

    @property
    def chain(self) -> list[BaseLLM]:
        return [self.inner, *self.fallbacks]

    async def _notify(self, type: str, data: dict[str, Any]) -> None:
        if self.on_event is None:
            return
        result = self.on_event(type, data)
        if result is not None and hasattr(result, "__await__"):
            await result

    def _record(self, llm: BaseLLM, status: str, started: float, usage: Usage | None = None) -> None:
        if self.metrics is None:
            return
        labels = {"model": llm.model, "provider": getattr(llm, "provider", llm.kind)}
        self.metrics.incr("llm_requests_total", {**labels, "status": status})
        if status == "ok":
            self.metrics.observe("llm_latency_seconds", labels, time.perf_counter() - started)
            if usage:
                self.metrics.incr("llm_tokens_total", {**labels, "direction": "input"}, usage.input_tokens)
                self.metrics.incr("llm_tokens_total", {**labels, "direction": "output"}, usage.output_tokens)
                self.metrics.incr("llm_cost_usd_total", labels, usage.cost)

    # ───────────────────────── non-streaming ─────────────────────────
    async def chat(self, messages: list[Message], params: ChatParams | None = None) -> LLMResponse:
        last_error: Exception | None = None
        chain = self.chain
        for position, llm in enumerate(chain):
            breaker = _breaker_for(llm)
            attempts = self.retry.max_attempts if position == 0 else 1
            for attempt in range(1, attempts + 1):
                if not breaker.allow():
                    await self._notify(
                        str(EventType.LOG),
                        {"level": "warning", "message": f"circuit {breaker.state} for {llm.model}; skipping"},
                    )
                    break
                started = time.perf_counter()
                try:
                    async with asyncio.timeout(self.timeout):
                        response = await llm.chat(messages, params)
                except asyncio.CancelledError:
                    # 消费者取消（run 停止/SSE 断开）不是提供方故障：不计熔断失败，
                    # 仅释放 half-open 探针闸门（全库核对一 高-9，与 stream 路径对齐）
                    breaker.record_aborted()
                    raise
                except Exception as exc:  # noqa: BLE001 - normalized below
                    last_error = exc
                    if not is_deterministic_failure(exc):  # 确定性失败不进熔断（中-10）
                        breaker.record_failure()
                    self._record(llm, "error", started)
                    retryable = is_retryable(exc)
                    await self._notify(
                        str(EventType.LOG),
                        {
                            "level": "warning",
                            "message": f"LLM error ({exc.__class__.__name__}): {str(exc)[:300]}",
                            "model": llm.model,
                            "attempt": attempt,
                            "retryable": retryable,
                        },
                    )
                    if not retryable or attempt >= attempts:
                        break
                    delay = self.retry.delay_for(attempt)
                    await self._notify(
                        str(EventType.LOG),
                        {
                            "level": "warning",
                            "message": f"retrying {llm.model} in {delay:.2f}s (attempt {attempt + 1}/{attempts})",
                            "model": llm.model,
                        },
                    )
                    await asyncio.sleep(delay)
                    continue
                breaker.record_success()
                self._record(llm, "ok", started, response.usage)
                return response
            if position < len(chain) - 1:
                nxt = chain[position + 1]
                await self._notify(
                    str(EventType.LOG),
                    {
                        "level": "warning",
                        "message": f"falling back from {llm.model} to {nxt.model}",
                        "model": llm.model,
                    },
                )
        if last_error is not None:
            raise last_error
        raise LLMError(f"no model available (circuit open for {[m.model for m in chain]})", retryable=True)

    # ───────────────────────── streaming ─────────────────────────
    async def stream(self, messages: list[Message], params: ChatParams | None = None):  # type: ignore[override]
        last_error: Exception | None = None
        chain = self.chain
        for position, llm in enumerate(chain):
            breaker = _breaker_for(llm)
            attempts = self.retry.max_attempts if position == 0 else 1
            source = None
            first: LLMChunk | None = None
            leading: list[LLMChunk] = []  # 被跳过的空帧——仍需回放（model 等字段可能只出现在首帧）
            for attempt in range(1, attempts + 1):
                if not breaker.allow():
                    # 与 chat 路径一致：跳过打开的熔断器也要留痕（外审：stream 缺日志）
                    await self._notify(
                        str(EventType.LOG),
                        {"level": "warning", "message": f"circuit {breaker.state} for {llm.model}; skipping"},
                    )
                    break
                agen = llm.stream(messages, params)
                started = time.perf_counter()
                try:
                    # Only a failure *before* the first chunk may be retried.
                    # 空首帧不算"首包"（全库核对六 低项）：常见兼容层先发 role-only
                    # 占位块（content=""）再断连——用户尚未见到任何 token，此时把
                    # 重试窗口关掉等于把可重试的连接故障当 mid_stream 处理（实测
                    # 首帧前断连重试 3 次、空首帧后断连只请求 1 次）。
                    async with asyncio.timeout(self.timeout):
                        leading = []
                        first = await agen.__anext__()
                        while _is_empty_chunk(first):
                            leading.append(first)  # 不计入首包，但不丢弃：见下方回放
                            first = await agen.__anext__()
                except StopAsyncIteration:
                    source = agen  # empty stream: nothing to replay
                    break
                except (asyncio.CancelledError, GeneratorExit):
                    # 消费者在首包等待中放弃（停止/断连）：与首包后的 finally（aborted
                    # 分支）和 chat 路径同口径——仅释放探针闸门、不计失败。漏掉这一步
                    # _probing 永不复位，该模型被永久跳过（全库核对二 高-4）。
                    breaker.record_aborted()
                    await agen.aclose()
                    raise
                except Exception as exc:  # noqa: BLE001 - normalized below
                    last_error = exc
                    if not is_deterministic_failure(exc):  # 确定性失败不进熔断（中-10）
                        breaker.record_failure()
                    self._record(llm, "error", started)
                    await agen.aclose()
                    if not is_retryable(exc) or attempt >= attempts:
                        break
                    await asyncio.sleep(self.retry.delay_for(attempt))
                    continue
                source = agen
                break
            if source is None:
                if position < len(chain) - 1:
                    await self._notify(
                        str(EventType.LOG),
                        {
                            "level": "warning",
                            "message": f"falling back from {llm.model} to {chain[position + 1].model}",
                            "model": llm.model,
                        },
                    )
                continue

            accumulator = StreamAccumulator()
            started = time.perf_counter()
            completed = False
            failed = False
            aborted = False
            try:
                for chunk in leading:
                    accumulator.add(chunk)
                    yield chunk
                if first is not None:
                    accumulator.add(first)
                    yield first
                # 首包之后逐 chunk 设 idle 超时：provider 挂起不再无限悬挂 run
                #（TimeoutError 落入下方 except Exception，按 mid_stream 失败收口）。
                while True:
                    try:
                        async with asyncio.timeout(self.stream_idle_timeout):
                            chunk = await source.__anext__()
                    except StopAsyncIteration:
                        break
                    accumulator.add(chunk)
                    yield chunk
                completed = True
            except (asyncio.CancelledError, GeneratorExit):
                # 消费者放弃（用户"停止"/SSE 断开）不是提供方故障，不计入熔断
                # 失败——否则几次主动取消就会误开熔断器把模型判为不可用。
                # idle 超时表现为 TimeoutError 而非 CancelledError，不会被误归入此处。
                aborted = True
                raise
            except TimeoutError as exc:
                # idle 超时（provider 首包后挂起）也是提供方故障：计入熔断并按
                # mid_stream 上抛，让调用方决定降级。
                failed = True
                breaker.record_failure()
                self._record(llm, "error", started)
                error = LLMError(f"stream idle timeout: no chunk within {self.stream_idle_timeout:.0f}s", retryable=False)
                error.details = {**(error.details or {}), "mid_stream": True, "model": llm.model}
                raise error from exc
            except Exception as exc:  # noqa: BLE001 - normalized below
                failed = True
                breaker.record_failure()
                self._record(llm, "error", started)
                error = exc if isinstance(exc, LLMError) else LLMError(str(exc), retryable=False)
                error.details = {**(error.details or {}), "mid_stream": True, "model": llm.model}
                raise error from exc
            finally:
                if not completed and not failed:
                    if aborted:
                        # 消费者取消（用户"停止"/SSE 断开）：非提供方故障，不计失败，
                        # 仅释放探针闸门——否则 half-open 探针被取消后熔断器永久卡死
                        breaker.record_aborted()
                    else:
                        breaker.record_failure()  # consumer abandoned the stream early
                closer = getattr(source, "aclose", None)
                if callable(closer):
                    await closer()
            breaker.record_success()
            self._record(llm, "ok", started, accumulator.usage)
            return
        if last_error is not None:
            raise last_error
        raise LLMError(f"no model available (circuit open for {[m.model for m in chain]})", retryable=True)

    async def aclose(self) -> None:
        for llm in self.chain:
            closer = getattr(llm, "aclose", None) or getattr(llm, "close", None)
            if callable(closer):
                result = closer()
                if result is not None and hasattr(result, "__await__"):
                    await result
