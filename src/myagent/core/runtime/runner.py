"""AgentRunner: session/run lifecycle around the execution loops.

Responsibilities (the "backend engineering" seam of the kernel):

* sessions — append-only message history per conversation, persisted through a
  pluggable :class:`SessionStore` (in-memory for tests, DB for the server);
* runs — one execution of an agent turn with a unique id, ordered events,
  budget accounting and a terminal status;
* approval pause/resume — when a dangerous tool call needs a human, the run
  parks (``waiting_approval``) with the pending call persisted; an approve/deny
  decision resumes the very same loop without replaying the model turn;
* cancellation — cooperative checks between steps;
* memory — long-term recall before the loop, auto-extraction after it.

The API layer and the CLI both sit on top of this runner.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from ...context import bind, bind_budget
from ...core.guardrails import REFUSAL_MESSAGE
from ...errors import ApprovalRequired, RunCancelled
from ...security.permissions import Principal
from ...security.redact import redact_mapping
from ...utils import json_dumps, new_id, truncate_text
from ..agents.loops import (
    ConversationState,
    LoopBudget,
    LoopResult,
    LoopServices,
    PlanExecuteLoop,
    build_loop,
)
from ..agents.spec import AgentRegistry, AgentSpec
from ..cache import NO_CONTEXT, conversation_context_key
from ..events import AgentEvent, EventEmitter, EventType
from ..provenance import EvidencePool, resolve_citations
from ..types import Message, Role, ToolCall, Usage, tool_message, user_message

logger = logging.getLogger(__name__)


class RunStatus(StrEnum):
    RUNNING = "running"
    WAITING_APPROVAL = "waiting_approval"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


@dataclass
class RunRecord:
    id: str
    session_id: str
    agent: str
    status: RunStatus = RunStatus.RUNNING
    input: str = ""
    output: str = ""
    error: str | None = None
    pending_call: ToolCall | None = None
    citations: list[dict[str, Any]] = field(default_factory=list)
    handoffs: list[dict[str, Any]] = field(default_factory=list)
    plan: list[dict[str, Any]] = field(default_factory=list)
    usage: dict[str, Any] = field(default_factory=dict)
    routed_model: str | None = None
    # 发起者角色快照（全库核对二 低-24）：_principals 是进程内存，重启后恢复分支
    # 回落 editor——viewer 发起的危险工具 run 经"重启→审批"以 editor 权限执行。
    principal_roles: list[str] | None = None
    # 发起者租户快照（多租户检索隔离）：与角色同批持久化，审批恢复时检索作用域不变
    principal_tenant: str | None = None
    created_at: float = field(default_factory=time.time)
    finished_at: float | None = None
    events: list[AgentEvent] = field(default_factory=list)

    def public(self, *, include_events: bool = False) -> dict[str, Any]:
        data = {
            "id": self.id,
            "session_id": self.session_id,
            "agent": self.agent,
            "status": self.status.value,
            "input": self.input,
            "output": self.output,
            "error": self.error,
            "pending_call": self.pending_call.model_dump() if self.pending_call else None,
            "citations": self.citations,
            "handoffs": self.handoffs,
            "plan": self.plan,
            "usage": self.usage,
            "routed_model": self.routed_model,
            "created_at": self.created_at,
            "finished_at": self.finished_at,
        }
        if include_events:
            data["events"] = [e.model_dump(mode="json") for e in self.events]
        return data


@dataclass
class PreparedRun:
    """``prepare_run`` 的产物：run 行与用户消息已落库、事件扇出已挂，后台任务尚未启动。

    SSE 端点在开流前拿到它，准备段的任何失败都能作为普通 HTTP 错误返回（全库核对七 中-1）。
    """

    run: RunRecord
    session: SessionRecord
    loop: Any
    spec: AgentSpec
    principal: Principal
    content: str


@dataclass
class SessionRecord:
    id: str
    subject: str
    agent: str = "general"
    title: str = ""
    rolling_summary: str | None = None
    messages: list[Message] = field(default_factory=list)
    scratchpad: dict[str, Any] = field(default_factory=dict)
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)
    archived: bool = False

    def public(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "subject": self.subject,
            "agent": self.agent,
            "title": self.title or (self.messages[0].content[:40] if self.messages else ""),
            "rolling_summary": self.rolling_summary,
            "message_count": len(self.messages),
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "archived": self.archived,
        }


class SessionStore:
    """In-memory implementation of the session/run persistence interface.

    The API server swaps in the database-backed store with the same surface
    (see ``myagent/db/repository.py``); the runner only talks to this protocol.
    """

    def __init__(self) -> None:
        self._sessions: dict[str, SessionRecord] = {}
        self._runs: dict[str, RunRecord] = {}

    async def create_session(self, subject: str, agent: str, title: str = "", session_id: str | None = None) -> SessionRecord:
        record = SessionRecord(id=session_id or new_id("sess"), subject=subject, agent=agent, title=title)
        self._sessions[record.id] = record
        return record

    async def get_session(self, session_id: str) -> SessionRecord | None:
        return self._sessions.get(session_id)

    async def list_sessions(self, subject: str | None = None, include_archived: bool = False) -> list[SessionRecord]:
        items = [
            s
            for s in self._sessions.values()
            if (include_archived or not s.archived) and (subject is None or s.subject == subject)
        ]
        return sorted(items, key=lambda s: s.updated_at, reverse=True)

    async def save_session(self, session: SessionRecord) -> None:
        session.updated_at = time.time()
        self._sessions[session.id] = session

    async def delete_session(self, session_id: str) -> bool:
        return self._sessions.pop(session_id, None) is not None

    async def create_run(self, run: RunRecord) -> RunRecord:
        self._runs[run.id] = run
        return run

    async def update_run(self, run: RunRecord) -> None:
        self._runs[run.id] = run

    async def transition_run_status(self, run_id: str, from_status: str, to_status: str) -> bool:
        """条件状态迁移（全库核对一 高-3）：仅当当前状态匹配时更新，返回是否成功。

        检查与赋值之间无 await，asyncio 单线程下原子；DB 实现用条件 UPDATE。
        """
        run = self._runs.get(run_id)
        if run is None or run.status.value != from_status:
            return False
        run.status = RunStatus(to_status)
        return True

    async def get_run(self, run_id: str) -> RunRecord | None:
        return self._runs.get(run_id)

    async def list_runs(self, session_id: str | None = None, limit: int = 50, subject: str | None = None) -> list[RunRecord]:
        """List runs; ``subject`` narrows to that owner's runs（非 admin 的 API 层
        必传，防止跨租户读取，审计 P1-4）。"""
        items = []
        for run in self._runs.values():
            if session_id is not None and run.session_id != session_id:
                continue
            if subject is not None:
                session = self._sessions.get(run.session_id)
                if session is None or session.subject != subject:
                    continue
            items.append(run)
        return sorted(items, key=lambda r: r.created_at, reverse=True)[:limit]


class AgentRunner:
    def __init__(
        self,
        services: LoopServices,
        registry: AgentRegistry,
        *,
        store: SessionStore | None = None,
        memory: Any | None = None,
        approval_policy: str = "dangerous",
        max_seconds_per_run: float = 300.0,
    ) -> None:
        self.services = services
        self.agents = registry
        self.store = store or SessionStore()
        self.memory = memory or services.memory
        self.approval_policy = approval_policy
        self.max_seconds_per_run = max_seconds_per_run
        self._tasks: dict[str, asyncio.Task] = {}
        self._subscribers: dict[str, list[asyncio.Queue]] = {}
        # run → 发起者 principal（恢复时取回；终态随 done_callback 清理）
        self._principals: dict[str, Principal] = {}
        # 评测取证钩子：keep_evidence 预登记的 run 收尾时保留证据台账全文（evals 复核用
        # ——引用 dict 只带 snippet，正文 Source.text 不落库）；take_evidence 取走即清
        self._evidence_keep: set[str] = set()
        self._evidence: dict[str, EvidencePool] = {}
        # 会话持久化互斥（全库核对二 中-11）：_persist_session 的"读库→合并→写回"
        # 三步无锁时，同会话并发 run 的收尾互相踩——后写者读到旧基线、按前缀不
        # 符走全量重写，先写者的尾部消息被静默抹掉。每会话一把 asyncio.Lock。
        self._session_locks: dict[str, asyncio.Lock] = {}
        # services.registry carries the approval policy so tool gating matches.
        self.services.registry.approval_policy = approval_policy

    # ───────────────────────── SSE fan-out ─────────────────────────
    def subscribe(self, run_id: str) -> asyncio.Queue:
        """Live event stream for one run (drops the oldest entry when full)."""
        queue: asyncio.Queue = asyncio.Queue(maxsize=2000)
        self._subscribers.setdefault(run_id, []).append(queue)
        return queue

    def unsubscribe(self, run_id: str, queue: asyncio.Queue) -> None:
        queues = self._subscribers.get(run_id, [])
        if queue in queues:
            queues.remove(queue)
        if run_id in self._subscribers and not self._subscribers[run_id]:
            del self._subscribers[run_id]

    def _attach_fanout(self, emitter: Any, run_id: str) -> None:
        def sink(event: Any) -> None:
            for queue in self._subscribers.get(run_id, []):
                if queue.full():
                    with contextlib.suppress(Exception):
                        queue.get_nowait()  # drop oldest for slow consumers
                queue.put_nowait(event)

        emitter.subscribe(sink)

    def _attach_event_buffer(self, loop: Any, run: RunRecord) -> None:
        """事件缓冲（全库核对四 中-8）：环形缓冲（keep=1000）在**首次持久化之前**
        就会截断——超长流式回答的 delta 挤掉开头的 agent.started/step.started/tool.call，
        这些事件在任何存储里都不存在（重放缺口、评测 tool 计数与 OTel span 漏统计）。
        订阅 emitter 把每个事件同步记入缓冲，攒满阈值批量落库一次（写放大可控）；
        各持久化点经 `_collect_events` 合并环内 + 缓冲事件，终态/停车时尾部一并落库。
        sink 在 run 任务内联执行（emit 即 await），与该任务自身的 update_run 天然串行，
        无状态覆盖竞态。"""
        buffer: list[AgentEvent] = []
        loop.events_buffer = buffer  # type: ignore[attr-defined]

        async def sink(event: AgentEvent) -> None:
            buffer.append(event)
            if len(buffer) < 500:
                return
            self._merge_buffered_events(run, loop)
            with contextlib.suppress(Exception):
                await self.store.update_run(run)

        loop.events.subscribe(sink)  # type: ignore[attr-defined]

    def _merge_buffered_events(self, run: RunRecord, loop: Any) -> None:
        """环内 + 缓冲事件按 seq 合并进 run.events（缓冲去重清空）。"""
        buffer: list[AgentEvent] = getattr(loop, "events_buffer", [])
        by_seq: dict[int, AgentEvent] = {e.seq: e for e in run.events}
        for event in (*loop.events.events, *buffer):
            by_seq[event.seq] = event
        run.events = [by_seq[seq] for seq in sorted(by_seq)]
        persisted = {e.seq for e in run.events}
        buffer[:] = [e for e in buffer if e.seq not in persisted]

    def _collect_events(self, run: RunRecord, loop: Any) -> list[AgentEvent]:
        """各持久化点的统一事件收集：环内 + 未落库缓冲（中-8），替代裸 `list(loop.events.events)`。"""
        self._merge_buffered_events(run, loop)
        return list(run.events)

    def _attach_audit(self, emitter: Any, run_id: str, session: SessionRecord, principal: Principal | None) -> None:
        """工具调用审计：只在真实执行（TOOL_RESULT）后落审计表，参数按 tool_call_id 从 TOOL_CALL 关联。

        原实现订阅 TOOL_CALL——审批停车/被拒的调用从未执行却记成 ok，审批恢复
        再发一次 TOOL_CALL 还会让同一次执行落双行（live-approval-259 复盘：
        审计表看似"先执行后审批"）。TOOL_RESULT 只在执行后发出，天然规避两类
        失真；store 无 audit 接口时静默跳过。直调 `POST /tools/{name}/invoke`
        不走事件流，由端点自行审计。
        """
        store = self.store
        if store is None or not hasattr(store, "audit"):
            return
        actor = principal.subject if principal is not None else session.subject
        # 本 run 内 TOOL_CALL 的参数暂存（含即将停车/被拒的调用——它们最终不落审计）
        pending_args: dict[str, Any] = {}

        async def sink(event: Any) -> None:
            if event.type == EventType.TOOL_CALL.value:
                key = str(event.data.get("tool_call_id") or event.data.get("tool"))
                pending_args[key] = event.data.get("arguments")
                return
            if event.type != EventType.TOOL_RESULT.value:
                return
            key = str(event.data.get("tool_call_id") or event.data.get("tool"))
            with contextlib.suppress(Exception):
                await store.audit(
                    actor=actor,
                    action="tool.invoke",
                    resource=str(event.data.get("tool", "")),
                    session_id=session.id,
                    outcome="ok" if event.data.get("success") else "error",
                    detail={
                        "arguments": pending_args.get(key, {}),
                        "tool_call_id": event.data.get("tool_call_id"),
                        "run_id": run_id,
                        "latency_ms": event.data.get("latency_ms"),
                    },
                )

        emitter.subscribe(sink)

    # ───────────────────────── sessions ─────────────────────────
    async def create_session(self, subject: str, agent: str = "general", title: str = "") -> SessionRecord:
        self.agents.get(agent)  # validate
        return await self.store.create_session(subject, agent, title)

    async def list_sessions(self, subject: str | None = None, include_archived: bool = False) -> list[SessionRecord]:
        return await self.store.list_sessions(subject, include_archived)

    async def get_session(self, session_id: str) -> SessionRecord | None:
        return await self.store.get_session(session_id)

    async def rename_session(self, session_id: str, title: str) -> SessionRecord | None:
        # 与 run 的会话写同锁（全库核对三 中-10）：锁内重读最新消息再落库——
        # 无锁时持有陈旧全量消息的 save_session 会按前缀不符触发整表重写，
        # 抹掉并发 run 刚持久化的协议消息。
        lock = self._session_locks.setdefault(session_id, asyncio.Lock())
        async with lock:
            session = await self.store.get_session(session_id)
            if session is None:
                return None
            session.title = title
            await self.store.save_session(session)
            return session

    async def archive_session(self, session_id: str, archived: bool = True) -> SessionRecord | None:
        lock = self._session_locks.setdefault(session_id, asyncio.Lock())
        async with lock:
            session = await self.store.get_session(session_id)
            if session is None:
                return None
            session.archived = archived
            await self.store.save_session(session)
            return session

    async def delete_session(self, session_id: str) -> bool:
        # 在途 run 先取消（全库核对五 中-11）：原先直接删行——run 继续调模型/
        # 执行带副作用的工具，收尾 update_run 还会把已删的行 merge 回库（实测：
        # 删除后 run 照常 completed，库里留下悬挂 run 行与事件）。取消在锁外做：
        # _cancel_parked 自身要拿会话锁补闭合消息，锁内调用会死锁。
        for run in await self.store.list_runs(session_id):
            if run.status.value in (RunStatus.RUNNING.value, RunStatus.WAITING_APPROVAL.value):
                await self.request_cancel(run.id)
        lock = self._session_locks.setdefault(session_id, asyncio.Lock())
        async with lock:
            deleted = await self.store.delete_session(session_id)
        if deleted:
            # 锁回收（全库核对六 低项）：_session_locks 只增不减，会话删光后每会话
            # 一把 asyncio.Lock 永久留存。删除成功后弹出——并发来迟的使用者会经
            # setdefault 拿到新锁，而会话已删、持久化走 vanished 跳过，无竞态面。
            self._session_locks.pop(session_id, None)
        return deleted

    async def session_messages(self, session_id: str, limit: int | None = None) -> list[Message]:
        session = await self.store.get_session(session_id)
        if session is None:
            return []
        messages = session.messages
        return messages[-limit:] if limit else messages

    # ───────────────────────── runs ─────────────────────────
    async def start_run(
        self,
        session_id: str,
        content: str,
        *,
        principal: Principal | None = None,
        agent: str | None = None,
        wait: bool = False,
        run_id: str | None = None,
        extract_memory: bool = True,
        plan: list[dict[str, Any]] | None = None,
    ) -> RunRecord:
        """Create a run for one user turn. ``wait=True`` runs it inline (CLI/evals).

        ``run_id`` lets SSE endpoints subscribe *before* the run starts so no
        event is missed. ``extract_memory=False`` 供评测路径关闭长期记忆自动
        抽取（全库核对六 低项）——评测以一次性 `eval:<id>` 为主体，抽取的记忆
        无清理通道，在 memory.db 里按评测次累积。
        """
        # 会话追加写与 _persist_session/rename/archive 同锁（全库核对三 中-10）：
        # 锁内重读最新消息再追加——无锁时两个并发 start_run 各持陈旧副本互相
        # 整表覆盖，用户消息瞬间丢失；且陈旧 save_session 会抹掉停车 run 的协议。
        prepared = await self.prepare_run(session_id, content, principal=principal, agent=agent, run_id=run_id, plan=plan)
        return await self.launch(prepared, wait=wait, extract_memory=extract_memory)

    async def prepare_run(
        self,
        session_id: str,
        content: str,
        *,
        principal: Principal | None = None,
        agent: str | None = None,
        run_id: str | None = None,
        plan: list[dict[str, Any]] | None = None,
    ) -> PreparedRun:
        """``start_run`` 的前半段：校验 → 建循环 → 落 run 行与用户消息 → 挂事件扇出，**不启动后台任务**。

        全部失败都在这里同步抛给调用方（全库核对七 中-1）：原实现整段跑在 SSE 端点的
        后台任务里，create_run/save_session 抛错（database is locked 等）无人取回——
        客户端拿到 200 text/event-stream 却 0 帧，挂到 600s 空闲超时；create_session
        已先期落库留下空会话。端点开流前 ``await`` 本方法即可把失败变成普通 HTTP 错误。
        """
        lock = self._session_locks.setdefault(session_id, asyncio.Lock())
        async with lock:
            session = await self.store.get_session(session_id)
            if session is None:
                raise KeyError(f"unknown session '{session_id}'")
            agent_name = agent or session.agent
            spec = self.agents.get(agent_name)
            # 子代理解析前置到任何持久化之前（全库核对五 高-3）：配置错误的
            # supervisor（subagents 引用不存在的名字，如热加载了坏 agents.yaml）
            # 原先在 create_run 之后才炸——任务在后台死亡，留下永久 running 的
            # 孤儿 run 占据并发槽且无法取消（3 次后会话 429）。
            try:
                subagents = {name: self.agents.get(name) for name in spec.subagents}
            except KeyError as exc:
                raise ValueError(f"agent '{agent_name}' references unknown subagent: {exc}") from exc
            if spec.mode == "supervisor" and not subagents:
                subagents = {}
            run = RunRecord(id=run_id or new_id("run"), session_id=session_id, agent=agent_name, input=content)
            effective = principal or Principal.from_roles(session.subject, ["editor"])
            # 发起者角色随 run 持久化（全库核对二 低-24）：进程内 _principals 重启即失，
            # 审批恢复只能回落 editor——viewer 发起的危险工具 run 会以 editor 权限执行。
            run.principal_roles = list(effective.roles)
            # 租户随角色同批快照：审批恢复的检索作用域与发起时一致（多租户隔离）
            run.principal_tenant = effective.tenant
            # build_loop 前置到任何持久化之前（全库核对六 高-2）：supervisor 配
            # subagents: []（热加载/自定义 spec 均可产生，第五轮 高-3 的"未知名字"
            # 校验罩不住空列表）时 SupervisorLoop.__init__ 抛 ValueError——原先在
            # create_run + 用户消息落库之后才炸，留下永久 running 的孤儿 run
            # （cancel 返回 False、SSE 只剩 keepalive、3 条后会话 429）。
            loop = build_loop(self.services, spec, EventEmitter(run.id), subagents)
            if plan and not isinstance(loop, PlanExecuteLoop):
                # 显式计划只对 plan_execute 有意义（面试缺口 #12）：投给 react/
                # supervisor 会被静默忽略——用户以为编排生效实际没有。fail-fast
                # 让调用方（HTTP 层转 422）拿到可操作错误。
                raise ValueError(f"explicit plan requires a plan_execute agent, got '{spec.mode}'")
            await self.store.create_run(run)
            session.messages.append(user_message(content))
            if plan:
                # 用户显式编排的 DAG 计划（面试缺口 #12）：写入 scratchpad 复用
                # PlanExecuteLoop 的计划快照入口——从步骤 0 执行预置计划，跳过
                # 规划 LLM 调用，但仍走 depends_on 波次调度/审批/预算/收尾。
                # explicit 标记区分"新预置计划"与审批恢复快照（后者才有
                # "已获批准并执行完毕"的续跑话术）；首个步骤启动后被
                # _save_plan_state 常规快照覆盖，恢复语义不受影响。
                # 落库与用户消息同锁同批；终态清理走既有的 plan_execute pop。
                session.scratchpad["plan_execute"] = {
                    "goal": content,
                    "plan": [dict(step) for step in plan],
                    "cursor": 0,
                    "progress": [],
                    "replanned": False,
                    "step_start": len(session.messages),
                    "explicit": True,
                }
            write_failure: Exception | None = None
            try:
                await self.store.save_session(session)
            except Exception as exc:  # noqa: BLE001 - 收口后原样抛给调用方
                write_failure = exc
        if write_failure is not None:
            # run 行已落库而用户消息写失败（DB 锁/断连）：按终态契约把 run 收口为 failed
            # （带 run.failed 事件可重放）再把异常抛给调用方——否则这行永久 running，占据
            # 会话并发槽直到进程重启的启动收口。必须在会话锁之外做：_fail_run 的快照
            # 清理要拿同一把非重入锁，锁内调用即死锁。
            await self._fail_run(run, loop, write_failure)
            raise write_failure
        self._attach_event_buffer(loop, run)
        self._attach_fanout(loop.events, run.id)
        self._attach_audit(loop.events, run.id, session, effective)
        return PreparedRun(run=run, session=session, loop=loop, spec=spec, principal=effective, content=content)

    async def launch(self, prepared: PreparedRun, *, wait: bool = False, extract_memory: bool = True) -> RunRecord:
        """``start_run`` 的后半段：为已准备好的 run 启动后台任务。"""
        run = prepared.run
        task = asyncio.create_task(
            self._execute(
                run,
                prepared.session,
                prepared.loop,
                prepared.spec,
                prepared.principal,
                prepared.content,
                extract_memory=extract_memory,
            ),
            name=f"run:{run.id}",
        )
        self._principals[run.id] = prepared.principal
        self._tasks[run.id] = task
        # 完成（含异常）即从注册表移除：原实现只有 wait 路径清理，非阻塞
        # 发起的 run 会永久留在 _tasks（审计 P1-10）；principal 登记同步清理
        task.add_done_callback(lambda _t, run_id=run.id: self._tasks.pop(run_id, None))
        if wait:
            await self._await_task(run.id, task)
        return await self.store.get_run(run.id) or run

    async def _await_task(self, run_id: str, task: asyncio.Task) -> None:
        try:
            await task
        except asyncio.CancelledError:
            pass
        finally:
            self._tasks.pop(run_id, None)

    def _drop_principal(self, run_id: str) -> None:
        """非停车终态时回收 principal 登记（停车 run 的登记要留到审批恢复）。"""
        self._principals.pop(run_id, None)

    def keep_evidence(self, run_id: str) -> None:
        """评测取证钩子：预登记的 run 收尾时保留证据台账全文（evals/quality 复核用）。

        与 SSE「先订阅后启动」同款 run_id 预登记模式——台账正文不落库（引用 dict 只带
        200 字符 snippet），要复核就必须在收尾时截留；未登记的 run 不保留，零开销。
        """
        self._evidence_keep.add(run_id)

    def take_evidence(self, run_id: str) -> EvidencePool | None:
        """取走并清除保留的证据台账（评测侧 finally 调用，防进程内累积）。"""
        self._evidence_keep.discard(run_id)
        return self._evidence.pop(run_id, None)

    async def _clear_recovery_snapshots(self, session_id: str) -> None:
        """终态化时清掉本会话的循环恢复快照（全库核对三 高-1）。

        plan_execute/supervisor 把续跑快照写进会话 scratchpad（loops.py
        _save_plan_state/_save_supervisor_state），但取消/失败路径原先不清理——
        同会话下一个 run 会误入恢复分支，用旧计划/旧子代理转写劫持全新任务
        （实测：取消停车后发"你好"仍续跑旧退款计划）。恢复路径再次停车时
        循环会先刷新快照，不受本清理影响。"""
        lock = self._session_locks.setdefault(session_id, asyncio.Lock())
        async with lock:
            try:
                session = await self.store.get_session(session_id)
            except Exception:  # noqa: BLE001 - 存储不可用时跳过清理，不影响终态化
                return
            if session is None or not isinstance(session.scratchpad, dict):
                return
            removed = [key for key in ("plan_execute", "supervisor") if key in session.scratchpad]
            if not removed:
                return
            for key in removed:
                session.scratchpad.pop(key, None)
            with contextlib.suppress(Exception):
                await self.store.save_session(session)

    async def _persist_session(self, session: SessionRecord, state: Any) -> None:
        """会话持久化（全库核对一 高-7）：以库内现行为基线按消息 id 合并，本 run 只追加新消息。

        同会话并发 run（上限 3）原先在收尾时用各自的 state 快照整体替换会话历史
        ——A 收尾抹掉 B 的消息、B 收尾再抹掉 A 的，静默丢历史。改为先读库内
        最新消息，把 state 中库内没有的消息（本 run 的问答）追加到尾部：无并发
        时与原行为完全一致，有并发时互不覆盖（顺序可能交错但不丢数据）。
        scratchpad 一并落库——plan_execute/supervisor 的恢复快照随会话持久化
        （全库核对二 高-5），审批恢复跨进程也有效。
        "读库→合并→写回"三步经每会话锁串行化（全库核对二 中-11）——无锁时后写者
        读到旧基线、按前缀不符回退全量重写，先写者的尾部消息被静默抹掉。
        """
        lock = self._session_locks.setdefault(session.id, asyncio.Lock())
        async with lock:
            try:
                fresh = await self.store.get_session(session.id)
            except Exception:  # noqa: BLE001 - 存储不可用时退回原行为，由 save_session 报错
                fresh = None
                vanished = False
            else:
                vanished = fresh is None
            if vanished:
                # 会话已被删除（全库核对六 中-1）：批准执行窗口内 DELETE /sessions
                # 到达时，原先退回"整表覆盖"分支把消息行原样 INSERT 回已删会话
                # （实测留下 6 行孤儿消息）。跳过持久化：run 行不复活（update_run
                # 条件 UPDATE 兜底），消息行也不复活。
                logger.info("session %s vanished; skipping persist", session.id)
                return
            if fresh is not None:
                known = {m.id for m in fresh.messages}
                merged = list(fresh.messages)
                for message in state.messages:
                    if message.id not in known:
                        merged.append(message)
                session.messages = merged
                # 元数据以库内现行为准（全库核对五 中-5）：save_session 会写回
                # title/archived/agent——这些字段取自本 run 启动时的快照，收尾时
                # 原样写回会把 run 进行期间的 rename/archive 静默回滚（实测：run
                # 进行中改名+归档成功，收尾后标题回空、archived 翻回 False）。
                # 内存版 store 的 fresh 就是本对象，赋值为 no-op。
                session.title = fresh.title
                session.archived = fresh.archived
                session.agent = fresh.agent
                # scratchpad 按键合并而非整字典替换（全库核对四 中-5）：state.scratchpad
                # 是本 run 启动时的拷贝——并发 run（如停车 run 的恢复快照）在本 run
                # 启动后写入 DB 的键会被整字典替换抹掉，审批恢复退化成整体重跑。
                # 以库内现行为基线合并，用启动键基线（scratchpad_baseline）区分两种
                # 「state 里没有」：基线里有（本 run 显式 pop，如完成清理）→ 删除
                # 生效；基线里没有（陈旧拷贝未见过的并发写入）→ 保留库内值。
                fresh_scratch = fresh.scratchpad if isinstance(fresh.scratchpad, dict) else {}
                state_scratch = state.scratchpad if isinstance(state.scratchpad, dict) else {}
                baseline = state.scratchpad_baseline
                merged_scratch: dict[str, Any] = {}
                for key, value in fresh_scratch.items():
                    if key in state_scratch:
                        merged_scratch[key] = state_scratch[key]
                    elif baseline and key in baseline:
                        continue  # 本 run 显式删除
                    else:
                        merged_scratch[key] = value  # 并发写入，保留
                for key, value in state_scratch.items():
                    if key not in fresh_scratch:
                        merged_scratch[key] = value
                if isinstance(fresh_scratch.get("citations"), dict) or isinstance(state_scratch.get("citations"), dict):
                    # citations 追加式累积：两级键合并，保留并发 run 各自的引用
                    merged_scratch["citations"] = {
                        **(fresh_scratch.get("citations") or {}),
                        **(state_scratch.get("citations") or {}),
                    }
                session.scratchpad = merged_scratch
            else:
                session.messages = list(state.messages)
                session.scratchpad = state.scratchpad
            await self.store.save_session(session)

    async def _execute(
        self,
        run: RunRecord,
        session: SessionRecord,
        loop: Any,
        spec: AgentSpec,
        principal: Principal,
        content: str,
        *,
        extract_memory: bool = True,
    ) -> None:
        state = ConversationState(
            messages=list(session.messages), rolling_summary=session.rolling_summary, scratchpad=session.scratchpad
        )
        state.scratchpad_baseline = set(state.scratchpad)  # 中-5：合并时区分显式删除与陈旧拷贝
        budget = LoopBudget(
            max_steps=spec.max_steps,
            max_cost=self.services.settings.agent.max_cost_per_run if self.services.settings else 2.0,
            deadline=time.monotonic() + self.max_seconds_per_run,
        )
        # 预算绑进上下文（全库核对七 中-9）：循环外的辅助模型调用（滚动摘要/记忆抽取/重排）
        # 经 charge_run_budget 计入同一预算
        with bind_budget(budget):
            await self._execute_bound(run, session, loop, spec, principal, content, state, budget, extract_memory=extract_memory)

    async def _execute_bound(
        self,
        run: RunRecord,
        session: SessionRecord,
        loop: Any,
        spec: AgentSpec,
        principal: Principal,
        content: str,
        state: ConversationState,
        budget: LoopBudget,
        *,
        extract_memory: bool = True,
    ) -> None:
        ctx = self._tool_context(run, session, principal, state)
        subject = session.subject
        guardrail = self.services.guardrail
        cache = getattr(self.services.container, "cache", None) if self.services.container is not None else None
        try:
            # Platform policy runs before the model: input guardrails and cache.
            if guardrail is not None:
                verdict = guardrail.check_input(content)
                if verdict.allowed and verdict.rule:
                    # warn 模式命中（全库核对六 低项）：只阻断不记痕等于 warn 从不可
                    # 达——放行的注入尝试无事件无日志，运营侧无法观测。GUARDRAIL_
                    # BLOCKED 事件带 action=warn，控制台/评测消费者按未知类型忽略。
                    matched = (verdict.details or {}).get("matched", "")
                    await loop.events.emit(
                        EventType.GUARDRAIL_BLOCKED,
                        {"rule": verdict.rule, "action": "warn", "message": verdict.message, "matched": matched},
                    )
                    logger.warning("guardrail warn (run %s): rule=%s matched=%s", run.id, verdict.rule, matched)
                if not verdict.allowed:
                    refusal = Message(
                        role=Role.ASSISTANT, content=REFUSAL_MESSAGE, agent=spec.name, metadata={"guardrail": verdict.rule}
                    )
                    state.add(refusal)
                    await self._persist_session(session, state)
                    run.status = RunStatus.COMPLETED
                    run.output = refusal.content
                    run.usage = {**budget.usage.model_dump(), "steps": budget.steps, "tool_calls": 0, "tool_errors": 0}
                    run.finished_at = time.time()
                    await loop.events.emit(EventType.GUARDRAIL_BLOCKED, {"rule": verdict.rule, "message": verdict.message})
                    await loop.events.emit(
                        EventType.MESSAGE_COMPLETED, {"content": refusal.content, "citations": [], "blocked": True}
                    )
                    staged = loop.events.stage(EventType.RUN_COMPLETED, {"output": run.output, "usage": run.usage})
                    run.events = self._collect_events(run, loop)
                    await self.store.update_run(run)
                    await loop.events.flush(staged)
                    self._drop_principal(run.id)
                    return
            # 缓存键带会话历史指纹（全库核对七 中-2）：key 原先只有 subject + agent + 文本，
            # 同用户在全新会话里首条发"那换货呢"会原样回放他在别的会话里的追问答案。
            # 当前用户消息是 state.messages 的最后一条，历史即其之前的全部消息。
            cache_context = conversation_context_key(state.messages[:-1]) if cache is not None else NO_CONTEXT
            cached = (
                await self._cache_lookup(cache, spec.name, content, subject=subject, context=cache_context)
                if cache is not None
                else None
            )
            if cached is not None:
                answer = Message(
                    role=Role.ASSISTANT,
                    content=cached.answer,
                    agent=spec.name,
                    metadata={"cache": cached.metadata.get("layer", "exact"), **cached.metadata},
                )
                if cached.metadata.get("citations"):
                    # 缓存条目 metadata 的 citations 显式落在消息上（**cached.metadata
                    # 已带，此处仅在条目缺该键时兜底），刷新后引用可见
                    answer.metadata.setdefault("citations", cached.metadata["citations"])
                state.add(answer)
                await self._persist_session(session, state)
                run.status = RunStatus.COMPLETED
                run.output = answer.content
                # 缓存命中带上写入时的引用（全库核对六 中-9）：kb_qa 类命中原先
                # citations 恒空——严格引用代理的回答只剩正文里的 [n] 标记。
                citations = cached.metadata.get("citations") or []
                run.citations = citations
                run.usage = {
                    **budget.usage.model_dump(),
                    "steps": budget.steps,
                    "tool_calls": 0,
                    "tool_errors": 0,
                    "cache_hit": True,
                }
                run.finished_at = time.time()
                await loop.events.emit(EventType.CACHE_HIT, {"layer": cached.metadata.get("layer", "exact")})
                await loop.events.emit(
                    EventType.MESSAGE_COMPLETED, {"content": answer.content, "citations": citations, "cached": True}
                )
                cached_staged = loop.events.stage(
                    EventType.GROUNDING_CHECKED,
                    {
                        # 命中回放写入时的解析结果（cited/spans 已随条目缓存），不重新检查
                        "citations": citations,
                        "cited_indexes": [c.get("index") for c in citations if isinstance(c, dict) and c.get("cited")],
                        "invalid_markers": [],
                        "cached": True,
                    },
                )
                staged = loop.events.stage(EventType.RUN_COMPLETED, {"output": run.output, "usage": run.usage, "cached": True})
                run.events = self._collect_events(run, loop)
                await self.store.update_run(run)
                await loop.events.flush(cached_staged, staged)
                self._drop_principal(run.id)
                return
            with bind(run_id=run.id, session_id=session.id, user_id=subject, agent=spec.name):
                # Recall for memory happens inside the loop; extraction after it.
                result: LoopResult = await loop.run(state, ctx, budget, subject=subject)
        except ApprovalRequired as exc:
            run.status = RunStatus.WAITING_APPROVAL
            run.pending_call = exc.tool_call
            try:
                # 同批（并行）工具中已执行的 safe 结果随 state 留存——停车也要持久化
                # 会话，否则恢复时从 session 重建会把这些结果丢掉（todo 循环层）。
                await self._persist_session(session, state)
                # 停车也持久化预算快照（全库核对一 中-22）：恢复时按已消耗步数/成本续算，
                # 否则恢复即归零、多次审批的 run 实际预算 N 倍、run.usage 低报。
                run.usage = {
                    **budget.usage.model_dump(),
                    "steps": budget.steps,
                    "tool_calls": budget.tool_calls,
                    "tool_errors": budget.tool_errors,
                    # 墙钟剩余随快照持久化（全库核对四 杂项）：恢复时续算——原实现
                    # 恢复即全额重置 deadline，反复停车-批准可无限延长墙钟。
                    "wall_clock_left": max(0.0, (budget.deadline or 0.0) - time.monotonic()),
                }
                # 停车持久化当时的证据台账：恢复时 adopt 接回原编号（原停车 citations 恒空）
                run.citations = ctx.evidence.citations()
                # Persist *before* fanning out: the client may POST its decision the
                # moment the event arrives, and the endpoint must already see the parked status.
                await self.store.update_run(run)
                # approval.required 先 stage 入列、与事件一并落库**之后**才 flush（全库核对七
                # 在线验证）：原实现 emit 即推流、事件表在其后的第二次 update_run 才提交——
                # 客户端"见帧即 approve"与该提交并发时，decide_approval 的 get_run 读到
                # 截断事件表，恢复 emitter 的 seq 种子偏低，恢复期所有 seq ≤ 停车已落库
                # max 的事件被 update_run 的 seq>stored_max 过滤器静默丢弃（含批准执行的
                # tool.call/tool.result 执行证据；真实 GLM 在线验证实测复现：run_events
                # 只剩 parking 段与恢复的尾部 delta，批准执行的执行段永久丢失）。
                staged = loop.events.stage(
                    EventType.APPROVAL_REQUIRED,
                    {
                        "tool": exc.tool_call.name,
                        "arguments": exc.tool_call.arguments,
                        "tool_call_id": exc.tool_call.id,
                        "reason": exc.reason,
                    },
                )
                run.events = self._collect_events(run, loop)
                await self.store.update_run(run)
                await loop.events.flush(staged)
            except asyncio.CancelledError:
                # 停车写入窗口被 request_cancel 的 task.cancel() 打断（全库核对四
                # 中-6）。按取消意图终态化——终态写入自身再做二次取消兜底（全库
                # 核对五 中-1：处理器内的 await 原先无兜底，第二次 cancel 会把任务
                # 带异常击落、DB 楔在 running）。
                pending = run.pending_call
                await self._write_cancelled_terminal(run, loop, reason="cancelled while parking", clear_pending=True)
                # 停车写入窗口的取消同样要补闭合消息（全库核对七 在线验证）：补遗-22/
                # 中-5 的闭合消息原先只在 _cancel_parked 写——客户端"见帧即取消"与
                # 停车分支的事件落库并发时取消走 task.cancel()，绕过 _cancel_parked，
                # 会话里留下未答复的 assistant(tool_calls)（ReAct）或无任何取消痕迹
                # （supervisor），下一轮模型重新发起被取消的危险操作（真实 GLM 实测：
                # 取消后追问 259/7，模型并行重发 process_refund 并二次停车）。
                await self._append_park_closure(run, pending)
                await self._cleanup_snapshots_best_effort(run.session_id)
                self._drop_principal(run.id)
                return
            except Exception as exc:  # noqa: BLE001 - 停车写入窗口的普通异常（DB 锁/断连）也必须终态化（全库核对五 中-1）
                await self._fail_run(run, loop, exc, budget=budget)
                return
            return
        except RunCancelled:
            await self._write_cancelled_terminal(run, loop, reason="cancelled by user")
            await self._cleanup_snapshots_best_effort(run.session_id)
            self._drop_principal(run.id)
            return
        except asyncio.CancelledError:
            await self._write_cancelled_terminal(run, loop, reason="cancelled by user")
            await self._cleanup_snapshots_best_effort(run.session_id)
            self._drop_principal(run.id)
            return
        except Exception as exc:  # noqa: BLE001 - any loop failure fails the run visibly
            await self._fail_run(run, loop, exc, budget=budget)
            return
        try:
            await self._finalize_success(
                run=run,
                session=session,
                loop=loop,
                spec=spec,
                budget=budget,
                state=state,
                result=result,
                subject=subject,
                content=content,
                extract_memory=extract_memory,
                cache_context=cache_context,
                evidence=ctx.evidence,
            )
        except asyncio.CancelledError:
            # 收尾窗口被取消（全库核对二 中-10）：不兜底则 run 永远停在 running、
            # 无终态事件、取消也无法补救（并发 slot 泄漏）。按取消意图终态化。
            await self._fail_run(run, loop, RunCancelled("cancelled during finalization"), cancelled=True, budget=budget)
            raise
        except Exception as exc:  # noqa: BLE001 - 收尾故障（护栏/记忆/缓存/落库）也必须终态化
            await self._fail_run(run, loop, exc, budget=budget)
            return

    async def _regenerate_answer(
        self,
        spec: AgentSpec,
        query: str,
        evidence: EvidencePool,
        grounding_result: Any,
        checker: Any,
        budget: LoopBudget,
        *,
        level: str,
    ) -> tuple[str, Any, Any] | None:
        """纠正重试：带未支撑结论清单与同一份资料块重问一次。

        返回 ``(新答案, 新检查结果, 新解析)``——仅当新答案接地（或如实弃答）时由调用方
        采用；预算耗尽/离线/模型不可用/新答案仍未接地返回 None（按动作处理原答案）。
        """
        from ...utils import estimate_tokens
        from ..grounding import build_regenerate_messages
        from ..llm.base import ChatParams

        llm = self.services.router.llm() if self.services.router is not None else None
        if llm is None:
            return None
        sources_block = evidence.render(evidence.sources()) or "（无检索资料）"
        unsupported = [claim.text for claim in grounding_result.claims if not claim.supported]
        rules = ""
        if spec.grounding_level() == "strict":
            from ..grounding import STRICT_RULE

            rules = STRICT_RULE
        messages = build_regenerate_messages(
            system_prompt=f"{spec.system_prompt or ''}\n{rules}".strip(),
            query=query,
            evidence_block=sources_block,
            original_answer=grounding_result.original_output or "",
            unsupported=unsupported,
        )
        try:
            response = await llm.chat(messages, ChatParams(temperature=0.0, max_tokens=2048))
        except Exception as exc:  # noqa: BLE001 - 重问失败按原答案处理
            logger.warning("grounding regenerate failed (%s: %.80s)", exc.__class__.__name__, str(exc))
            return None
        # 重问用量计入 run 预算（此处不在 bind_budget 作用域内，手动记账）
        if hasattr(budget, "add"):
            from ..types import Usage

            usage = Usage(
                input_tokens=estimate_tokens(query) + estimate_tokens(sources_block),
                output_tokens=estimate_tokens(response.content or ""),
            )
            cost = getattr(llm, "cost", None)
            if callable(cost):
                with contextlib.suppress(Exception):
                    usage.cost = float(cost(usage))
            budget.add(usage)
        new_answer = (response.content or "").strip()
        if not new_answer:
            return None
        _ = level
        new_resolution = resolve_citations(new_answer, evidence)
        new_grounding = await checker.check(
            new_answer, evidence, level=spec.grounding_level(), query=query, agent=spec.name, budget=budget
        )
        if not new_grounding.grounded and not new_grounding.abstained:
            return None  # 重试后仍未接地：按动作处理原答案
        return new_answer, new_grounding, new_resolution

    @staticmethod
    def _terminal_usage(budget: Any) -> dict[str, Any]:
        """失败/取消终态的 usage 快照（全库核对四 杂项：失败路径成本/Token 漏账）。"""
        if budget is None:
            return {}
        return {
            **budget.usage.model_dump(),
            "steps": budget.steps,
            "tool_calls": budget.tool_calls,
            "tool_errors": budget.tool_errors,
            "wall_clock_left": max(0.0, (budget.deadline or 0.0) - time.monotonic()),
        }

    async def _persist_terminal(self, run: RunRecord, loop: Any, staged: Any) -> None:
        # 终态事件必须送达（全库核对五 中-1 回归追加）：update_run 抛错时原先连同
        # flush 一起跳过——SSE 订阅者收不到终态帧，只能干等 600s 空闲超时（实测：
        # update_run 的 IntegrityError 让每个 SSE 用例各挂 10 分钟）。状态写不进库
        # 是存储故障，但终态帧不依赖 DB，照常投递；订阅者据此收场，残留的 running
        # 行由启动收口（reconcile_orphan_runs）兜底。
        try:
            await self.store.update_run(run)
        except Exception:  # noqa: BLE001 - 存储故障：记录后仍投递终态事件
            logger.exception("failed to persist terminal state for run %s; delivering terminal event anyway", run.id)
        await loop.events.flush(staged)

    async def _persist_terminal_guarded(self, run: RunRecord, loop: Any, staged: Any) -> None:
        """终态写入不被取消打断（全库核对五 中-1）：shield 让写入任务在取消信号下
        继续跑，本协程吞掉取消信号重入等待直至写入完成；写入自身的真实异常只记日志。"""
        persist = asyncio.ensure_future(self._persist_terminal(run, loop, staged))
        while True:
            if persist.done() and persist.cancelled():
                logger.warning("run %s: terminal persist task was cancelled", run.id)
                return
            try:
                await asyncio.shield(persist)
                return
            except asyncio.CancelledError:
                logger.warning("run %s: cancel arrived during terminal write; persisting anyway", run.id)
            except Exception:  # noqa: BLE001 - 终态化自身的存储故障只记日志（调用方已在异常处理中）
                logger.exception("failed to persist terminal state for run %s", run.id)
                return

    async def _write_cancelled_terminal(
        self, run: RunRecord, loop: Any, *, reason: str, clear_pending: bool = False, budget: Any = None
    ) -> None:
        """按取消意图写终态（全库核对五 中-1）：取消处理器自身的 await 窗口没有兜底时，
        request_cancel 的第二次 cancel（或收口期间的存储故障）会把任务带异常击落，
        DB 永远停在 running、并发槽泄漏、再取消返回 False。这里对 update_run/flush
        做 (Exception, CancelledError) 双重兜底——尽力而为并留日志，终态写不进去时
        启动收口（reconcile_orphan_runs）仍能兜底。"""
        run.status = RunStatus.CANCELLED
        run.output = "(run cancelled)"
        if clear_pending:
            run.pending_call = None
        run.finished_at = time.time()
        if budget is not None and not run.usage:
            run.usage = self._terminal_usage(budget)  # 失败/取消也落 usage（全库核对四 杂项）
        staged = loop.events.stage(EventType.RUN_CANCELLED, {"reason": reason})
        run.events = self._collect_events(run, loop)
        await self._persist_terminal_guarded(run, loop, staged)

    async def _cleanup_snapshots_best_effort(self, session_id: str) -> None:
        """终态化后的恢复快照清理尽力而为（全库核对五 中-1）：窗口内二次取消/存储
        故障不再把任务带异常击落（快照残留由下一次同会话 run 的恢复入口校验兜底）。"""
        try:
            await self._clear_recovery_snapshots(session_id)
        except (Exception, asyncio.CancelledError):  # noqa: BLE001
            logger.debug("recovery snapshot cleanup interrupted for session %s", session_id, exc_info=True)

    async def _fail_run(
        self, run: RunRecord, loop: Any, exc: BaseException, *, cancelled: bool = False, budget: Any = None
    ) -> None:
        """统一的失败终态化：状态、错误、终态事件按 stage→update_run→flush 契约落库
        （全库核对二 中-10；循环失败的 except 分支与收尾兜底共用）。

        调用时机是"终态帧尚未交付"的失败/取消——交付后的收尾窗口由
        _finalize_success 的 best-effort 块自行消化，不走这里（全库核对三 高-2）。
        """
        run.status = RunStatus.CANCELLED if cancelled else RunStatus.FAILED
        if cancelled:
            run.output = "(run cancelled)"
        run.error = f"{exc.__class__.__name__}: {exc}"
        run.finished_at = time.time()
        # 失败/取消也落 usage（全库核对四 杂项）：失败路径的成本/Token 漏账——
        # 评测成本断言对 failed run 空过、成本面板漏账、预算消耗不可审计。
        if budget is not None and not run.usage:
            run.usage = self._terminal_usage(budget)
        event_type = EventType.RUN_CANCELLED if cancelled else EventType.RUN_FAILED
        staged = loop.events.stage(event_type, {"error": run.error, "reason": "cancelled by user" if cancelled else run.error})
        run.events = self._collect_events(run, loop)
        with contextlib.suppress(Exception):
            self._export_otel_spans(run, run.events)
        await self._persist_terminal_guarded(run, loop, staged)
        await self._cleanup_snapshots_best_effort(run.session_id)
        self._drop_principal(run.id)

    async def _finalize_success(
        self,
        *,
        run: RunRecord,
        session: SessionRecord,
        loop: Any,
        spec: AgentSpec,
        budget: LoopBudget,
        state: ConversationState,
        result: LoopResult,
        subject: str,
        content: str,
        extract_memory: bool = True,
        cache_context: str = NO_CONTEXT,
        evidence: Any | None = None,
    ) -> None:
        """两个执行路径（首轮/审批恢复）共用的成功收尾：输出护栏、终态持久化、
        记忆抽取、应答缓存、OTel 导出——恢复分支此前缺后四者（todo 恢复分支对齐）。"""
        if run.id in self._evidence_keep:
            # 评测取证（evals/runner 经 keep_evidence 预登记）：两条成功路径（首轮/审批恢复）
            # 都在此收口，台账全文截留一处即可——引用 dict 只带 snippet，评测侧复核需要正文
            self._evidence[run.id] = evidence
        guardrail = self.services.guardrail
        cache = getattr(self.services.container, "cache", None) if self.services.container is not None else None
        final_content = result.final.content
        if guardrail is not None and final_content:
            output_verdict = guardrail.check_output(final_content)
            if not output_verdict.allowed:
                final_content = REFUSAL_MESSAGE
                result.final.metadata["guardrail"] = output_verdict.rule
            elif output_verdict.sanitized is not None:
                final_content = output_verdict.sanitized
                result.final.metadata["guardrail"] = output_verdict.rule
            result.final.content = final_content
        run.status = RunStatus.COMPLETED
        run.output = final_content
        # 正文引用解析：回填台账条目的 cited/spans，台账外编号进 invalid_markers
        # （在输出护栏之后、终态落库之前执行；MESSAGE_COMPLETED 在循环内已先行发出，
        # 无法回填，故另发 grounding.checked 事件承载解析结果）
        resolution = resolve_citations(final_content, evidence) if (evidence is not None and final_content) else None
        run.citations = evidence.citations() if resolution is not None else result.citations
        if run.citations:
            # 引用命中率计数（面试缺口 #19）：cited True/False 各计一次——
            # citation_hit_rate = cited/(cited+uncited)，命中率走低说明答案在脱离
            # 检索上下文作答（幻觉面扩大），可直接接告警
            metrics = getattr(self.services, "metrics", None)
            if metrics is not None:
                for citation in run.citations:
                    metrics.incr(
                        "kb_citations_total",
                        {"agent": spec.name, "cited": "true" if citation.get("cited") else "false"},
                    )
            # 引用随最终消息持久化：控制台刷新/重开会话后对话里的引用不再消失
            # （原先 metadata.citations 全库零写入点，ChatView 历史读到的恒为空）
            result.final.metadata["citations"] = run.citations
        # 答案级接地检查（防幻觉）：action=off 或代理 off 时不检查；advisory 无证据跳过
        grounding_result = None
        applied_action = "flag"
        grounded_blocked = False
        regenerated = False
        checker = getattr(self.services, "grounding", None)
        if checker is None:
            # 未装配检查器（内核测试/嵌入 runner）用默认词法检查器；显式 off 的部署不兜底
            grounding_settings = (
                getattr(self.services.settings, "grounding", None) if self.services.settings is not None else None
            )
            if grounding_settings is None or getattr(grounding_settings, "action", "flag") != "off":
                from ..grounding import GroundingChecker

                checker = GroundingChecker(grounding_settings)
        if checker is not None and final_content and evidence is not None:
            level = spec.grounding_level()
            has_evidence = bool(evidence.evidence_texts())
            if level != "off" and (level == "strict" or has_evidence):
                grounding_result = await checker.check(
                    final_content, evidence, level=level, query=content, agent=spec.name, budget=budget
                )
                applied_action = str(getattr(checker, "action", "flag") or "flag")
                if not grounding_result.grounded and not grounding_result.abstained:
                    original_answer = final_content
                    # 纠正重试（MYAGENT_GROUNDING__REGENERATE）：带未支撑结论清单与同一份
                    # 资料块重问一次；重试后接地则采用新答案，否则按动作处理原答案。
                    # no_evidence（零召回）不重问——模型没有依据可依托，重问只会再编一次。
                    if (
                        getattr(checker.settings, "regenerate", False)
                        and "no_evidence" not in grounding_result.reasons
                        and budget is not None
                        and budget.usage.cost < budget.max_cost
                    ):
                        adopted = await self._regenerate_answer(
                            spec, content, evidence, grounding_result, checker, budget, level=level
                        )
                        if adopted is not None:
                            new_answer, new_grounding, new_resolution = adopted
                            final_content = new_answer
                            result.final.content = new_answer
                            grounding_result = new_grounding
                            grounding_result.original_output = original_answer
                            resolution = new_resolution
                            run.citations = evidence.citations()
                            if run.citations:
                                result.final.metadata["citations"] = run.citations
                            regenerated = True
                    if not grounding_result.grounded and not grounding_result.abstained:
                        if applied_action == "block":
                            from ..grounding import UNGROUNDED_MESSAGE

                            final_content = UNGROUNDED_MESSAGE
                            result.final.content = final_content
                            grounded_blocked = True  # 未接地的回答不落缓存（会把编造内容回放成事实）
                        elif applied_action == "annotate" and level == "strict":
                            from ..grounding import annotate_answer

                            final_content = annotate_answer(original_answer, resolution, grounding_result)
                            result.final.content = final_content
                        if applied_action in ("block", "annotate"):
                            grounding_result.original_output = original_answer
        if grounding_result is not None:
            result.final.metadata["grounding"] = {
                "score": grounding_result.score,
                "grounded": grounding_result.grounded,
                "abstained": grounding_result.abstained,
                "reasons": grounding_result.reasons,
                "action": applied_action,
                "method": grounding_result.method,
                **({"regenerated": True} if regenerated else {}),
            }
        run.output = final_content
        run.handoffs = result.handoffs
        run.plan = result.plan
        run.routed_model = result.routed_model
        run.usage = {
            **budget.usage.model_dump(),
            "steps": budget.steps,
            "tool_calls": budget.tool_calls,
            "tool_errors": budget.tool_errors,
        }
        run.finished_at = time.time()
        # Persist the conversation (request already in history; add the answer).
        session.rolling_summary = state.rolling_summary
        await self._persist_session(session, state)
        # 终态原子落库（全库核对一 高-5）：终态事件先与状态同一事务写入、持久化完成后
        # 才推给订阅者。原实现先落状态、事件等记忆抽取/缓存写完再落——轮询客户端
        # （examples/CLI）看到 completed 即退出并 aclose()，收尾任务被取消，事件永久
        # 丢失；改成"emit 后再落库"又会让客户端在落库前收到终态帧。stage →
        # update_run → flush 让"轮询看到终态即事件完整"与"收到终态帧即状态可见"
        # 两个契约同时成立。
        grounding_staged = None
        if run.citations or resolution is not None:
            payload: dict[str, Any] = {
                "citations": run.citations,
                "cited_indexes": list(resolution.cited_indexes) if resolution is not None else [],
                "invalid_markers": sorted(set(resolution.invalid_markers)) if resolution is not None else [],
            }
            if grounding_result is not None:
                payload.update(
                    {
                        "score": grounding_result.score,
                        "grounded": grounding_result.grounded,
                        "abstained": grounding_result.abstained,
                        "reasons": grounding_result.reasons,
                        "method": grounding_result.method,
                        "action": applied_action,
                        "uncited_claims": grounding_result.uncited_claims,
                        "misattributed": grounding_result.misattributed,
                        **({"regenerated": True} if regenerated else {}),
                        # 逐结论明细（供控制台"未支撑结论"展开与评测回放；文本截断防载荷膨胀）
                        "claims": [
                            {
                                "text": claim.text[:120],
                                "support": claim.support,
                                "supported": claim.supported,
                                "fabricated_numbers": claim.fabricated_numbers,
                            }
                            for claim in grounding_result.claims
                        ],
                    }
                )
                if grounding_result.original_output:
                    payload["output"] = grounding_result.original_output
                    if final_content != grounding_result.original_output:
                        # 动作后的最终正文（annotate 追加清单 / block 提示语 / 重问新答案）：
                        # 控制台用它替换直播气泡——不能回放 output（那是改写前的原答案）
                        payload["content"] = final_content
            grounding_staged = loop.events.stage(EventType.GROUNDING_CHECKED, payload)
        staged = loop.events.stage(EventType.RUN_COMPLETED, {"output": run.output, "usage": run.usage})
        run.events = self._collect_events(run, loop)
        await self.store.update_run(run)
        try:
            if grounding_staged is not None:
                await loop.events.flush(grounding_staged)
            await loop.events.flush(staged)
        except asyncio.CancelledError:
            # 交付中断：状态此刻已落库为 completed（update_run 先于 flush）——按已交付
            # 语义收场，不翻转终态（全库核对三 高-2）。
            logger.info("run %s completed; terminal frame delivery interrupted", run.id)
            self._drop_principal(run.id)
            return
        # 终态帧已送达订阅者：此后的记忆抽取/缓存写入/OTel/事件补写是 best-effort
        # 收尾——窗口内被取消或失败一律保持已交付的 completed 终态（全库核对三 高-2：
        # 原实现会经外层兜底把 run 翻成 cancelled、output 抹成 "(run cancelled)" 并在
        # completed 帧之后补推 run.cancelled，终态契约与审计/历史互相矛盾）。
        try:
            # Auto-extract durable facts from this exchange (never blocks the answer).
            # extract_memory=False 供评测路径（eval:<id> 主体的记忆无清理通道，低项）
            if self.memory is not None and extract_memory:
                usage_before = budget.usage.model_dump()
                with contextlib.suppress(Exception):
                    await self.memory.extract_and_store(subject, content, final_content)
                    await loop.events.emit(EventType.MEMORY_SAVED, {"extracted": True})
                if budget.usage.model_dump() != usage_before:
                    # 记忆抽取的模型用量已计入预算（全库核对七 中-9）：终态帧此刻已交付，
                    # 补写持久化记录——/runs 面板与评测成本断言以记录为准
                    run.usage = {**run.usage, **budget.usage.model_dump()}
                    with contextlib.suppress(Exception):
                        await self.store.update_run(run)
            if cache is not None and final_content and budget.tool_calls == 0 and not grounded_blocked:
                # 动作型回答不落缓存（全库核对三 中-8）：发生过工具调用的 run，其
                # 回答常含副作用陈述（"工单 T2000 已创建"）——缓存命中会跳过工具
                # 执行并把上次的副作用陈述回放成事实。只有纯模型回答才缓存；
                # 被接地检查 block 的回答同样不缓存（编造内容不得回放成事实）。
                with contextlib.suppress(Exception):
                    await cache.put(
                        spec.name,
                        content,
                        final_content,
                        # 引用随条目缓存（全库核对六 中-9）：命中路径回放，不再恒空；
                        # 取解析后的 run.citations（含 cited/spans），命中回放即带归属
                        metadata={
                            "agent": spec.name,
                            "layer": "exact",
                            **({"citations": run.citations} if run.citations else {}),
                        },
                        subject=subject,
                        context=cache_context,
                    )
            with contextlib.suppress(Exception):
                self._export_otel_spans(run, loop.events.events)
            run.events = self._collect_events(run, loop)
            await self.store.update_run(run)
        except asyncio.CancelledError:
            logger.info("run %s delivered; best-effort finalization cancelled (terminal state kept)", run.id)
        except Exception:  # noqa: BLE001 - 收尾补写失败只记日志，completed 终态保持不变
            logger.exception("run %s best-effort finalization failed (terminal state kept)", run.id)
        finally:
            self._drop_principal(run.id)

    def _export_otel_spans(self, run: RunRecord, events: list[AgentEvent]) -> None:
        """终态时把 run 事件流映射为 OTel spans（run 总 span + 工具/LLM 子 span）。"""
        container = self.services.container if self.services is not None else None
        bridge = container.extra.get("otel") if container is not None else None
        if bridge is None or not getattr(bridge, "available", False):
            return
        try:
            started = events[0].timestamp if events else time.time()
            ended = run.finished_at or time.time()
            bridge.export_finished_span(
                f"agent.run.{run.agent}",
                start_ts=started,
                end_ts=ended,
                status="ok" if run.status is RunStatus.COMPLETED else "error",
                attributes={"run_id": run.id, "session_id": run.session_id, "steps": run.usage.get("steps", 0)},
            )
            tool_start: dict[str, float] = {}
            # LLM 子 span（面试缺口 #18）：llm.request（#17 输入快照事件）标记调用
            # 开始，message.completed 的 usage 载荷标记结束并带 token 属性——
            # 全链路 trace 里此前只有 run 总 span + tool.*，模型调用时长/成本不可见
            llm_starts: list[tuple[float, str]] = []
            for event in events:
                if event.type == EventType.TOOL_CALL.value:
                    tool_start[str(event.data.get("tool_call_id"))] = event.timestamp
                elif event.type == EventType.TOOL_RESULT.value:
                    call_id = str(event.data.get("tool_call_id"))
                    start_ts = tool_start.pop(call_id, event.timestamp)
                    bridge.export_finished_span(
                        f"tool.{event.data.get('tool')}",
                        start_ts=start_ts,
                        end_ts=event.timestamp,
                        status="ok" if event.data.get("success") else "error",
                        attributes={"tool": event.data.get("tool"), "run_id": run.id},
                    )
                elif event.type == EventType.LLM_REQUEST.value:
                    llm_starts.append((event.timestamp, str(event.data.get("model") or run.agent)))
                elif event.type == EventType.MESSAGE_COMPLETED.value and llm_starts:
                    # 配对最近的 llm.request（事件协议同源：每次模型调用恰好
                    # 一次 request → 一次 completed，顺序执行下 FIFO 配对成立）
                    start_ts, model = llm_starts.pop(0)
                    usage = event.data.get("usage") or {}
                    bridge.export_finished_span(
                        f"llm.chat.{model}",
                        start_ts=start_ts,
                        end_ts=event.timestamp,
                        status="ok",
                        attributes={
                            "model": model,
                            "run_id": run.id,
                            "input_tokens": int(usage.get("input_tokens") or 0),
                            "output_tokens": int(usage.get("output_tokens") or 0),
                            "cost": float(usage.get("cost") or 0.0),
                        },
                    )
        except Exception:  # noqa: BLE001 - observability must never break persistence
            logger.debug("otel export failed", exc_info=True)

    async def _cache_lookup(
        self, cache: Any, agent: str, content: str, *, subject: str | None = None, context: str = NO_CONTEXT
    ) -> Any:
        try:
            return await cache.get(agent, content, subject=subject, context=context)
        except Exception:  # noqa: BLE001 - a broken cache must not break runs
            return None

    def _tool_context(self, run: RunRecord, session: SessionRecord, principal: Principal, state: ConversationState) -> Any:
        from ...core.tools.base import ToolContext

        # 知识库绑定取自 run 的 agent spec（多租户隔离）：模型只能收窄不能扩权；
        # 未知名字（不会发生，run.agent 在 prepare 时已校验）按无绑定处理
        agent_spec = self.agents.get(run.agent) if run.agent in self.agents.names() else None
        ctx = ToolContext(
            run_id=run.id,
            session_id=session.id,
            user_id=session.subject,
            agent=session.agent,
            principal=principal,
            kbs=tuple(getattr(agent_spec, "kbs", ()) or ()),
            scratchpad=session.scratchpad,
            services=self.services.container,  # AppServices: settings/knowledge/memory/workspace
            evidence=EvidencePool(),  # run 级证据台账：循环与工具共用，编号 run 内唯一
        )
        if run.citations:
            # 审批恢复：接回停车前的台账（保留原编号，新来源接续编号）
            ctx.evidence.adopt(run.citations)
        return ctx

    # ───────────────────────── approval ─────────────────────────
    async def decide_approval(self, run_id: str, decision: str, *, tool_call_id: str | None = None) -> RunRecord:
        """Approve or deny a parked run; the loop resumes with the same history."""
        run = await self.store.get_run(run_id)
        if run is None:
            raise KeyError(f"unknown run '{run_id}'")
        if run.status is not RunStatus.WAITING_APPROVAL or run.pending_call is None:
            raise ValueError(f"run '{run_id}' is not waiting for approval")
        pending = run.pending_call
        # 校验全部前置到原子认领**之前**（全库核对二 高-3：原顺序先认领后校验——
        # 错误的 tool_call_id 在认领后才抛错，run 卡在 running、pending_call 未清、
        # 无执行任务；正确 id 重试 409、取消失败，永久占据并发 slot）。
        if tool_call_id and tool_call_id != pending.id:
            raise ValueError("tool_call_id does not match the pending call")
        session = await self.store.get_session(run.session_id)
        if session is None:
            raise KeyError("session vanished")
        spec = self.agents.get(run.agent)
        # 原子认领（第一轮 全库核对二 高-3）：仅当仍处 waiting_approval 时置 running，
        # 并发/重复审批恰好一个生效。
        if not await self.store.transition_run_status(run.id, RunStatus.WAITING_APPROVAL.value, RunStatus.RUNNING.value):
            raise ValueError(f"run '{run_id}' is not waiting for approval (claimed by a concurrent request)")
        # 认领后重读事件（全库核对七 在线验证）：停车分支的事件落库与本次读取并发时
        # （客户端未按 SSE 帧时序、直接对停车态 approve 等），读到的可能是截断事件表
        # ——恢复 emitter 的 seq 种子偏低后，恢复期事件与已落库 seq 撞号，被 update_run
        # 的 seq>stored_max 过滤器静默丢弃（含批准执行的 tool.call/tool.result 执行证据）。
        fresh = await self.store.get_run(run.id)
        if fresh is not None and len(fresh.events) > len(run.events):
            run.events = fresh.events
        try:
            subagents = {name: self.agents.get(name) for name in spec.subagents}
            loop = build_loop(self.services, spec, EventEmitter(run.id, keep=len(run.events) + 200), subagents)
            self._attach_event_buffer(loop, run)
            self._attach_fanout(loop.events, run.id)
            # Replay past events so SSE subscribers reconnecting via the run endpoint see them.
            for event in run.events:
                loop.events.seq = max(loop.events.seq, event.seq)
                loop.events.events.append(event)
        except Exception:
            # 认领后的准备阶段失败（此时尚未执行任何工具）——安全释放认领，run
            # 回到 waiting_approval 可重试审批，而不是楔死在 running。
            await self.store.transition_run_status(run.id, RunStatus.RUNNING.value, RunStatus.WAITING_APPROVAL.value)
            run.status = RunStatus.WAITING_APPROVAL
            raise
        run.status = RunStatus.RUNNING
        run.pending_call = None
        state = ConversationState(
            messages=list(session.messages), rolling_summary=session.rolling_summary, scratchpad=session.scratchpad
        )
        state.scratchpad_baseline = set(state.scratchpad)  # 中-5：合并时区分显式删除与陈旧拷贝
        budget = LoopBudget(
            max_steps=spec.max_steps,
            max_cost=self.services.settings.agent.max_cost_per_run if self.services.settings else 2.0,
            deadline=time.monotonic() + self.max_seconds_per_run,
        )
        # 恢复续算（全库核对一 中-22）：停车前已消耗的步数/工具调用/成本从 run.usage
        # 接回——原实现恢复即归零。
        prior_usage = run.usage or {}
        budget.steps = int(prior_usage.get("steps") or 0)
        budget.tool_calls = int(prior_usage.get("tool_calls") or 0)
        budget.tool_errors = int(prior_usage.get("tool_errors") or 0)
        # 墙钟续算（全库核对四 杂项）：停车快照里的剩余时间接回，而不是全额重置
        wall_left = prior_usage.get("wall_clock_left")
        if wall_left is not None:
            budget.deadline = time.monotonic() + max(0.0, float(wall_left))
        budget.usage = Usage(
            input_tokens=int(prior_usage.get("input_tokens") or 0),
            output_tokens=int(prior_usage.get("output_tokens") or 0),
            reasoning_tokens=int(prior_usage.get("reasoning_tokens") or 0),
            cached_tokens=int(prior_usage.get("cached_tokens") or 0),
            cost=float(prior_usage.get("cost") or 0),
        )
        # 原发起者的 principal（全库核对一 中-22：原实现硬编码 editor——viewer 发起的
        # run 被批准后以 editor 权限继续）。进程内登记，重启后回退 session 属主的
        # editor 并产生告警日志。
        principal = self._principals.get(run_id)
        if principal is None and run.principal_roles:
            # 重启后进程内登记表已失——用随 run 持久化的角色快照重建（全库核对二 低-24）；
            # 租户随角色同批恢复，检索作用域不因重启漂移（多租户隔离）
            principal = Principal.from_roles(session.subject, run.principal_roles, tenant=run.principal_tenant)
            logger.info("run %s resumed from persisted principal roles %s", run_id, run.principal_roles)
        if principal is None:
            principal = Principal.from_roles(session.subject, ["editor"], tenant=run.principal_tenant)
            logger.warning("run %s resumed without a recorded principal (legacy row); using editor roles", run_id)
        self._attach_audit(loop.events, run.id, session, principal)

        if decision == "approve":
            # Execute the pending call now (approved), then continue the loop.
            # 批准的工具执行登记为可取消任务（全库核对六 中-1）：原先内联在本请求
            # 协程里——执行期间 run 不在 _tasks，request_cancel 对它返回 False，
            # DELETE /sessions 对在途审批无能为力（工具照常执行、消息行被写回已删
            # 会话）。登记后取消/删会话与普通运行中 run 同语义。
            ctx = self._tool_context(run, session, principal, state)
            ctx.approved.add(pending.id)
            if not any(m.is_tool_call_request and pending.id in {c.id for c in m.tool_calls} for m in state.messages):
                state.add(Message(role=Role.ASSISTANT, content="", tool_calls=[pending]))
            exec_task: asyncio.Task = asyncio.create_task(
                loop.run_tools([pending], ctx, budget, state=state),
                name=f"run:{run.id}:pending",
            )
            self._tasks[run.id] = exec_task
            exec_task.add_done_callback(lambda t, rid=run.id: self._tasks.pop(rid, None) if self._tasks.get(rid) is t else None)
            try:
                await exec_task
            except asyncio.CancelledError:
                # 批准执行窗口被取消（工具可能已执行/执行到一半）：按取消意图终态化，
                # 已产生的结果先落会话（未删除时）；不向请求方传播取消——决策本身
                # 已发生，端点照常返回 cancelled 状态的 run。
                self._tasks.pop(run.id, None)
                with contextlib.suppress(Exception):
                    await self._persist_session(session, state)
                await self._write_cancelled_terminal(run, loop, reason="cancelled during approval execution", budget=budget)
                await self._cleanup_snapshots_best_effort(run.session_id)
                self._drop_principal(run.id)
                return await self.store.get_run(run.id) or run
            except Exception as exc:
                # 执行阶段失败：工具可能已执行（或执行到一半）——绝不能退回
                # waiting_approval 让审批重放（危险工具会二次执行）。终态化为
                # failed 并按终态契约落库（stage → update_run → flush）。
                # 已执行（或部分执行）的结果先落会话：恢复 run 的失败/取消路径
                # 不再持久化会话，缺这一步历史会留下悬空的 tool_call 请求，后续
                # run 的模型按 sanitize 占位提示"修正重试"→ 已执行的危险操作二次
                # 发起（全库核对四 高-4）。
                with contextlib.suppress(Exception):
                    await self._persist_session(session, state)
                run.status = RunStatus.FAILED
                run.error = f"{exc.__class__.__name__}: {exc}"
                run.finished_at = time.time()
                staged = loop.events.stage(EventType.RUN_FAILED, {"error": run.error})
                run.events = self._collect_events(run, loop)
                with contextlib.suppress(Exception):
                    self._export_otel_spans(run, run.events)
                await self.store.update_run(run)
                await loop.events.flush(staged)
                await self._clear_recovery_snapshots(run.session_id)
                self._drop_principal(run.id)
                raise
            # 批准执行的结果立即落会话（全库核对四 高-4）：此前只存在于内存
            # state——恢复 run 在收尾前失败/被取消时不落会话，历史留悬空请求，
            # 后续 run 的模型会重新发起已执行的危险操作（审计有 tool.invoke、
            # 会话无结果）。
            with contextlib.suppress(Exception):
                await self._persist_session(session, state)
        else:
            # 与 approve 路径同款去重守卫（全库核对二 中-9）：停车时该 tool_call 请求
            # 已随会话持久化，无条件补写会让模型看到两条同 id 请求 + sanitize_for_provider
            # 在两者之间合成的 "(tool result unavailable)" 假工具结果——严格 OpenAI
            # 兼容端点可能拒收，弱模型会被误导。
            if not any(m.is_tool_call_request and pending.id in {c.id for c in m.tool_calls} for m in state.messages):
                state.add(Message(role=Role.ASSISTANT, content="", tool_calls=[pending]))
            state.add(
                tool_message(
                    pending.id,
                    "用户拒绝了该操作（denied by user）。请在不执行该操作的情况下继续，或向用户说明替代方案。",
                    name=pending.name,
                )
            )
            await loop.events.emit(EventType.APPROVAL_REQUIRED, {"tool_call_id": pending.id, "decision": "denied"})
            # deny 闭合消息同样立即落会话（高-4 同源）：恢复 run 收尾前失败/取消
            # 时，拒绝语义不能只留在内存。
            with contextlib.suppress(Exception):
                await self._persist_session(session, state)
        run.events = self._collect_events(run, loop)
        await self.store.update_run(run)
        task = asyncio.create_task(
            self._execute_resumed(run, session, loop, spec, principal, state, budget),
            name=f"run:{run.id}:resume",
        )
        self._principals[run.id] = principal
        self._tasks[run.id] = task
        task.add_done_callback(lambda _t, run_id=run.id: self._tasks.pop(run_id, None))
        return await self.store.get_run(run.id) or run

    async def resume_run(self, run_id: str, *, wait: bool = False) -> RunRecord:
        """崩溃/中断续跑（list.md 面试缺口 #5）：从持久化检查点恢复 failed run。

        检查点即事件流与会话历史：会话消息全量持久化（每次工具结果 add 进历史
        即落库）、run_events 存全过程、run.usage 存预算消耗——重启后按消息重建
        循环状态即可从断点继续，不用重头执行。区别于审批停车（decide_approval）：
        停车 run 保存精确的"断在哪一步"（pending_call），failed run 只保存"走到
        哪"（消息序列），恢复 = 以现有消息为新起点再走一轮（模型已见过全部
        历史，不会重做已完成步骤；预算从 run.usage 续算，不因续跑刷新）。

        只有 failed 可续（completed/cancelled/未知状态拒绝）；运行中的 run 拒绝。
        """
        run = await self.store.get_run(run_id)
        if run is None:
            raise KeyError(f"unknown run '{run_id}'")
        if run.status is not RunStatus.FAILED:
            raise ValueError(f"run '{run_id}' is not failed (status={run.status.value}) — nothing to resume")
        session = await self.store.get_session(run.session_id)
        if session is None:
            raise KeyError("session vanished")
        # 原子认领（与审批恢复同款）：并发续跑恰好一个生效
        if not await self.store.transition_run_status(run.id, RunStatus.FAILED.value, RunStatus.RUNNING.value):
            raise ValueError(f"run '{run_id}' was resumed by a concurrent request")
        # 原子认领只改库不改内存对象（DatabaseStore 的 get_run 每次返回新对象）：
        # 必须同步 run.status，否则后面的 update_run(run) 用仍为 FAILED 的快照写回——
        # wait=False 的 HTTP 续跑直接返回 failed，且状态回退让并发请求能重复认领。
        run.status = RunStatus.RUNNING
        try:
            fresh = await self.store.get_run(run.id)
            if fresh is not None and len(fresh.events) > len(run.events):
                run.events = fresh.events
            spec = self.agents.get(run.agent)
            if spec is None:
                raise ValueError(f"unknown agent '{run.agent}' — cannot rebuild the loop")
            subagents = {name: self.agents.get(name) for name in spec.subagents}
            loop = build_loop(self.services, spec, EventEmitter(run.id, keep=len(run.events) + 200), subagents)
            # 与首轮/审批恢复同款装配（缺失时：长流丢早期事件、SSE 订阅者收不到续跑帧）
            self._attach_event_buffer(loop, run)
            self._attach_fanout(loop.events, run.id)
            state = ConversationState(
                messages=list(session.messages), rolling_summary=session.rolling_summary, scratchpad=session.scratchpad
            )
            # 与首轮/审批恢复同款基线（缺位时 _run_dag 的快照 pop 会被旧库值回填）
            state.scratchpad_baseline = set(state.scratchpad)
            budget = LoopBudget(
                max_steps=spec.max_steps,
                max_cost=self.services.settings.agent.max_cost_per_run if self.services.settings else 2.0,
                deadline=time.monotonic() + self.max_seconds_per_run,
            )
            prior_usage = run.usage or {}
            budget.steps = int(prior_usage.get("steps") or 0)
            budget.tool_calls = int(prior_usage.get("tool_calls") or 0)
            budget.tool_errors = int(prior_usage.get("tool_errors") or 0)
            wall_left = prior_usage.get("wall_clock_left")
            if wall_left is not None:
                budget.deadline = time.monotonic() + max(0.0, float(wall_left))
            budget.usage = Usage(
                input_tokens=int(prior_usage.get("input_tokens") or 0),
                output_tokens=int(prior_usage.get("output_tokens") or 0),
                reasoning_tokens=int(prior_usage.get("reasoning_tokens") or 0),
                cached_tokens=int(prior_usage.get("cached_tokens") or 0),
                cost=float(prior_usage.get("cost") or 0),
            )
            principal = self._principals.get(run_id)
            if principal is None and run.principal_roles:
                principal = Principal.from_roles(session.subject, run.principal_roles, tenant=run.principal_tenant)
                logger.info("run %s resumed from persisted principal roles %s", run_id, run.principal_roles)
            if principal is None:
                principal = Principal.from_roles(session.subject, ["editor"], tenant=run.principal_tenant)
                logger.warning("run %s resumed without a recorded principal (legacy row); using editor roles", run_id)
            self._attach_audit(loop.events, run.id, session, principal)
            await loop.events.emit(
                EventType.RUN_RESUMED,
                {"restored_messages": len(state.messages), "prior_steps": budget.steps},
            )
            run.events = self._collect_events(run, loop)
            await self.store.update_run(run)
        except BaseException:
            # 认领后的准备阶段失败（尚未创建执行任务）——安全释放认领，run 回到
            # failed 可重试，而不是楔死在 running 永久占据会话并发槽。与
            # decide_approval 的回退同款（那里回到 waiting_approval）。
            with contextlib.suppress(Exception):
                await self.store.transition_run_status(run.id, RunStatus.RUNNING.value, RunStatus.FAILED.value)
            run.status = RunStatus.FAILED
            raise
        task = asyncio.create_task(
            self._execute_resumed(run, session, loop, spec, principal, state, budget),
            name=f"run:{run.id}:resume",
        )
        self._principals[run.id] = principal
        self._tasks[run.id] = task
        task.add_done_callback(lambda _t, run_id=run.id: self._tasks.pop(run_id, None))
        if wait:
            await self._await_task(run.id, task)
        return await self.store.get_run(run.id) or run

    async def _execute_resumed(
        self,
        run: RunRecord,
        session: SessionRecord,
        loop: Any,
        spec: AgentSpec,
        principal: Principal,
        state: ConversationState,
        budget: LoopBudget,
    ) -> None:
        # 预算绑进上下文（全库核对七 中-9，与 _execute 同款）：恢复后的摘要/重排/记忆抽取同样计费
        with bind_budget(budget):
            await self._execute_resumed_bound(run, session, loop, spec, principal, state, budget)

    async def _execute_resumed_bound(
        self,
        run: RunRecord,
        session: SessionRecord,
        loop: Any,
        spec: AgentSpec,
        principal: Principal,
        state: ConversationState,
        budget: LoopBudget,
    ) -> None:
        subject = session.subject
        ctx = self._tool_context(run, session, principal, state)
        # 审批只放行本次人工批准的那一个调用（全库核对五 高-1）：原实现把历史全部
        # tool_call id 一并放进 approved——id 由兼容层/解析器生成的部署（弱模型、
        # 本地推理；本项目 DemoLLM 修复前每轮都从 call_0_0 起号）在停车→批准后，
        # 模型下一轮复用旧 id 即可让**新的**危险调用免审批执行（实测：1 次审批、
        # 退款执行 2 次）。历史里已执行的调用本就带结果、循环不会重跑；模型复用
        # 旧 id 重发时按未审批停车——这正是审批门应拦截的情形（deny 后同 id 重发
        # 原先也会被静默执行）。
        try:
            with bind(run_id=run.id, session_id=session.id, user_id=subject, agent=spec.name):
                result = await loop.run(state, ctx, budget, subject=subject)
        except ApprovalRequired as exc:  # another call needs approval
            run.status = RunStatus.WAITING_APPROVAL
            run.pending_call = exc.tool_call
            try:
                # 同批（并行）工具中已执行的 safe 结果随 state 留存——停车也要持久化
                # 会话，否则恢复时从 session 重建会把这些结果丢掉（todo 循环层）。
                await self._persist_session(session, state)
                run.usage = {
                    **budget.usage.model_dump(),
                    "steps": budget.steps,
                    "tool_calls": budget.tool_calls,
                    "tool_errors": budget.tool_errors,
                    # 墙钟剩余随快照持久化（全库核对四 杂项）：恢复时续算——原实现
                    # 恢复即全额重置 deadline，反复停车-批准可无限延长墙钟。
                    "wall_clock_left": max(0.0, (budget.deadline or 0.0) - time.monotonic()),
                }
                # 再次停车同样落台账（与 _execute_bound 停车分支同口径）
                run.citations = ctx.evidence.citations()
                # Persist *before* fanning out: the client may POST its decision the
                # moment the event arrives, and the endpoint must already see the parked status.
                await self.store.update_run(run)
                # approval.required 先 stage 入列、与事件一并落库**之后**才 flush（全库核对七
                # 在线验证）：原实现 emit 即推流、事件表在其后的第二次 update_run 才提交——
                # 客户端"见帧即 approve"与该提交并发时，decide_approval 的 get_run 读到
                # 截断事件表，恢复 emitter 的 seq 种子偏低，恢复期所有 seq ≤ 停车已落库
                # max 的事件被 update_run 的 seq>stored_max 过滤器静默丢弃（含批准执行的
                # tool.call/tool.result 执行证据；真实 GLM 在线验证实测复现：run_events
                # 只剩 parking 段与恢复的尾部 delta，批准执行的执行段永久丢失）。
                staged = loop.events.stage(
                    EventType.APPROVAL_REQUIRED,
                    {
                        "tool": exc.tool_call.name,
                        "arguments": exc.tool_call.arguments,
                        "tool_call_id": exc.tool_call.id,
                        "reason": exc.reason,
                    },
                )
                run.events = self._collect_events(run, loop)
                await self.store.update_run(run)
                await loop.events.flush(staged)
            except asyncio.CancelledError:
                # 二次停车写入窗口被取消（全库核对四 中-6）。按取消意图终态化——
                # 终态写入自身再做二次取消兜底（全库核对五 中-1，首轮路径同款）。
                await self._write_cancelled_terminal(
                    run, loop, reason="cancelled while parking", clear_pending=True, budget=budget
                )
                await self._cleanup_snapshots_best_effort(run.session_id)
                self._drop_principal(run.id)
                return
            except Exception as exc:  # noqa: BLE001 - 停车写入窗口的普通异常也必须终态化（全库核对五 中-1）
                await self._fail_run(run, loop, exc, budget=budget)
                return
            return
        except RunCancelled:
            await self._write_cancelled_terminal(run, loop, reason="cancelled by user", budget=budget)
            await self._cleanup_snapshots_best_effort(run.session_id)
            self._drop_principal(run.id)
            return
        except asyncio.CancelledError:
            await self._write_cancelled_terminal(run, loop, reason="cancelled by user", budget=budget)
            await self._cleanup_snapshots_best_effort(run.session_id)
            self._drop_principal(run.id)
            return
        except Exception as exc:  # noqa: BLE001 - 循环失败统一走 _fail_run（含终态写入兜底，全库核对五 中-1）
            await self._fail_run(run, loop, exc, budget=budget)
            return
        try:
            await self._finalize_success(
                run=run,
                session=session,
                loop=loop,
                spec=spec,
                budget=budget,
                state=state,
                result=result,
                subject=subject,
                content=next((m.content for m in reversed(state.messages) if m.role is Role.USER), ""),
                evidence=ctx.evidence,
            )
        except asyncio.CancelledError:
            # 与首轮路径同款兜底：恢复分支的收尾故障/取消此前裸调上穿，任务带异常
            # 终止会让 run 永久 running（全库核对三 高-2 顺带收口）。
            await self._fail_run(run, loop, RunCancelled("cancelled during finalization"), cancelled=True, budget=budget)
            raise
        except Exception as exc:  # noqa: BLE001 - 收尾故障也必须终态化
            await self._fail_run(run, loop, exc, budget=budget)
            return

    # ───────────────────────── cancellation ─────────────────────────
    async def request_cancel(self, run_id: str) -> bool:
        """取消一个 run：运行中 → 取消其任务；停车等审批 → 直接终态化。

        停车（waiting_approval）后执行任务已返回，没有可 cancel 的协程——
        原实现只能返回 False，run 永久占据并发 slot（审计 P1-10）。现在按
        取消意图收口并向订阅者推终态事件，SSE 流随之正常结束。
        """
        task = self._tasks.get(run_id)
        if task is not None and not task.done():
            task.cancel()
            return True
        return await self._cancel_parked(run_id)

    @staticmethod
    def _closure_message(pending: ToolCall, history: list[Message]) -> Message:
        """停车 run 取消后写回会话的闭合消息（全库核对三 补遗-22 / 全库核对七 中-5）。

        历史里有对应的 ``assistant(tool_calls)`` 请求（ReAct / plan_execute：协议消息
        镜像进父会话）时补 tool 结果，与请求配对。没有时——supervisor 顺序转交与
        fan-out：子代理的协议消息只活在 ``sub_state``，父会话从未见过该请求——再补
        tool 消息就只是孤儿，下一轮被 ``sanitize_for_provider`` 整条丢弃，模型看到的
        序列是「退款请求 → 新问题」，"已取消"对模型不可见（实测：父会话
        ``[user, tool(process_refund)]``）。此时改写 USER 位的平台记录（与召回块同款
        降信任位 + ``metadata.kind``），模型可见、控制台可按 kind 单独渲染。
        """
        text = "该操作已被用户取消（cancelled by user）。不要重新执行该操作。"
        paired = any(
            message.role is Role.ASSISTANT and any(call.id == pending.id for call in (message.tool_calls or []))
            for message in history
        )
        if paired:
            return tool_message(pending.id, text, name=pending.name)
        arguments = truncate_text(json_dumps(redact_mapping(pending.arguments)), 300)
        return user_message(
            f"[平台记录] 子代理发起的工具调用 {pending.name}({arguments}) {text}除非用户在后续消息中明确再次要求。",
            kind="cancel_note",
            tool=pending.name,
            tool_call_id=pending.id,
        )

    async def _append_park_closure(self, run: RunRecord, pending: ToolCall | None) -> None:
        """停车取消（含停车写入窗口被 task.cancel 打断的路径）共用的闭合消息落库。

        补遗-22 / 中-5 / 在线验证补充：经每会话锁追加，失败不影响终态化。
        """
        if pending is None:
            return
        lock = self._session_locks.setdefault(run.session_id, asyncio.Lock())
        # 带退避重试（全库核对七 在线验证）：取消与停车分支的事件落库并发时，被取消的
        # update_run 仍持有 SQLite 写锁——原实现的单次尝试 + 静默吞掉会让闭合消息在
        # "database is locked" 里永久丢失（真实 GLM 在线验证实测：取消说明没落库，
        # 下一轮模型重新发起被取消的退款并二次停车）。
        for attempt in range(3):
            lock_taken = False
            try:
                await asyncio.sleep(0.2 * attempt)
                async with lock:
                    lock_taken = True
                    session = await self.store.get_session(run.session_id)
                    if session is None:
                        return
                    session.messages.append(self._closure_message(pending, session.messages))
                    await self.store.save_session(session)
                    return
            except (Exception, asyncio.CancelledError):  # noqa: BLE001 - 闭合尽力而为，重试后仍失败仅告警
                logger.warning(
                    "park closure append attempt %d failed for session %s (run %s)",
                    attempt + 1,
                    run.session_id,
                    run.id,
                    exc_info=attempt == 2,
                )
                if lock_taken:
                    return  # 锁内已失败：重试需重新走锁，交给下一轮
                await asyncio.sleep(0.2)

    async def _cancel_parked(self, run_id: str) -> bool:
        """停车 run 取消：原子认领（waiting_approval → cancelled），与并发审批互斥。

        认领失败说明 run 已被审批恢复（running）或已取消/终态化——返回 False，
        不覆盖任何一方的状态（全库核对一 高-3：原实现无条件下写入，取消与批准
        交叠时"已取消"会被审批覆盖、工具照常执行）。
        """
        run = await self.store.get_run(run_id)
        if run is None:
            return False
        if not await self.store.transition_run_status(run_id, RunStatus.WAITING_APPROVAL.value, RunStatus.CANCELLED.value):
            return False
        run.status = RunStatus.CANCELLED
        run.output = "(run cancelled)"
        pending = run.pending_call
        run.pending_call = None
        run.finished_at = time.time()
        # 停车时待审批的 tool_call 请求已随会话持久化——取消必须像 deny 一样补
        # 工具结果闭合消息（全库核对三 补遗-22，真实模型回归发现）：否则历史里
        # 留下未答复的 assistant(tool_calls)，后续 run 的模型看到 sanitize 合成的
        # "(tool result unavailable)" 占位会把被用户取消的危险操作重新发起
        # （实测：取消退款停车后问"259/7 等于几"，真实 GLM 重新发起同一退款并
        # 二次停车）。经每会话锁追加，失败不影响终态化。
        if pending is not None:
            await self._append_park_closure(run, pending)
        # keep 覆盖全部历史事件（质量复查）：EventEmitter 默认 keep=1000，重放超长
        # run 的历史时会把最早的事件挤出环形缓冲——下方 `run.events = list(emitter.events)`
        # 就会用截断后的序列覆盖 run.events（与 decide_approval 处 keep=len+200 同口径）
        emitter = EventEmitter(run.id, keep=max(1000, len(run.events) + 200))
        # 终态事件要推给在等 SSE 流的订阅者（全库核对一 中-12：原 emitter 无任何
        # sink，停车取消后 SSE 只能等 600s 空闲超时才断）
        self._attach_fanout(emitter, run.id)
        # 重放历史事件再追加终态事件：seq 连续，SSE/持久化重放按原序看到取消
        for event in run.events:
            emitter.seq = max(emitter.seq, event.seq)
            emitter.events.append(event)
        staged = emitter.stage(EventType.RUN_CANCELLED, {"reason": "cancelled while waiting for approval"})
        # 终态事件随 run.events 一并落库（全库核对六 中-8）：原实现 run.events 停留在
        # 停车时点——`GET /runs/{id}/events` 重放里永远没有 run.cancelled（实测 status
        # 已是 cancelled 而事件末尾仍是 approval.required），断线重放通道对这条终态
        # 永远缺最后一帧。emitter.events 此刻已含重放的全部历史 + 终态帧，整表替换。
        run.events = list(emitter.events)
        try:
            await self.store.update_run(run)
        except Exception:  # noqa: BLE001 - 存储故障不扣发终态帧（与 _persist_terminal 同口径）
            logger.exception("failed to persist cancelled terminal state for run %s", run.id)
        await emitter.flush(staged)
        await self._clear_recovery_snapshots(run.session_id)
        self._drop_principal(run.id)
        return True

    async def get_run(self, run_id: str) -> RunRecord | None:
        return await self.store.get_run(run_id)

    async def list_runs(self, session_id: str | None = None, limit: int = 50, subject: str | None = None) -> list[RunRecord]:
        return await self.store.list_runs(session_id, limit, subject=subject)

    async def wait_for_run(self, run_id: str, timeout: float | None = None) -> RunRecord | None:
        task = self._tasks.get(run_id)
        if task is not None:
            with contextlib.suppress(TimeoutError, asyncio.CancelledError):
                await (asyncio.wait_for(asyncio.shield(task), timeout) if timeout else task)
        return await self.store.get_run(run_id)

    async def aclose(self) -> None:
        for task in list(self._tasks.values()):
            if not task.done():
                task.cancel()
        await asyncio.gather(*self._tasks.values(), return_exceptions=True)
        self._tasks.clear()


__all__ = ["AgentRunner", "RunRecord", "RunStatus", "SessionRecord", "SessionStore"]
