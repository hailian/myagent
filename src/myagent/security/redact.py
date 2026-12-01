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

_BANK_CARD_RE = re.compile(r"(?<!\d)\d(?:[ -]?\d){12,18}(?!\d)")
_BANK_CARD_MASK = "***-****-****-****"

_PII_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    # mainland China ID card (18 digits, last may be X) — before the shorter numeric rules
    (re.compile(r"(?<![\dX])(\d{6})(\d{8})(\d{3}[\dX])(?![\dX])"), r"\1********\3"),
    # mainland China mobile phone（全库核对五 低-3）：+86 / 0086 / 86 国家码前缀
    # （可带空格/连字符）原先不匹配——"(?<!\d)" 使 "+86138…" 整串漏网（实测 8/8
    # 样本明文落库，个别还碰巧过 Luhn 被错当卡号遮蔽）；分组分隔符同样容忍
    # （"+86 138 1234 5678" 原先落到卡号正则被整段遮蔽）。
    (re.compile(r"(?<!\d)((?:\+?86|0086)[ -]?)?(1[3-9]\d)(?:[ -]?(\d{4}))(?:[ -]?(\d{4}))(?!\d)"), r"\1\2****\4"),
    # email local part
    (re.compile(r"([A-Za-z0-9._%+-])[A-Za-z0-9._%+-]*(@[A-Za-z0-9.-]+\.[A-Za-z]{2,})"), r"\1***\2"),
]


def _luhn_ok(digits: str) -> bool:
    """Luhn 校验（ISO/IEC 7812-1）：真实卡号必过，时间戳/订单号几乎必败。"""
    total = 0
    parity = len(digits) % 2
    for index, char in enumerate(digits):
        digit = ord(char) - 48
        if index % 2 == parity:
            digit *= 2
            if digit > 9:
                digit -= 9
        total += digit
    return total % 10 == 0


def _redact_bank_cards(text: str) -> str:
    """银行卡号脱敏：13-19 位数字（允许空格/连字符分组）且通过 Luhn 校验才遮蔽。

    全库核对二 中-12：原固定正则只匹配 13-15 位——16/19 位真实卡号漏脱敏、13 位
    毫秒时间戳/单号反被误改写。Luhn 把两者同时纠准（纯数字串恰好通过 Luhn 的
    概率 ~1/10，且时间戳分布上几乎不出现）。
    """

    def _replace(match: re.Match[str]) -> str:
        candidate = match.group()
        digits = re.sub(r"[ -]", "", candidate)
        return _BANK_CARD_MASK if 13 <= len(digits) <= 19 and _luhn_ok(digits) else candidate

    return _BANK_CARD_RE.sub(_replace, text)


def redact_text(text: str, *, mask_pii: bool = True) -> str:
    if not text:
        return text
    if mask_pii:
        for pattern, replacement in _PII_PATTERNS:
            text = pattern.sub(replacement, text)
        text = _redact_bank_cards(text)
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
