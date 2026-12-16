"""API routes: chat (SSE), sessions, runs, approvals, tools, knowledge, evals, admin."""

from __future__ import annotations

import asyncio
import contextlib
from pathlib import Path
from typing import Annotated, Any, Literal

from fastapi import APIRouter, File, Form, HTTPException, Query, UploadFile
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from ..core.agents.loops import normalize_explicit_plan
from ..errors import (
    AppError,
    ConflictError,
    InvalidInputError,
    PermissionDeniedError,
    RateLimitedError,
    ToolPermissionDeniedError,
)
from ..security.permissions import can_access_session, require
from ..utils import new_id, resolve_asset
from .deps import PrincipalDep, StateDep


# ───────────────────────── request/response models ─────────────────────────
class ChatRequest(BaseModel):
    content: str = Field(min_length=1, max_length=24_000)
    session_id: str | None = None
    agent: str | None = None


class WorkflowStepRequest(BaseModel):
    """编排画布上的一个步骤：depends_on 列出必须先完成的步骤 id（面试缺口 #12）。"""

    id: int = Field(gt=0)
    title: str = Field(min_length=1, max_length=200)
    detail: str = Field("", max_length=1000)
    depends_on: list[int] = Field(default_factory=list)


class WorkflowRunRequest(BaseModel):
    goal: str = Field(min_length=1, max_length=24_000)
    steps: list[WorkflowStepRequest] = Field(min_length=1, max_length=12)
    agent: str | None = None
    session_id: str | None = None


class ApprovalRequest(BaseModel):
    decision: str = Field(pattern="^(approve|deny)$")
    tool_call_id: str | None = None


class SessionCreate(BaseModel):
    agent: str = "general"
    # sessions.title 列 String(200)：超长标题 SQLite 畅通、PG 上 INSERT 即 500
    # （全库核对七 低项）
    title: str = Field("", max_length=200)


class SessionPatch(BaseModel):
    title: str | None = Field(None, max_length=200)
    archived: bool | None = None


class ToolInvokeRequest(BaseModel):
    arguments: dict[str, Any] = Field(default_factory=dict)


class KBIngestText(BaseModel):
    text: str = Field(min_length=1, max_length=2_000_000)
    title: str = ""
    kb: str = "default"
    chunk_size: int = 500
    chunk_overlap: int = 80
    replace_existing: bool = True  # 同 kb+title 视为更新（去重），False 追加新文档


class KBSearch(BaseModel):
    query: str
    kb: str | None = None
    # 下界钳到 1（全库核对四 杂项）：负数 top_k 使 hits[:top_k] 倒切（除末尾 |k| 条
    # 外全部返回），不报错；上界对齐 list_runs 的 200 上限口径。
    top_k: int = Field(default=5, ge=1, le=200)
    rerank: bool | None = None


class EvalRunRequest(BaseModel):
    # dataset 只允许数据集名字符：全库核对四 高-2——任意字符串经
    # `examples_dir / f"{dataset}.json"` 拼接 + resolve_asset 对绝对路径放行，
    # 构成路径穿越（"../evil"、"/abs/path" 读宿主任意 .json 并经 422 details
    # 回显内容）。名字 → 路径的拼接只应接受安全文件名。
    dataset: str = Field(pattern=r"^[A-Za-z0-9_-]+$")
    agent: str | None = None
    tags: list[str] | None = None
    use_judge: bool = False


class FeedbackRequest(BaseModel):
    rating: Literal[-1, 0, 1]
    comment: str = ""


def _run_public(run, *, include_events: bool = False) -> dict[str, Any]:
    return run.public(include_events=include_events)


async def _invalidate_kb_cache(state: Any) -> None:
    """知识库变更（入库/删除/重嵌入）后失效应答缓存（全库核对六 中-9）：缓存键只含
    subject+agent+query，不失效则命中路径回放旧文档的答案（实测文档更新后仍回答
    旧政策且 citations 为空），与 refresh-assets 后失效同口径。"""
    if state.services.cache is not None:
        await state.services.cache.invalidate()


# ───────────────────────── sessions & chat ─────────────────────────
sessions_router = APIRouter(tags=["sessions"])
chat_router = APIRouter(tags=["chat"])
runs_router = APIRouter(tags=["runs"])


@sessions_router.post("/sessions")
async def create_session(body: SessionCreate, state: StateDep, principal: PrincipalDep):
    # 未知 agent 预检（全库核对五 低-1）：KeyError 落成 500 internal_error——
    # 用户输入错误当内部错误，与 /chat 的同类修复（三高-5）口径不一致
    if body.agent not in state.services.agents.names():
        raise InvalidInputError(
            f"unknown agent '{body.agent}'; available: {', '.join(state.services.agents.names())}",
            details={"agent": body.agent, "available": state.services.agents.names()},
        )
    session = await state.runner.create_session(principal.subject, body.agent, body.title)
    await state.store.audit(actor=principal.subject, action="session.create", resource=session.id)
    return {"session": session.public()}


@sessions_router.get("/sessions")
async def list_sessions(state: StateDep, principal: PrincipalDep, include_archived: bool = False):
    items = await state.runner.list_sessions(principal.subject, include_archived)
    return {"sessions": [s.public() for s in items]}


@sessions_router.get("/sessions/{session_id}")
async def get_session(session_id: str, state: StateDep, principal: PrincipalDep, include_messages: bool = True):
    session = await state.runner.get_session(session_id)
    if session is None:
        raise HTTPException(404, detail="session not found")
    if not can_access_session(principal, session.subject):
        raise PermissionDeniedError("you do not have access to this session")
    data = session.public()
    if include_messages:
        data["messages"] = [m.to_public_dict() for m in session.messages]
    return {"session": data}


@sessions_router.patch("/sessions/{session_id}")
async def patch_session(session_id: str, body: SessionPatch, state: StateDep, principal: PrincipalDep):
    session = await state.runner.get_session(session_id)
    if session is None:
        raise HTTPException(404, detail="session not found")
    if not can_access_session(principal, session.subject):
        raise PermissionDeniedError("you do not have access to this session")
    updated = None
    if body.title is not None:
        updated = await state.runner.rename_session(session_id, body.title)
    if body.archived is not None:
        updated = await state.runner.archive_session(session_id, body.archived)
    return {"session": updated.public()}


@sessions_router.delete("/sessions/{session_id}")
async def delete_session(session_id: str, state: StateDep, principal: PrincipalDep):
    session = await state.runner.get_session(session_id)
    if session is None:
        raise HTTPException(404, detail="session not found")
    if not can_access_session(principal, session.subject):
        raise PermissionDeniedError("you do not have access to this session")
    await state.runner.delete_session(session_id)
    await state.store.audit(actor=principal.subject, action="session.delete", resource=session_id, outcome="ok")
    return {"deleted": True}


def _sse_frame(event) -> str:  # AgentEvent
    return event.sse_frame()


# 知识库单文件上传上限
MAX_UPLOAD_BYTES = 20_000_000


async def _read_upload_bounded(file: UploadFile, *, limit: int = MAX_UPLOAD_BYTES) -> bytes:
    """有界读取上传文件（全库核对七 中-3）。

    原实现 ``await file.read()`` 先把整个文件物化进内存、再比较上限——持 kb:write 的
    请求体多大内存就涨多大（实测流式上传 120MB：返回 413，但服务进程 VmHWM 105→228MB，
    拒绝发生在物化之后）。Starlette 在 multipart 解析阶段已把文件落到 spool 临时文件并
    记录 ``size``：先按 size 拒绝，再按 ``limit + 1`` 有界读取兜底（size 缺失或与实际
    不符时最多也只物化上限 + 1 字节）。
    """
    too_large = f"file too large ({limit // 1_000_000}MB limit)"
    if file.size is not None and file.size > limit:
        raise AppError(too_large, status_code=413)
    data = await file.read(limit + 1)
    if len(data) > limit:
        raise AppError(too_large, status_code=413)
    return data


def _sse_run_response(runner: Any, run_id: str, queue: asyncio.Queue) -> StreamingResponse:
    """SSE 帧投递 + 终态持久化栅栏 + 退订——/chat 与 /workflows/run 共用。"""
    # 行为与原先内联在 /chat 中的 event_stream 逐字一致：5s keepalive、
    # 600s 空闲断开、终态帧后等 run_events 落齐再收流。
    async def event_stream():
        try:
            idle = 0.0
            while True:
                try:
                    event = await asyncio.wait_for(queue.get(), timeout=5.0)
                except TimeoutError:
                    idle += 5.0
                    if idle > 600:  # 连续 10 分钟无事件即断开（非总流时长）
                        break
                    yield ": keepalive\n\n"
                    continue
                idle = 0.0
                yield _sse_frame(event)
                if event.type in ("run.completed", "run.failed", "run.cancelled"):
                    # Persistence barrier: the runner persists the event list right
                    # after the terminal fan-out; wait briefly so a client polling
                    # GET /runs/{id}/events immediately after this stream closes
                    # already sees the full history.
                    for _ in range(100):
                        stored = await runner.get_run(run_id)
                        if stored is not None and stored.events and stored.events[-1].seq >= event.seq:
                            break
                        await asyncio.sleep(0.03)
                    break
        finally:
            runner.unsubscribe(run_id, queue)

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no", "Connection": "keep-alive"},
    )


@chat_router.post("/chat")
async def chat(body: ChatRequest, state: StateDep, principal: PrincipalDep):
    """Stream one agent turn as Server-Sent Events.

    The stream stays open across a human-approval pause: approve via
    ``POST /runs/{id}/approval`` and the remaining events arrive on the same
    connection (single replica, connection intact). After a disconnect the
    client cannot re-subscribe to the live stream — recover via
    ``GET /runs/{id}/events?after_seq=N``（run_events 持久化重放）。
    """
    # agent:run 把门（全库核对二 中-16）：零权限自定义 key 只认证不授权也能发起
    # LLM run 消耗预算——三个默认角色均持有该权限，UX 不变。
    require(principal, "agent:run")
    # agent 合法性预检（全库核对三 高-5）：原实现只在 create_session/build_loop
    # 里校验——新会话路径 KeyError 落成 500、已有会话路径 SSE 流开着挂到 600s
    # 空闲超时且不留任何 run 记录。入口先查注册表，422 快速失败。
    agent = body.agent or (state.settings.default_agent if not body.session_id else "")
    if body.session_id:
        session = await state.runner.get_session(body.session_id)
        if session is None:
            raise HTTPException(404, detail="session not found")
        if not can_access_session(principal, session.subject):
            raise PermissionDeniedError("you do not have access to this session")
        agent = body.agent or session.agent
    if agent not in state.services.agents.names():
        raise InvalidInputError(
            f"unknown agent '{agent}'; available: {', '.join(state.services.agents.names())}",
            details={"agent": agent, "available": state.services.agents.names()},
        )
    # 子代理引用校验（全库核对五 高-3）：配置错误的 supervisor（如热加载了坏
    # agents.yaml）原先在后台任务里才炸——SSE 开流后无任何事件、无 run 记录，
    # 客户端挂到 600s 空闲超时。入口先查引用，422 快速失败。
    unknown_subagents = [sub for sub in state.services.agents.get(agent).subagents if sub not in state.services.agents.names()]
    if unknown_subagents:
        raise InvalidInputError(
            f"agent '{agent}' references unknown subagent(s): {', '.join(unknown_subagents)}",
            details={"agent": agent, "unknown_subagents": unknown_subagents},
        )
    # supervisor 必须至少有一个子代理（全库核对六 高-2）：空列表（自定义 spec/旧版
    # 热加载写入）放行到 start_run 的 build_loop 才抛 ValueError——run 行与用户消息
    # 已落库，孤儿 running run 无法取消、SSE 只剩 keepalive 直到 600s 空闲超时。
    supervisor_spec = state.services.agents.get(agent)
    if supervisor_spec.mode == "supervisor" and not supervisor_spec.subagents:
        raise InvalidInputError(
            f"agent '{agent}' 是 supervisor 但未配置任何子代理；请在 agents.yaml 中为其配置可用的 subagents",
            details={"agent": agent},
        )
    session_created_here = not body.session_id
    if not body.session_id:
        session = await state.runner.create_session(principal.subject, agent)
    # The endpoint owns id generation so it can subscribe *before* the run starts.
    run_id = new_id("run")
    # 并发上限：按非终态 run 数动态判定（不绑 SSE 连接——审批暂停/断线后
    # run 仍占 slot，终态自动释放）
    active_runs = [r for r in await state.runner.list_runs(session.id) if r.status.value in ("running", "waiting_approval")]
    if len(active_runs) >= state.settings.rate_limit.max_runs_per_session:
        # 限流语义（全库核对二 低-32a）：信封 code=rate_limited + Retry-After（与
        # 限流中间件同口径），不再是裸 AppError 的 app_error
        raise RateLimitedError(
            f"该会话已有 {len(active_runs)} 个运行在进行（含等待审批），请先处理或取消",
            details={"retry_after_seconds": 5},
        )
    queue = state.runner.subscribe(run_id)
    # 对话发起入审计链（审计链：原仅工具直调与运维动作有审计）
    await state.store.audit(
        actor=principal.subject, action="chat.send", resource=run_id, session_id=session.id, detail={"agent": agent}
    )
    # 准备段在开流前同步完成（全库核对七 中-1）：create_run/save_session 等存储错误原先
    # 只能在后台任务里死亡且无人取回——客户端拿到 200 text/event-stream 却 0 帧，挂到
    # 600s 空闲超时，create_session 还留下孤儿会话。现在失败即回普通 HTTP 错误：
    # 未落 run 行的（create_run 之前失败）回滚本请求新建的会话；ValueError/KeyError 是
    # 配置/输入问题按 422/404 回，其余交给全局 500 处理器（日志留栈）。
    try:
        prepared = await state.runner.prepare_run(session.id, body.content, principal=principal, agent=agent, run_id=run_id)
    except Exception as exc:
        state.runner.unsubscribe(run_id, queue)
        if session_created_here and not await state.runner.list_runs(session.id):
            with contextlib.suppress(Exception):
                await state.runner.delete_session(session.id)
        if isinstance(exc, ValueError):
            raise InvalidInputError(str(exc)) from exc
        if isinstance(exc, KeyError):
            raise HTTPException(404, detail="session not found") from exc
        raise
    # 订阅已建立、准备已完成：开流前就启动后台任务——响应尚未开始客户端就断开时 run 照常
    # 执行并持久化（事件经扇出进已订阅队列，不丢帧）。
    await state.runner.launch(prepared)

    return _sse_run_response(state.runner, run_id, queue)


@chat_router.post("/workflows/run")
async def run_workflow(body: WorkflowRunRequest, state: StateDep, principal: PrincipalDep):
    """执行用户在编排画布上画好的 DAG 计划（面试缺口 #12）。

    与 /chat 的差别：计划由请求体显式给出，不调用规划 LLM；经 runner 注入
    scratchpad 后复用 PlanExecuteLoop 的 depends_on 波次调度（同层并行、
    依赖失败级联跳过）、审批停车、预算与终态落库。SSE 帧形态与 /chat 完全一致。
    """
    require(principal, "agent:run")
    plan = normalize_explicit_plan([step.model_dump() for step in body.steps])
    agent = body.agent or (state.settings.default_agent if not body.session_id else "")
    if body.session_id:
        session = await state.runner.get_session(body.session_id)
        if session is None:
            raise HTTPException(404, detail="session not found")
        if not can_access_session(principal, session.subject):
            raise PermissionDeniedError("you do not have access to this session")
        agent = body.agent or session.agent
    if agent not in state.services.agents.names():
        raise InvalidInputError(
            f"unknown agent '{agent}'; available: {', '.join(state.services.agents.names())}",
            details={"agent": agent, "available": state.services.agents.names()},
        )
    # 显式计划只对 plan_execute 有意义：投给 react/supervisor 会被静默忽略，
    # 用户以为编排生效实际没有——入口即拒绝，给出可操作的 422。
    if state.services.agents.get(agent).mode != "plan_execute":
        raise InvalidInputError(
            f"agent '{agent}' 不是 plan_execute 模式，无法执行编排计划",
            details={"agent": agent, "mode": state.services.agents.get(agent).mode},
        )
    session_created_here = not body.session_id
    if session_created_here:
        session = await state.runner.create_session(principal.subject, agent)
    run_id = new_id("run")
    active_runs = [r for r in await state.runner.list_runs(session.id) if r.status.value in ("running", "waiting_approval")]
    if len(active_runs) >= state.settings.rate_limit.max_runs_per_session:
        raise RateLimitedError(
            f"该会话已有 {len(active_runs)} 个运行在进行（含等待审批），请先处理或取消",
            details={"retry_after_seconds": 5},
        )
    queue = state.runner.subscribe(run_id)
    await state.store.audit(
        actor=principal.subject,
        action="workflow.run",
        resource=run_id,
        session_id=session.id,
        detail={"agent": agent, "steps": len(plan)},
    )
    try:
        prepared = await state.runner.prepare_run(
            session.id, body.goal, principal=principal, agent=agent, run_id=run_id, plan=plan
        )
    except Exception as exc:
        state.runner.unsubscribe(run_id, queue)
        if session_created_here and not await state.runner.list_runs(session.id):
            with contextlib.suppress(Exception):
                await state.runner.delete_session(session.id)
        if isinstance(exc, ValueError):
            raise InvalidInputError(str(exc)) from exc
        if isinstance(exc, KeyError):
            raise HTTPException(404, detail="session not found") from exc
        raise
    await state.runner.launch(prepared)
    return _sse_run_response(state.runner, run_id, queue)


@runs_router.get("/runs")
async def list_runs(state: StateDep, principal: PrincipalDep, session_id: str | None = None, limit: int = 50):
    if session_id:
        session = await state.runner.get_session(session_id)
        if session and not can_access_session(principal, session.subject):
            raise PermissionDeniedError("you do not have access to this session")
    # 属主过滤：不带 session_id 时只返回调用者自己的 run（run 记录含输入/输出
    # 与待审批参数，跨租户可见是越权——审计 P1-4）；admin 经通配符看全部。
    subject = None if principal.is_admin else principal.subject
    # 下界钳到 0（全库核对二 低-22）：SQLite LIMIT -1 语义为无上限、PG 直接报错
    runs = await state.runner.list_runs(session_id, max(0, min(limit, 200)), subject=subject)
    return {"runs": [_run_public(r) for r in runs]}


@runs_router.get("/runs/{run_id}")
async def get_run(run_id: str, state: StateDep, principal: PrincipalDep, include_events: bool = True):
    run = await state.runner.get_run(run_id)
    if run is None:
        raise HTTPException(404, detail="run not found")
    # fail-closed（全库核对三 低-21）：原实现 `if session and not ...` 在会话查不到
    # 时直接跳过属主检查（fail-open）——内存版 SessionStore 删会话不删 run，任何
    # 登录用户即可读他人 run 全文。会话缺失一律 404。
    session = await state.runner.get_session(run.session_id)
    if session is None or not can_access_session(principal, session.subject):
        raise HTTPException(404, detail="run not found")
    return {"run": _run_public(run, include_events=include_events)}


@runs_router.get("/runs/{run_id}/events")
async def run_events(run_id: str, state: StateDep, principal: PrincipalDep, after_seq: int = 0):
    """Persisted event replay (SSE Last-Event-ID recovery)."""
    run = await state.runner.get_run(run_id)
    if run is None:
        raise HTTPException(404, detail="run not found")
    session = await state.runner.get_session(run.session_id)
    if session is None or not can_access_session(principal, session.subject):
        raise HTTPException(404, detail="run not found")  # fail-closed（全库核对三 低-21）
    events = [e for e in run.events if e.seq > after_seq]
    return {
        "events": [
            {"id": f"{run_id}:{e.seq}", "seq": e.seq, "type": e.type, "agent": e.agent, "data": e.data, "timestamp": e.timestamp}
            for e in events
        ],
        "status": run.status.value,
    }


@runs_router.post("/runs/{run_id}/cancel")
async def cancel_run(run_id: str, state: StateDep, principal: PrincipalDep):
    run = await state.runner.get_run(run_id)
    if run is None:
        raise HTTPException(404, detail="run not found")
    session = await state.runner.get_session(run.session_id)
    if session is None or not can_access_session(principal, session.subject):
        raise HTTPException(404, detail="run not found")  # fail-closed（全库核对三 低-21）
    cancelled = await state.runner.request_cancel(run_id)
    await state.store.audit(actor=principal.subject, action="run.cancel", resource=run_id)
    return {"requested": cancelled}


@runs_router.post("/runs/{run_id}/resume")
async def resume_run(run_id: str, state: StateDep, principal: PrincipalDep):
    """崩溃/中断续跑（list.md 面试缺口 #5）：failed run 从持久化检查点（会话消息
    + run_events + run.usage）重建循环状态继续执行，不重头再来。"""
    run = await state.runner.get_run(run_id)
    if run is None:
        raise HTTPException(404, detail="run not found")
    session = await state.runner.get_session(run.session_id)
    if session is None or not can_access_session(principal, session.subject):
        raise HTTPException(404, detail="run not found")  # fail-closed（全库核对三 低-21）
    # 续跑重新进入执行循环（可触发写工具），与 /chat 同口径校验 agent:run
    require(principal, "agent:run")
    resumed = await state.runner.resume_run(run_id)
    await state.store.audit(actor=principal.subject, action="run.resume", resource=run_id)
    return {"status": resumed.status.value}


@runs_router.post("/runs/{run_id}/approval")
async def decide_approval(run_id: str, body: ApprovalRequest, state: StateDep, principal: PrincipalDep):
    run = await state.runner.get_run(run_id)
    if run is None:
        raise HTTPException(404, detail="run not found")
    session = await state.runner.get_session(run.session_id)
    if session is None or not can_access_session(principal, session.subject):
        raise HTTPException(404, detail="run not found")  # fail-closed（全库核对三 低-21）
    require(principal, "approval:decide")
    # 审批人与发起人分离（第五轮设计风险 R3，opt-in）：默认关闭保持单操作者
    # HITL 模型；多租户开启后，发起人不得批准自己的危险操作。
    if state.settings.agent.approval_require_different_subject and principal.subject == session.subject:
        raise PermissionDeniedError(
            "审批人与发起人必须不同（MYAGENT_AGENT__APPROVAL_REQUIRE_DIFFERENT_SUBJECT=true）",
            details={"run_subject": session.subject, "approver": principal.subject},
        )
    if run.status.value != "waiting_approval":
        # 对非停车 run 提交审批是调用方错误：409 而非 500（审计 P2，原实现
        # 落到 runner 的 ValueError 被兜底成 internal_error）
        raise ConflictError(f"run '{run_id}' is not waiting for approval (status: {run.status.value})")
    # 认领前先快照 pending（live-approval-259：decide_approval 返回后
    # pending_call 已置空，tool 会恒 null）；审计在**原子认领成功后**落库
    # （全库核对三 中-9：原先先落审计后认领——stale tool_call_id 的 409 也
    # 留下一条 outcome=ok 的"批准"记录，同一 run 出现两次成功批准）。参数
    # 由仓储侧脱敏。
    pending = run.pending_call
    try:
        run = await state.runner.decide_approval(run_id, body.decision, tool_call_id=body.tool_call_id)
    except ValueError as exc:
        # 并发审批/取消竞争下原子认领失败（全库核对一 高-3）：409 而非 500，
        # 且不落审计（决策并未发生）
        raise ConflictError(str(exc)) from exc
    await state.store.audit(
        actor=principal.subject,
        action="run.approval",
        resource=run_id,
        session_id=run.session_id,
        outcome="ok" if body.decision == "approve" else "denied",
        detail={
            "decision": body.decision,
            "tool": pending.name if pending else None,
            "arguments": pending.arguments if pending else None,
        },
    )
    return {"run": _run_public(run)}


@runs_router.post("/runs/{run_id}/feedback")
async def add_feedback(run_id: str, body: FeedbackRequest, state: StateDep, principal: PrincipalDep):
    # feedback:write 原先定义后从未被检查（全库核对三 低-13）：现在接线，零权限
    # 自定义 key 不再能对任意可读 run 打分
    require(principal, "feedback:write")
    run = await state.runner.get_run(run_id)
    if run is None:
        raise HTTPException(404, detail="run not found")
    session = await state.runner.get_session(run.session_id)
    if session is None or not can_access_session(principal, session.subject):
        raise PermissionDeniedError("you do not have access to this run")
    await state.store.add_feedback(run_id, body.rating, body.comment, principal.subject, run.session_id)
    await state.store.audit(actor=principal.subject, action="run.feedback", resource=run_id, detail={"rating": body.rating})
    return {"recorded": True}


# ───────────────────────── tools / agents / models ─────────────────────────
platform_router = APIRouter(tags=["platform"])


@platform_router.get("/tools")
async def list_tools(state: StateDep, principal: PrincipalDep):
    return {"tools": state.services.registry.describe(principal)}


@platform_router.post("/tools/{name}/invoke")
async def invoke_tool(name: str, body: ToolInvokeRequest, state: StateDep, principal: PrincipalDep):
    """Manual tool invocation (API callers): strict mode raises typed errors."""
    from ..core.tools.base import ToolContext

    ctx = ToolContext(principal=principal, user_id=principal.subject, services=state.services)
    try:
        result = await state.services.registry.invoke(name, body.arguments, ctx, strict=True)
    except Exception as exc:
        # 被拒/失败的直调也要落审计（全库核对五 低-2）：strict 模式在权限拒绝/
        # 超时/未知工具时先抛错，原实现审计在调用之后永不执行——安全上最该
        # 留痕的失败尝试恰恰没有记录。参数仓储侧脱敏同口径。
        await state.store.audit(
            actor=principal.subject,
            action="tool.invoke",
            resource=name,
            outcome="denied" if isinstance(exc, ToolPermissionDeniedError) else "error",
            detail={"arguments": body.arguments, "error": str(exc)[:500]},
        )
        raise
    await state.store.audit(
        actor=principal.subject,
        action="tool.invoke",
        resource=name,
        outcome="ok" if result.success else "error",
        detail={"arguments": body.arguments},
    )
    return {"result": result.model_dump(mode="json")}


@platform_router.get("/agents")
async def list_agents(state: StateDep, principal: PrincipalDep):
    # 需登录（审计 P1-4）：agent 描述/拓扑属于平台信息，不对匿名暴露
    return {
        "agents": [
            {
                "name": spec.name,
                "description": spec.description,
                "mode": spec.mode,
                "subagents": spec.subagents,
                "use_knowledge": spec.use_knowledge,
                "use_memory": spec.use_memory,
                "max_steps": spec.max_steps,
            }
            for spec in state.services.agents.all()
        ]
    }


@platform_router.get("/models")
async def list_models(state: StateDep, principal: PrincipalDep):
    return {"models": state.services.router.describe()}


@platform_router.get("/memory")
async def list_memory(state: StateDep, principal: PrincipalDep):
    # memory:* 权限接线（全库核对六 低项）：权限定义后从未被检查——零权限 key
    # 200（对照 /audit 403）、无 memory:* 的 viewer 通过授权门仅在查找时 404。
    require(principal, "memory:read")
    if state.services.memory is None:
        return {"items": []}
    items = await state.services.memory.list_for(principal.subject)
    return {"items": [item.to_dict() for item in items]}


@platform_router.post("/memory/reembed")
async def memory_reembed(state: StateDep, principal: PrincipalDep):
    """按当前 embedding 模型重嵌入维度不匹配的记忆（切换模型后的迁移，与 /kb/reembed 对应）。"""
    require(principal, "memory:write")
    if state.services.memory is None:
        raise HTTPException(404, detail="memory service disabled")
    report = await state.services.memory.reembed_mismatched()
    await state.store.audit(actor=principal.subject, action="memory.reembed", outcome="ok", detail=report)
    return {"report": report}


@platform_router.delete("/memory/{item_id}")
async def delete_memory(item_id: str, state: StateDep, principal: PrincipalDep):
    require(principal, "memory:write")
    if state.services.memory is None:
        raise HTTPException(404, detail="memory service disabled")
    deleted = await state.services.memory.forget(principal.subject, item_id)
    if not deleted:
        raise HTTPException(404, detail="memory not found")
    return {"deleted": True}


# ───────────────────────── knowledge base ─────────────────────────
kb_router = APIRouter(prefix="/kb", tags=["knowledge"])


@kb_router.post("/ingest/text")
async def ingest_text(body: KBIngestText, state: StateDep, principal: PrincipalDep):
    require(principal, "kb:write")
    document = await state.services.knowledge.ingest_text(
        body.text,
        title=body.title,
        kb=body.kb,
        chunk_size=body.chunk_size,
        chunk_overlap=body.chunk_overlap,
        principal=principal,
        replace_existing=body.replace_existing,
    )
    await _invalidate_kb_cache(state)
    await state.store.audit(
        actor=principal.subject, action="kb.ingest", resource=document.id, detail={"kb": body.kb, "title": document.title}
    )
    return {"document": document.public()}


@kb_router.post("/ingest/file")
async def ingest_file(
    state: StateDep,
    principal: PrincipalDep,
    file: Annotated[UploadFile, File(...)],
    kb: str = Form("default"),
    title: str = Form(""),
    replace_existing: bool = Form(True),
):
    require(principal, "kb:write")
    data = await _read_upload_bounded(file)
    document = await state.services.knowledge.ingest_bytes(
        data,
        file.filename or "upload.txt",
        kb=kb,
        title=title,
        principal=principal,
        replace_existing=replace_existing,
    )
    await _invalidate_kb_cache(state)
    await state.store.audit(
        actor=principal.subject,
        action="kb.ingest",
        resource=document.id,
        # 租户入审计（多租户隔离）：跨租户数据操作的留痕可追查
        detail={"kb": kb, "filename": file.filename, "tenant": principal.tenant},
    )
    return {"document": document.public()}


@kb_router.get("/documents")
async def kb_documents(state: StateDep, principal: PrincipalDep, kb: str | None = None):
    # 与 /kb/search 同口径把门（全库核对二 低-18）：文档元数据不能对零权限 key 枚举
    require(principal, "kb:read")
    # 传 principal：服务端按租户过滤（多租户隔离），控制台只拿到本租户可见的元数据
    docs = await state.services.knowledge.list_documents(kb, principal=principal)
    return {"documents": [d.public() for d in docs]}


@kb_router.post("/reembed")
async def kb_reembed(state: StateDep, principal: PrincipalDep, kb: str | None = None):
    """按当前 embedding 模型原地重嵌入维度不匹配的知识块（模型切换后的迁移）。"""
    require(principal, "kb:write")
    report = await state.services.knowledge.reembed_mismatched(kb=kb, principal=principal)
    await _invalidate_kb_cache(state)  # KB 变更失效应答缓存（中-9）
    await state.store.audit(
        actor=principal.subject, action="kb.reembed", outcome="ok", detail={**report, "tenant": principal.tenant}
    )
    return {"report": report}


@kb_router.delete("/documents/{document_id}")
async def kb_delete(document_id: str, state: StateDep, principal: PrincipalDep):
    require(principal, "kb:write")
    deleted = await state.services.knowledge.delete_document(document_id, principal=principal)
    if not deleted:
        raise HTTPException(404, detail="document not found")
    await _invalidate_kb_cache(state)  # KB 变更失效应答缓存（中-9）
    await state.store.audit(
        actor=principal.subject, action="kb.delete", resource=document_id, detail={"tenant": principal.tenant}
    )
    return {"deleted": True}


@kb_router.post("/search")
async def kb_search(body: KBSearch, state: StateDep, principal: PrincipalDep):
    # 与其余 kb.* 端点同口径把门：检索也需要 kb:read（此前漏检，仅靠服务层租户过滤）
    require(principal, "kb:read")
    hits = await state.services.knowledge.search(
        body.query,
        principal=principal,
        top_k=body.top_k,
        kb=body.kb,
        rerank=body.rerank,
    )
    return {"results": [hit.to_dict() | {"text": hit.text} for hit in hits]}


# ───────────────────────── evals / admin ─────────────────────────
admin_router = APIRouter(tags=["admin"])


@admin_router.post("/evals/run")
async def evals_run(body: EvalRunRequest, state: StateDep, principal: PrincipalDep):
    require(principal, "eval:run")
    # Path 包裹必须保留（全库核对三 高-4）：examples_dir 默认 None 时字面量
    # "datasets" 是 str——75bba97 把 Path(...) 弄丢后 str / str 直接 TypeError，
    # 默认配置下评测端点必 500（测试夹具都显式传 examples_dir 故零覆盖）。
    dataset_path = resolve_asset(Path(state.settings.examples_dir or "datasets") / f"{body.dataset}.json")
    if not dataset_path.exists():
        raise HTTPException(404, detail=f"dataset '{body.dataset}' not found under {dataset_path.parent}")
    from ..evals.dataset import EvalDataset
    from ..evals.metrics import LLMJudge
    from ..evals.runner import EvalRunner

    # body 级 agent 预检（全库核对四 低-28）：未知 agent 原先返回 200 空报告（语义含糊）
    if body.agent and body.agent not in state.runner.agents.names():
        raise InvalidInputError(f"unknown agent '{body.agent}'", details={"known": state.runner.agents.names()})
    # 数据集格式/JSON 非法由 EvalDataset.load 统一映射 InvalidInputError（中-10）
    dataset = EvalDataset.load(dataset_path)
    judge = LLMJudge(state.services.router.llm()) if body.use_judge else None
    evaluator = EvalRunner(state.runner, judge=judge, principal=principal)
    report = await evaluator.run(dataset, agent=body.agent, tags=body.tags, use_judge=body.use_judge)
    return {"report": report}


@admin_router.get("/evals")
async def evals_list(state: StateDep, principal: PrincipalDep):
    # 与兄弟端点 /evals/{eval_id}、/evals/compare 同口径把门（全库核对二 低-18）
    require(principal, "eval:run")
    if state.store is None:
        return {"runs": []}
    return {"runs": await state.store.list_eval_runs()}


# 注意：/evals/compare 必须声明在 /evals/{eval_id} 之前，否则 "compare" 会被
# 当作 eval_id 吞掉（路由遮蔽，对比端点不可达）。
@admin_router.get("/evals/compare")
async def evals_compare(
    state: StateDep,
    principal: PrincipalDep,
    current: str = Query(..., description="当前评测 ID"),
    baseline: str = Query(..., description="基线评测 ID"),
):
    """两次评测的趋势对比（通过率/延迟/成本 delta + 逐用例状态迁移）。"""
    require(principal, "eval:run")
    from ..evals.metrics import compare_reports

    if state.store is None:
        raise HTTPException(404, detail="persistence disabled")
    current_results = await state.store.get_eval_results(current)
    baseline_results = await state.store.get_eval_results(baseline)
    if not current_results or not baseline_results:
        raise HTTPException(404, detail="eval id not found")

    def fake_agg(results, eval_id):
        cases = len(results)
        passed = sum(1 for r in results if r["passed"])
        return {
            "eval_id": eval_id,
            "cases": cases,
            "passed": passed,
            "pass_rate": round(passed / cases, 3) if cases else 0.0,
            "avg_latency_ms": sum(r["latency_ms"] for r in results) / cases if cases else 0,
            "total_cost_usd": sum(r["cost_usd"] for r in results),
            "results": results,
        }

    return {"comparison": compare_reports(fake_agg(current_results, current), fake_agg(baseline_results, baseline))}


@admin_router.get("/evals/{eval_id}")
async def eval_results(eval_id: str, state: StateDep, principal: PrincipalDep):
    require(principal, "eval:run")
    if state.store is None:
        return {"results": []}
    results = await state.store.get_eval_results(eval_id)
    # 质量均值随行返回（条目存于 score_json，无需改表；无质量条目的历史评测 quality 为空）
    from ..evals.metrics import quality_means

    return {"results": results, "quality": quality_means(results)}


@admin_router.get("/audit")
async def audit_list(
    state: StateDep, principal: PrincipalDep, limit: int = 100, action: str | None = None, outcome: str | None = None
):
    require(principal, "audit:read")
    # 下界钳到 0（全库核对二 低-22）：负数 limit 不再退化为全表
    # 属主收窄（全库核对五 中-3）：审计行含 run_id/session_id/工具与参数——
    # 非 admin 只读自己的审计行，admin（"*" 通配）保留全平台视角。
    return {
        "records": await state.store.list_audit(
            limit=max(0, min(limit, 500)),
            action=action,
            outcome=outcome,
            actor=None if principal.is_admin else principal.subject,
        )
    }


@admin_router.post("/audit/purge")
async def audit_purge(state: StateDep, principal: PrincipalDep):
    """清理超过保留期的审计与运行事件（admin，仅 DB 后端）。"""
    # 破坏性操作用独立写权限把门，不再复用读权限 audit:read（审计 P1-4）
    require(principal, "audit:write")
    if state.store is None:
        raise HTTPException(404, detail="persistence disabled")
    report = await state.store.purge_expired(
        retention_days=state.settings.audit.retention_days,
        purge_events=state.settings.audit.purge_events,
        event_retention_days=state.settings.audit.event_retention_days,
    )
    await state.store.audit(actor=principal.subject, action="audit.purge", outcome="ok", detail=report)
    return {"report": report}


@admin_router.post("/agents/refresh-assets")
async def agents_refresh_assets(state: StateDep, principal: PrincipalDep):
    """显式触发热加载：重读 prompts/agents.yaml 并覆盖已注册 spec。"""
    require(principal, "agent:write")
    updated = state.services.agents.refresh_assets()
    # persona 变更后应答缓存同批失效（全库核对五 低-11）：缓存键只含
    # subject+agent+query——不清则 TTL 窗口（默认 1h）内继续回放旧 persona
    # 生成的回答，热加载对已问过的问题不生效。
    if state.services.cache is not None:
        await state.services.cache.invalidate()
    return {"updated": updated, "agents": state.services.agents.names()}


@admin_router.get("/mcp")
async def mcp_status(state: StateDep, principal: PrincipalDep):
    require(principal, "mcp:use")
    manager = state.services.mcp
    return {"servers": manager.describe() if manager else []}


@admin_router.post("/mcp/{name}/reload")
async def mcp_reload(name: str, state: StateDep, principal: PrincipalDep):
    require(principal, "mcp:use")
    manager = state.services.mcp
    if manager is None or name not in manager.connections:
        raise HTTPException(404, detail="mcp server not found")
    tools = await manager.reload(name)
    return {"server": name, "tools": [t.name for t in tools]}


@admin_router.get("/cache")
async def cache_stats(state: StateDep, principal: PrincipalDep):
    require(principal, "audit:read")
    cache = state.services.cache
    return {"cache": cache.stats() if cache else None}


@admin_router.post("/cache/invalidate")
async def cache_invalidate(state: StateDep, principal: PrincipalDep, agent: str | None = None):
    # 破坏性操作用独立写权限把门，不再复用读权限 audit:read（审计 P1-4）
    require(principal, "cache:write")
    if state.services.cache is None:
        return {"invalidated": 0}
    return {"invalidated": await state.services.cache.invalidate(agent)}


all_routers = [chat_router, sessions_router, runs_router, platform_router, kb_router, admin_router]

__all__ = ["all_routers", "sessions_router", "chat_router", "runs_router", "platform_router", "kb_router", "admin_router"]
