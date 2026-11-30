"""Deterministic models: a scripted one for tests and an offline demo model.

Neither touches the network. ``ScriptedLLM`` replays canned turns (assertions in
tests inspect what was sent to the "model"), ``DemoLLM`` is a small rule engine
that drives real tool calls so the whole pipeline can be exercised without an
API key (``myagent demo``, ``make run`` with no ``.env``).
"""

from __future__ import annotations

import asyncio
import itertools
import re
from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel, Field, field_validator

from ...errors import LLMError
from ...utils import estimate_tokens, truncate_text
from ..types import Message, Role, Usage
from .base import BaseLLM, ChatParams, LLMChunk, ToolCallDelta, messages_to_openai


class ScriptedToolCall(BaseModel):
    name: str
    arguments: dict[str, Any] = Field(default_factory=dict)


class ScriptedTurn(BaseModel):
    content: str | None = None
    reasoning: str | None = None
    tool_calls: list[ScriptedToolCall] = Field(default_factory=list)
    chunk_size: int = 4
    finish_reason: str | None = None
    error: str | None = None  # raise a retryable LLMError instead of answering
    delay: float = 0.0
    usage: Usage | None = None

    @field_validator("tool_calls", mode="before")
    @classmethod
    def _accept_shorthand(cls, value: Any) -> Any:
        if not value:
            return []
        normalized = []
        for item in value:
            if isinstance(item, tuple):
                normalized.append({"name": item[0], "arguments": item[1] if len(item) > 1 else {}})
            else:
                normalized.append(item)
        return normalized


def turn(
    content: str | None = None,
    *,
    tool_calls: Iterable[ScriptedToolCall | dict | tuple] = (),
    **kwargs: Any,
) -> ScriptedTurn:
    return ScriptedTurn(content=content, tool_calls=list(tool_calls), **kwargs)


def _first_group(match: re.Match[str] | None, default: str) -> str:
    if match is None:
        return default
    for group in match.groups():
        if group:
            return group
    return default


def _chunked(text: str, size: int) -> Iterator[str]:
    size = max(1, size)
    for i in range(0, len(text), size):
        yield text[i : i + size]


class ScriptedLLM(BaseLLM):
    """Replays ``script`` turn by turn and records every request it receives."""

    kind = "scripted"

    def __init__(
        self,
        script: Sequence[ScriptedTurn | dict | str],
        *,
        model: str = "scripted",
        on_exhausted: str = "error",  # "error" surfaces test bugs; "repeat" reuses the last turn
        call_no_offset: int = 0,
        **kwargs: Any,
    ) -> None:
        super().__init__(model=model, **kwargs)
        self.turns = [
            ScriptedTurn(content=item) if isinstance(item, str) else ScriptedTurn.model_validate(item) for item in script
        ]
        self.on_exhausted = on_exhausted
        # tool_call id 偏移：DemoLLM 每个请求新建实例、游标都从 0 起——同一会话里
        # 多步工具调用的 id 全是 call_0_0，前端按 call_id 配对工具卡/审计关联全部错乱
        # （全库核对一 中-16）。实例级递增偏移保证跨请求唯一。
        self.call_no_offset = call_no_offset
        self.calls: list[list[dict[str, Any]]] = []
        self.request_params: list[dict[str, Any]] = []
        self._cursor = 0

    @property
    def exhausted(self) -> bool:
        return self._cursor >= len(self.turns)

    async def stream(self, messages: list[Message], params: ChatParams | None = None) -> Any:
        self.calls.append(messages_to_openai(messages))
        self.request_params.append(params.model_dump(exclude_none=True) if params else {})
        if self._cursor >= len(self.turns):
            if self.on_exhausted != "repeat" or not self.turns:
                raise LLMError(
                    f"scripted model '{self.model}' exhausted after {self._cursor} turns; "
                    "the agent loop asked for more completions than the script provides",
                    retryable=False,
                )
            item = self.turns[-1]
        else:
            item = self.turns[self._cursor]
        call_no = self.call_no_offset + self._cursor
        self._cursor += 1
        if item.error:
            raise LLMError(item.error, retryable=True)
        if item.delay:
            await asyncio.sleep(item.delay)

        for piece in _chunked(item.content or "", item.chunk_size):
            yield LLMChunk(delta_content=piece)
        for index, call in enumerate(item.tool_calls):
            yield LLMChunk(tool_calls=[ToolCallDelta(index=index, id=f"call_{call_no}_{index}", name=call.name)])
            arguments = call.arguments if isinstance(call.arguments, str) else _dumps(call.arguments)
            for piece in _chunked(arguments, 12):
                yield LLMChunk(tool_calls=[ToolCallDelta(index=index, arguments=piece)])
        usage = item.usage or Usage(
            input_tokens=sum(estimate_tokens(str(m.get("content") or "")) + 6 for m in self.calls[-1]),
            output_tokens=estimate_tokens(item.content or "")
            + sum(estimate_tokens(_dumps(c.arguments)) + 8 for c in item.tool_calls),
        )
        usage.cost = self.cost(usage)
        yield LLMChunk(
            delta_reasoning=item.reasoning or "",
            finish_reason=item.finish_reason or ("tool_calls" if item.tool_calls else "stop"),
            usage=usage,
            model=self.model,
        )


def _dumps(value: Any) -> str:
    import json

    return json.dumps(value, ensure_ascii=False, default=str)


# ───────────────────────────── offline demo model ─────────────────────────────
@dataclass
class _Intent:
    """A keyword rule mapping a user request to one tool call."""

    tools: tuple[str, ...]  # first name that exists in the registry is used
    pattern: re.Pattern[str]
    args: Callable[[re.Match[str], str], dict[str, Any]]
    label: str


def _email_or_default(text: str, default: str) -> str:
    found = re.search(r"[\w.+-]+@[\w-]+\.[\w.]+", text)
    return found.group() if found else default


def _search_first(pattern: str, text: str, default: str) -> str:
    found = re.search(pattern, text)
    return _first_group(found, default) if found else default


_ORDER_ID = r"([A-Za-z]*\d{6,})"
_INTENTS: list[_Intent] = [
    _Intent(
        ("calculator", "calculate", "math"),
        re.compile(r"(-?\d+(?:\.\d+)?\s*[\+\-\*/×÷]\s*-?\d+(?:\.\d+)?(?:\s*[\+\-\*/×÷]\s*-?\d+(?:\.\d+)?)*)"),
        lambda m, _: {"expression": m.group(1).replace("×", "*").replace("÷", "/")},
        "算术计算",
    ),
    _Intent(
        ("get_order", "lookup_order", "query_order", "order_lookup"),
        re.compile(rf"(?:订单|order)[^\dA-Za-z]{{0,8}}{_ORDER_ID}|{_ORDER_ID}(?![\d])"),
        lambda m, _: {"order_id": _first_group(m, "").upper()},
        "订单查询",
    ),
    _Intent(
        ("refund", "process_refund", "create_refund"),
        re.compile(r"退款|refund", re.I),
        lambda m, text: {
            "order_id": _search_first(_ORDER_ID, text, "ORD-1001").upper(),
            "amount": float(_search_first(r"(\d+(?:\.\d+)?)\s*(?:元|块|¥|\$|yuan)", text, "99")),
            # 演示模型无法真正核对商品：从原文提取商品词作为 confirmed_item
            # （通俗叫法与订单商品是包含关系即可通过工具的商品一致性校验）。
            # 提取不到时不传——工具按缺参拒绝，演示如实呈现失败而非伪造成功。
            **(
                {"confirmed_item": found.group()}
                if (found := re.search(r"无线降噪耳机|机械键盘|数据线|智能手机|保温杯|办公椅|耳机|键盘|手机", text))
                else {}
            ),
        },
        "退款",
    ),
    _Intent(
        ("create_ticket", "create_support_ticket", "ticket_create"),
        re.compile(r"工单|投诉|反馈|转人工|ticket", re.I),
        lambda m, text: {
            "subject": truncate_text(text.strip().split("\n")[0], 40),
            "description": text.strip()[:500],
            "priority": "high" if re.search(r"紧急|urgent|马上|立即", text, re.I) else "normal",
        },
        "创建工单",
    ),
    _Intent(
        ("send_email", "email", "send_mail"),
        re.compile(r"邮件|email|e-mail", re.I),
        lambda m, text: {
            "to": _email_or_default(text, "customer@example.com"),
            "subject": truncate_text(text.strip().split("\n")[0], 40),
            "body": text.strip()[:800],
        },
        "发送邮件",
    ),
    _Intent(
        ("create_calendar_event", "create_event", "schedule_meeting", "calendar_create"),
        re.compile(r"日程|会议安排|提醒我|安排会议|calendar|schedule", re.I),
        lambda m, text: {"title": truncate_text(text.strip().split("\n")[0], 40), "duration_minutes": 30},
        "日程安排",
    ),
    _Intent(
        ("sql_query", "run_sql", "query_database"),
        re.compile(r"数据库|SQL|统计|销量|销售额|销售排行", re.I),
        lambda m, text: {
            "sql": "SELECT p.name, SUM(oi.quantity) AS total_qty, ROUND(SUM(oi.quantity * oi.unit_price), 2) AS revenue "
            "FROM order_items oi JOIN products p ON p.id = oi.product_id GROUP BY p.name ORDER BY total_qty DESC LIMIT 5"
            if re.search(r"销量|销售|排行", text)
            else "SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name"
        },
        "数据库查询",
    ),
    _Intent(
        ("python_execute", "run_python", "python", "code_interpreter"),
        re.compile(r"画.*(图|chart)|图表|可视化|\bplot\b|\bchart\b", re.I),
        lambda m, _: {
            "code": "import pandas as pd, glob\n"
            "files = glob.glob('*.csv')\n"
            "print('found', files)\n"
            "if files:\n"
            "    df = pd.read_csv(files[0])\n"
            "    print(df.head().to_string())\n"
            "    print(df.describe().to_string())"
        },
        "数据分析",
    ),
    _Intent(
        ("web_search", "search", "search_web", "internet_search"),
        re.compile(r"搜索|搜一下|最新|新闻|search", re.I),
        lambda m, text: {"query": re.sub(r"请|帮我|搜索|搜一下|查一下|一下|关于", "", text).strip()[:120] or text[:120]},
        "联网搜索",
    ),
    _Intent(
        ("knowledge_search", "search_knowledge", "kb_search", "retrieve", "rag_search", "search_documents"),
        re.compile(
            r"怎么|如何|为什么|是什么|什么|能否|可不可以|可以吗|是否|政策|流程|规则|退货|退款|保修|质保|运费|多久|FAQ",
            re.I,
        ),
        lambda m, text: {"query": text.strip()[:300]},
        "知识库检索",
    ),
]


class DemoLLM(BaseLLM):
    """Rule-based stand-in for a real model when no API key is configured.

    It maps the latest user message to a queue of intents, issues the matching
    tool calls one at a time (recording progress in the conversation itself) and
    finally summarizes the tool outputs.
    """

    kind = "demo"

    def __init__(self, *, model: str = "demo-rules", delay: float = 0.0, **kwargs: Any) -> None:
        super().__init__(model=model, **kwargs)
        self.delay = delay
        self.calls: list[list[dict[str, Any]]] = []
        self.request_params: list[dict[str, Any]] = []
        # 每个请求新建内部 ScriptedLLM（游标恒从 0 起）——用实例级递增偏移保证
        # 跨请求/跨步骤的 tool_call id 唯一（全库核对一 中-16）
        self._call_seq = itertools.count(1)

    @staticmethod
    def _plan_intents(text: str, available: set[str]) -> list[tuple[str, re.Match[str], dict[str, Any], str]]:
        plan = []
        for intent in _INTENTS:
            tool = next((name for name in intent.tools if name in available), None)
            if tool is None:
                continue
            match = intent.pattern.search(text)
            if match:
                plan.append((tool, match, intent.args(match, text), intent.label))
        return plan

    def decide(self, messages: list[Message], tool_names: Iterable[str]) -> ScriptedTurn | None:
        """Public so tests (and the curious) can inspect what the demo model would do."""
        last_user = max((i for i, m in enumerate(messages) if m.role is Role.USER), default=-1)
        if last_user < 0:
            return None
        text = messages[last_user].content
        system_text = "\n".join(m.content for m in messages if m.role is Role.SYSTEM)
        if not list(tool_names):
            # Supervisor / planner contexts (no tools offered): routing, planning,
            # finalize, or integrate.
            import json as _json

            if '"steps"' in system_text:
                # plan_execute 规划调用（system 带 PLAN_PROMPT 的 steps JSON 模板）。
                # 原先落到 echo 兜底，_parse_plan 从修正提示词里捞出 {"title": "…"}
                # 占位模板——离线计划全是"…"、零工具调用、综合报"专家结果为空"
                # （全库核对三 低-15）。演示模型给出可执行的单步计划：目标即步骤，
                # 步骤执行阶段按下方意图规则真实调工具。
                goal = next((m.content for m in messages if m.role is Role.USER), text).strip()
                return turn(
                    content=_json.dumps(
                        {"steps": [{"id": 1, "title": truncate_text(goal, 60), "detail": goal}]},
                        ensure_ascii=False,
                    ),
                    reasoning="（离线演示模型）输出单步计划，步骤执行按意图规则调用工具",
                )
            if "已收到的报告" in text:
                # Decision round: 先按关键词并行派发全部相关专家；有报告即收尾。
                if re.search(r"\[\w+ 的报告\]", text):
                    return turn(content=_json.dumps({"final": True}, ensure_ascii=False))
                targets = []
                if re.search(r"政策|允不允许|流程|规则|保修|运费", text):
                    targets.append(("kb_qa", "查询相关政策条款"))
                if re.search(r"订单|物流|退款|发货", text):
                    targets.append(("customer_service", "查询订单状态"))
                if re.search(r"统计|分析|销量|报表", text):
                    targets.append(("data_analyst", "数据分析"))
                if not targets:
                    return turn(content=_json.dumps({"final": True}, ensure_ascii=False))
                if len(targets) == 1:
                    name, instruction = targets[0]
                    return turn(content=_json.dumps({"agent": name, "instruction": instruction}, ensure_ascii=False))
                fanout = [{"agent": name, "instruction": instruction} for name, instruction in targets]
                return turn(content=_json.dumps({"fanout": fanout}, ensure_ascii=False))
            if "最终回答" in text or "专家结果" in text:
                # Integration round: synthesize the report blocks directly.
                whole = "\n".join(m.content for m in messages)
                blocks = re.findall(r"【(\w+)】([^【]+)", whole)
                if blocks:
                    lines = [(agent, max(block.strip().splitlines(), key=len)) for agent, block in blocks if block.strip()]
                    body = "\n".join(f"[{agent}] {line}" for agent, line in lines)
                    return turn(content="综合专家结果：\n" + body[:800])
                tool_msgs = [m for m in messages if m.role is Role.TOOL]
                if tool_msgs:
                    # plan_execute 综合：摘要来自历史里的真实工具结果（原先无论
                    # 是否执行过工具都报"专家结果为空"）。
                    lines = ["已完成你的请求，结果如下：", ""]
                    for message in tool_msgs:
                        status = "失败" if "error" in message.content[:40].lower() else "成功"
                        lines.append(f"• {message.name or 'tool'}（{status}）：{truncate_text(message.content.strip(), 300)}")
                    return turn(content="\n".join(lines), reasoning="（离线演示模型）汇总步骤结果并作答")
                return turn(content="专家结果为空，无法汇总，请换个问法或转人工。")
        done = {call.name for message in messages[last_user + 1 :] for call in message.tool_calls}
        results = [m for m in messages[last_user + 1 :] if m.role is Role.TOOL]
        for tool, _match, args, label in self._plan_intents(text, set(tool_names)):
            if tool in done:
                continue
            return turn(
                tool_calls=[(tool, args)],
                reasoning=f"（离线演示模型）识别到意图「{label}」→ 调用 {tool}",
            )
        if results:
            lines = ["已完成你的请求，结果如下：", ""]
            for message in results:
                status = "失败" if "error" in message.content[:40].lower() else "成功"
                lines.append(f"• {message.name or 'tool'}（{status}）：{truncate_text(message.content.strip(), 300)}")
            return turn(content="\n".join(lines), reasoning="（离线演示模型）汇总工具结果并作答")
        return turn(
            content=(
                "（离线演示模型，未调用真实 LLM）我收到了你的消息：“"
                f"{truncate_text(text.strip(), 120)}”。\n\n"
                "配置 MYAGENT_LLM__API_KEY 后会由真实模型回答。离线状态下可以试试：\n"
                "- 帮我算 12*8+5\n- 查一下订单 ORD20240001\n- 退货政策是什么？\n- 帮我提交一个工单：物流太慢\n"
                "- 帮我把订单 ORD20240001 退款 99 元（会触发人工审批）"
            ),
            reasoning="（离线演示模型）未识别到工具意图，直接回复",
        )

    async def stream(self, messages: list[Message], params: ChatParams | None = None):  # type: ignore[override]
        self.calls.append(messages_to_openai(messages))
        self.request_params.append(params.model_dump(exclude_none=True) if params else {})
        tool_names = [
            function["name"] for tool in (params.tools if params else None) or [] if (function := tool.get("function") or {})
        ]
        decision = self.decide(messages, tool_names)
        if decision is None:
            decision = turn(content="你好！有什么可以帮你？")
        scripted = ScriptedLLM([decision], model=self.model, pricing=self.pricing, call_no_offset=next(self._call_seq))
        if self.delay:
            await asyncio.sleep(self.delay)
        async for chunk in scripted.stream(messages, params):
            chunk.model = self.model
            yield chunk
