"""LLM layer: provider streaming, resilience (retry/breaker/fallback), routing."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator

import httpx2
import pytest

from myagent.config import ModelSpec, RoutingSettings
from myagent.core.llm.base import (
    BaseLLM,
    ChatParams,
    LLMChunk,
    StreamAccumulator,
    ThinkTagSplitter,
    ToolCallDelta,
    messages_to_openai,
    sanitize_for_provider,
)
from myagent.core.llm.embeddings import CachedEmbedder
from myagent.core.llm.fake import DemoLLM, ScriptedLLM, turn
from myagent.core.llm.openai_compat import LLMUnsupportedParamError, OpenAICompatLLM, classify_provider_error
from myagent.core.llm.pricing import Pricing, lookup_pricing
from myagent.core.llm.resilient import CircuitBreaker, ResilientLLM, RetryPolicy, is_retryable
from myagent.core.llm.router import ModelRouter, RouteHint, build_llm
from myagent.core.types import Message, Role, ToolCall, tool_message, user_message
from myagent.errors import (
    LLMContextLengthError,
    LLMError,
    LLMRateLimitError,
    LLMTimeoutError,
)
from tests.fake_embedder import FakeEmbedder
from tests.mock_openai import MockOpenAIApp, completion, embedding_response, http_error

TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "get_weather",
            "description": "weather",
            "parameters": {"type": "object", "properties": {"city": {"type": "string"}}},
        },
    }
]


@pytest.fixture
async def mock_llm():
    app = MockOpenAIApp()
    http = httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), base_url="http://mock/v1")
    llm = OpenAICompatLLM(
        model="mock-model", api_key="test-key", base_url="http://mock/v1", http_client=http, pricing=lookup_pricing("gpt-4o-mini")
    )
    yield llm, app
    await llm.aclose()
    await http.aclose()


async def _drain(agen: AsyncIterator[LLMChunk]) -> StreamAccumulator:
    accumulator = StreamAccumulator()
    async for chunk in agen:
        accumulator.add(chunk)
    return accumulator


# ───────────────────────── OpenAI-compatible provider ─────────────────────────
async def test_stream_text_usage_and_cost(mock_llm):
    llm, app = mock_llm
    app.enqueue(completion("你好，世界！Hello.", usage=(1000, 500)))
    accumulator = await _drain(llm.stream([user_message("hi")], ChatParams(temperature=0.2)))
    assert "".join(accumulator.content_parts) == "你好，世界！Hello."
    assert accumulator.finish_reason == "stop"
    assert accumulator.usage.input_tokens == 1000 and accumulator.usage.output_tokens == 500
    assert llm.cost(accumulator.usage) == pytest.approx((1000 * 0.15 + 500 * 0.6) / 1e6)
    # 流式 usage 自带计价（全库核对一 高-6：原实现 from_openai 只填 token，成本预算对
    # 真实流式路径恒 0——旧测试只断言外部计算，测不出该缺陷）
    assert accumulator.usage.cost == pytest.approx((1000 * 0.15 + 500 * 0.6) / 1e6)
    sent = app.requests[0]
    assert sent["stream"] is True and sent["temperature"] == 0.2 and sent["stream_options"] == {"include_usage": True}
    assert sent["messages"] == [{"role": "user", "content": "hi"}]


async def test_stream_tool_call_fragments_are_reassembled(mock_llm):
    llm, app = mock_llm
    app.enqueue(
        completion(None, tool_calls=[("get_weather", {"city": "北京", "units": "c"}), ("calculator", {"expression": "2*(3+4)"})])
    )
    response = await llm.chat([user_message("weather?")], ChatParams(tools=TOOLS))
    assert [call.name for call in response.tool_calls] == ["get_weather", "calculator"]
    assert response.tool_calls[0].id == "call_0"
    assert response.tool_calls[0].arguments == {"city": "北京", "units": "c"}
    assert response.tool_calls[1].arguments == {"expression": "2*(3+4)"}
    assert response.finish_reason == "tool_calls"
    # and the request carried the tools we were given
    assert app.requests[0]["tools"] == TOOLS and app.requests[0]["tool_choice"] == "auto"


async def test_non_streaming_request_and_reasoning_channel(mock_llm):
    llm, app = mock_llm
    app.enqueue(completion("答案是 42", reasoning="先想一下……"))
    response = await llm.chat([user_message("meaning of life?")])
    assert app.requests[0]["stream"] is False
    assert response.content == "答案是 42"
    assert response.message.reasoning == "先想一下……"
    assert response.usage.cost > 0


async def test_inline_think_tags_are_split(mock_llm):
    llm, app = mock_llm
    app.enqueue(completion("<think>内部推理</think>最终答案"))
    accumulator = await _drain(llm.stream([user_message("q")]))
    assert "".join(accumulator.content_parts) == "最终答案"
    assert "".join(accumulator.reasoning_parts) == "内部推理"


async def test_stream_options_rejected_endpoint_still_works(mock_llm):
    llm, app = mock_llm
    app.enqueue(http_error(400, "Unrecognized request argument supplied: stream_options"))
    app.enqueue(completion("ok", usage=(10, 5)))
    accumulator = await _drain(llm.stream([user_message("q")]))
    assert "".join(accumulator.content_parts) == "ok"
    assert "stream_options" not in app.requests[1]
    assert llm._stream_usage is False


async def test_usage_estimated_when_endpoint_omits_it(mock_llm):
    llm, app = mock_llm
    response = completion("a reasonably long answer")
    response.pop("usage")
    app.enqueue(response)
    result = await llm.chat([user_message("hello there")])
    assert result.usage.input_tokens > 0 and result.usage.output_tokens > 0


async def test_context_overflow_is_classified(mock_llm):
    llm, app = mock_llm
    app.enqueue(
        http_error(
            400,
            "This model's maximum context length is 4096 tokens. However, you requested 5000 tokens.",
            "invalid_request_error",
        )
    )
    with pytest.raises(LLMContextLengthError):
        await llm.chat([user_message("x" * 10)])


async def test_auth_error_is_not_retryable(mock_llm):
    llm, app = mock_llm
    app.enqueue(http_error(401, "Incorrect API key provided", "invalid_api_key"))
    with pytest.raises(LLMError) as info:
        await llm.chat([user_message("x")])
    assert info.value.retryable is False
    assert info.value.details["status_code"] == 401


# ───────────────────────── error classification ─────────────────────────
def test_rate_limit_and_timeout_are_retryable():
    assert is_retryable(LLMRateLimitError("slow down")) is True
    assert is_retryable(LLMTimeoutError("late")) is True
    assert is_retryable(LLMError("bad", retryable=False)) is False
    assert is_retryable(LLMUnsupportedParamError("x")) is False


def test_classify_wraps_unknown_exceptions():
    class Weird(Exception):
        pass

    error = classify_provider_error(Weird("boom"), provider="p", model="m")
    assert isinstance(error, LLMError) and error.retryable is False and error.model == "m"


# ───────────────────────── accumulator / protocol helpers ─────────────────────────
def test_accumulator_keeps_repeated_ids_and_name_fragments():
    accumulator = StreamAccumulator()
    # Some endpoints repeat the id/name on every fragment; others stream the name in pieces.
    accumulator.add(LLMChunk(tool_calls=[ToolCallDelta(index=0, id="a", name="get_", arguments='{"ci')]))
    accumulator.add(LLMChunk(tool_calls=[ToolCallDelta(index=0, id="a", name="weather", arguments='ty": "巴黎"}')]))
    accumulator.add(LLMChunk(tool_calls=[ToolCallDelta(index=1, id="b", name="other", arguments="not json")]))
    calls = accumulator.tool_calls()
    assert [(c.id, c.name, c.arguments) for c in calls] == [
        ("a", "get_weather", {"city": "巴黎"}),
        ("b", "other", {}),
    ]
    assert calls[0].raw_arguments == '{"city": "巴黎"}'
    assert calls[0].to_openai()["function"]["arguments"] == '{"city": "巴黎"}'
    # Unparseable arguments are still preserved on the call object for auditing...
    assert calls[1].raw_arguments == "not json" and calls[1].arguments == {}
    # ...but echoed back as valid JSON, otherwise strict endpoints reject the history with a 400.
    assert calls[1].to_openai()["function"]["arguments"] == "{}"


def test_think_tag_splitter_streaming_boundaries():
    splitter = ThinkTagSplitter()
    out = [splitter.feed(piece) for piece in ["<thi", "nk>计划", "步骤一</th", "ink>答案", "继续"]]
    content = "".join(c for c, _ in out)
    reasoning = "".join(r for _, r in out)
    assert (content, reasoning) == ("答案继续", "计划步骤一")
    plain = ThinkTagSplitter()
    assert plain.feed("<bold>no tags here") == ("<bold>no tags here", "")
    assert plain.feed(" more") == (" more", "")


def test_sanitize_drops_orphans_and_closes_unanswered():
    request = ToolCall(name="a", arguments={})
    unanswered = ToolCall(name="b", arguments={})
    history = [
        user_message("q1"),
        Message(role=Role.ASSISTANT, content="", tool_calls=[request, unanswered]),
        tool_message(request.id, "a-result"),
        user_message("q2"),
        tool_message(request.id, "late orphan"),  # request already closed by q2
        user_message("q3"),
    ]
    cleaned = sanitize_for_provider(history)
    assert [m.content for m in cleaned] == [
        "q1",
        "",
        "a-result",
        "(tool result unavailable: the run was interrupted before this call completed)",
        "q2",
        "q3",
    ]
    payload = messages_to_openai(cleaned)
    assert [m.get("tool_call_id") for m in payload if m["role"] == "tool"] == [request.id, unanswered.id]


def test_pricing_lookup_exact_and_prefix():
    assert lookup_pricing("gpt-4o-mini-2024-07-18").output_per_1m == 0.60
    assert lookup_pricing("deepseek-chat").input_per_1m == 0.14
    assert lookup_pricing("unknown-model") is None
    pricing = Pricing(input_per_1m=1, cached_input_per_1m=0.1, output_per_1m=2)
    # 500k fresh input + 500k cached input + 250k output
    assert pricing.cost(input_tokens=1_000_000, cached_tokens=500_000, output_tokens=250_000) == pytest.approx(1.05)


# ───────────────────────── resilience ─────────────────────────
def _fast_retry() -> RetryPolicy:
    return RetryPolicy(max_attempts=3, base_delay=0.0)


async def test_resilient_retries_retryable_errors_then_succeeds():
    inner = ScriptedLLM(
        [turn(error="rate limited"), turn(error="timeout"), turn(content="finally")], pricing=lookup_pricing("gpt-4o-mini")
    )
    llm = ResilientLLM(inner, retry=_fast_retry())
    response = await llm.chat([user_message("q")])
    assert response.content == "finally" and len(inner.calls) == 3
    assert inner.circuit_breaker.state == "closed"


class _HardFailure(BaseLLM):
    kind = "hard"

    def __init__(self) -> None:
        super().__init__(model="hard")
        self.calls = 0

    async def stream(self, messages, params=None):  # type: ignore[override]
        self.calls += 1
        raise LLMError("bad request", retryable=False)
        yield  # pragma: no cover - makes this an async generator


async def test_resilient_does_not_retry_non_retryable_errors():
    inner = _HardFailure()
    llm = ResilientLLM(inner, retry=_fast_retry())
    with pytest.raises(LLMError) as info:
        await llm.chat([user_message("q")])
    assert info.value.retryable is False and inner.calls == 1


async def test_resilient_falls_back_to_secondary_model():
    events: list[tuple[str, dict]] = []

    async def on_event(type_: str, data: dict) -> None:
        events.append((type_, data))

    primary = ScriptedLLM([turn(error="boom")])
    secondary = ScriptedLLM([turn("from backup")])
    llm = ResilientLLM(primary, fallbacks=[secondary], retry=RetryPolicy(max_attempts=1), on_event=on_event)
    response = await llm.chat([user_message("q")])
    assert response.content == "from backup"
    assert any("falling back" in data["message"] for _, data in events)


async def test_circuit_breaker_opens_and_half_opens():
    breaker = CircuitBreaker("m", failure_threshold=2, reset_timeout=0.05)
    assert breaker.allow()
    breaker.record_failure()
    breaker.record_failure()
    assert breaker.state == "open" and not breaker.allow()
    import time

    time.sleep(0.12)  # 余量放大到 70ms：真实时钟下 10ms 余量曾 flaky（审计测试卫生）
    assert breaker.state == "half_open" and breaker.allow()
    breaker.record_success()
    assert breaker.state == "closed"


async def test_half_open_admits_a_single_probe():
    """half-open 单探针：探针在途时并发调用不再全部放行（与 docstring "one probe" 对齐）。"""
    import time

    breaker = CircuitBreaker("m", failure_threshold=1, reset_timeout=0.05)
    breaker.record_failure()
    assert breaker.state == "open" and not breaker.allow()
    time.sleep(0.12)
    assert breaker.allow() is True  # 第一只探针放行
    assert breaker.allow() is False  # 其余并发调用等下一窗口
    breaker.record_success()
    assert breaker.state == "closed" and breaker.allow()
    time.sleep(0.12)
    breaker.record_failure()  # 重开后再进 half_open，闸门要复位可再次放行
    time.sleep(0.12)
    assert breaker.allow() is True and breaker.allow() is False


def test_breaker_record_aborted_releases_probe():
    """探针被消费者取消：只释放闸门，不计成功也不计失败（全库核对一 高-9）。

    原实现取消时两个 record 都不调——half-open 的 _probing 永不复位，
    该模型被永久跳过（单模型部署从此全部 no model available）。
    """
    import time

    breaker = CircuitBreaker("m", failure_threshold=1, reset_timeout=0.05)
    breaker.record_failure()
    time.sleep(0.12)
    assert breaker.allow() is True and breaker.allow() is False  # 单探针闸门
    breaker.record_aborted()
    assert breaker.state == "half_open"  # 不因取消重开
    assert breaker.allow() is True  # 闸门已释放，可再次探针（修复前永久 False）


async def test_half_open_probe_cancelled_releases_gate():
    """ResilientLLM.stream 集成：half-open 探针在途被消费者取消后，模型不被永久跳过（全库核对一 高-9）。"""
    import time

    inner = _SlowStream()
    breaker = CircuitBreaker("slow", failure_threshold=1, reset_timeout=0.05)
    inner.circuit_breaker = breaker
    llm = ResilientLLM(inner, retry=_fast_retry())
    breaker.record_failure()
    assert not breaker.allow()
    time.sleep(0.12)  # 进入 half_open
    gen = llm.stream([user_message("q")])
    assert (await gen.__anext__()).delta_content == "a"  # 探针在途
    await gen.aclose()  # 消费者取消
    assert breaker.allow() is True, "探针取消后闸门必须释放，否则模型被永久跳过"


def test_is_retryable_matches_real_transport_types():
    """传输层异常按真实类型匹配——同名异类不再误判（外审：类名字符串匹配脆弱）。"""
    import httpx2

    assert is_retryable(httpx2.ReadTimeout("t")) is True
    assert is_retryable(httpx2.ConnectError("c")) is True

    class ConnectError(Exception):  # 与传输异常同名但毫无关系的业务异常
        pass

    assert is_retryable(ConnectError("x")) is False
    assert is_retryable(KeyError("x")) is False
    assert is_retryable(LLMError("x", retryable=True)) is True
    assert is_retryable(LLMError("x", retryable=False)) is False
    assert is_retryable(asyncio.CancelledError()) is False


async def test_stream_skips_open_breaker_with_log():
    """stream 与 chat 一致：跳过打开的熔断器留 LOG 事件（外审：此前仅 chat 有）。"""
    events: list[tuple[str, dict]] = []

    async def on_event(type_: str, data: dict) -> None:
        events.append((type_, data))

    primary = ScriptedLLM([turn("x")])
    primary.circuit_breaker = CircuitBreaker("p", failure_threshold=1)
    primary.circuit_breaker.record_failure()
    llm = ResilientLLM(primary, retry=_fast_retry(), on_event=on_event)
    with pytest.raises(LLMError, match="no model available"):
        [c async for c in llm.stream([user_message("q")])]
    assert primary.calls == []  # 从未真正调用
    assert any("circuit open" in d["message"] for _, d in events)


async def test_breaker_skips_open_model():
    primary = ScriptedLLM([turn(error="down")] * 3)
    primary.circuit_breaker = CircuitBreaker("p", failure_threshold=1)
    primary.circuit_breaker.record_failure()
    llm = ResilientLLM(primary, retry=_fast_retry())
    with pytest.raises(LLMError):
        await llm.chat([user_message("q")])
    assert primary.calls == []  # never even tried


class _MidStreamFailure(BaseLLM):
    kind = "mid"

    def __init__(self) -> None:
        super().__init__(model="mid")
        self.calls = 0

    async def stream(self, messages, params=None):  # type: ignore[override]
        self.calls += 1
        yield LLMChunk(delta_content="partial")
        raise LLMError("connection reset", retryable=True)


async def test_mid_stream_failure_is_not_retried():
    inner = _MidStreamFailure()
    llm = ResilientLLM(inner, retry=_fast_retry())
    received = []
    with pytest.raises(LLMError) as info:
        async for chunk in llm.stream([user_message("q")]):
            received.append(chunk.delta_content)
    assert received == ["partial"] and inner.calls == 1
    assert info.value.details["mid_stream"] is True


class _SlowStream(BaseLLM):
    kind = "slow"

    def __init__(self) -> None:
        super().__init__(model="slow")
        self.calls = 0

    async def stream(self, messages, params=None):  # type: ignore[override]
        self.calls += 1
        yield LLMChunk(delta_content="a")
        yield LLMChunk(delta_content="b")
        yield LLMChunk(delta_content="c")


async def test_consumer_abort_does_not_trip_the_breaker():
    """用户主动取消/断开不是提供方故障——反复放弃流不应打开熔断器（审计 P1-11）。"""
    inner = _SlowStream()
    llm = ResilientLLM(inner, retry=_fast_retry())
    for _ in range(5):  # failure_threshold=5：五次取消在修复前恰好误开熔断
        gen = llm.stream([user_message("q")])
        await gen.__anext__()  # 收到第一个 chunk 后主动放弃
        await gen.aclose()
    assert inner.circuit_breaker.state == "closed"
    received = [chunk.delta_content async for chunk in llm.stream([user_message("q")])]
    assert received == ["a", "b", "c"]


class _HangAfterFirst(BaseLLM):
    kind = "hang"

    def __init__(self) -> None:
        super().__init__(model="hang")
        self.calls = 0

    async def stream(self, messages, params=None):  # type: ignore[override]
        self.calls += 1
        yield LLMChunk(delta_content="first")
        await asyncio.sleep(5)  # 首包后 provider 挂起
        yield LLMChunk(delta_content="never")  # pragma: no cover


async def test_stream_idle_timeout_fails_mid_stream_and_counts_as_fault():
    """首包之后 provider 挂起：idle 超时把流按 mid_stream 失败收口，不再无限悬挂 run。"""
    inner = _HangAfterFirst()
    llm = ResilientLLM(inner, retry=_fast_retry(), stream_idle_timeout=0.05)
    received = []
    with pytest.raises(LLMError) as info:
        async for chunk in llm.stream([user_message("q")]):
            received.append(chunk.delta_content)
    assert received == ["first"] and inner.calls == 1
    assert info.value.details["mid_stream"] is True
    assert "idle" in info.value.message
    assert inner.circuit_breaker.failures == 1  # 挂起属于提供方故障，计入熔断
    assert inner.circuit_breaker.state == "closed"  # 未达阈值，不误开


async def test_stream_idle_timeout_disabled_by_default():
    """未配置 idle 超时时行为不变（None = 不限制），由外部超时/断连兜底。"""
    inner = _HangAfterFirst()
    llm = ResilientLLM(inner, retry=_fast_retry())
    gen = llm.stream([user_message("q")])
    assert (await gen.__anext__()).delta_content == "first"
    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(gen.__anext__(), 0.3)
    await gen.aclose()


def test_build_llm_wires_stream_idle_timeout():
    spec = ModelSpec(name="x", model="m", stream_idle_timeout=7.5)
    llm = build_llm(spec)
    assert llm.stream_idle_timeout == 7.5
    assert build_llm(ModelSpec(name="y", model="m")).stream_idle_timeout == 120.0  # 默认值


# ───────────────────────── routing ─────────────────────────
def _specs() -> dict[str, ModelSpec]:
    return {
        "fast": ModelSpec(name="fast", model="gpt-4o-mini", tier="small", pricing=lookup_pricing("gpt-4o-mini")),
        "smart": ModelSpec(
            name="smart", model="gpt-4o", tier="large", pricing=lookup_pricing("gpt-4o"), capabilities={"tools", "vision"}
        ),
        "no-tools": ModelSpec(name="no-tools", model="glm-4-flash", tier="small", capabilities=set()),
    }


def _router(policy: str, **kw) -> ModelRouter:
    tracking: list[str] = []

    def factory(spec: ModelSpec, fallbacks, **_):
        tracking.append(spec.name)
        return ScriptedLLM([turn("ok")], model=spec.model)

    router = ModelRouter(_specs(), RoutingSettings(policy=policy, **kw), llm_factory=factory)
    router.tracking = tracking  # type: ignore[attr-defined]
    return router


def test_router_static_uses_default():
    router = _router("static", default_model="fast")
    assert router.select().spec_name == "fast"
    assert router.select().llm.model == "gpt-4o-mini"
    assert router.tracking == ["fast"]  # providers are built once and cached
    router.select()
    assert router.tracking == ["fast"]


def test_router_respects_capability_requirements():
    router = _router("cost")
    decision = router.select(RouteHint(needs_tools=True))
    assert decision.spec_name == "fast"
    vision = router.select(RouteHint(needs_vision=True))
    assert vision.spec_name == "smart"  # only smart advertises vision


def test_router_cost_vs_quality_and_tier():
    # cost: gpt-4o-mini (small, priced) beats gpt-4o (large); glm-4-flash has no known price
    # so it is valued at the small-tier reference price and loses the tie on ordering.
    assert _router("cost").select(RouteHint(input_tokens=1000)).spec_name == "fast"
    assert _router("quality").select(RouteHint(needs_tools=True)).spec_name == "smart"
    assert _router("static").select(tier="large").spec_name == "smart"
    assert _router("static").select(model="gpt-4o-mini").reason == "explicitly requested"
    assert _router("static").select(RouteHint(prefer_quality=True)).spec_name == "smart"
    assert _router("static").select(RouteHint(prefer_cost=True)).spec_name == "fast"


def test_router_complexity_policy():
    router = _router("complexity", small_model="fast", medium_model="fast", large_model="smart")
    # score: reasoning signal +2, large input +2, medium input +1, long history +1 → large ≥3, medium ≥1
    assert router.select(RouteHint(input_tokens=500)).spec_name == "fast"
    assert router.select(RouteHint(input_tokens=9_000)).spec_name == "fast"
    assert router.select(RouteHint(text="请一步步推导这个证明")).spec_name == "fast"  # 2 → medium
    assert router.select(RouteHint(input_tokens=30_000)).spec_name == "fast"  # 2 → medium
    assert router.select(RouteHint(input_tokens=30_000, needs_reasoning=True)).spec_name == "smart"
    assert router.select(RouteHint(needs_reasoning=True, history_turns=10)).spec_name == "smart"
    assert "reasoning" in router.select(RouteHint(needs_reasoning=True)).reason


def test_router_builds_fallback_chain():
    specs = _specs()
    specs["fast"].fallbacks = ["no-tools"]
    built: list[list[str]] = []

    def factory(spec, fallbacks, **_):
        built.append([f.name for f in fallbacks])
        return ScriptedLLM([turn("x")])

    router = ModelRouter(specs, RoutingSettings(fallbacks={"fast": ["smart", "no-tools"]}), llm_factory=factory)
    llm = router.llm("fast")
    assert built == [["no-tools", "smart"]]  # spec-level first, then routing-level, de-duplicated
    assert isinstance(llm, ScriptedLLM)
    assert [s.name for s in router._fallback_specs(specs["fast"])] == ["no-tools", "smart"]


def test_real_factory_builds_resilient_stack():
    spec = ModelSpec(
        name="a",
        model="deepseek-chat",
        api_key="k",
        params={"temperature": 0.1, "max_tokens_field": "max_completion_tokens", "seed": 7},
    )
    spec_b = ModelSpec(name="b", model="gpt-4o-mini", api_key="k")
    from myagent.core.llm.router import build_llm

    llm = build_llm(spec, [spec_b])
    assert isinstance(llm, ResilientLLM) and [m.model for m in llm.chain] == ["deepseek-chat", "gpt-4o-mini"]
    merged = llm.inner.params(ChatParams(max_tokens=99))
    assert merged.max_tokens == 99 and merged.extra_body == {"seed": 7} and merged.temperature == 0.1
    assert llm.inner._max_tokens_field == "max_completion_tokens"
    assert llm.retry.max_attempts == 3


# ───────────────────────── offline demo model + embeddings ─────────────────────────
async def test_demo_tool_call_ids_unique_across_requests():
    """演示模型跨请求的 tool_call id 必须唯一（全库核对一 中-16）。

    原实现每个请求新建内部 ScriptedLLM、游标恒从 0 起——同一会话多步工具调用
    的 id 全是 call_0_0：前端按 call_id 配对工具卡、审计按 id 关联参数全部错乱。
    """
    llm = DemoLLM()
    names = [{"type": "function", "function": {"name": n, "parameters": {"type": "object"}}} for n in ("get_order", "calculator")]
    ids: list[str] = []
    for _ in range(2):
        async for chunk in llm.stream([user_message("查一下订单 ORD20240001")], ChatParams(tools=names)):
            for call in chunk.tool_calls or []:
                if call.id:
                    ids.append(call.id)
    assert len(ids) == 2, f"两次请求应各产生一个 tool_call id：{ids}"
    assert len(ids) == len(set(ids)), f"跨请求 tool_call id 冲突：{ids}"


async def test_demo_llm_issues_tool_call_then_summarizes():
    llm = DemoLLM(pricing=lookup_pricing("gpt-4o-mini"))
    names = [{"type": "function", "function": {"name": n, "parameters": {"type": "object"}}} for n in ("calculator", "get_order")]
    first = await llm.chat([user_message("帮我算 12*8+5")], ChatParams(tools=names))
    assert [c.name for c in first.tool_calls] == ["calculator"]
    assert first.tool_calls[0].arguments == {"expression": "12*8+5"}
    assert first.message.reasoning  # demo model explains its decision on the reasoning channel
    second = await llm.chat(
        [user_message("帮我算 12*8+5"), first.message, tool_message(first.tool_calls[0].id, "101", name="calculator")],
        ChatParams(tools=names),
    )
    assert "101" in second.content and "已完成" in second.content
    chat = await llm.chat([user_message("今天天气不错")], ChatParams(tools=names))
    assert "离线演示模型" in chat.content and not chat.tool_calls


async def test_fake_embedder_deterministic_and_cached():
    embedder = CachedEmbedder(FakeEmbedder(128))
    vectors = await embedder.embed(["如何申请退款", "退款申请的流程", "quarterly revenue report"])
    assert vectors.shape == (3, 128)
    again = await embedder.embed(["如何申请退款"])
    assert (again[0] == vectors[0]).all() and embedder.hits >= 1


async def test_remote_embedder_via_mock_endpoint():
    from myagent.core.llm.embeddings import OpenAICompatEmbedder

    app = MockOpenAIApp(default=embedding_response)
    http = httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), base_url="http://mock/v1")
    embedder = OpenAICompatEmbedder(model="mock-embed", api_key="k", http_client=http)
    vectors = await embedder.embed(["sales revenue", "sales revenue"])
    assert vectors.shape == (2, 16) and embedder.dim == 16
    assert (vectors[0] == vectors[1]).all()
    await embedder.aclose()
    await http.aclose()


class _HungFirstChunkStream(BaseLLM):
    """首包永不到达的流——用于测试消费者在首包等待窗口取消。"""

    kind = "hung"

    def __init__(self) -> None:
        super().__init__(model="hung")

    async def stream(self, messages, params=None):  # type: ignore[override]
        await asyncio.sleep(5)  # 首包挂起（idle 超时远大于测试窗口）
        yield LLMChunk(delta_content="a")  # pragma: no cover - 不可达


async def test_half_open_probe_cancelled_before_first_chunk_releases_gate():
    """全库核对二 高-4：half-open 探针在"首包等待中"被取消同样必须释放闸门。

    原修复只盖住了首包之后的窗口（finally 的 aborted 分支）——首包窗口里
    CancelledError 不经 except Exception，_probing 永不复位，模型被永久跳过。
    """
    import time

    inner = _HungFirstChunkStream()
    breaker = CircuitBreaker("hung", failure_threshold=1, reset_timeout=0.05)
    inner.circuit_breaker = breaker
    llm = ResilientLLM(inner, retry=_fast_retry())
    breaker.record_failure()
    time.sleep(0.12)  # 进入 half_open
    gen = llm.stream([user_message("q")])
    task = asyncio.create_task(gen.__anext__())
    await asyncio.sleep(0.05)  # 探针在途（首包窗口内）
    task.cancel()  # 消费者放弃
    with pytest.raises(asyncio.CancelledError):
        await task
    assert breaker.allow() is True, "首包窗口取消后闸门必须释放（修复前永久卡死）"


# ───────────────────────── 查询改写：Provider 路径 ─────────────────────────
async def test_query_rewrite_via_provider_parses_and_shapes_request(mock_llm):
    """QueryRewriter 走真实 OpenAICompatLLM：请求形状（system+user、temperature=0）与 JSON 解析。"""
    import json as _json

    from myagent.core.types import Message, Role
    from myagent.rag.query_rewrite import QueryRewriter, RewriteOptions

    llm, app = mock_llm
    payload = _json.dumps(
        {"standalone": "差旅报销中二线城市的住宿费标准", "subs": [], "step_back": None, "hyde": None}, ensure_ascii=False
    )
    app.enqueue(completion(payload, usage=(150, 30)))
    rewriter = QueryRewriter(llm)
    history = [Message(role=Role.USER, content="一线城市住宿标准是多少"), Message(role=Role.ASSISTANT, content="每晚上限 500 元")]
    plan = await rewriter.rewrite("那二线城市呢", history, RewriteOptions(condense=True))
    assert plan.standalone == "差旅报销中二线城市的住宿费标准" and plan.fallback is None
    request = app.requests[0]
    assert request["temperature"] == 0.0, "规划调用必须温度 0（可复现优先）"
    roles = [m["role"] for m in request["messages"]]
    assert roles == ["system", "user"]
    assert "不可信数据" in request["messages"][0]["content"], "系统提示必须声明问题与历史是不可信数据"
    assert "一线城市住宿标准是多少" in request["messages"][1]["content"], "历史进 user 消息供指代消解"
    assert "那二线城市呢" in request["messages"][1]["content"]


async def test_query_rewrite_provider_garbage_falls_back(mock_llm):
    from myagent.core.types import Message, Role
    from myagent.rag.query_rewrite import QueryRewriter, RewriteOptions

    llm, app = mock_llm
    app.enqueue(completion("抱歉，我无法完成该任务。"))
    app.enqueue(completion('{"standalone": "纠正后的独立问题"}'))
    rewriter = QueryRewriter(llm)
    plan = await rewriter.rewrite("q", [Message(role=Role.USER, content="h")], RewriteOptions(condense=True))
    assert plan.standalone == "纠正后的独立问题"
    assert len(app.requests) == 2  # 纠正轮确实发出了第二次请求
