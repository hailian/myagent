"""Cost- and capability-aware model routing.

Every callable model is a :class:`ModelSpec` (name, tier, capabilities, price).
Agents ask for a *tier* or describe the request with a :class:`RouteHint`; the
router picks a concrete model according to ``routing.policy``:

* ``static``   – one configured model (optionally one per tier);
* ``complexity`` – rule-based tier selection from request size and signals;
* ``cost``     – cheapest model that satisfies the required capabilities;
* ``quality``  – highest-tier model that satisfies the required capabilities.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence
from typing import Any

from pydantic import BaseModel, ConfigDict

from ...config import ModelSpec, RoutingSettings
from ...errors import NotFoundError
from ...utils import estimate_tokens
from .base import BaseLLM, ChatParams
from .openai_compat import OpenAICompatLLM
from .resilient import EventCallback, ResilientLLM, RetryPolicy

LLMFactory = Callable[[ModelSpec, Sequence[ModelSpec]], BaseLLM]

_TIER_RANK = {"small": 0, "medium": 1, "large": 2}
# Stand-in prices (input, output USD/1M) for models without a known price list entry.
_TIER_REFERENCE_PRICE = {"small": (0.15, 0.6), "medium": (1.0, 4.0), "large": (8.0, 32.0)}


def _openai_llm_from_spec(spec: ModelSpec) -> OpenAICompatLLM:
    params = dict(spec.params)
    max_tokens_field = params.pop("max_tokens_field", None) or "max_tokens"
    # 前缀缓存（面试缺口 #13）：从 params 摘出（否则会混进 extra_body 发给端点）
    prompt_cache = bool(params.pop("prompt_cache", False))
    default_params = ChatParams(
        temperature=params.pop("temperature", None),
        max_tokens=params.pop("max_tokens", None),
        top_p=params.pop("top_p", None),
        # Anything else (seed, presence_penalty, provider-specific options...) goes into the body.
        extra_body={**(params.pop("extra_body", None) or {}), **params},
    )
    return OpenAICompatLLM(
        model=spec.model,
        api_key=spec.api_key or "",
        base_url=spec.base_url,
        provider=spec.provider,
        name=spec.name,
        timeout=spec.timeout or 120.0,
        default_params=default_params,
        pricing=spec.pricing,
        context_window=spec.context_window,
        max_output_tokens=spec.max_output_tokens,
        capabilities=spec.capabilities,
        stream_usage=True if spec.stream_usage is None else spec.stream_usage,
        max_tokens_field=max_tokens_field,
        prompt_cache=prompt_cache,
    )


def build_llm(
    spec: ModelSpec,
    fallback_specs: Sequence[ModelSpec] = (),
    *,
    metrics: Any | None = None,
    on_event: EventCallback | None = None,
) -> BaseLLM:
    """Create a resilient provider stack for ``spec`` (primary + fallbacks)."""
    inner = _openai_llm_from_spec(spec)
    attempts = max(1, (spec.max_retries if spec.max_retries is not None else 2) + 1)
    stream_idle_timeout = getattr(spec, "stream_idle_timeout", None)
    if not fallback_specs:
        return ResilientLLM(
            inner,
            retry=RetryPolicy(max_attempts=attempts),
            timeout=spec.timeout or 120.0,
            stream_idle_timeout=stream_idle_timeout,
            metrics=metrics,
            on_event=on_event,
        )
    # fallback 裸构建（全库核对六 低项）：原先递归 build_llm——每个 fallback 又是
    # 带 3 次重试 + 独立熔断器的 ResilientLLM，"fallback 单次尝试"的约定被内层
    # 放大（实测 503 时主 3 次 + fallback 3 次），双层熔断叠加后真实错误被
    # "no model available (circuit open)" 掩盖。裸 provider 即可：外层 wrapper 对
    # 所有位置统一计时/计 metrics/发事件，_breaker_for 挂在裸实例上仍有独立熔断。
    fallbacks = [_openai_llm_from_spec(fallback) for fallback in fallback_specs]
    return ResilientLLM(
        inner,
        fallbacks=fallbacks,
        retry=RetryPolicy(max_attempts=attempts),
        timeout=spec.timeout or 120.0,
        stream_idle_timeout=stream_idle_timeout,
        metrics=metrics,
        on_event=on_event,
    )


class RouteHint(BaseModel):
    """What the caller knows about the upcoming request."""

    text: str = ""
    input_tokens: int = 0
    expected_output_tokens: int = 512
    history_turns: int = 0
    needs_tools: bool = False
    needs_reasoning: bool = False
    needs_vision: bool = False
    prefer_quality: bool = False
    prefer_cost: bool = False


class RouteDecision(BaseModel):
    model_config = ConfigDict(arbitrary_types_allowed=True)

    spec_name: str
    model: str
    tier: str
    reason: str
    estimated_cost: float = 0.0
    llm: BaseLLM

    def public(self) -> dict[str, Any]:
        return self.model_dump(exclude={"llm"})


class ModelRouter:
    def __init__(
        self,
        specs: dict[str, ModelSpec],
        routing: RoutingSettings | None = None,
        *,
        llm_factory: Callable[..., BaseLLM] = build_llm,
        metrics: Any | None = None,
        on_event: EventCallback | None = None,
    ) -> None:
        if not specs:
            raise ValueError("ModelRouter needs at least one ModelSpec")
        self.specs = dict(specs)
        self.routing = routing or RoutingSettings()
        self._factory = llm_factory
        self.metrics = metrics
        self.on_event = on_event
        self._llms: dict[str, BaseLLM] = {}

    # ───────────────────────── lookup ─────────────────────────
    def _fallback_specs(self, spec: ModelSpec) -> list[ModelSpec]:
        names = [*spec.fallbacks, *self.routing.fallbacks.get(spec.name, [])]
        out: list[ModelSpec] = []
        for name in names:
            fallback = self.specs.get(name)
            if fallback and fallback.name != spec.name and fallback not in out:
                out.append(fallback)
        return out

    def llm(self, name: str | None = None) -> BaseLLM:
        """Cached provider for a model spec (the default choice when unnamed)."""
        if name is None:
            name = self.select().spec_name
        spec = self.spec(name)
        if spec.name not in self._llms:
            self._llms[spec.name] = self._factory(spec, self._fallback_specs(spec), metrics=self.metrics, on_event=self.on_event)
        return self._llms[spec.name]

    def spec(self, name: str) -> ModelSpec:
        if name not in self.specs:
            raise NotFoundError(f"unknown model '{name}'", details={"available": sorted(self.specs)})
        return self.specs[name]

    def describe(self) -> list[dict[str, Any]]:
        rows = []
        for spec in self.specs.values():
            price = spec.pricing.model_dump() if spec.pricing else None
            rows.append(
                {
                    "name": spec.name,
                    "model": spec.model,
                    "provider": spec.provider,
                    "tier": spec.tier,
                    "capabilities": sorted(spec.capabilities),
                    "context_window": spec.context_window,
                    "pricing": price,
                    "fallbacks": [f.name for f in self._fallback_specs(spec)],
                }
            )
        return rows

    # ───────────────────────── selection ─────────────────────────
    @staticmethod
    def _supports(spec: ModelSpec, hint: RouteHint) -> bool:
        return not (
            (hint.needs_tools and "tools" not in spec.capabilities)
            or (hint.needs_reasoning and "reasoning" not in spec.capabilities)
            or (hint.needs_vision and "vision" not in spec.capabilities)
        )

    def _estimated_cost(self, spec: ModelSpec, hint: RouteHint) -> float:
        input_tokens = hint.input_tokens or estimate_tokens(hint.text)
        if spec.pricing is not None:
            # 显式定价优先（全库核对六 低项）：known 只反映"快照命中"——用户自定义
            # 定价（如免费模型全 0）原先被挡在档位参考价之后，cost 策略把免费模型
            # 判贵（实测 estimated_cost=0.002050 vs 付费小档 0.000307）。
            return spec.pricing.cost(input_tokens=input_tokens, output_tokens=hint.expected_output_tokens)
        price_in, price_out = _TIER_REFERENCE_PRICE[spec.tier]
        return (input_tokens * price_in + hint.expected_output_tokens * price_out) / 1_000_000

    def _tier_model(self, tier: str, capable: list[ModelSpec]) -> ModelSpec | None:
        configured = getattr(self.routing, f"{tier}_model", None)
        if configured:
            spec = self.spec(configured)
            # 配置的 {tier}_model 同样受能力过滤约束（全库核对六 低项）：原先直接
            # 返回——needs_vision 的请求被路由到配置的无视觉模型（实测）。配置不
            # 在 capable 里时回退档位内候选（或无候选时的 capable 首个，由调用方兜底）。
            if spec in capable:
                return spec
            return next((s for s in capable if s.tier == tier), None)
        return next((spec for spec in capable if spec.tier == tier), None)

    def complexity_tier(self, hint: RouteHint) -> tuple[str, str]:
        """Rule-based complexity score → tier. Returns ``(tier, reason)``."""
        tokens = hint.input_tokens or estimate_tokens(hint.text)
        score, reasons = 0, []
        if hint.needs_reasoning or any(re.search(kw, hint.text, re.I) for kw in self.routing.reasoning_keywords):
            score += 2
            reasons.append("reasoning requested/signalled")
        if tokens >= self.routing.large_input_tokens:
            score += 2
            reasons.append(f"large input (~{tokens} tokens)")
        elif tokens >= self.routing.medium_input_tokens:
            score += 1
            reasons.append(f"medium input (~{tokens} tokens)")
        if hint.history_turns >= 8:
            score += 1
            reasons.append(f"long conversation ({hint.history_turns} turns)")
        if score >= 3:
            return "large", ", ".join(reasons)
        if score >= 1:
            return "medium", ", ".join(reasons)
        return "small", "simple request"

    def select(self, hint: RouteHint | None = None, *, tier: str | None = None, model: str | None = None) -> RouteDecision:
        hint = hint or RouteHint()
        if model:
            spec = self.specs.get(model) or next((s for s in self.specs.values() if s.model == model), None)
            if spec is None:
                raise NotFoundError(f"unknown model '{model}'", details={"available": sorted(self.specs)})
            llm = self.llm(spec.name)
            # 如实报告实际服务的模型名（全库核对二 中-17）：离线 DemoLLM 报 demo-rules
            # 而非 spec.model（glm-4-flash）；真实 Provider 两者一致，行为不变。
            return RouteDecision(
                spec_name=spec.name,
                model=str(getattr(llm, "model", "") or spec.model),
                tier=spec.tier,
                reason="explicitly requested",
                estimated_cost=self._estimated_cost(spec, hint),
                llm=llm,
            )

        candidates = list(self.specs.values())
        capable = [spec for spec in candidates if self._supports(spec, hint)]
        if not capable:
            # Nobody advertises the capability: try the best available anyway rather than fail.
            capable = candidates

        if tier:
            chosen = next((spec for spec in capable if spec.tier == tier), None) or capable[0]
            reason = f"tier '{tier}' requested"
        elif self.routing.policy == "complexity":
            wanted, why = self.complexity_tier(hint)
            chosen = self._tier_model(wanted, capable)
            if chosen is not None:
                reason = f"complexity routing → {wanted} ({why})"
            else:
                # 目标档位无可用模型：回退首个候选并如实说明（全库核对六 低项——
                # 原 reason 仍写目标档位，误导追踪/评测的归因）。
                chosen = capable[0]
                reason = f"complexity routing → {wanted} 无可用模型，回退首选（{why}）"
        elif hint.prefer_quality or self.routing.policy == "quality":
            # An explicit quality request wins over an explicit cost request.
            chosen = max(capable, key=lambda spec: (_TIER_RANK[spec.tier], -self._estimated_cost(spec, hint)))
            reason = "highest-tier capable model"
        elif hint.prefer_cost or self.routing.policy == "cost":
            chosen = min(capable, key=lambda spec: (self._estimated_cost(spec, hint), -_TIER_RANK[spec.tier]))
            reason = "lowest estimated cost among capable models"
        elif self.routing.default_model and self.routing.default_model in {s.name for s in capable}:
            chosen = self.spec(self.routing.default_model)
            reason = "configured default"
        else:
            chosen = capable[0]
            reason = "first configured model"
        chosen_llm = self.llm(chosen.name)
        return RouteDecision(
            spec_name=chosen.name,
            # 如实报告实际服务的模型名（全库核对二 中-17）——离线事件的 agent.started
            # 原先谎报 glm-4-flash（demo-rules 修复只改了 LLM 实例名，事件读的是
            # 这里的 spec.model）。
            model=str(getattr(chosen_llm, "model", "") or chosen.model),
            tier=chosen.tier,
            reason=reason,
            estimated_cost=self._estimated_cost(chosen, hint),
            llm=chosen_llm,
        )

    async def aclose(self) -> None:
        for llm in self._llms.values():
            closer = getattr(llm, "aclose", None)
            if callable(closer):
                await closer()
        self._llms.clear()
