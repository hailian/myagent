"""Request-scoped context shared by logging, tracing and persistence."""

from __future__ import annotations

import contextlib
from collections.abc import Iterator
from contextvars import ContextVar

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
