"""Small helpers used across the codebase: ids, token estimation, JSON repair."""

from __future__ import annotations

import asyncio
import json
import logging
import math
import re
import threading
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any, TypeVar

T = TypeVar("T")

logger = logging.getLogger(__name__)

# Hiragana, Katakana, CJK radicals/unified ideographs, fullwidth forms.
_CJK_RE = re.compile(r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]")
_WORD_RE = re.compile(r"[A-Za-z0-9_]+")
_TRAILING_COMMA_RE = re.compile(r",\s*([}\]])")
_STRING_RE = re.compile(r'"(?:[^"\\]|\\.)*"', re.DOTALL)
_CONTROL_RE = re.compile(r"[\x00-\x1f]")
JSON_OPENERS = ("{", "[")
_UNSET = object()  # extract_json 的哨兵：首个可解析值本身可能是 None/False


def new_id(prefix: str = "") -> str:
    core = uuid.uuid4().hex
    return f"{prefix}_{core}" if prefix else core


def now() -> float:
    return time.time()


_TIKTOKEN_ENCODING: Any = None
_TIKTOKEN_TRIED = False
_TIKTOKEN_LOCK = threading.Lock()


def _get_tiktoken_encoding() -> Any:
    """惰性加载 o200k_base（真实 BPE 计数）；失败则永久回退启发式。

    加载在后台线程进行（审计 P2：编码文件缺失时 tiktoken 走 requests 同步
    下载且无超时，在事件循环上首次调用可能冻结整个服务）。完成前返回 None
    → 调用方走启发式，loaded 后自动切精确计数。
    """
    global _TIKTOKEN_ENCODING, _TIKTOKEN_TRIED
    with _TIKTOKEN_LOCK:
        if not _TIKTOKEN_TRIED:
            _TIKTOKEN_TRIED = True

            def _load() -> None:
                global _TIKTOKEN_ENCODING
                try:
                    import tiktoken

                    _TIKTOKEN_ENCODING = tiktoken.get_encoding("o200k_base")
                    logger.debug("tiktoken o200k_base loaded — precise token counting enabled")
                except Exception:  # noqa: BLE001 - 离线/未安装时回退
                    logger.debug("tiktoken unavailable — falling back to heuristic token estimation")

            threading.Thread(target=_load, name="tiktoken-load", daemon=True).start()
    return _TIKTOKEN_ENCODING


def _heuristic_tokens(text: str) -> int:
    cjk = len(_CJK_RE.findall(text))
    words = _WORD_RE.findall(text)
    letters = sum(len(word) for word in words)
    rest = len(text) - cjk - letters
    return max(1, cjk + math.ceil(len(words) * 1.3) + math.ceil(rest / 4))


def estimate_tokens(text: str) -> int:
    """Token count for budget gating.

    首选 tiktoken o200k_base（真实 BPE，覆盖中英；tiktoken 未安装或编码
    文件不可下载时自动回退启发式——后者偏高约 25-45%，偏保守方向，用于
    上下文裁剪安全）。
    """
    if not text:
        return 0
    encoding = _get_tiktoken_encoding()
    if encoding is not None:
        return len(encoding.encode(text, disallowed_special=()))
    return _heuristic_tokens(text)


def truncate_text(text: str, max_chars: int, head_ratio: float = 0.6) -> str:
    """Clip ``text`` to ``max_chars`` keeping both the head and the tail."""
    if max_chars <= 0 or len(text) <= max_chars:
        return text
    head = max(1, int(max_chars * head_ratio))
    tail = max(0, max_chars - head)
    omitted = len(text) - head - tail
    return f"{text[:head]}\n...[truncated {omitted} chars]...\n{text[len(text) - tail :] if tail else ''}"


def truncate_by_tokens(text: str, max_tokens: int) -> str:
    """Clip ``text`` so its estimated token count stays below ``max_tokens``."""
    if estimate_tokens(text) <= max_tokens:
        return text
    # ~3.5 chars per token on average; a second pass tightens the estimate.
    approx_chars = max(1, int(max_tokens * 3.5))
    if estimate_tokens(text[:approx_chars]) > max_tokens:
        while approx_chars > 1 and estimate_tokens(text[:approx_chars]) > max_tokens:
            approx_chars = int(approx_chars * 0.9)
    return truncate_text(text, approx_chars)


def _scan_balanced(text: str, start: int) -> str | None:
    opener = text[start]
    closer = "}" if opener == "{" else "]"
    depth = 0
    in_string = False
    escaped = False
    for i in range(start, len(text)):
        ch = text[i]
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
            continue
        if ch == '"':
            in_string = True
        elif ch == opener:
            depth += 1
        elif ch == closer:
            depth -= 1
            if depth == 0:
                return text[start : i + 1]
    return None  # unbalanced: the model output was probably cut off


def _repair_json(candidate: str) -> str:
    """Apply the fixes that cover most malformed LLM JSON: trailing commas,
    unescaped control characters inside strings, Python/JS literals."""
    fixed = _TRAILING_COMMA_RE.sub(r"\1", candidate)

    def _escape_controls(match: re.Match[str]) -> str:
        body = _CONTROL_RE.sub(lambda m: json.dumps(m.group())[1:-1], match.group()[1:-1])
        return f'"{body}"'

    fixed = _STRING_RE.sub(_escape_controls, fixed)
    outside = _STRING_RE.split(fixed)
    strings = _STRING_RE.findall(fixed)
    revived: list[str] = []
    for i, chunk in enumerate(outside):
        chunk = re.sub(r"\bTrue\b", "true", chunk)
        chunk = re.sub(r"\bFalse\b", "false", chunk)
        chunk = re.sub(r"\bNone\b|\bNaN\b|Infinity", "null", chunk)
        revived.append(chunk)
        if i < len(strings):
            revived.append(strings[i])
    return "".join(revived)


def extract_json(text: str) -> Any | None:
    """Extract the first parseable JSON value from ``text``.

    Handles raw JSON, fenced ```json blocks and JSON surrounded by prose, and
    falls back to light repair before giving up. 多候选时 **dict 优先**（全库核对六
    低项）：弱模型输出以编号列表开头（"[1] see {…}"）时，原先取首个可解析值返回
    list，真正的 JSON 对象被丢掉——调用方（计划/决策解析）要的是 dict。
    """
    if not text:
        return None
    stripped = text.strip()
    try:
        return json.loads(stripped)
    except json.JSONDecodeError:
        pass
    first_value: Any = _UNSET
    pos = 0
    while True:
        starts = [stripped.find(op, pos) for op in JSON_OPENERS]
        starts = [s for s in starts if s >= 0]
        if not starts:
            return None if first_value is _UNSET else first_value
        start = min(starts)
        candidate = _scan_balanced(stripped, start)
        if candidate is None:
            pos = start + 1
            continue
        for attempt in (candidate, _repair_json(candidate)):
            try:
                value = json.loads(attempt)
            except json.JSONDecodeError:
                continue
            if isinstance(value, dict):
                return value
            if first_value is _UNSET:
                first_value = value
            break
        pos = start + 1


def _reject_json_constant(name: str) -> Any:
    """strict JSON 的 NaN/Infinity/-Infinity 拒绝（全库核对六 低项）：非严格
    json.loads 会把 NaN 解析成 float('nan')，金额类守卫 `x <= 0 or x > 上限`
    对 NaN 恒为 False 而放行（实测 process_refund 退款 nan 元成功）。"""
    raise ValueError(f"non-finite JSON constant: {name}")


def _all_finite(value: Any) -> bool:
    if isinstance(value, float):
        return math.isfinite(value)
    if isinstance(value, dict):
        return all(_all_finite(item) for item in value.values())
    if isinstance(value, list):
        return all(_all_finite(item) for item in value)
    return True


def parse_tool_arguments(raw: str | dict | None) -> dict[str, Any] | None:
    """Best-effort parse of tool-call arguments into a dict (``None`` on failure)."""
    if raw is None or raw == "":
        return {}
    if isinstance(raw, dict):
        return raw if _all_finite(raw) else None
    try:
        value = json.loads(raw, parse_constant=_reject_json_constant)
    except (json.JSONDecodeError, TypeError, ValueError):
        value = extract_json(raw) if isinstance(raw, str) else None
    # extract_json 的修复路径仍是宽松解析——二次把关非有限数
    if isinstance(value, dict) and not _all_finite(value):
        return None
    return value if isinstance(value, dict) else None


def json_dumps(obj: Any, *, indent: int | None = None) -> str:
    return json.dumps(obj, ensure_ascii=False, indent=indent, default=str)


def safe_json_loads(raw: str | None) -> dict[str, Any]:
    """Parse a JSON object, returning ``{}`` instead of raising."""
    if not raw:
        return {}
    try:
        value = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return {}
    return value if isinstance(value, dict) else {}


async def run_sync(fn: Callable[..., T], *args: Any, **kwargs: Any) -> T:
    """Run a blocking function off the event loop while preserving contextvars."""
    return await asyncio.to_thread(fn, *args, **kwargs)


def clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


# 随包分发的运行时资产（wheel 经 hatch force-include 落在 myagent/assets/，
# 见 pyproject [tool.hatch.build.targets.wheel.force-include]）
_BUNDLED_ASSETS_DIR = Path(__file__).resolve().parent / "assets"


def resolve_asset(relative: str | Path) -> Path:
    """运行时资产（prompts/agents.yaml、评测数据集）的解析：CWD 相对优先 → 包内副本兜底。

    仓库/可编辑安装走 CWD 相对路径（用户可改、热加载可写，行为不变）；wheel 安装
    没有 CWD 资产目录，落到包内只读副本。绝对路径不参与包内兜底（pathlib 拼接会
    丢弃前缀，语义上也无从兜底）；两者都缺失时返回原路径——让上层按惯有方式报错
    （"file not found: <path>"），而不是在这里吞掉问题。
    """
    local = Path(relative)
    if local.exists() or local.is_absolute():
        return local
    packaged = _BUNDLED_ASSETS_DIR / local
    if packaged.exists():
        return packaged
    return local
