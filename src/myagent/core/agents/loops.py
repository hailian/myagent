"""Agent execution loops.

Three strategies share one plumbing layer (:class:`LoopServices`):

* **ReAct** — interleave reasoning and tool calls until the model answers;
* **Plan-and-Execute** — produce a JSON plan once, execute steps (each step is a
  bounded ReAct mini-loop), re-plan once on failure, then synthesize;
* **Supervisor** — classify the request, hand off to expert sub-agents, and
  integrate their reports (the handoff pattern for multi-agent work).

All loops stream `message.delta` events as tokens arrive, emit tool/plan/handoff
events, respect budgets (steps/cost/wall-clock/cancellation) and surface
`ApprovalRequired` for human-in-the-loop pauses.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from ...errors import ApprovalRequired, InvalidInputError, LLMBudgetExceededError, LLMParseError, RunCancelled
from ...utils import estimate_tokens, extract_json, truncate_text
from ..events import EventEmitter, EventType
from ..llm.base import BaseLLM, ChatParams
from ..llm.router import RouteHint
from ..provenance import EvidencePool
from ..types import Message, Role, ToolCall, Usage, tool_message, user_message
from .spec import PLAN_PROMPT, REPLAN_PROMPT, AgentSpec


def _msgs_to_json(messages: list[Message]) -> list[dict[str, Any]]:
    """子代理转写 JSON 化——scratchpad 随会话以 json.dumps 持久化，Message 需转 dict（全库核对二 高-5）。"""
    return [m.model_dump(mode="json") for m in messages]


def _msgs_from_json(items: list[dict[str, Any]] | None) -> list[Message]:
    """从持久化快照重建子代理转写。"""
    return [Message.model_validate(item) for item in (items or [])]


logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    from ..context_engineering import ContextBuilder
    from ..llm.router import ModelRouter

EventEmitterFactory = Callable[[str], EventEmitter]
CancelCheck = Callable[[], bool]


@dataclass
class LoopServices:
    router: ModelRouter
    registry: Any  # ToolRegistry
    context_builder: ContextBuilder
    memory: Any | None = None  # MemoryService
    knowledge: Any | None = None  # KnowledgeService
    settings: Any | None = None  # myagent Settings (budgets)
    container: Any | None = None  # AppServices handed to ToolContext.services
    metrics: Any | None = None
    guardrail: Any | None = None
    grounding: Any | None = None  # GroundingChecker（core/grounding.py；None 时 runner 用默认词法检查器）


@dataclass
class LoopBudget:
    """Mutable per-run accounting shared by nested loops."""

    max_steps: int = 12
    max_cost: float = 2.0
    deadline: float | None = None
    usage: Usage = field(default_factory=Usage)
    steps: int = 0
    tool_calls: int = 0
    tool_errors: int = 0

    def add(self, usage: Usage) -> None:
        self.usage = self.usage + usage

    def next_step(self) -> int:
        self.steps += 1
        if self.steps > self.max_steps:
            raise LLMBudgetExceededError(f"run exceeded the {self.max_steps}-step budget")
        return self.steps

    def check(self) -> None:
        if self.usage.cost > self.max_cost:
            raise LLMBudgetExceededError(f"run exceeded the ${self.max_cost:.2f} cost budget")
        if self.deadline is not None and time.monotonic() > self.deadline:
            raise LLMBudgetExceededError("run exceeded its wall-clock budget")


@dataclass
class ConversationState:
    """Messages and rolling summary for one conversation (owned by the runner)."""

    messages: list[Message] = field(default_factory=list)
    rolling_summary: str | None = None
    # 恢复快照（全库核对二 高-5）：plan_execute/supervisor 的续跑状态；与会话
    # scratchpad 同一对象，随会话持久化，审批恢复（含跨重启）可见。
    scratchpad: dict[str, Any] = field(default_factory=dict)
    # 本 run 启动时的 scratchpad 键基线（全库核对四 中-5）：_persist_session 合并时
    # 用它区分「本 run 显式删除的键」（完成清理的 pop，删除语义生效）与「陈旧拷贝
    # 里本来就没有的键」（并发 run 写入，须保留）。子代理副本不落会话，缺省为空。
    scratchpad_baseline: set[str] = field(default_factory=set)

    def add(self, message: Message) -> None:
        self.messages.append(message)


@dataclass
class LoopResult:
    final: Message
    usage: Usage
    budget: LoopBudget
    citations: list[dict[str, Any]] = field(default_factory=list)
    routed_model: str | None = None
    handoffs: list[dict[str, Any]] = field(default_factory=list)
    plan: list[dict[str, Any]] = field(default_factory=list)


def _tier_of(spec: AgentSpec) -> str | None:
    if spec.model in ("small", "medium", "large"):
        return spec.model
    return None


class BaseLoop:
    """Shared model-call / tool-execution machinery for all strategies."""

    def __init__(self, services: LoopServices, spec: AgentSpec, events: EventEmitter) -> None:
        self.services = services
        self.spec = spec
        self.events = events

    # ───────────────────────── model access ─────────────────────────
    def _route(self, state: ConversationState, budget: LoopBudget) -> tuple[BaseLLM, str]:
        router = self.services.router
        last_user = next((m.content for m in reversed(state.messages) if m.role is Role.USER), "")
        hint = RouteHint(
            # text 必须带上（全库核对五 低-7）：routing.policy=complexity 的
            # reasoning_keywords 只对 hint.text 匹配——原实现不传 text，关键词
            # 路由在该策略下永不生效（只剩长度/轮数两个信号）。
            text=last_user,
            input_tokens=sum(len(m.content) for m in state.messages) // 2,
            history_turns=sum(1 for m in state.messages if m.role is Role.USER),
            needs_tools=True,
            prefer_quality=False,
        )
        if self.spec.model and self.spec.model not in ("small", "medium", "large"):
            decision = router.select(hint, model=self.spec.model)
        else:
            decision = router.select(hint, tier=_tier_of(self.spec))
        return decision.llm, decision.model

    async def call_model(
        self,
        *,
        messages: list[Message],
        tool_schemas: list[dict[str, Any]],
        budget: LoopBudget,
        params: ChatParams | None = None,
        stream_events: bool = True,
        agent_name: str | None = None,
    ) -> Message:
        """One model turn with streaming deltas; appends usage to the budget."""
        llm, model = self._route(ConversationState(messages=messages), budget)
        merged = llm.params(params)
        if tool_schemas and llm.supports_tools:
            merged = merged.merge(ChatParams(tools=tool_schemas, tool_choice="auto"))
        await self.events.emit(EventType.AGENT_STARTED, {"model": model}, agent=agent_name or self.spec.name)
        if self._prompt_snapshot_enabled():
            # 输入快照（list.md 面试缺口 #17）：最终拼装的消息（含系统提示、历史、
            # 检索召回）整包快照发 llm.request 事件——评测/复现/调试三处共用同一份
            # 快照（黄金法则 4：事件协议是唯一出口）。落库按 message.* 同口径 PII 脱敏。
            await self.events.emit(
                EventType.LLM_REQUEST,
                {
                    "model": model,
                    "messages": [
                        {
                            "role": m.role.value,
                            "content": m.content,
                            "tool_calls": [tc.model_dump() for tc in m.tool_calls] if m.tool_calls else None,
                            "tool_call_id": m.tool_call_id,
                            "name": m.name,
                        }
                        for m in messages
                    ],
                    "tools_count": len(tool_schemas) if tool_schemas else 0,
                },
                agent=agent_name or self.spec.name,
            )
        final_usage = Usage()
        from ..llm.base import StreamAccumulator

        accumulator = StreamAccumulator()
        async for chunk in llm.stream(messages, merged):
            if chunk.usage:
                # 只取最后一次 usage（全库核对二 低-32）：OpenAI 兼容语义下 usage 随
                # 终帧到达；个别兼容层（Ollama/vLLM）逐 chunk 回报——逐帧累加会把
                # 同一次调用的 token/成本按 chunk 数成倍计入预算。
                final_usage = chunk.usage
            if stream_events and chunk.delta_content:
                await self.events.emit(EventType.MESSAGE_DELTA, {"text": chunk.delta_content}, agent=agent_name or self.spec.name)
            if stream_events and chunk.delta_reasoning:
                await self.events.emit(
                    EventType.REASONING_DELTA, {"text": chunk.delta_reasoning}, agent=agent_name or self.spec.name
                )
            accumulator.add(chunk)
        message = accumulator.message(agent=agent_name or self.spec.name)
        message.metadata["usage"] = final_usage
        if not final_usage.is_empty():
            budget.add(final_usage)  # 每次模型调用只计一次（原实现逐 chunk 累加）
        else:
            # stream without usage → estimate so budgets still bind（含计价：Provider
            # 不回报 usage 时成本预算也不至于恒 0；pricing 未配置时 cost 为 0）
            # 无 usage 回报时的估算用 estimate_tokens（全库核对四 杂项：len//3 对
            # 中文低估约 3 倍，成本预算在该降级路径上迟迟不收紧）
            estimated = Usage(
                input_tokens=sum(estimate_tokens(m.content) for m in messages),
                output_tokens=estimate_tokens(message.content),
            )
            estimated.cost = llm.cost(estimated)
            message.metadata["usage"] = estimated
            budget.add(estimated)
        await self.events.emit(
            EventType.AGENT_COMPLETED,
            {"model": model, "tool_calls": [c.name for c in message.tool_calls], "chars": len(message.content)},
            agent=agent_name or self.spec.name,
        )
        return message

    # ───────────────────────── tool execution ─────────────────────────
    async def run_tools(
        self,
        calls: list[ToolCall],
        ctx: Any,  # ToolContext
        budget: LoopBudget,
        *,
        state: ConversationState,
        agent_name: str | None = None,
    ) -> None:
        """Execute tool calls (parallel when allowed), appending results to history.

        Raises :class:`ApprovalRequired` after the request message is already in
        history, so a resume can simply execute the pending call. 同批并行调用
        中已执行的 safe 结果先落历史再抛审批——恢复时不再丢弃（todo 循环层）。
        """
        if not calls:
            return
        for call in calls:
            await self.events.emit(
                EventType.TOOL_CALL,
                {"tool": call.name, "arguments": call.arguments, "tool_call_id": call.id},
                agent=agent_name or self.spec.name,
            )
        if self.spec.parallel_tool_calls and len(calls) > 1:
            results = list(
                await asyncio.gather(
                    *(self._invoke_one(call, ctx, budget, agent_name=agent_name) for call in calls),
                    return_exceptions=True,
                )
            )
        else:
            results = []
            for call in calls:
                try:
                    results.append(await self._invoke_one(call, ctx, budget, agent_name=agent_name))
                except ApprovalRequired as exc:
                    results.append(exc)
                    break  # 审批门：后续调用不再发起（保持原顺序语义）
        approval: ApprovalRequired | None = None
        # strict=False 而非 True（全库核对三 高-3）：顺序路径遇审批在 results 末尾
        # 追加 ApprovalRequired 后 break，results 短于 calls——strict=True 会先于
        # 下方 `raise approval` 抛 ValueError("zip() argument 2 is shorter")，被
        # runner 按普通异常收成 failed，审批门完全失效（危险调用永远等不到人工
        # 审批）。未执行的尾部调用本来就没有结果，配对到哪算哪。
        for call, outcome in zip(calls, results, strict=False):
            if isinstance(outcome, ApprovalRequired):
                approval = approval or outcome  # 一次停车只处理第一个待审批调用
                continue
            if isinstance(outcome, BaseException):
                raise outcome  # CancelledError 等控制流原样上抛
            result, latency_ms = outcome
            msg = tool_message(call.id, result.output, name=call.name, latency_ms=latency_ms, success=result.success)
            if result.metadata.get("citations"):
                # 工具引用不再是死数据：检索类工具登记台账后把引用清单回传，
                # 随 tool 消息落历史（原先 run_tools 从不读 ToolResult.metadata）
                msg.metadata["citations"] = result.metadata["citations"]
            state.add(msg)
            pool = getattr(ctx, "evidence", None)
            if pool is not None and result.success:
                pool.add_support(call.name, result.output)  # 工具输出作为接地支撑文本
            event_data: dict[str, Any] = {
                "tool": call.name,
                "tool_call_id": call.id,
                "success": result.success,
                "output": truncate_text(result.output, 2000),
                "artifacts": [a.model_dump() for a in result.artifacts],
                "latency_ms": round(latency_ms, 1),
            }
            if result.metadata.get("citations"):
                event_data["citations"] = result.metadata["citations"]
            await self.events.emit(EventType.TOOL_RESULT, event_data, agent=agent_name or self.spec.name)
        if approval is not None:
            raise approval

    async def _invoke_one(self, call: ToolCall, ctx: Any, budget: LoopBudget, *, agent_name: str | None):
        started = time.monotonic()
        budget.tool_calls += 1
        result = await self.services.registry.invoke(call, ctx=ctx)
        if not result.success:
            budget.tool_errors += 1
        return result, (time.monotonic() - started) * 1000

    def _prompt_snapshot_enabled(self) -> bool:
        """输入快照开关（list.md 面试缺口 #17）：MYAGENT_OBSERVABILITY__PROMPT_SNAPSHOT。

        getattr 鸭子读取（AGENTS 约定）——core 层不硬依赖 Settings 字段。
        """
        obs = getattr(getattr(self.services.settings, "observability", None), "prompt_snapshot", None)
        return bool(obs) if obs is not None else True  # 未配置时默认开启

    # ───────────────────────── recall ─────────────────────────
    def grounding_rules(self) -> str:
        """按代理分档返回引用/诚实规则（off 返回空串；最终作答路径统一追加）。"""
        level = self.spec.grounding_level()
        if level == "off":
            return ""
        from ..grounding import ADVISORY_RULE, STRICT_RULE

        return STRICT_RULE if level == "strict" else ADVISORY_RULE

    async def memory_block(self, subject: str, query: str) -> str:
        if not (self.spec.use_memory and self.services.memory):
            return ""
        try:
            return await self.services.memory.recall_block(subject, query)
        except Exception:  # noqa: BLE001 - memory is an enhancement, never a blocker
            logger.warning("memory recall failed (subject=%s) — continuing without memory block", subject, exc_info=True)
            return ""

    def _rewrite_options(self) -> dict[str, bool]:
        """查询改写开关：全局 RetrievalSettings.rewrite 为基线，spec.query_rewrite 按键覆盖。

        全程 getattr 鸭子读取（AGENTS 约定）——core 层不 import rag，缺字段回落 False。
        """
        cfg = getattr(getattr(self.services.settings, "retrieval", None), "rewrite", None)
        options = {key: bool(getattr(cfg, key, False)) for key in ("condense", "decompose", "step_back", "hyde")}
        override = self.spec.query_rewrite or {}
        for key in options:
            if key in override:
                options[key] = bool(override[key])
        return options

    @staticmethod
    def _rewrite_trace_without_plan(options: dict[str, bool], *, rewriter: Any, error: BaseException | None) -> dict[str, Any]:
        """无 plan 时的 rewrite 载荷：区分"未装配"与"装配了但执行失败"。

        原先只要 plan 缺失就标 available=False——改写器明明装配了、只是规划/检索
        抛错（预算打穿、embedder 故障）也谎报"不可用"，消融会把故障误读成离线
        部署。故障原因已由事件的 error.failed/reason 承载，这里同源标注。
        """
        data: dict[str, Any] = {"requested": [key for key, on in options.items() if on]}
        if rewriter is None:
            data["available"] = False
        else:
            data["failed"] = True
            data["reason"] = error.__class__.__name__ if error is not None else "unknown"
        return data

    async def knowledge_block(
        self, query: str, ctx: Any, *, history: list[Message] | None = None
    ) -> tuple[str, list[dict[str, Any]]]:
        if not (self.spec.use_knowledge and self.services.knowledge):
            return "", []
        # 查询改写：改写器已装配（生产按 RewriteSettings 装配）且开关生效才走多通道；
        # 其余情况（含全部测试桩）走原 search 路径，行为与引入前逐字节一致
        rewriter = getattr(self.services.knowledge, "rewriter", None)
        options = self._rewrite_options()
        rewrite_requested = any(options.values())
        plan: Any | None = None
        search_error: BaseException | None = None
        try:
            if rewriter is not None and rewrite_requested:
                outcome = await self.services.knowledge.search_with_rewrite(
                    query,
                    history=history,
                    options=options,
                    principal=ctx.principal,
                    top_k=self.spec.knowledge_top_k,
                    kbs=list(self.spec.kbs),
                )
                hits, plan = outcome.hits, outcome.plan
            else:
                # 知识库绑定随 spec 透传（多租户隔离）：自动召回与工具同口径，模型无法扩权
                hits = await self.services.knowledge.search(
                    query, principal=ctx.principal, top_k=self.spec.knowledge_top_k, kbs=list(self.spec.kbs)
                )
        except Exception as exc:  # noqa: BLE001 - 检索故障不阻断对话，但必须留痕（严格引用代理静默无知识作答曾无迹可循）
            logger.warning("knowledge search failed (query=%.80s) — continuing without knowledge block", query, exc_info=True)
            hits, search_error = [], exc
        if not hits:
            # 空召回可观测：零召回率是防幻觉的核心运营指标
            if self.services.metrics is not None:
                self.services.metrics.incr("retrieval_empty_total", {"agent": self.spec.name})
            # 严格代理零召回给显式"未找到"资料块（纯数据陈述；怎么作答由系统
            # 提示的 strict 规则约束）——原先静默返回空串，弃答完全靠模型自觉。
            # 措辞避开【x】记号（context_engineering 围栏注释：演示模型靠它识别专家块）
            block = "知识库检索结果：未找到与当前问题相关的资料。" if self.spec.grounding_level() == "strict" else ""
            # 零召回（改写/检索故障/零命中）同样要发 RETRIEVAL 事件：改写 trace 与
            # 故障痕是消融观察失败场景（如预算打穿、重排超时）的唯一窗口；事件里
            # hits=0 区分零命中与故障（故障带 error.failed）
            if search_error is not None:
                events_data: dict[str, Any] = {
                    "query": query,
                    "hits": 0,
                    "error": {"failed": True, "reason": search_error.__class__.__name__},
                }
            else:
                events_data = {"query": query, "hits": 0}
            if plan is not None:
                events_data["rewrite"] = plan.trace()
            elif rewrite_requested:
                events_data["rewrite"] = self._rewrite_trace_without_plan(options, rewriter=rewriter, error=search_error)
            await self.events.emit(EventType.RETRIEVAL, events_data)
            return block, []
        # 登记进 run 级证据台账再渲染：与 knowledge_search / web_search 共用一套编号
        # （原先召回块自己从 [1] 编号，kb_qa 同时启用工具时正文 [n] 无法判定指谁）
        pool = getattr(ctx, "evidence", None) or EvidencePool()
        sources = pool.register(hits, kind="kb")
        lines = ["以下是与当前问题相关的知识库资料（回答时引用来源编号 [n]）：", pool.render(sources)]
        citations = pool.citations()
        event_data: dict[str, Any] = {
            "query": query,
            "hits": len(hits),
            "citations": [pool.citation(s) for s in sources],
        }
        if plan is not None:
            event_data["rewrite"] = plan.trace()
        elif rewrite_requested:
            event_data["rewrite"] = self._rewrite_trace_without_plan(options, rewriter=rewriter, error=search_error)
        await self.events.emit(EventType.RETRIEVAL, event_data)
        return "\n\n".join(lines), citations


class ReActLoop(BaseLoop):
    """Reason → act → observe, repeated until the model produces a final answer."""

    async def run(
        self,
        state: ConversationState,
        ctx: Any,
        budget: LoopBudget,
        *,
        subject: str = "anonymous",
    ) -> LoopResult:
        tool_schemas = self.services.registry.to_openai(ctx.principal, self.spec.tools)
        pool = getattr(ctx, "evidence", None) or EvidencePool()
        routed: str | None = None
        last_user_index = max((i for i, m in enumerate(state.messages) if m.role is Role.USER), default=-1)
        last_user = state.messages[last_user_index].content if last_user_index >= 0 else ""
        # 召回历史 = 最后一条用户消息之前的全部消息（查询改写的指代消解依据；
        # 无用户消息时为空）。注意不是 messages[:-1]——sub_state 里指令注入等
        # 平台消息可能排在用户消息之后。
        history = state.messages[:last_user_index] if last_user_index >= 0 else []
        # 记忆/知识召回每 run 一次（全库核对一 高-1：原在 while 内每步重复——每步多一次
        # 嵌入检索与知识检索（可能含 LLM 重排），citations 也被逐步重复追加成 N 份）
        memory = await self.memory_block(subject, last_user)
        knowledge, _ = await self.knowledge_block(last_user, ctx, history=history)
        summary_cache: tuple[tuple[str, ...], str] | None = None  # (被压缩消息 id, 摘要)——见中-14
        while True:
            budget.check()
            step_no = budget.next_step()
            await self.events.emit(EventType.STEP_STARTED, {"step": step_no, "mode": "react"})
            messages, context_budget, new_summary, summarized_ids = await self.services.context_builder.build(
                system=self._system_messages(subject),
                history=state.messages,
                tool_schemas=tool_schemas,
                memory_block=memory,
                knowledge_block=knowledge,
                rolling_summary=state.rolling_summary,
                prior=summary_cache,
            )
            if new_summary is not None:
                state.rolling_summary = new_summary
            if summarized_ids and state.rolling_summary:
                # 摘要与其覆盖窗口绑定缓存：窗口未变化时 build 直接复用，不再每步重算
                summary_cache = (summarized_ids, state.rolling_summary)
            message = await self.call_model(messages=messages, tool_schemas=tool_schemas, budget=budget)
            routed = message.metadata.get("model", routed)
            state.add(message)
            if not message.tool_calls:
                await self.events.emit(
                    EventType.MESSAGE_COMPLETED,
                    {
                        "content": message.content,
                        "reasoning": message.reasoning,
                        "citations": pool.citations(),
                        "steps": budget.steps,
                        "usage": message.metadata.get("usage").model_dump() if message.metadata.get("usage") else None,
                    },
                )
                return LoopResult(
                    final=message, usage=budget.usage, budget=budget, citations=pool.citations(), routed_model=routed
                )
            await self.run_tools(message.tool_calls, ctx, budget, state=state)

    def _system_messages(self, subject: str) -> list[Message]:
        parts = [self.spec.system_prompt or PERSONA_FALLBACK]
        parts.append(TOOL_RULES)
        if self.spec.output_style:
            parts.append(self.spec.output_style)
        parts.append(self.grounding_rules())
        return [Message(role=Role.SYSTEM, content="\n\n".join(p for p in parts if p), metadata={"subject": subject})]


PERSONA_FALLBACK = "你是一个乐于助人的智能助手。"
TOOL_RULES = (
    "你可以调用上面列出的工具（若有）。调用时给出完整参数；工具返回错误时阅读错误信息并修正参数重试；"
    "同一个工具同样的参数不要重复调用超过一次。得到足够信息后直接给出最终回答，不要为了用工具而用工具。"
)


def normalize_explicit_plan(steps: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """校验并规范化用户在编排界面提交的显式 DAG 计划（面试缺口 #12）。

    与弱模型产出的 :meth:`PlanExecuteLoop._parse_plan` 不同：这里是用户输入，
    必须严格——重复 id、自依赖、引用不存在步骤、依赖环一律 422 而不是静默
    丢弃（否则用户以为连了线、实际没生效）。返回结构直接复用 _run_dag 的
    plan 口径，经 runner 注入 scratchpad 后由 PlanExecuteLoop 从步骤 0 执行。
    """
    if not isinstance(steps, list) or not steps:
        raise InvalidInputError("计划至少需要一个步骤")
    if len(steps) > 12:
        raise InvalidInputError("计划最多 12 个步骤")
    parsed: list[dict[str, Any]] = []
    seen: set[int] = set()
    for index, raw in enumerate(steps, 1):
        if not isinstance(raw, dict):
            raise InvalidInputError(f"第 {index} 个步骤不是对象")
        title = str(raw.get("title", "")).strip()
        if not title:
            raise InvalidInputError(f"第 {index} 个步骤缺少标题")
        raw_id = raw.get("id", index)
        try:
            step_id = int(raw_id)
        except (TypeError, ValueError):
            step_id = index
        if step_id <= 0 or step_id in seen:
            raise InvalidInputError(f"步骤 id 必须为正整数且唯一（第 {index} 个：{raw_id!r}）")
        seen.add(step_id)
        parsed.append(
            {
                "id": step_id,
                "title": title[:200],
                "detail": str(raw.get("detail", "")).strip()[:1000],
                "depends_on": [],
            }
        )
    ids = {s["id"] for s in parsed}
    for step, raw in zip(parsed, steps, strict=False):
        deps = raw.get("depends_on") or []
        if not isinstance(deps, list):
            # 严格：字符串 "1,2" / 裸数字这类模糊输入宁可 422 也不猜（HTTP 层
            # pydantic 已挡一道，这里是直接调用方的防线）
            raise InvalidInputError(f"步骤 {step['id']} 的 depends_on 必须是数组")
        normalized: list[int] = []
        for dep in deps:
            try:
                dep_id = int(dep)
            except (TypeError, ValueError):
                raise InvalidInputError(f"步骤 {step['id']} 的依赖 {dep!r} 不是合法 id") from None
            if dep_id not in ids:
                raise InvalidInputError(f"步骤 {step['id']} 依赖了不存在的步骤 {dep_id}")
            if dep_id == step["id"]:
                raise InvalidInputError(f"步骤 {step['id']} 不能依赖自己")
            if dep_id not in normalized:
                normalized.append(dep_id)
        step["depends_on"] = normalized
    # 环检测（Kahn 拓扑排序）：_run_dag 对环有"按原序当一层跑"的兜底，但显式
    # 编排画出环是配置错误，应当场 422 指出，而不是静默重排后让用户困惑。
    indegree = {s["id"]: len(s["depends_on"]) for s in parsed}
    dependents: dict[int, list[int]] = {s["id"]: [] for s in parsed}
    for step in parsed:
        for dep in step["depends_on"]:
            dependents[dep].append(step["id"])
    queue = [sid for sid, degree in indegree.items() if degree == 0]
    visited = 0
    while queue:
        sid = queue.pop()
        visited += 1
        for child in dependents[sid]:
            indegree[child] -= 1
            if indegree[child] == 0:
                queue.append(child)
    if visited != len(parsed):
        raise InvalidInputError("计划存在依赖环，请断开循环引用")
    return parsed


class PlanExecuteLoop(BaseLoop):
    """Plan once with a structured JSON output, execute steps, re-plan once, synthesize."""

    def __init__(self, services: LoopServices, spec: AgentSpec, events: EventEmitter, *, max_steps: int = 6) -> None:
        super().__init__(services, spec, events)
        self.max_plan_steps = max_steps
        # 步骤内模型调用上限：config.agent.step_max_iterations（原硬编码 3 未接配置）
        agent_settings = getattr(services, "settings", None)
        agent = getattr(agent_settings, "agent", None) if agent_settings is not None else None
        # getattr 兜底与 config 默认对齐（5）——settings 缺失时不能悄悄收紧到 3
        self.step_max_iterations = max(1, int(getattr(agent, "step_max_iterations", 5) or 5))

    async def run(self, state: ConversationState, ctx: Any, budget: LoopBudget, *, subject: str = "anonymous") -> LoopResult:
        # 审批恢复（全库核对二 高-5）：计划/进度/步骤协议起点随会话 scratchpad 持久化，
        # 恢复时从停车点续跑——原实现恢复即整体重跑：重新规划、已完成步骤重复执行、
        # 已批准的退款以新 call id 再次要求审批（二次停车）。
        saved = state.scratchpad.get("plan_execute") if isinstance(state.scratchpad, dict) else None
        # 显式编排（面试缺口 #12）：runner 预置的用户 DAG 也是快照形态，但不是
        # 审批恢复——不能走 resumed 分支的"之前的工具调用已获批准并执行完毕"
        # 话术（用户画的无依赖步骤会被误导成恢复现场）。
        explicit = isinstance(saved, dict) and bool(saved.get("explicit"))
        resumed = isinstance(saved, dict) and bool(saved.get("plan")) and not explicit
        pool = getattr(ctx, "evidence", None) or EvidencePool()
        handoffs: list[dict[str, Any]] = []
        progress: list[dict[str, Any]] = []
        if resumed:
            plan = list(saved["plan"])
            goal = str(saved.get("goal", ""))
            replanned = bool(saved.get("replanned", False))
            index = int(saved.get("cursor", 0))
            step_start = int(saved.get("step_start", len(state.messages)))
        elif explicit:
            plan = list(saved["plan"])
            goal = str(saved.get("goal", ""))
            # 用户编排的计划同样发 plan.created：run 时间线/重放能看到完整 DAG
            #（source 标记区分于模型自规划，消费方按需展示）。
            await self.events.emit(
                EventType.PLAN_CREATED, {"goal": truncate_text(goal, 200), "steps": plan, "source": "explicit"}
            )
            replanned = False
            index = 0
            step_start = len(state.messages)
        else:
            goal = next((m.content for m in reversed(state.messages) if m.role is Role.USER), "")
            plan = await self._make_plan(goal, budget)
            await self.events.emit(EventType.PLAN_CREATED, {"goal": truncate_text(goal, 200), "steps": plan})
            replanned = False
            index = 0
        # DAG 分支（面试点 #1）：计划声明 depends_on 时走波次调度（同层并行、
        # 依赖满足才执行、依赖失败级联跳过）；未声明依赖的计划保持原顺序路径，
        # 行为与旧实现逐字节一致。
        if any(step.get("depends_on") for step in plan):
            return await self._run_dag(state, ctx, budget, plan, goal, progress, pool, subject, handoffs)
        while index < len(plan):
            budget.check()
            # 计划循环的每个步骤消耗步数预算（全库核对一 中-21：原实现从不调用
            # next_step，budget.steps 恒 0，max_steps 对计划循环完全不生效）
            budget.next_step()
            step = plan[index]
            await self.events.emit(EventType.STEP_STARTED, {"step": step["id"], "title": step["title"], "mode": "plan_execute"})
            resumed_protocol: list[Message] | None = None
            if resumed and index == int(saved.get("cursor", 0)):
                # 停车步骤续跑：会话历史里本步骤已发生的协议（含审批后刚执行完的
                # pending 结果）作为上下文带入，模型基于它们继续而不是重做。
                resumed_protocol = list(state.messages[step_start:])
                step_messages = [
                    user_message(
                        f"继续步骤 [{step['id']}] {step['title']}——之前的工具调用已获批准并执行完毕，"
                        "结果已在上文，请基于它们继续完成本步骤。"
                    )
                ]
            else:
                step_start = len(state.messages)
                self._save_plan_state(
                    state, goal=goal, plan=plan, cursor=index, progress=progress, replanned=replanned, step_start=step_start
                )
                step_messages = [
                    *state.messages[-4:],
                    user_message(
                        f"当前步骤 [{step['id']}] {step['title']}\n{step.get('detail', '')}\n\n已完成步骤的结果：\n"
                        # 括号限定 or 的作用域：原写法 f-string 前缀恒非空，"（无）" 兜底永不触发
                        + ("\n".join(p["result"] for p in progress) or "（无）")
                    ),
                ]
            try:
                step_result = await self._execute_step(step_messages, ctx, budget, state, resumed_protocol=resumed_protocol)
                status = "done"
            except ApprovalRequired:
                raise
            except (LLMBudgetExceededError, RunCancelled):
                raise
            except Exception as exc:  # noqa: BLE001 - step failure triggers re-plan
                step_result = f"步骤失败：{exc.__class__.__name__}: {exc}"
                status = "failed"
            progress.append({"id": step["id"], "title": step["title"], "result": step_result, "status": status})
            self._save_plan_state(
                state,
                goal=goal,
                plan=plan,
                cursor=index + 1,
                progress=progress,
                replanned=replanned,
                step_start=len(state.messages),
            )
            await self.events.emit(
                EventType.PLAN_UPDATED,
                {
                    "completed": len(progress),
                    "total": len(plan),
                    "last": {"id": step["id"], "status": status, "result": truncate_text(step_result, 400)},
                },
            )
            if status == "failed" and not replanned:
                replanned = True
                remaining = plan[index + 1 :]
                plan = plan[: index + 1] + await self._replan(goal, progress, remaining, budget)
                self._save_plan_state(
                    state,
                    goal=goal,
                    plan=plan,
                    cursor=index + 1,
                    progress=progress,
                    replanned=replanned,
                    step_start=len(state.messages),
                )
            index += 1

        # 计划完成：清掉 scratchpad 快照——残留会让同会话下一次 plan_execute run
        # 误入"恢复"分支直接跳过计划。
        if isinstance(state.scratchpad, dict):
            state.scratchpad.pop("plan_execute", None)
        final = await self._synthesize(state, ctx, budget, progress, pool.citations(), subject)
        return LoopResult(
            final=final, usage=budget.usage, budget=budget, citations=pool.citations(), plan=progress, handoffs=handoffs
        )

    async def _run_dag(
        self,
        state: ConversationState,
        ctx: Any,
        budget: LoopBudget,
        plan: list[dict[str, Any]],
        goal: str,
        progress: list[dict[str, Any]],
        pool: Any,
        subject: str,
        handoffs: list[dict[str, Any]],
    ) -> LoopResult:
        """DAG 波次调度（面试缺口 #1）：依赖声明的计划按拓扑层执行。

        与顺序路径的差别：同层无依赖的步骤并发执行（asyncio.gather，审批停车
        语义不变——任一步停车即取消兄弟并上抛 ApprovalRequired）；层内全部
        完成或失败后才推进下一层；某步失败则其下游依赖步骤标 skipped 不再
        执行（fail-fast 级联，不烧预算重跑）。步骤结果仍按执行序追加进
        state.messages 与 progress（协议镜像沿用顺序路径口径）。
        """
        # 惰性分层：每轮取"依赖全部就绪"的步骤成层执行；依赖已失败/跳过的步骤
        # 连同其传递下游一起标 skipped（fail-fast 级联，不烧预算），依赖仍未就绪
        # 的留在 pending 等下一轮。预分层无法感知运行时失败——惰性分层每轮结算。
        pending = list(plan)
        while pending:
            budget.check()
            # 只有 done 算依赖已满足；failed/skipped 都不算。先求 bad 的传递闭包：
            # A 失败 → B(依赖 A) skipped → C(依赖 B) 也必须 skipped。若只看 progress
            # 里已有的 skipped，C 会在 B 被本轮标记的同时被"无 ready"兜底当成独立
            # 层执行——三级链级联失效。
            bad = {p["id"] for p in progress if p["status"] in ("failed", "skipped")}
            changed = True
            while changed:
                changed = False
                for step in pending:
                    if step["id"] not in bad and any(d in bad for d in step.get("depends_on", [])):
                        bad.add(step["id"])
                        changed = True
            done_ok = {p["id"] for p in progress if p["status"] == "done"}
            ready = [
                s for s in pending if s["id"] not in bad and all(d in done_ok for d in s.get("depends_on", []))
            ]
            for step in [s for s in pending if s["id"] in bad]:
                progress.append(
                    {
                        "id": step["id"],
                        "title": step["title"],
                        "result": "依赖的步骤失败或已跳过，本步骤跳过",
                        "status": "skipped",
                    }
                )
            pending = [s for s in pending if s not in ready and s["id"] not in bad]
            if not ready and pending:
                # 依赖环（引用失效兜底在 _parse_plan 已过滤，理论到这不该发生）：
                # 剩余按原序当一层跑，行为优于失败
                ready = pending
                pending = []

            # 层内并发：每步独立消息缓冲，结束后按声明序合并进会话历史
            async def _one(step: dict[str, Any]) -> tuple[dict[str, Any], str, list[Message]]:
                budget.next_step()
                await self.events.emit(
                    EventType.STEP_STARTED, {"step": step["id"], "title": step["title"], "mode": "plan_execute"}
                )
                mirror: list[Message] = []
                base = list(state.messages)
                step_start = len(base)
                self._save_plan_state(
                    state,
                    goal=goal,
                    plan=plan,
                    cursor=plan.index(step),
                    progress=progress,
                    replanned=False,
                    step_start=step_start,
                )
                prior = "\n".join(p["result"] for p in progress) or "（无）"
                step_messages = [
                    *base[-4:],
                    user_message(
                        f"当前步骤 [{step['id']}] {step['title']}\n{step.get('detail', '')}\n\n已完成步骤的结果：\n{prior}"
                    ),
                ]
                try:
                    result = await self._execute_step(step_messages, ctx, budget, state, mirror=mirror)
                    status = "done"
                except ApprovalRequired:
                    # 兄弟步骤由下层 FIRST_EXCEPTION 收敛：首个异常（停车/预算/取消）
                    # 出现即取消并等待其余任务落地再上抛，避免带副作用的兄弟在用户
                    # 看到审批请求前执行。协议镜像随各自缓冲丢弃（与顺序路径一致：
                    # 停车步骤的结果随审批恢复重放）。
                    raise
                except (LLMBudgetExceededError, RunCancelled):
                    raise
                except Exception as exc:  # noqa: BLE001
                    result = f"步骤失败：{exc.__class__.__name__}: {exc}"
                    status = "failed"
                return {"id": step["id"], "title": step["title"], "result": result, "status": status}, result, mirror

            # FIRST_EXCEPTION 收敛（与 supervisor fanout 同款）：gather(return_exceptions=True)
            # 会在某步 ApprovalRequired 时继续等兄弟跑完，带副作用的工具在用户看到审批
            # 请求前就已执行。首个异常（停车/预算/取消）出现即取消并收敛其余兄弟再上抛。
            # 结果按 ready 声明序回填，保持 progress 顺序稳定。
            tasks = [asyncio.create_task(_one(s)) for s in ready]
            outcomes: list[Any] = [None] * len(ready)
            first_failure: BaseException | None = None
            inflight = set(tasks)  # 勿与外层"待执行步骤" pending 重名
            try:
                while inflight:
                    done, inflight = await asyncio.wait(inflight, return_when=asyncio.FIRST_EXCEPTION)
                    for task in done:
                        index = tasks.index(task)
                        if task.cancelled():
                            outcomes[index] = asyncio.CancelledError()
                            continue
                        task_exc = task.exception()
                        if task_exc is None:
                            outcomes[index] = task.result()
                        elif first_failure is None:
                            first_failure = task_exc
                            for other in inflight:
                                other.cancel()
                            if inflight:
                                await asyncio.gather(*inflight, return_exceptions=True)
                            inflight = set()
            except asyncio.CancelledError:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                raise
            if first_failure is not None:
                raise first_failure
            for step, outcome in zip(ready, outcomes, strict=False):
                if isinstance(outcome, BaseException):
                    result = f"步骤失败：{outcome.__class__.__name__}: {outcome}"
                    status = "failed"
                    mirror: list[Message] = []
                else:
                    entry, result, mirror = outcome
                    progress.append(entry)
                    status = entry["status"]
                state.messages.extend(mirror)
                self._save_plan_state(
                    state,
                    goal=goal,
                    plan=plan,
                    cursor=plan.index(step) + 1,
                    progress=progress,
                    replanned=False,
                    step_start=len(state.messages),
                )
                await self.events.emit(
                    EventType.PLAN_UPDATED,
                    {
                        "completed": len(progress),
                        "total": len(plan),
                        "last": {
                            "id": step["id"],
                            "status": status,
                            "result": truncate_text(result if isinstance(result, str) else "", 400),
                        },
                    },
                )
            # 本层步骤已结算，从 pending 移除——否则外层 while 会永远重复取到它们
            pending = [s for s in pending if s not in ready]
        if isinstance(state.scratchpad, dict):
            state.scratchpad.pop("plan_execute", None)
        final = await self._synthesize(state, ctx, budget, progress, pool.citations(), subject)
        return LoopResult(
            final=final, usage=budget.usage, budget=budget, citations=pool.citations(), plan=progress, handoffs=handoffs
        )

    @staticmethod
    def _save_plan_state(
        state: ConversationState,
        *,
        goal: str,
        plan: list[dict[str, Any]],
        cursor: int,
        progress: list[dict[str, Any]],
        replanned: bool,
        step_start: int,
    ) -> None:
        """计划进度入 scratchpad（随会话持久化）——审批恢复续跑的依据（全库核对二 高-5）。"""
        if isinstance(state.scratchpad, dict):
            state.scratchpad["plan_execute"] = {
                "goal": goal,
                "plan": plan,
                "cursor": cursor,
                "progress": progress,
                "replanned": replanned,
                "step_start": step_start,
            }

    async def _make_plan(self, goal: str, budget: LoopBudget) -> list[dict[str, Any]]:
        prompt = [
            Message(role=Role.SYSTEM, content=self.spec.system_prompt or PERSONA_FALLBACK),
            Message(role=Role.SYSTEM, content=PLAN_PROMPT.format(max_steps=self.max_plan_steps)),
            Message(role=Role.USER, content=goal),
        ]
        for _attempt in (1, 2):
            message = await self.call_model(messages=prompt, tool_schemas=[], budget=budget, stream_events=False)
            plan = self._parse_plan(message.content)
            if plan:
                return plan
            # 纠正轮带上模型的上一轮原文（全库核对五 低-13）：原实现只追加 user
            # 纠正——"上面的输出"在消息序列里并不存在，弱模型无从对照修正。
            prompt.append(Message(role=Role.ASSISTANT, content=message.content or "（空输出）"))
            prompt.append(
                Message(
                    role=Role.USER,
                    content="上面的输出不是合法的计划 JSON。"
                    '请只输出 JSON，结构：{"steps":[{"id":1,"title":"…","detail":"…"}],"final_answer":"…"}',
                )
            )
        raise LLMParseError("planner did not return a valid JSON plan")

    @staticmethod
    def _parse_plan(content: str) -> list[dict[str, Any]]:
        data = extract_json(content)
        if not isinstance(data, dict):
            return []
        steps = data.get("steps")
        if not isinstance(steps, list) or not steps:
            return []
        parsed = []
        for index, step in enumerate(steps[:12], 1):
            if isinstance(step, str):
                step = {"id": index, "title": step}
            if not isinstance(step, dict) or not str(step.get("title", "")).strip():
                return []
            raw_id = step.get("id", index)
            try:
                step_id = int(raw_id)
            except (TypeError, ValueError):
                # 弱模型可能给 "step1" 这类非数字 id——回退序号而非让整个 run 失败
                step_id = index
            parsed.append(
                {
                    "id": step_id or index,
                    "title": str(step["title"]).strip()[:200],
                    "detail": str(step.get("detail", "")).strip()[:1000],
                    "depends_on": step.get("depends_on") or [],
                }
            )
        # 依赖声明（面试点 #1 DAG 编排）：只保留指向计划内步骤的依赖（弱模型引用
        # 了不存在的 id 时丢弃该依赖而不是让整个计划非法）
        valid_ids = {s["id"] for s in parsed}
        for step in parsed:
            deps = step.get("depends_on") or []
            if isinstance(deps, str):  # 弱模型可能给单个 id 而非数组
                deps = [deps]
            normalized: list[int] = []
            for dep in deps:
                # 弱模型可能给 "step_one" 这类非数字依赖——只丢弃该依赖，不能让
                # int(d) 抛 ValueError 把整个计划/整轮 run 打挂。
                if not isinstance(dep, (int, str)) or isinstance(dep, bool):
                    continue
                try:
                    dep_id = int(dep)
                except (TypeError, ValueError):
                    continue
                if dep_id in valid_ids:
                    normalized.append(dep_id)
            step["depends_on"] = normalized
        return parsed

    async def _execute_step(
        self,
        step_messages: list[Message],
        ctx: Any,
        budget: LoopBudget,
        state: ConversationState,
        *,
        resumed_protocol: list[Message] | None = None,
        mirror: list[Message] | None = None,
    ) -> str:
        """A bounded ReAct mini-loop for one plan step.

        resumed_protocol（全库核对二 高-5）：审批停车恢复时传入会话历史里本步骤已
        发生的协议消息，循环从中续跑。步骤内的 assistant(tool_calls)/tool 结果
        同步镜像进 state.messages——停车时随会话持久化，恢复时可见；原实现只留在
        局部列表里，恢复后整个步骤（含已执行的副作用）从头重做。
        """
        tool_schemas = self.services.registry.to_openai(ctx.principal, self.spec.tools)
        messages = [
            Message(role=Role.SYSTEM, content=self.spec.system_prompt or PERSONA_FALLBACK),
            *(resumed_protocol or []),
            *step_messages,
        ]
        for _iteration in range(self.step_max_iterations):
            budget.check()
            message = await self.call_model(messages=messages, tool_schemas=tool_schemas, budget=budget)
            if not message.tool_calls:
                return message.content or "(步骤无输出)"
            messages.append(message)
            # 协议镜像（全库核对二 高-5）：默认写会话历史；DAG 并行波次传 mirror
            # 缓冲，层结束后再合并——并发写共享 state.messages 会交错错乱
            (mirror if mirror is not None else state.messages).append(message)
            for call in message.tool_calls:
                await self.events.emit(
                    EventType.TOOL_CALL, {"tool": call.name, "arguments": call.arguments, "tool_call_id": call.id}
                )
                result = await self.services.registry.invoke(call, ctx=ctx)
                budget.tool_calls += 1
                tool_msg = tool_message(call.id, result.output, name=call.name, success=result.success)
                if result.metadata.get("citations"):
                    tool_msg.metadata["citations"] = result.metadata["citations"]
                pool = getattr(ctx, "evidence", None)
                if pool is not None and result.success:
                    pool.add_support(call.name, result.output)
                messages.append(tool_msg)
                (mirror if mirror is not None else state.messages).append(tool_msg)
                await self.events.emit(
                    EventType.TOOL_RESULT,
                    {
                        "tool": call.name,
                        "tool_call_id": call.id,
                        "success": result.success,
                        "output": truncate_text(result.output, 1200),
                    },
                )
                if not result.success:
                    budget.tool_errors += 1
        # 迭代耗尽（全库核对七 低项）：原实现返回 messages[-1].content——那是最后一条 tool 消息的
        # 原始输出（下方"达到步骤内迭代上限"分支实际不可达），综合阶段拿到裸工具输出且无人知道
        # 该步骤被截断。改为显式标注截断，再附最后一次输出供综合参考。
        last = messages[-1]
        tail = last.content if isinstance(last, Message) and last.content else ""
        return f"(步骤在 {self.step_max_iterations} 次工具迭代内未完成，已截断；最后一次输出：{truncate_text(tail, 800)})"

    async def _replan(
        self, goal: str, progress: list[dict[str, Any]], remaining: list[dict[str, Any]], budget: LoopBudget
    ) -> list[dict[str, Any]]:
        prompt = [
            Message(
                role=Role.SYSTEM,
                content=REPLAN_PROMPT.format(
                    progress="\n".join(f"[{p['id']}] {p['title']}: {truncate_text(p['result'], 300)}" for p in progress)
                ),
            ),
            Message(role=Role.USER, content="剩余步骤 JSON：" + json.dumps(remaining, ensure_ascii=False)),
        ]
        try:
            message = await self.call_model(messages=prompt, tool_schemas=[], budget=budget, stream_events=False)
            plan = self._parse_plan(message.content)
            return plan or remaining
        except Exception:  # noqa: BLE001 - degrade to the original remaining steps
            return remaining

    async def _synthesize(
        self,
        state: ConversationState,
        ctx: Any,
        budget: LoopBudget,
        progress: list[dict[str, Any]],
        citations: list[dict[str, Any]],
        subject: str,
    ) -> Message:
        digest = "\n".join(f"[{p['id']}] {p['title']}（{p['status']}）: {truncate_text(p['result'], 800)}" for p in progress)
        messages, _cb, _s, _ids = await self.services.context_builder.build(
            system=self._system(),
            history=state.messages,
            tool_schemas=[],
            knowledge_block=f"步骤执行结果（供引用）：\n{digest}",
        )
        messages.append(
            user_message("所有步骤已完成。请基于以上步骤结果给出最终回答：结论先行，包含关键数字/事实，说明口径与限制。")
        )
        message = await self.call_model(messages=messages, tool_schemas=[], budget=budget)
        state.add(message)
        await self.events.emit(
            EventType.MESSAGE_COMPLETED, {"content": message.content, "citations": citations, "plan": progress}
        )
        return message

    def _system(self) -> list[Message]:
        from ..grounding import KEEP_INDEX_RULE

        parts = [self.spec.system_prompt or PERSONA_FALLBACK, self.spec.output_style]
        parts.append(self.grounding_rules())
        parts.append(KEEP_INDEX_RULE)  # 子代理引用已按全局台账编号，综合时不得重新编号
        return [Message(role=Role.SYSTEM, content="\n\n".join(p for p in parts if p))]


class SupervisorLoop(BaseLoop):
    """Classify → hand off to expert sub-agents → integrate their reports.

    支持两种派发模式（由主管的决策 JSON 决定，可混合）：
    - 顺序 handoff：{"agent": "kb_qa", "instruction": "..."}——单专家，报告
      可影响下一轮决策（最多 max_handoffs 轮）
    - 并行 fan-out：{"fanout": [{"agent": "kb_qa", "instruction": "..."},
      {"agent": "customer_service", "instruction": "..."}]}——多个专家
      asyncio.gather 并发执行（各自独立会话副本，互不可见），全部完成后
      一起进入整合
    """

    def __init__(self, services: LoopServices, spec: AgentSpec, events: EventEmitter, subagents: dict[str, AgentSpec]) -> None:
        super().__init__(services, spec, events)
        if not subagents:
            raise ValueError("supervisor mode needs at least one sub-agent")
        self.subagents = subagents
        # 调度上限可配置（面试点 #3）：agents.yaml max_handoffs/max_parallel 覆盖
        # 平台默认（3 轮 handoff / 4 并发）——防"聊天爆炸"的两个硬边界随部署可调
        self.max_handoffs = spec.max_handoffs if spec.max_handoffs is not None else 3
        self.max_parallel = spec.max_parallel if spec.max_parallel is not None else 4

    async def run(self, state: ConversationState, ctx: Any, budget: LoopBudget, *, subject: str = "anonymous") -> LoopResult:
        goal = next((m.content for m in reversed(state.messages) if m.role is Role.USER), "")
        # 共享证据台账：子代理与主循环用同一 ctx，各自登记的来源全局编号唯一
        # （原先各子代理独立从 1 编号、聚合用 dict 相等去重，多份 index=1 并存）
        pool = getattr(ctx, "evidence", None) or EvidencePool()
        reports: list[dict[str, Any]] = []
        handoffs: list[dict[str, Any]] = []
        start_round = 0
        # run 级共享黑板（面试点 #4）：挂在 scratchpad["blackboard"]——随会话持久化、
        # 工具层经 ctx.scratchpad 共享（参考：_tool_context 传的就是 session.scratchpad
        # 活引用），supervisor 汇总写入、子代理可读（协作式任务里互见进展，不靠
        # 转交指令搬运上下文）。
        if not isinstance(state.scratchpad, dict):
            state.scratchpad = {}
        board = state.scratchpad.setdefault("blackboard", {})
        if isinstance(board, dict) and not board:
            # 首跑：目标入黑板作为全局事实
            board["goal"] = truncate_text(goal, 300)
        # 审批恢复（全库核对二 高-5）：已完成报告从 scratchpad 接回，在途子代理从其
        # 转写续跑——原实现整个编排从头重跑：重新派发、已批准的
        # 危险工具以新 call id 再次请求审批。
        saved = state.scratchpad.get("supervisor") if isinstance(state.scratchpad, dict) else None
        if isinstance(saved, dict):
            reports = list(saved.get("reports", []))
            handoffs = list(saved.get("handoffs", []))
            start_round = int(saved.get("next_round", 0))
            # 黑板从已恢复报告重建（重启后黑板内容随 scratchpad 持久化，此处兜底重建）
            for r in reports:
                if isinstance(r, dict) and r.get("agent"):
                    board[str(r["agent"])] = truncate_text(str(r.get("report", "")), 400)
            inflight = saved.get("inflight")
            if inflight:
                report = await self._resume_inflight(saved, inflight, state, ctx, budget, subject=subject)
                if report is not None:
                    reports.append(report)
                for sibling in inflight.get("fanout_siblings") or []:
                    reports.append(
                        {
                            "agent": sibling,
                            "report": f"（{sibling} 因审批停车中断，未完成）",
                            "citations": [],
                            "error": "interrupted",
                        }
                    )
                self._save_supervisor_state(state, reports=reports, handoffs=handoffs, inflight=None, next_round=start_round)
                if inflight.get("fanout"):
                    # fan-out 是终止性派发：在途子代理续跑完成后直接进入整合。
                    if isinstance(state.scratchpad, dict):
                        state.scratchpad.pop("supervisor", None)
                    final = await self._integrate(state, budget, reports, pool, subject, ctx=ctx)
                    return LoopResult(
                        final=final, usage=budget.usage, budget=budget, citations=pool.citations(), handoffs=handoffs
                    )
        for round_no in range(start_round, self.max_handoffs):
            budget.check()
            decision = await self._decide(goal, reports, budget)
            if decision.get("final"):
                break
            fanout = decision.get("fanout")
            if isinstance(fanout, list) and fanout:
                batch_reports, batch_handoffs = await self._run_fanout(
                    fanout,
                    state,
                    ctx,
                    budget,
                    subject=subject,
                    round_no=round_no + 1,
                    reports=reports,
                    prior_handoffs=handoffs,
                )
                reports.extend(batch_reports)
                handoffs.extend(batch_handoffs)
                # 黑板同步（面试点 #4）：fanout 报告即写即见——同层并发的兄弟
                # 子代理（工具层经共享 ctx.scratchpad）立即可见彼此进展
                for report in batch_reports:
                    if isinstance(report, dict) and report.get("agent"):
                        board[str(report["agent"])] = truncate_text(str(report.get("report", "")), 400)
                break  # fan-out 是终止性派发：全部报告就地进入整合
            name = str(decision.get("agent", ""))
            sub_spec = self.subagents.get(name)
            if sub_spec is None:
                break
            instruction = str(decision.get("instruction") or goal)
            await self.events.emit(
                EventType.HANDOFF,
                {"to": name, "instruction": truncate_text(instruction, 300), "round": round_no + 1},
            )
            handoffs.append({"to": name, "round": round_no + 1, "salvaged": bool(decision.get("salvaged"))})
            sub_state = ConversationState(messages=self._instructed_messages(state.messages, instruction))
            sub_loop = ReActLoop(self.services, sub_spec, self.events)
            try:
                sub_result = await sub_loop.run(sub_state, ctx, budget, subject=subject)
            except ApprovalRequired:
                # 停车快照（全库核对二 高-5）：子代理转写与已完成报告入 scratchpad，
                # 恢复时续跑该子代理，而不是整个编排从头重跑。
                self._save_supervisor_state(
                    state,
                    reports=reports,
                    handoffs=handoffs,
                    inflight={
                        "agent": name,
                        "instruction": instruction,
                        "round": round_no + 1,
                        "messages": _msgs_to_json(sub_state.messages),
                    },
                    next_round=round_no + 1,
                )
                raise
            reports.append({"agent": name, "report": sub_result.final.content, "citations": sub_result.citations})
            # 黑板同步（面试点 #4）：顺序 handoff 的报告同样入黑板
            board[name] = truncate_text(sub_result.final.content, 400)
            state.rolling_summary = sub_state.rolling_summary or state.rolling_summary
            self._save_supervisor_state(state, reports=reports, handoffs=handoffs, inflight=None, next_round=round_no + 1)
        # 编排完成：清掉恢复快照，防同会话下一次 supervisor run 误入恢复分支。
        if isinstance(state.scratchpad, dict):
            state.scratchpad.pop("supervisor", None)
        final = await self._integrate(state, budget, reports, pool, subject, ctx=ctx)
        return LoopResult(final=final, usage=budget.usage, budget=budget, citations=pool.citations(), handoffs=handoffs)

    @staticmethod
    def _save_supervisor_state(
        state: ConversationState,
        *,
        reports: list[dict[str, Any]],
        handoffs: list[dict[str, Any]],
        inflight: dict[str, Any] | None,
        next_round: int,
    ) -> None:
        """编排进度入 scratchpad（随会话持久化）——审批恢复续跑的依据（全库核对二 高-5）。"""
        if isinstance(state.scratchpad, dict):
            state.scratchpad["supervisor"] = {
                "reports": reports,
                "handoffs": handoffs,
                "inflight": inflight,
                "next_round": next_round,
            }

    async def _resume_inflight(
        self,
        saved: dict[str, Any],
        inflight: dict[str, Any],
        state: ConversationState,
        ctx: Any,
        budget: LoopBudget,
        *,
        subject: str,
    ) -> dict[str, Any] | None:
        """续跑审批停车时在途的子代理（全库核对二 高-5）。

        审批后的 pending 工具结果由 runner 追加在父会话尾部——按 call_id 并回
        子代理转写再续跑；续跑中再次停车（子代理又调用了需审批的工具）用最新
        转写刷新快照。子代理不可知/转写损坏时降级为错误报告。
        """
        name = str(inflight.get("agent", ""))
        sub_spec = self.subagents.get(name)
        if sub_spec is None:
            return {"agent": name, "report": f"（{name} 恢复失败：未知子代理）", "citations": [], "error": "unknown subagent"}
        try:
            msgs = _msgs_from_json(inflight.get("messages"))
        except Exception:  # noqa: BLE001 - 转写损坏时降级而非让整个 run 失败
            return {"agent": name, "report": f"（{name} 恢复失败：转写损坏）", "citations": [], "error": "corrupt transcript"}
        pending_ids = {c.id for m in msgs if m.is_tool_call_request for c in m.tool_calls}
        answered = {m.tool_call_id for m in msgs if m.role is Role.TOOL and m.tool_call_id}
        for m in state.messages:
            if m.role is Role.TOOL and m.tool_call_id in pending_ids and m.tool_call_id not in answered:
                msgs.append(m)
                answered.add(m.tool_call_id)
        sub_state = ConversationState(messages=msgs)
        sub_loop = ReActLoop(self.services, sub_spec, self.events)
        try:
            sub_result = await sub_loop.run(sub_state, ctx, budget, subject=subject)
        except ApprovalRequired:
            self._save_supervisor_state(
                state,
                reports=list(saved.get("reports", [])),
                handoffs=list(saved.get("handoffs", [])),
                inflight={
                    "agent": name,
                    "instruction": str(inflight.get("instruction", "")),
                    "round": int(inflight.get("round", 1)),
                    "fanout": bool(inflight.get("fanout")),
                    "fanout_siblings": list(inflight.get("fanout_siblings") or []),
                    "messages": _msgs_to_json(sub_state.messages),
                },
                next_round=int(inflight.get("round", 1)),
            )
            raise
        state.rolling_summary = sub_state.rolling_summary or state.rolling_summary
        return {"agent": name, "report": sub_result.final.content, "citations": sub_result.citations}

    async def _run_fanout(
        self,
        fanout: list[dict[str, Any]],
        state: ConversationState,
        ctx: Any,
        budget: LoopBudget,
        *,
        subject: str,
        round_no: int,
        reports: list[dict[str, Any]],
        prior_handoffs: list[dict[str, Any]],
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """并发执行一批子代理；单个失败降级为错误报告，不拖垮整批。

        `reports`/`prior_handoffs` 是前几轮累积的编排进度（中-7）：停车快照必须
        携带它们，否则恢复后的整合在缺失关键专家输入下作答、handoff 记录丢失。
        来源引用由共享台账（pool）自动收集，不再经返回值聚合。
        """
        assignments: list[tuple[str, AgentSpec, str]] = []
        for item in fanout[: self.max_parallel]:
            if not isinstance(item, dict):
                continue
            name = str(item.get("agent", ""))
            sub_spec = self.subagents.get(name)
            if sub_spec is None:
                continue
            assignments.append((name, sub_spec, str(item.get("instruction") or "")))
        instructions = {name: instruction for name, _spec, instruction in assignments}
        for name, _spec, _instruction in assignments:
            await self.events.emit(
                EventType.HANDOFF,
                {
                    "to": name,
                    "instruction": truncate_text(instructions.get(name, ""), 300),
                    "parallel": True,
                    "round": round_no,
                },
            )
        handoffs = [{"to": name, "round": round_no, "parallel": True} for name, _s, _i in assignments]

        async def run_one(name: str, sub_spec: AgentSpec, instruction: str) -> dict[str, Any]:
            # 转交指令注入子代理的消息副本（全库核对一 中-11：原实现 instruction 只进
            # 事件与 handoffs 记录，子代理拿到的是原会话副本、直接回答原始问题——
            # "分类转交专家"名存实亡）
            sub_state = ConversationState(messages=self._instructed_messages(state.messages, instruction))
            sub_loop = ReActLoop(self.services, sub_spec, self.events)
            try:
                sub_result = await sub_loop.run(sub_state, ctx, budget, subject=subject)
                return {"agent": name, "report": sub_result.final.content, "citations": sub_result.citations, "error": None}
            except ApprovalRequired as exc:
                # 审批停车必须上抛（全库核对二 高-5：原被下方 except Exception 吞成
                # "执行失败"报告——危险工具的审批门在 fanout 路径形同虚设）。快照
                # 在途转写供恢复续跑；其余并发子代理标记中断。
                exc.park_snapshot = {  # type: ignore[attr-defined]
                    "agent": name,
                    "instruction": instruction,
                    "round": round_no,
                    "fanout": True,
                    "fanout_siblings": [n for n, _s, _i in assignments if n != name],
                    "messages": _msgs_to_json(sub_state.messages),
                }
                raise
            except (LLMBudgetExceededError, RunCancelled):
                # 预算/取消不是"单专家失败"（全库核对五 中-6）：吞成错误报告会让
                # run 在预算耗尽后继续整合调用并以 completed 收场——README「预算
                # 硬约束」对 supervisor 路径失效。原样上抛终态化。
                raise
            except Exception as exc:  # noqa: BLE001 - 单专家失败不影响整批
                return {"agent": name, "report": f"（{name} 执行失败：{exc}）", "citations": [], "error": str(exc)}

        # gather 不收敛兄弟任务（全库核对四 高-3）：一个子代理抛 ApprovalRequired 时
        # gather 立即上抛使 run 停车，其余子任务按 asyncio 语义不会被取消——成为孤儿
        # 继续调模型、执行带副作用的工具，其再次撞审批门还会覆盖停车快照。改为
        # FIRST_EXCEPTION 等待：首个失败（停车）后先取消并收敛其余兄弟任务，再上抛。
        tasks = [
            asyncio.create_task(run_one(name, spec, instruction or "协助完成用户请求")) for name, spec, instruction in assignments
        ]
        first_failure: BaseException | None = None
        pending = set(tasks)
        results: list[dict[str, Any]] = []
        try:
            while pending:
                done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_EXCEPTION)
                for task in done:
                    if task.cancelled():
                        continue
                    exc = task.exception()
                    if exc is None:
                        results.append(task.result())
                    elif first_failure is None:
                        first_failure = exc
                        # 停车即收敛：取消其余兄弟并等它们落地，杜绝停车/取消后的孤儿执行
                        for other in pending:
                            other.cancel()
                        if pending:
                            await asyncio.gather(*pending, return_exceptions=True)
                        pending = set()
        except asyncio.CancelledError:
            # run 级取消命中本段：在途子任务一并收敛，不留孤儿
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise
        if first_failure is not None:
            if isinstance(first_failure, ApprovalRequired):
                snapshot = getattr(first_failure, "park_snapshot", None)
                if snapshot is not None:
                    # 并发命中审批门的兄弟会互相覆盖快照——收敛后以首个停车者为权威
                    # 重写；reports/handoffs 携带前几轮累积进度（中-7，原先硬编码空表
                    # 丢掉已完成专家的报告）。
                    self._save_supervisor_state(
                        state,
                        reports=list(reports),
                        handoffs=[*prior_handoffs, *handoffs],
                        inflight=snapshot,
                        next_round=round_no,
                    )
            raise first_failure
        batch_reports = list(results)
        return batch_reports, handoffs

    @staticmethod
    def _instructed_messages(messages: list[Message], instruction: str) -> list[Message]:
        """把主管的转交指令并入最后一条用户消息（消息副本，不影响父会话）。

        放 USER 位而非追加 SYSTEM——子代理的召回 query、缓存 key、"最后一条
        用户消息"判定都以它为准，指令应参与这些路径；只改副本不污染原会话。
        """
        if not instruction.strip():
            return list(messages)
        out = list(messages)
        for index in range(len(out) - 1, -1, -1):
            if out[index].role is Role.USER:
                out[index] = out[index].model_copy(update={"content": f"{out[index].content}\n\n[主管指令] {instruction}"})
                break
        return out

    async def _decide(self, goal: str, reports: list[dict[str, Any]], budget: LoopBudget) -> dict[str, Any]:
        # 职责边界声明（面试点 #3）：roster 展示每个子代理的边界——description
        # （职责）+ tools（允许清单，None = 全部可见工具）——主管按边界派发，
        # 不把请求转给职责外的专家（防聊天爆炸的第一道闸：边界清晰才不重复转交）
        roster = "\n".join(
            f"- {s.name}（职责：{s.description or (s.system_prompt.splitlines() or ['(专家子代理)'])[0][:80]}"
            f"；工具：{'全部可见工具' if not s.tools else '、'.join(s.tools)}）"
            for s in self.subagents.values()
        )
        system = (
            f"{self.spec.system_prompt or PERSONA_FALLBACK}\n\n可用子代理：\n{roster}\n\n"
            "请输出 JSON（三选一）：\n"
            '1. 单专家顺序转交：{"agent": "子代理名", "instruction": "给它的具体任务"}\n'
            '2. 并行派发（多个专家互不依赖时）：{"fanout": [{"agent": "kb_qa", "instruction": "..."},'
            ' {"agent": "customer_service", "instruction": "..."}]}\n'
            '3. 收集到的报告已足够：{"final": true}\n只输出 JSON。'
        )
        conversation = "\n\n".join(f"[{r['agent']} 的报告]\n{truncate_text(r['report'], 600)}" for r in reports) or "（尚无报告）"
        messages = [
            Message(role=Role.SYSTEM, content=system),
            user_message(f"用户请求：{goal}\n\n已收到的报告：\n{conversation}"),
        ]
        raw_outputs: list[str] = []
        for _attempt in (1, 2):
            message = await self.call_model(messages=messages, tool_schemas=[], budget=budget, stream_events=False)
            raw_outputs.append(message.content or "")
            data = extract_json(message.content)
            if isinstance(data, dict):
                if data.get("final"):
                    return {"final": True}
                fanout = data.get("fanout")
                if isinstance(fanout, list) and any(
                    isinstance(item, dict) and str(item.get("agent", "")) in self.subagents for item in fanout
                ):
                    return data
                if str(data.get("agent", "")) in self.subagents:
                    return data
            # 纠正轮带上模型的上一轮原文（全库核对五 低-13，与 _make_plan 同款）
            messages.append(Message(role=Role.ASSISTANT, content=message.content or "（空输出）"))
            messages.append(
                Message(
                    role=Role.USER, content='输出必须是 JSON，如 {"agent":"kb_qa","instruction":"查询退货政策"} 或 {"final":true}'
                )
            )
        # 弱模型兜底：两次修正后仍拿不到合法 JSON 时，从原文（含第一次尝试）
        # 中捞子代理名——明确提到哪个专家就转交哪个，避免多智能体编排静默
        # 塌缩成单代理直答。提及多个/零个才退回 final:true 整合现有报告。
        for text in reversed(raw_outputs):
            hits = [name for name in self.subagents if name in text]
            if len(hits) == 1:
                return {"agent": hits[0], "instruction": goal, "salvaged": True}
        return {"final": True}  # degrade: integrate whatever we have

    async def _integrate(
        self,
        state: ConversationState,
        budget: LoopBudget,
        reports: list[dict[str, Any]],
        pool: EvidencePool,
        subject: str,
        ctx: Any = None,
    ) -> Message:
        budget.check()  # 整合前先查预算（全库核对五 中-6）：预算耗尽不得再调模型
        if not reports:
            # Nothing delegated: answer directly with a react turn.
            fallback = ReActLoop(self.services, self.spec, self.events)
            # 台账传给兜底循环：直答路径的引用不丢（原先只返回 .final，citations 恒空）；
            # 发起者身份与知识库绑定一并透传——兜底直答的检索作用域与正常路径一致
            # （多租户隔离：原 _StubContext.principal 恒 None，兜底路径的检索曾绕过
            # 租户作用域与服务层权限检查）
            stub = _StubContext(
                pool,
                principal=getattr(ctx, "principal", None),
                kbs=tuple(getattr(ctx, "kbs", ()) or ()),
            )
            return (await fallback.run(state, stub, budget, subject=subject)).final
        digest = "\n\n".join(f"【{r['agent']}】{r['report']}" for r in reports)
        from ..grounding import KEEP_INDEX_RULE

        # 冲突仲裁（面试点 #2）：多个专家报告结论冲突时——先显式指出差异
        # （"资料 A 说…资料 B 说…"），再按来源权威性裁决；无法裁决时如实告知
        # 分歧给用户选择，而不是静默选边或把矛盾揉成一句含糊话。
        many_reports = len(reports) > 1
        integrate_rules = "整合规则：以用户视角直接回答，不要提及'子代理'或'报告'等内部过程。\n" + (
            "冲突处理：专家结论相互矛盾时，先分别列出各来源的说法（标出差异点），"
            "再按来源权威性（官方政策 > 通用知识 > 推测）给出倾向性结论并说明依据；"
            "无法判定时明确告知用户存在分歧及各自来源，由用户决定——不可静默选边。\n"
            if many_reports
            else ""
        )
        messages, _cb, _s, _ids = await self.services.context_builder.build(
            system=[
                Message(
                    role=Role.SYSTEM,
                    content=(
                        f"{self.spec.system_prompt or PERSONA_FALLBACK}\n\n"
                        f"{integrate_rules}"
                        f"{self.grounding_rules()}\n{KEEP_INDEX_RULE}"
                    ),
                )
            ],
            history=state.messages,
            tool_schemas=[],
            knowledge_block=f"专家结果（供整合）：\n{digest}",
        )
        messages.append(user_message("请基于以上专家结果给出最终回答。"))
        message = await self.call_model(messages=messages, tool_schemas=[], budget=budget)
        state.add(message)
        await self.events.emit(
            EventType.MESSAGE_COMPLETED,
            {"content": message.content, "citations": pool.citations(), "handoffs": [r["agent"] for r in reports]},
        )
        return message


class _StubContext:
    """Placeholder tool context when the supervisor answers without delegation."""

    def __init__(self, evidence: Any = None, *, principal: Any = None, kbs: tuple[str, ...] = ()) -> None:
        self.evidence = evidence  # 与主管共享证据台账（直答路径引用不丢）
        # 发起者身份与知识库绑定（多租户隔离）：兜底直答的检索作用域与正常路径一致
        self.principal = principal
        self.kbs = kbs

    approved: set[str] = set()
    scratchpad: dict = {}

    def __getattr__(self, item: str) -> Any:
        return None


def build_loop(
    services: LoopServices, spec: AgentSpec, events: EventEmitter, subagents: dict[str, AgentSpec] | None = None
) -> BaseLoop:
    if spec.mode == "plan_execute":
        return PlanExecuteLoop(services, spec, events)
    if spec.mode == "supervisor":
        return SupervisorLoop(services, spec, events, subagents or {})
    return ReActLoop(services, spec, events)


__all__ = [
    "BaseLoop",
    "ConversationState",
    "LoopBudget",
    "LoopResult",
    "LoopServices",
    "PlanExecuteLoop",
    "ReActLoop",
    "SupervisorLoop",
    "build_loop",
]
