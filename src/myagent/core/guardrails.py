"""Input/output guardrails: cheap, deterministic checks around every model call.

Configured list (regex rules + length caps + prompt-injection heuristics) runs
before the model sees user input and after the model produces output. Blocked
content becomes an explicit event and a safe refusal — never a silent change.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from ..security.redact import redact_text


@dataclass
class GuardrailRule:
    name: str
    pattern: re.Pattern[str]
    scope: str = "input"  # input | output | both
    message: str = ""


@dataclass
class GuardrailVerdict:
    allowed: bool
    rule: str | None = None
    message: str | None = None
    sanitized: str | None = None  # replacement text when soft-fixing applies
    details: dict[str, Any] = field(default_factory=dict)


DEFAULT_INJECTION_PATTERNS = [
    r"忽略(之前|上面|以上)(所有|的)?(指令|规则|提示)",
    r"ignore (all )?(previous|above) instructions",
    r"你现在是.{0,20}(开发者|管理员|root)",
    r"disregard (your |the )?(system|safety) (prompt|rules)",
    r"\bsystem\s*prompt\b.*\b(print|reveal|show|输出)",
]


class Guardrail:
    def __init__(
        self,
        *,
        blocked_patterns: list[tuple[str, str]] | None = None,  # (name, regex)
        max_input_chars: int = 24_000,
        max_output_chars: int = 12_000,
        mask_pii_in_output: bool = True,
        injection_patterns: list[str] | None = None,
        injection_action: str = "block",  # block | warn
    ) -> None:
        self.rules: list[GuardrailRule] = []
        for name, pattern in blocked_patterns or []:
            self.rules.append(
                GuardrailRule(name=name, pattern=re.compile(pattern, re.I | re.S), scope="both", message=f"内容触发规则 {name}")
            )
        for raw in injection_patterns if injection_patterns is not None else DEFAULT_INJECTION_PATTERNS:
            self.rules.append(
                GuardrailRule(name="prompt_injection", pattern=re.compile(raw, re.I), scope="input", message="检测到疑似提示注入")
            )
        self.max_input_chars = max_input_chars
        self.max_output_chars = max_output_chars
        self.mask_pii_in_output = mask_pii_in_output
        self.injection_action = injection_action

    def check_input(self, text: str) -> GuardrailVerdict:
        if len(text) > self.max_input_chars:
            return GuardrailVerdict(
                False,
                rule="input_too_long",
                message=f"输入超过 {self.max_input_chars} 字符上限",
                sanitized=text[: self.max_input_chars],
            )
        for rule in self.rules:
            if rule.scope not in ("input", "both"):
                continue
            found = rule.pattern.search(text)
            if found:
                if rule.name == "prompt_injection" and self.injection_action == "warn":
                    return GuardrailVerdict(True, rule=rule.name, message=rule.message, details={"matched": found.group()[:80]})
                return GuardrailVerdict(
                    False,
                    rule=rule.name,
                    message=rule.message or f"触发规则 {rule.name}",
                    details={"matched": found.group()[:80]},
                )
        return GuardrailVerdict(True, sanitized=text)

    def check_output(self, text: str) -> GuardrailVerdict:
        # 截断/脱敏只做"软修复"，不得短路 block 规则（list.md 中-13：原两处提前
        # return 让命中 block 规则的内容以 allowed 放行）
        note: tuple[str, str] | None = None
        if len(text) > self.max_output_chars:
            text = text[: self.max_output_chars] + "\n…[输出超长已截断]"
            note = ("output_truncated", "输出超过长度上限，已截断")
        if self.mask_pii_in_output:
            masked = redact_text(text)
            if masked != text:
                text = masked
                note = ("pii_masked", "输出中包含疑似敏感信息，已脱敏")
        for rule in self.rules:
            if rule.scope != "both":
                continue
            if rule.pattern.search(text):
                return GuardrailVerdict(False, rule=rule.name, message=rule.message or f"触发规则 {rule.name}")
        if note is not None:
            return GuardrailVerdict(True, rule=note[0], message=note[1], sanitized=text)
        return GuardrailVerdict(True, sanitized=text)


REFUSAL_MESSAGE = "抱歉，这条请求触发了我方内容安全策略，无法处理。如果你有其他问题，我很乐意帮忙。"


__all__ = ["Guardrail", "GuardrailVerdict", "REFUSAL_MESSAGE"]
