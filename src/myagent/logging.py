"""Structured (JSON) logging with correlation ids from :mod:`myagent.context`."""

from __future__ import annotations

import json
import logging
import sys
from typing import Any

from . import context

_RESERVED = {
    "name",
    "msg",
    "args",
    "levelname",
    "levelno",
    "pathname",
    "filename",
    "module",
    "exc_info",
    "exc_text",
    "stack_info",
    "lineno",
    "funcName",
    "created",
    "msecs",
    "relativeCreated",
    "thread",
    "threadName",
    "processName",
    "process",
    "taskName",
    "message",
    "asctime",
}
_CONTEXT_KEYS = ("trace_id", "run_id", "session_id", "user_id", "agent")


class ContextFilter(logging.Filter):
    """Copy the bound correlation ids onto every record."""

    def filter(self, record: logging.LogRecord) -> bool:
        snapshot = context.snapshot()
        for key in _CONTEXT_KEYS:
            setattr(record, key, snapshot.get(key, ""))
        return True


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "ts": self.formatTime(record, datefmt="%Y-%m-%dT%H:%M:%S") + f".{int(record.msecs):03d}",
            "level": record.levelname.lower(),
            "logger": record.name,
            "msg": record.getMessage(),
        }
        for key in _CONTEXT_KEYS:
            value = getattr(record, key, "")
            if value:
                payload[key] = value
        for key, value in record.__dict__.items():
            if key in _RESERVED or key.startswith("_") or isinstance(value, logging.LogRecord):
                continue
            if isinstance(value, (str, int, float, bool)) or value is None:
                payload[key] = value
            else:
                try:
                    payload[key] = json.dumps(value, ensure_ascii=False, default=str)
                except (TypeError, ValueError):
                    payload[key] = str(value)
        if record.exc_info:
            payload["exc"] = self.formatException(record.exc_info)
        return json.dumps(payload, ensure_ascii=False, default=str)


class TextFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        base = super().format(record)
        ids = " ".join(f"{k}={getattr(record, k, '')}" for k in _CONTEXT_KEYS if getattr(record, k, ""))
        return f"{base}  [{ids}]" if ids else base


_configured = False


def setup_logging(level: str = "INFO", fmt: str = "auto") -> None:
    """Configure the root logger once. ``fmt`` is ``json``, ``text`` or ``auto``
    (JSON when stdout is not a TTY, text otherwise)."""
    global _configured
    if _configured:
        logging.getLogger().setLevel(level.upper())
        return
    if fmt == "auto":
        fmt = "text" if sys.stdout.isatty() else "json"
    handler = logging.StreamHandler(sys.stdout)
    if fmt == "json":
        handler.setFormatter(JsonFormatter())
    else:
        handler.setFormatter(TextFormatter("%(asctime)s %(levelname)-7s %(name)s: %(message)s", datefmt="%H:%M:%S"))
    handler.addFilter(ContextFilter())
    root = logging.getLogger()
    root.handlers.clear()
    root.addHandler(handler)
    root.setLevel(level.upper())
    # Third-party loggers are noisy at INFO and we already trace LLM/tool calls.
    for noisy in ("httpx", "httpcore", "openai", "mcp", "asyncio"):
        logging.getLogger(noisy).setLevel(max(logging.getLogger(noisy).level, logging.WARNING))
    _configured = True


def get_logger(name: str) -> logging.Logger:
    return logging.getLogger(name)
