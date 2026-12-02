"""Request-scoped context shared by logging, tracing and persistence."""

from __future__ import annotations

import contextlib
import logging
from collections.abc import Iterator
from contextvars import ContextVar
from typing import Any

from .core.types import Usage
from .utils import estimate_tokens

logger = logging.getLogger(__name__)

trace_id_var: ContextVar[str] = ContextVar("trace_id", default="")
run_id_var: ContextVar[str] = ContextVar("run_id", default="")
session_id_var: ContextVar[str] = ContextVar("session_id", default="")
user_id_var: ContextVar[str] = ContextVar("user_id", default="")
agent_var: ContextVar[str] = ContextVar("agent", default="")

_VARS = {
    "trace_id": trace_id_var,
    "run_id": run_id_var,
    "session_id": session_id_var,
    "user_id": user_id_var,
    "agent": agent_var,
}


# 当前 run 的预算（全库核对七 中-9）：循环外的辅助模型调用——滚动摘要、记忆抽取、LLM 重排——
# 都直接 llm.chat，原先不经 LoopBudget.add：Token/成本不进 run.usage，max_cost_per_run 对它们
# 不生效（实测摘要 51k tokens/$5.13 vs 预算 $0.5 → run completed，记账 $0.032）。runner 把每个
# run 的预算绑进上下文，各调用点经 charge_run_budget 计入同一预算；无绑定时为 no-op。
budget_var: ContextVar[Any | None] = ContextVar("run_budget", default=None)


@contextlib.contextmanager
def bind_budget(budget: Any) -> Iterator[None]:
    """把 run 预算绑进上下文（run 任务及其创建的子任务继承）。"""
    token = budget_var.set(budget)
    try:
        yield
    finally:
        budget_var.reset(token)


def charge_run_budget(response: Any, llm: Any, *, what: str, prompt_text: str = "") -> Usage | None:
    """把一次循环外的模型调用计入当前 run 预算；返回计入的用量（无绑定/无法计量时 None）。

    用量优先取 provider 回报的 ``response.usage``；缺失时按文本估算并用 ``llm.cost`` 计价
    （与 call_model 的降级口径一致）。计入后立即 ``budget.check()``：辅助调用把预算打穿同样
    立即以 LLMBudgetExceededError 停下，不再让下一次主调用继续花钱。
    """
    budget = budget_var.get()
    if budget is None:
        return None
    usage = getattr(response, "usage", None)
    if not isinstance(usage, Usage) or usage.is_empty():
        content = getattr(response, "content", "") or ""
        usage = Usage(input_tokens=estimate_tokens(prompt_text), output_tokens=estimate_tokens(content))
        cost = getattr(llm, "cost", None)
        if callable(cost):
            with contextlib.suppress(Exception):
                usage.cost = float(cost(usage))
        if usage.is_empty():
            return None
    budget.add(usage)
    logger.debug("run budget charged by %s", what)
    budget.check()
    return usage


def snapshot() -> dict[str, str]:
    """Return the currently bound identifiers (empty values are dropped)."""
    return {name: var.get() for name, var in _VARS.items() if var.get()}


@contextlib.contextmanager
def bind(**values: str | None) -> Iterator[None]:
    """Bind context identifiers for the duration of the block.

    Values are stored in contextvars, so they are inherited by ``asyncio`` tasks
    created inside the block and picked up by structured log records and spans.
    ``None`` values are ignored, which makes it convenient to re-bind partially.
    """
    tokens = []
    for name, value in values.items():
        var = _VARS.get(name)
        if var is None or not value:
            continue
        tokens.append((var, var.set(value)))
    try:
        yield
    finally:
        for var, token in reversed(tokens):
            var.reset(token)
