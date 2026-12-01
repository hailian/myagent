"""Token pricing used for cost accounting and cost-aware model routing."""

from __future__ import annotations

from pydantic import BaseModel


class Pricing(BaseModel):
    """USD per one million tokens."""

    input_per_1m: float = 0.0
    output_per_1m: float = 0.0
    cached_input_per_1m: float = 0.0

    @property
    def known(self) -> bool:
        return self.input_per_1m > 0 or self.output_per_1m > 0

    @classmethod
    def from_tuple(cls, value: tuple[float, float, float]) -> Pricing:
        return cls(input_per_1m=value[0], cached_input_per_1m=value[1], output_per_1m=value[2])

    def cost(
        self,
        *,
        input_tokens: int,
        output_tokens: int,
        cached_tokens: int = 0,
    ) -> float:
        billable_input = max(0, input_tokens - cached_tokens)
        return (
            billable_input * self.input_per_1m
            + max(0, cached_tokens) * self.cached_input_per_1m
            + max(0, output_tokens) * self.output_per_1m
        ) / 1_000_000


# Reference list prices (USD per 1M tokens: input, cached input, output).
# These are *snapshots that go stale* — they exist so cost dashboards show
# plausible numbers out of the box. Override per model with `pricing:` in the
# model spec (see README) when accurate accounting matters.
DEFAULT_PRICING: dict[str, tuple[float, float, float]] = {
    # DeepSeek
    "deepseek-chat": (0.14, 0.028, 0.28),
    "deepseek-reasoner": (0.55, 0.14, 2.19),
    # OpenAI
    "gpt-4o-mini": (0.15, 0.075, 0.60),
    "gpt-4o": (2.50, 1.25, 10.00),
    "gpt-4.1-nano": (0.10, 0.025, 0.40),
    "gpt-4.1-mini": (0.40, 0.10, 1.60),
    "gpt-4.1": (2.00, 0.50, 8.00),
    "o3-mini": (1.10, 0.55, 4.40),
    # Zhipu GLM
    "glm-4-flash": (0.0, 0.0, 0.0),
    "glm-4-flashx": (0.07, 0.0, 0.07),
    "glm-4-air": (0.07, 0.0, 0.07),
    "glm-4-plus": (0.70, 0.0, 0.70),
    # GLM-5.3-Flash 官方 USD 刊例（docs.bigmodel.cn，2026-12-01 查证；人民币口径
    # 0.8 / 0.23 / 2.8 元每百万 tokens）。在库之前 run.usage.cost 对该型号恒 0、
    # max_cost_per_run 不触发（在线验证实测）。
    "glm-5.3-flash": (0.15, 0.03, 0.50),
    # Alibaba Qwen (DashScope)
    "qwen-turbo": (0.30, 0.0, 0.60),
    "qwen-plus": (0.80, 0.0, 2.00),
    "qwen-max": (2.40, 0.0, 9.60),
    # Embeddings
    "text-embedding-3-small": (0.02, 0.0, 0.0),
    "text-embedding-3-large": (0.13, 0.0, 0.0),
}


def lookup_pricing(model: str) -> Pricing | None:
    """Find pricing by exact model name, then by prefix (ignores date suffixes
    such as ``gpt-4o-mini-2024-07-18`` and deployment-style prefixes)."""
    if not model:
        return None
    key = model.lower()
    if key in DEFAULT_PRICING:
        return Pricing.from_tuple(DEFAULT_PRICING[key])
    # longest matching prefix wins: "foo/gpt-4o-mini-2024" -> gpt-4o-mini
    best: str | None = None
    for candidate in DEFAULT_PRICING:
        if (
            key.startswith(candidate)
            and (best is None or len(candidate) > len(best))
            or candidate in key
            and (best is None or len(candidate) > len(best))
        ):
            best = candidate
    return Pricing.from_tuple(DEFAULT_PRICING[best]) if best else None
