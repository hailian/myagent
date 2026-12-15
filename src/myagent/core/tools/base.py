"""Tool abstraction and registry: schema, permissions, approval gate, execution.

A tool is anything with a name, a JSON Schema for its arguments and an async
``execute``. The registry is the single place where model-requested calls are
checked against the caller's permissions and the approval policy before they
run, which keeps authorization out of individual tools.
"""

from __future__ import annotations

import asyncio
import contextvars
import functools
import hashlib
import inspect
import logging
import threading
import time
from abc import ABC, abstractmethod
from collections import OrderedDict
from collections.abc import Callable, Iterable
from contextvars import ContextVar
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, create_model

from ...errors import (
    ApprovalRequired,
    ToolError,
    ToolNotFoundError,
    ToolPermissionDeniedError,
    ToolTimeoutError,
)
from ...security.permissions import RISK_PERMISSIONS, Principal, has_permission
from ...security.redact import redact_mapping
from ...utils import json_dumps, parse_tool_arguments, truncate_text
from ..types import ToolCall

logger = logging.getLogger(__name__)


# 协作式取消信号（全库核对七 中-7）：工作线程里的同步工具（python_execute 的进程等待
# 循环等）可经 current_cancel_event() 读到本次调用的 threading.Event——await 被取消
# （run 取消 / 工具超时）时由 FunctionTool.execute 置位。asyncio 只能取消 await，
# 取消不了线程与子进程；没有这个信号，模型代码会一直跑到自然结束（实测取消 run 后
# 心跳文件仍推进 12 秒并照常写工作区）。
_CANCEL_EVENT: ContextVar[threading.Event | None] = ContextVar("myagent_tool_cancel", default=None)


def current_cancel_event() -> threading.Event | None:
    """当前这次工具调用的取消信号（在工作线程内读取）；不经 FunctionTool 调度时为 None。"""
    return _CANCEL_EVENT.get()


class RiskLevel(StrEnum):
    SAFE = "safe"  # pure computation, no side effects, no I/O
    READ = "read"  # reads external systems
    WRITE = "write"  # mutates external systems (reversible)
    DANGEROUS = "dangerous"  # irreversible / costly: refunds, deletes, messages to third parties


class ToolAnnotations(BaseModel):
    """Mirrors MCP tool annotations so remote and local tools look alike."""

    title: str | None = None
    read_only_hint: bool | None = None
    destructive_hint: bool | None = None
    idempotent_hint: bool | None = None
    open_world_hint: bool | None = None


class Artifact(BaseModel):
    kind: str = "file"  # file | image | table | link
    name: str
    path: str | None = None
    url: str | None = None
    mime: str | None = None


class ToolResult(BaseModel):
    output: str  # what the model sees
    data: Any = None  # structured payload for UIs / callers
    error: str | None = None
    success: bool = True
    artifacts: list[Artifact] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)

    @classmethod
    def ok(cls, output: str, *, data: Any = None, artifacts: list[Artifact] | None = None, **metadata: Any) -> ToolResult:
        return cls(output=output, data=data, artifacts=artifacts or [], metadata=metadata)

    @classmethod
    def failed(cls, error: str, *, output: str | None = None, **metadata: Any) -> ToolResult:
        return cls(output=output or f"Error: {error}", error=error, success=False, metadata=metadata)


class ToolContext(BaseModel):
    """Everything a tool may know about the call it is executing."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    run_id: str = ""
    session_id: str = ""
    user_id: str = ""
    agent: str | None = None
    principal: Principal | None = None
    # 知识库绑定（多租户检索隔离）：runner 从 agent spec 注入；检索类工具透传服务，
    # 模型的 kb 参数只能在此集合内收窄
    kbs: tuple[str, ...] = ()
    scratchpad: dict[str, Any] = Field(default_factory=dict)  # working memory shared with the agent
    approved: set[str] = Field(default_factory=set)  # tool_call ids approved by a human
    services: Any = None  # service container (knowledge base, memory, workspace...), set by the runtime
    # run 级证据台账（core/provenance.py）：检索类工具先登记再按台账编号渲染，
    # 循环最终引用直接取台账；直调（无 runner）为 None，工具就地新建局部台账
    evidence: Any = None
    # 写操作幂等键（面试缺口 #7）：业务工具声明幂等键后，同一 run 内重复键
    # 直接回放上次结果，不真正执行；None 时注册表回退按 (工具, 参数) 指纹判重
    idempotency_key: str | None = None

    @property
    def subject(self) -> str:
        return self.user_id or (self.principal.subject if self.principal else "anonymous")


def coerce_result(value: Any) -> ToolResult:
    if isinstance(value, ToolResult):
        return value
    if isinstance(value, str):
        return ToolResult.ok(value)
    return ToolResult.ok(json_dumps(value), data=value)


class BaseTool(ABC):
    name: str = ""
    description: str = ""
    parameters: dict[str, Any] = {"type": "object", "properties": {}}
    timeout_s: float = 30.0
    risk_level: RiskLevel = RiskLevel.READ
    required_permissions: tuple[str, ...] = ()
    annotations: ToolAnnotations | None = None
    category: str = "general"
    source: str = "builtin"  # builtin | custom | mcp:<server>
    # 逐工具审批覆盖（全库核对一 中-15）：True=无论全局策略如何都需人工审批；
    # None=按 registry.approval_policy 由风险级别决定
    approval: bool | None = None

    def to_openai(self) -> dict[str, Any]:
        return {
            "type": "function",
            "function": {"name": self.name, "description": self.description, "parameters": self.parameters},
        }

    def permissions(self) -> tuple[str, ...]:
        return (RISK_PERMISSIONS[self.risk_level.value], *self.required_permissions)

    def summary(self, arguments: dict[str, Any]) -> str:
        """Short human-readable line used in audit records and approval prompts."""
        return f"{self.name}({truncate_text(json_dumps(arguments), 200)})"

    async def run(self, arguments: dict[str, Any], ctx: ToolContext) -> ToolResult:
        """Validate, execute and normalize; tool exceptions become failed results.

        This is the safe entry point whether a tool is called by the registry,
        the MCP server or tests: ``execute`` implementations may simply raise.
        """
        try:
            return coerce_result(await self.execute(**arguments))
        except Exception as exc:  # noqa: BLE001 - tools signal failure by raising
            return ToolResult.failed(f"{exc.__class__.__name__}: {exc}")

    @abstractmethod
    async def execute(self, **kwargs: Any) -> ToolResult | str | dict[str, Any] | list[Any]:
        """Run the tool. Raise to signal a failure (the registry converts it)."""

    async def aclose(self) -> None:  # noqa: B027 - optional hook, not a required protocol
        """Release resources held by the tool (MCP sessions, files...)."""


def _model_from_signature(fn: Callable[..., Any]) -> type[BaseModel]:
    """Build a pydantic model from a function's signature (type hints → schema)."""
    fields: dict[str, Any] = {}
    for name, param in inspect.signature(fn).parameters.items():
        if name == "ctx" or param.kind in (param.VAR_POSITIONAL, param.VAR_KEYWORD):
            continue
        annotation = param.annotation if param.annotation is not inspect.Parameter.empty else Any
        default = ... if param.default is inspect.Parameter.empty else param.default
        fields[name] = (annotation, default)
    return create_model(f"{fn.__name__.title().replace('_', '')}Args", **fields)


class FunctionTool(BaseTool):
    """Wrap a typed Python function as a tool.

    The function may take a ``ctx`` parameter (injected :class:`ToolContext`);
    every other parameter becomes a schema property. Blocking functions run in
    a worker thread so tool I/O never blocks the event loop.
    """

    def __init__(
        self,
        fn: Callable[..., Any],
        *,
        name: str | None = None,
        description: str | None = None,
        timeout_s: float | None = None,
        risk_level: RiskLevel | str = RiskLevel.READ,
        permissions: Iterable[str] = (),
        annotations: ToolAnnotations | None = None,
        category: str = "custom",
        approval: bool | None = None,
        executor: Any | None = None,
    ) -> None:
        self.fn = fn
        self.name = name or fn.__name__
        self.description = description or (inspect.getdoc(fn) or "").strip().split("\n")[0] or self.name
        self._takes_ctx = "ctx" in inspect.signature(fn).parameters
        self.args_model = _model_from_signature(fn)
        schema = self.args_model.model_json_schema()
        schema.pop("title", None)
        self.parameters = schema
        self.timeout_s = timeout_s if timeout_s is not None else 30.0
        self.risk_level = RiskLevel(risk_level)
        self.required_permissions = tuple(permissions)
        self.approval = approval
        self.annotations = annotations
        self.category = category
        self.source = "custom" if category == "custom" else "builtin"
        self._is_async = inspect.iscoroutinefunction(fn) or callable(fn) and inspect.iscoroutinefunction(fn.__call__)
        # 专用执行器（全库核对七 中-6）：任何带 ``submit`` 的 ThreadPoolExecutor 同类对象。
        # 长时间占用线程的同步工具（python_execute 的进程等待）原先与全部同步工具共用
        # asyncio 默认线程池 min(32, cpu+4)——默认池打满即饿死 calculator/嵌入/向量库/记忆。
        self._executor = executor

    async def run(self, arguments: dict[str, Any], ctx: ToolContext) -> ToolResult:
        try:
            args = self.args_model.model_validate(arguments)
        except Exception as exc:  # pydantic.ValidationError → let the model fix its arguments
            return ToolResult.failed(f"invalid arguments for '{self.name}': {exc}")
        call_args = args.model_dump()
        if self._takes_ctx:
            call_args["ctx"] = ctx
        return await super().run(call_args, ctx)

    async def execute(self, **kwargs: Any) -> ToolResult | str | dict[str, Any] | list[Any]:
        if self._is_async:
            return await self.fn(**kwargs)
        # never block the event loop. 同步函数跑在线程里：发布取消信号并把 contextvar
        # 带进线程（to_thread / run_in_executor 调用时都会复制当前上下文）。
        cancel_event = threading.Event()
        token = _CANCEL_EVENT.set(cancel_event)
        try:
            if self._executor is not None:
                # run_in_executor 不复制上下文（to_thread 复制）：显式带上，取消信号才进得了线程
                future = asyncio.get_running_loop().run_in_executor(
                    self._executor, contextvars.copy_context().run, functools.partial(self.fn, **kwargs)
                )
            else:
                future = asyncio.to_thread(self.fn, **kwargs)
            try:
                return await future
            except asyncio.CancelledError:
                # await 被取消不等于线程停下来：通知工作线程自行收场（杀子进程等）
                cancel_event.set()
                raise
        finally:
            _CANCEL_EVENT.reset(token)


def tool(
    fn: Callable[..., Any] | None = None,
    *,
    name: str | None = None,
    description: str | None = None,
    timeout_s: float | None = None,
    risk_level: RiskLevel | str = RiskLevel.READ,
    permissions: Iterable[str] = (),
    annotations: ToolAnnotations | None = None,
    category: str = "custom",
    approval: bool | None = None,
    executor: Any | None = None,
) -> Any:
    """Decorator turning a typed function into a :class:`FunctionTool`."""

    def wrap(f: Callable[..., Any]) -> FunctionTool:
        return FunctionTool(
            f,
            name=name,
            description=description,
            timeout_s=timeout_s,
            risk_level=risk_level,
            permissions=permissions,
            annotations=annotations,
            category=category,
            approval=approval,
            executor=executor,
        )

    return wrap(fn) if fn is not None else wrap


# Failure classes → (audit status, whether the message is safe to show the model as-is)
_STRICT_ERRORS: dict[str, type[Exception]] = {
    "denied": ToolPermissionDeniedError,
    "timeout": ToolTimeoutError,
    "unknown_tool": ToolNotFoundError,
}


class ToolRegistry:
    def __init__(
        self,
        *,
        approval_policy: str = "dangerous",  # never | dangerous | write_and_dangerous
        hide_unauthorized: bool = True,
        metrics: Any | None = None,
        disabled: Iterable[str] = (),
        idempotent_replay_window_s: float = 60.0,
    ) -> None:
        self.approval_policy = approval_policy
        self.hide_unauthorized = hide_unauthorized
        # 工具调用审计不走 listener（全库核对五 死代码清理：定义后全仓无传参方，
        # 生产审计经 runner._attach_audit 订阅 TOOL_RESULT 事件落库）
        self.metrics = metrics
        # 运维禁用清单（全库核对七 中-4）：MYAGENT_TOOLS__DISABLED 原先零消费方——
        # 配了禁用沙箱/外联工具照常注册执行。注册期跳过（含 MCP 后续注册）+ 调用期
        # 拒绝，两处都认；禁用名单里的工具即使被别处直接塞进 _tools 也调不动。
        self.disabled: set[str] = set(disabled)
        # 工具调用幂等（面试缺口 #7）：弱模型经常调同一工具两次（幻觉重复调用、
        # 或同一 turn 发两个等价 call）。窗口内同工具同参数（若工具声明幂等键则以
        # 键为准）直接回放上次结果——写操作（退款/发邮件）不再产生第二次副作用。
        # 只回放成功结果：失败重试是模型自纠错的正常路径，回放失败会把瞬时故障
        # 伪装成确定结论。窗口 0 关闭。键含 (会话, 主体) 防跨会话串答。
        self.idempotent_replay_window_s = idempotent_replay_window_s
        self._replay: OrderedDict[tuple[str, str, str], tuple[float, ToolResult]] = OrderedDict()
        self._tools: dict[str, BaseTool] = {}

    # ───────────────────────── registration ─────────────────────────
    def register(self, item: BaseTool | Callable[..., Any], *, replace: bool = False, **kwargs: Any) -> BaseTool:
        item = item if isinstance(item, BaseTool) else FunctionTool(item, **kwargs)
        if not item.name:
            raise ValueError("tools need a name")
        if item.name in self.disabled:
            logger.info("tool '%s' is disabled by configuration (MYAGENT_TOOLS__DISABLED) — not registered", item.name)
            return item
        if item.name in self._tools and not replace:
            raise ValueError(f"tool '{item.name}' is already registered")
        self._tools[item.name] = item
        return item

    def register_all(self, items: Iterable[BaseTool | Callable[..., Any]], *, replace: bool = False) -> None:
        for item in items:
            self.register(item, replace=replace)

    def unregister(self, name: str) -> None:
        self._tools.pop(name, None)

    # ───────────────────────── lookup ─────────────────────────
    def get(self, name: str) -> BaseTool | None:
        return self._tools.get(name)

    def names(self) -> list[str]:
        return sorted(self._tools)

    def all(self) -> list[BaseTool]:
        return [self._tools[name] for name in sorted(self._tools)]

    def authorized(self, principal: Principal | None, item: BaseTool) -> bool:
        return all(has_permission(principal, perm) for perm in item.permissions())

    def visible(self, principal: Principal | None = None, names: Iterable[str] | None = None) -> list[BaseTool]:
        """Tools the caller may use, optionally restricted to ``names``."""
        wanted = set(names) if names is not None else set(self._tools)
        items = [self._tools[n] for n in sorted(wanted) if n in self._tools]
        if self.hide_unauthorized:
            items = [item for item in items if self.authorized(principal, item)]
        return items

    def to_openai(self, principal: Principal | None = None, names: Iterable[str] | None = None) -> list[dict[str, Any]]:
        return [item.to_openai() for item in self.visible(principal, names)]

    def requires_approval(self, item: BaseTool) -> bool:
        if item.approval is not None:
            return item.approval  # 逐工具覆盖优先于全局策略（全库核对一 中-15）
        level = item.risk_level.value
        if level == "dangerous":
            return self.approval_policy in ("dangerous", "write_and_dangerous")
        return level == "write" and self.approval_policy == "write_and_dangerous"

    def describe(self, principal: Principal | None = None) -> list[dict[str, Any]]:
        return [
            {
                "name": item.name,
                "description": item.description,
                "parameters": item.parameters,
                "risk_level": item.risk_level.value,
                "permissions": list(item.permissions()),
                "category": item.category,
                "source": item.source,
                "timeout_s": item.timeout_s,
                "annotations": item.annotations.model_dump(exclude_none=True) if item.annotations else None,
                "requires_approval": self.requires_approval(item),
                "authorized": self.authorized(principal, item),
            }
            for item in self.all()
        ]

    # ───────────────────────── execution ─────────────────────────
    async def invoke(
        self,
        call: ToolCall | str,
        arguments: dict[str, Any] | str | None = None,
        ctx: ToolContext | None = None,
        *,
        strict: bool = False,
    ) -> ToolResult:
        """Execute one tool call.

        In model mode (``strict=False``) every failure — unknown tool, bad
        arguments, permission, timeout, exception — comes back as a failed
        :class:`ToolResult` so the agent can correct itself. With
        ``strict=True`` (manual invocations from the API) the same failures raise.
        """
        ctx = ctx or ToolContext()
        if isinstance(call, str):
            call = ToolCall(name=call, arguments=parse_tool_arguments(arguments) or {})
        record: dict[str, Any] = {
            "tool": call.name,
            "arguments": redact_mapping(call.arguments),
            "tool_call_id": call.id,
            "run_id": ctx.run_id,
            "session_id": ctx.session_id,
            "subject": ctx.subject,
            "agent": ctx.agent,
        }
        started = time.perf_counter()
        status = "ok"
        item: BaseTool | None = None
        try:
            if call.name in self.disabled:
                raise ToolPermissionDeniedError(f"tool '{call.name}' is disabled by configuration (MYAGENT_TOOLS__DISABLED)")
            item = self._tools.get(call.name)
            if item is None:
                # 可用清单按调用者权限过滤（全库核对六 低项）：`hide_unauthorized`
                # 让未授权工具不出现在 schema 里，但原先的报错文本把全量工具名
                # 回给低权限主体——viewer 的 schema 只有 get_order，模型幻觉一个
                # 工具名后却从错误文本看到 process_refund 等全部工具。
                visible = [name for name in self.names() if self.authorized(ctx.principal, self._tools[name])]
                raise LookupError(f"unknown tool '{call.name}'. Available tools: {', '.join(visible) or 'none'}")
            missing = [perm for perm in item.permissions() if not has_permission(ctx.principal, perm)]
            if missing:
                raise ToolPermissionDeniedError(
                    f"tool '{item.name}' requires permission '{missing[0]}'",
                    details={"missing": missing, "subject": ctx.subject},
                )
            # strict=True means a human is calling directly via the API — that call
            # *is* the approval; the gate exists for model-initiated calls.
            if strict:
                ctx.approved.add(call.id)
            elif self.requires_approval(item) and call.id not in ctx.approved:
                # Control-flow signal for the agent loop: persist state, ask a human, resume later.
                raise ApprovalRequired(call, reason=f"'{item.name}' is a {item.risk_level.value} operation")
            args = call.arguments
            if call.raw_arguments is not None:
                args = parse_tool_arguments(call.raw_arguments)
            if args is None:
                # 参数不是合法 JSON（max_tokens 截断 / 弱模型输出）是模型可自纠错
                # 的输入错误（全库核对五 高-2）：原先 raise ValueError 不在任何
                # except 元组里——穿透 run_tools 让整个 run failed，模型零自纠错
                # 机会（README「失败回传模型自纠错」对该分支不成立）。模型模式返回
                # failed 结果并给修正指引；strict（人工直调）仍抛 ToolError。
                message = "tool arguments are not valid JSON — re-emit the complete call with a single valid JSON object"
                if strict:
                    self._finish(record, started, "error")
                    raise ToolError(message)
                result = ToolResult.failed(message)
            else:
                replayed = self._replay_lookup(item.name, args, ctx) if not strict else None
                if replayed is not None:
                    # 幂等回放（#7）：窗口内同工具同参数（若声明幂等键则以键为准）
                    # 直接回放上次成功结果，不真正执行——写操作不再产生第二次副作用。
                    result = replayed
                    record["status"] = "ok"
                    record["output"] = truncate_text(result.output, 2000)
                    self._finish(record, started, "ok")
                    return result
                # A cancelled to_thread() worker cannot be stopped outright; tools
                # that spawn processes/queries clean up on CancelledError themselves.
                async with asyncio.timeout(item.timeout_s):
                    result = await item.run(args, ctx)  # tool exceptions arrive as failed results
        except ApprovalRequired:
            raise
        except (LookupError, ToolPermissionDeniedError, TimeoutError) as exc:
            status, message = self._classify(exc, item.timeout_s if item is not None else None)
            record["error"] = message[:500]
            if strict:
                self._finish(record, started, status)
                raise self._strict_error(status, message) from exc
            result = ToolResult.failed(message)
        if not result.success and status == "ok":
            status, record["error"] = "error", (result.error or result.output)[:500]
        record["status"] = status
        record["output"] = truncate_text(result.output, 2000)
        if result.success:
            # 幂等记忆（#7）：成功结果进入重放窗口，供窗口内重复调用回放。
            # 失败不记——模型自纠错阶段的重复调用是正常路径（全库核对七 fix）。失败
            # 记进去会把瞬时故障（超时/服务端 5xx）固化为回放缓存里的确定结论。
            self._replay_record(item.name, args, ctx, result)
        self._finish(record, started, status)
        return result

    def _replay_key(self, name: str, args: dict[str, Any], ctx: ToolContext) -> tuple[str, str, str]:
        """幂等判重键：(工具, 会话/主体, 指纹/业务键)——不同会话不串，隔离优先。

        指纹优先取业务幂等键（调用方显式传 ``idempotency_key``，写操作工具的
        必填参数），否则按参数哈希（框架级兜底）。
        """
        key = ctx.idempotency_key or args.get("idempotency_key")
        fingerprint = key if isinstance(key, str) and key else hashlib.sha256(json_dumps(args).encode()).hexdigest()
        scope = ctx.run_id or ctx.session_id or ctx.subject
        return (name, scope, fingerprint)

    def _replay_lookup(self, name: str, args: dict[str, Any], ctx: ToolContext) -> ToolResult | None:
        if self.idempotent_replay_window_s <= 0:
            return None
        entry = self._replay.get(self._replay_key(name, args, ctx))
        if entry is None:
            return None
        ts, result = entry
        if time.monotonic() - ts > self.idempotent_replay_window_s:
            self._replay.pop(self._replay_key(name, args, ctx), None)
            return None
        logger.debug("tool call replayed: %s(ctx=%s) — window hit", name, ctx.run_id or ctx.session_id)
        return result

    def _replay_record(self, name: str, args: dict[str, Any], ctx: ToolContext, result: ToolResult) -> None:
        if self.idempotent_replay_window_s <= 0:
            return
        self._replay[self._replay_key(name, args, ctx)] = (time.monotonic(), result)
        # 窗口长度即容量上限（键随到期回收），超限兜底丢最旧
        while len(self._replay) > 4096:
            self._replay.popitem(last=False)

    @staticmethod
    def _classify(exc: Exception, timeout_s: float | None) -> tuple[str, str]:
        if isinstance(exc, ToolPermissionDeniedError):
            return "denied", f"permission denied: {exc.message}"
        if isinstance(exc, LookupError):
            return "unknown_tool", str(exc)
        if isinstance(exc, TimeoutError):
            return "timeout", f"tool call timed out after {timeout_s if timeout_s is not None else '?'}s"
        return "error", f"{exc.__class__.__name__}: {exc}"

    @staticmethod
    def _strict_error(status: str, message: str) -> Exception:
        error_cls = _STRICT_ERRORS.get(status)
        return error_cls(message) if error_cls else ToolError(message)

    def _finish(self, record: dict[str, Any], started: float, status: str) -> None:
        if self.metrics is not None:
            labels = {"tool": record["tool"], "status": status}
            self.metrics.incr("tool_calls_total", labels)
            self.metrics.observe("tool_latency_seconds", {"tool": record["tool"]}, time.perf_counter() - started)


__all__ = [
    "Artifact",
    "BaseTool",
    "FunctionTool",
    "RiskLevel",
    "ToolAnnotations",
    "ToolContext",
    "ToolRegistry",
    "ToolResult",
    "coerce_result",
    "tool",
]
