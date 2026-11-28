"""Redaction helpers used by audit logging and traces.

Secrets are masked by key name, PII by pattern. The goal is to keep logs
useful for debugging while never persisting credentials or personal data.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

_SECRET_KEY_RE = re.compile(r"(pass(word|wd)?|secret|token|api[_-]?key|authorization|cookie|credential|private[_-]?key)", re.I)
_FULL_MASK = "***"

_PII_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    # mainland China ID card (18 digits, last may be X) — before the shorter numeric rules
    (re.compile(r"(?<![\dX])(\d{6})(\d{8})(\d{3}[\dX])(?![\dX])"), r"\1********\3"),
    # mainland China mobile phone
    (re.compile(r"(?<!\d)(1[3-9]\d)(\d{4})(\d{4})(?!\d)"), r"\1****\3"),
    # email local part
    (re.compile(r"([A-Za-z0-9._%+-])[A-Za-z0-9._%+-]*(@[A-Za-z0-9.-]+\.[A-Za-z]{2,})"), r"\1***\2"),
    # bank-card numbers: 16-19 digits in groups (plain timestamps/ids are left alone)
    (re.compile(r"(?<!\d)(?:\d{4}[ -]?){3}\d{1,3}(?!\d)"), "***-****-****-****"),
]


def redact_text(text: str, *, mask_pii: bool = True) -> str:
    if not text:
        return text
    if mask_pii:
        for pattern, replacement in _PII_PATTERNS:
            text = pattern.sub(replacement, text)
    return text


def redact_mapping(data: Any, *, max_length: int = 2000, _depth: int = 0) -> Any:
    """Return a copy of ``data`` with secret-looking keys masked and long strings clipped."""
    if _depth > 8:
        return "…"
    if isinstance(data, Mapping):
        out: dict[str, Any] = {}
        for key, value in data.items():
            if isinstance(key, str) and _SECRET_KEY_RE.search(key) and isinstance(value, (str, bytes, int)):
                out[key] = _FULL_MASK
            else:
                out[key] = redact_mapping(value, max_length=max_length, _depth=_depth + 1)
        return out
    if isinstance(data, (list, tuple)):
        return [redact_mapping(item, max_length=max_length, _depth=_depth + 1) for item in data]
    if isinstance(data, str):
        if data.startswith(("sk-", "Bearer ")):
            return _FULL_MASK
        return data if len(data) <= max_length else data[:max_length] + f"…[+{len(data) - max_length} chars]"
    if isinstance(data, (int, float, bool)) or data is None:
        return data
    return redact_mapping(str(data), max_length=max_length)


def looks_secret(value: str) -> bool:
    if value.startswith(("sk-", "sk-ant-", "Bearer ")):
        return True
    return len(value) >= 32 and bool(re.fullmatch(r"[A-Za-z0-9_\-]{32,}", value))
