"""Database-backed persistence: sessions/runs/events + audit + feedback.

Implements the same surface as the runner's in-memory :class:`SessionStore`,
so the API server can swap one for the other without touching the kernel.
Messages are stored as individual rows (position-indexed) so sessions can be
rehydrated exactly, including tool-call protocols.
"""

from __future__ import annotations

import json
import time
from typing import Any

from sqlalchemy import Integer, delete, func, select, update
from sqlalchemy import inspect as sa_inspect
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ..core.events import AgentEvent, EventType
from ..core.runtime.runner import RunRecord, RunStatus, SessionRecord, SessionStore
from ..core.types import Message, Role, ToolCall
from ..security.redact import redact_mapping, redact_text
from ..utils import new_id
from .models import AuditRow, EvalResultRow, FeedbackRow, MessageRow, RunEventRow, RunRow, SessionRow


def _redact_pii_in(value: Any) -> Any:
    """递归对 dict/list 内的字符串做 PII 脱敏（全库核对四 低-29）。"""
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, dict):
        return {key: _redact_pii_in(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_redact_pii_in(item) for item in value]
    return value


class DatabaseStore(SessionStore):
    """Async SQLAlchemy implementation of the runner's persistence protocol."""

    def __init__(self, factory: async_sessionmaker[AsyncSession], *, audit_enabled: bool = True) -> None:
        self.factory = factory
        self.audit_enabled = audit_enabled

    # ───────────────────────── sessions ─────────────────────────
    async def create_session(self, subject: str, agent: str, title: str = "", session_id: str | None = None) -> SessionRecord:
        record = SessionRecord(id=session_id or new_id("sess"), subject=subject, agent=agent, title=title)
        async with self.factory() as session:
            session.add(SessionRow(id=record.id, subject=subject, agent=agent, title=title))
            await session.commit()
        return record

    async def _load_messages(self, session: AsyncSession, session_id: str) -> list[Message]:
        rows = (
            (await session.execute(select(MessageRow).where(MessageRow.session_id == session_id).order_by(MessageRow.idx)))
            .scalars()
            .all()
        )
        return [_row_to_message(row) for row in rows]

    async def get_session(self, session_id: str) -> SessionRecord | None:
        async with self.factory() as session:
            row = (await session.execute(select(SessionRow).where(SessionRow.id == session_id))).scalar_one_or_none()
            if row is None:
                return None
            record = SessionRecord(
                id=row.id,
                subject=row.subject,
                agent=row.agent,
                title=row.title,
                rolling_summary=row.rolling_summary,
                scratchpad=json.loads(row.scratchpad_json or "{}"),
                archived=row.archived,
                created_at=row.created_at,
                updated_at=row.updated_at,
            )
            record.messages = await self._load_messages(session, session_id)
            return record

    async def list_sessions(self, subject: str | None = None, include_archived: bool = False) -> list[SessionRecord]:
        query = select(SessionRow)
        if not include_archived:
            query = query.where(SessionRow.archived.is_(False))
        if subject is not None:
            query = query.where(SessionRow.subject == subject)
        async with self.factory() as session:
            rows = (await session.execute(query.order_by(SessionRow.updated_at.desc()))).scalars().all()
        records = [
            SessionRecord(
                id=row.id,
                subject=row.subject,
                agent=row.agent,
                title=row.title,
                rolling_summary=row.rolling_summary,
                archived=row.archived,
                created_at=row.created_at,
                updated_at=row.updated_at,
            )
            for row in rows
        ]
        return records

    async def save_session(self, record: SessionRecord) -> None:
        record.updated_at = time.time()
        async with self.factory() as session:
            await session.execute(
                update(SessionRow)
                .where(SessionRow.id == record.id)
                .values(
                    agent=record.agent,
                    title=record.title,
                    rolling_summary=record.rolling_summary,
                    scratchpad_json=json.dumps(record.scratchpad, ensure_ascii=False),
                    archived=record.archived,
                    updated_at=record.updated_at,
                )
            )
            # 增量写：长会话每轮 run 只追加尾部新消息，不再整表重写。
            # 前缀一致性检查兜底裁剪/重排等非追加改动（罕见时回退全量重写）。
            existing = (
                await session.execute(
                    select(MessageRow.id, MessageRow.content, MessageRow.metadata_json, MessageRow.idx)
                    .where(MessageRow.session_id == record.id)
                    .order_by(MessageRow.idx)
                )
            ).all()
            existing_ids = [row.id for row in existing]
            new_ids = [m.id for m in record.messages]
            if existing_ids == new_ids[: len(existing_ids)]:
                overlaps = len(existing_ids)
                # 前缀行也可能被原地修改（同 id 重写 content/metadata）：逐行
                # 比对内容，变了执行 UPDATE——原实现只看 id，改写静默不落库
                # （全库核对二 低-32c）。
                for row, message in zip(existing, record.messages[:overlaps], strict=False):
                    metadata_json = json.dumps(message.metadata, ensure_ascii=False, default=str)
                    if row.content == message.content and (row.metadata_json or "{}") == metadata_json:
                        continue
                    await session.execute(
                        update(MessageRow)
                        .where(MessageRow.id == message.id)
                        .values(content=message.content, metadata_json=metadata_json)
                    )
                # 删除被裁剪的尾部行（如摘要压缩后历史变短）
                await session.execute(delete(MessageRow).where(MessageRow.session_id == record.id, MessageRow.idx >= overlaps))
                for index in range(overlaps, len(record.messages)):
                    session.add(_message_to_row(record.messages[index], record.id, index))
            else:
                await session.execute(delete(MessageRow).where(MessageRow.session_id == record.id))
                for index, message in enumerate(record.messages):
                    session.add(_message_to_row(message, record.id, index))
            await session.commit()

    async def delete_session(self, session_id: str) -> bool:
        async with self.factory() as session:
            await session.execute(delete(MessageRow).where(MessageRow.session_id == session_id))
            await session.execute(
                delete(RunEventRow).where(RunEventRow.run_id.in_(select(RunRow.id).where(RunRow.session_id == session_id)))
            )
            await session.execute(delete(RunRow).where(RunRow.session_id == session_id))
            result = await session.execute(delete(SessionRow).where(SessionRow.id == session_id))
            await session.commit()
            return result.rowcount > 0

    # ───────────────────────── runs ─────────────────────────
    async def create_run(self, run: RunRecord) -> RunRecord:
        async with self.factory() as session:
            session.add(_run_to_row(run))
            await session.commit()
        return run

    async def update_run(self, run: RunRecord) -> None:
        async with self.factory() as session:
            # 已删 run 不复活（全库核对五 中-11 及其全文件回归追加）：delete_session
            # 会级联删 run 行，在途 run 被取消后的终态写入不得把它写回。初版用
            # "SELECT 存在检查 + merge"两步——与 DELETE 并发交错时 SELECT 读到存在、
            # merge（UPSERT）落在删除之后，已删行照样复活（全文件跑高概率复现）。
            # 条件 UPDATE 单语句原子：行不存在则 rowcount==0，直接跳过（事件一并
            # 不写），从根上消除复活窗口。
            row = _run_to_row(run)
            # 只写 _run_to_row 实际携带的列（与原 merge 语义一致）：getattr 遍历全部列
            # 会把构造器未设置的列（trace_json——NOT NULL、靠 INSERT 默认值）取成 None
            # 写回，直接违反非空约束（实测 IntegrityError → 终态写不进库）。
            row_state = sa_inspect(row)
            values = {
                attr.columns[0].name: row_state.dict[attr.key]
                for attr in row_state.mapper.column_attrs
                if attr.key in row_state.dict and attr.key != "id"
            }
            result = await session.execute(update(RunRow).where(RunRow.id == run.id).values(values))
            if not result.rowcount:
                return
            # 事件增量写：只插入尚未持久化的 seq（一次 run 内 update_run 会被
            # 多次调用——停车/终态各一次，逐 token 事件×全量删插是写放大，
            # 且 keep=1000 环形截断会把早期 tool.call 从内存挤掉，全量重写
            # 会把它们从 DB 也删掉——审计 P2）。DB 侧不做环形截断。
            stored_max = (
                await session.execute(select(func.max(RunEventRow.seq)).where(RunEventRow.run_id == run.id))
            ).scalar() or 0
            for event in run.events:
                if event.seq <= stored_max:
                    continue
                # TOOL_CALL / APPROVAL_REQUIRED 参数与审计同口径脱敏（全库核对二
                # 低-19 + 四 中-9）：run_events 落库与 GET /runs/{id}/events 回放均
                # 不带明文凭证。停车事件携带待审批调用的原始 arguments——漏脱敏时
                # Authorization 等凭证明文落库（保留期默认 14 天）并进 DB 备份，
                # 同一次停车的两份持久化（tool.call 已遮、approval.required 明文）
                # 口径不一致。
                data = event.data
                if event.type in (EventType.TOOL_CALL.value, EventType.APPROVAL_REQUIRED.value):
                    data = _redact_pii_in(redact_mapping(data))
                elif event.type == EventType.LLM_REQUEST.value:
                    # 输入快照（list.md 面试缺口 #17）：llm.request 载荷含用户消息全文，
                    # 与 message.* 同口径递归脱敏——手机号/卡号等 PII 不落 run_events。
                    data = _redact_pii_in(dict(data))
                    for field in ("messages",):
                        value = data.get(field)
                        if isinstance(value, list):
                            for item in value:
                                if isinstance(item, dict) and isinstance(item.get("content"), str):
                                    item["content"] = redact_text(item["content"])
                elif event.type == EventType.TOOL_RESULT.value:
                    # tool.call 参数值 / tool.result 输出做 PII 扫描（全库核对四
                    # 低-29）：用户消息里的手机号/卡号经模型进参数或回显在结果里时
                    # 原先原样落 run_events——同一数据在 message.* 中已被遮蔽，
                    # 持久化口径不一致。
                    data = _redact_pii_in(dict(data))
                elif event.type in (
                    EventType.MESSAGE_DELTA.value,
                    EventType.MESSAGE_COMPLETED.value,
                    EventType.REASONING_DELTA.value,
                    EventType.RUN_COMPLETED.value,
                    EventType.GROUNDING_CHECKED.value,
                ):
                    # message.* 与 run.completed 事件按同一口径对自由文本做 PII 脱敏
                    # （全库核对三 中-7）：输出护栏的 block 改写只发生在 run.output/
                    # 会话历史，而 message.completed/delta 事件先于护栏实时产生并
                    # 持久化——手机号/卡号等 PII 原样落 run_events 并经重放端点可见。
                    # 已知边界：delta 逐帧脱敏对跨 chunk 切开的 PII 不可靠（流式
                    # 通道本身同理），权威口径始终是 run.output。
                    # grounding.checked 载荷含结论原文（答案句子与引用片段），整包
                    # 递归脱敏（citations/claims 里的自由文本同一口径）
                    data = _redact_pii_in(dict(data))
                    for field in ("text", "content", "reasoning", "output"):
                        value = data.get(field)
                        if isinstance(value, str) and value:
                            data[field] = redact_text(value)
                session.add(
                    RunEventRow(
                        run_id=event.run_id,
                        seq=event.seq,
                        type=event.type,
                        agent=event.agent,
                        data_json=json.dumps(data, ensure_ascii=False, default=str),
                        created_at=event.timestamp,
                    )
                )
            await session.commit()

    async def transition_run_status(self, run_id: str, from_status: str, to_status: str) -> bool:
        """条件状态迁移（原子，全库核对一 高-3）：仅当当前状态匹配时更新，返回是否成功。

        审批认领（waiting_approval → running）与停车取消（→ cancelled）用它做
        互斥：原实现的状态检查在内存、落库在工具执行之后，两个并发审批都能
        通过检查、危险工具执行两次。
        """
        async with self.factory() as session:
            result = await session.execute(
                update(RunRow).where(RunRow.id == run_id, RunRow.status == from_status).values(status=to_status)
            )
            await session.commit()
            return bool(result.rowcount)

    async def get_run(self, run_id: str) -> RunRecord | None:
        async with self.factory() as session:
            row = (await session.execute(select(RunRow).where(RunRow.id == run_id))).scalar_one_or_none()
            if row is None:
                return None
            events = (
                (await session.execute(select(RunEventRow).where(RunEventRow.run_id == run_id).order_by(RunEventRow.seq)))
                .scalars()
                .all()
            )
            return _row_to_run(row, events)

    async def list_runs(self, session_id: str | None = None, limit: int = 50, subject: str | None = None) -> list[RunRecord]:
        query = select(RunRow).order_by(RunRow.created_at.desc()).limit(limit)
        if session_id:
            query = query.where(RunRow.session_id == session_id)
        if subject:
            # 属主过滤：join 会话表按 subject 收窄（跨租户读取防护，审计 P1-4）
            query = query.join(SessionRow, RunRow.session_id == SessionRow.id).where(SessionRow.subject == subject)
        async with self.factory() as session:
            rows = (await session.execute(query)).scalars().all()
        return [_row_to_run(row, []) for row in rows]

    async def reconcile_orphan_runs(self) -> int:
        """启动收口：上一进程崩溃遗留的 running run 标记为 failed。

        这些 run 已无宿主任务，不收口会永久占据会话并发 slot（审计 P1-10）。
        waiting_approval 不在此列：那是合法停车，pending_call 与会话历史已
        持久化，decide_approval 可在新进程里恢复——重启就 failed 等于静默
        取消人工决策（live-approval-259 复盘）；卡死的停车可显式取消。
        """
        async with self.factory() as session:
            rows = (await session.execute(select(RunRow.id, RunRow.agent).where(RunRow.status == RunStatus.RUNNING.value))).all()
            if not rows:
                return 0
            now = time.time()
            for run_id, agent in rows:
                # 终态事件补写（全库核对七 低项）：只改 status 的话，被收口的 run 在
                # GET /runs/{id}/events 里永远没有 run.failed 帧——按重放判断结束的
                # 消费方（SSE 断线重连、评测回放）会一直等。seq 取该 run 现有最大值 + 1。
                seq = (await session.execute(select(func.max(RunEventRow.seq)).where(RunEventRow.run_id == run_id))).scalar() or 0
                session.add(
                    RunEventRow(
                        run_id=run_id,
                        seq=int(seq) + 1,
                        type="run.failed",
                        agent=agent,
                        data_json=json.dumps(
                            {"error": "interrupted by server restart", "reason": "interrupted by server restart"},
                            ensure_ascii=False,
                        ),
                        created_at=now,
                    )
                )
            stmt = (
                update(RunRow)
                .where(RunRow.status == RunStatus.RUNNING.value)
                .values(status=RunStatus.FAILED.value, error="interrupted by server restart", finished_at=now)
            )
            await session.execute(stmt)
            await session.commit()
            return len(rows)

    # ───────────────────────── audit ─────────────────────────
    async def audit(
        self,
        *,
        actor: str,
        action: str,
        resource: str = "",
        session_id: str | None = None,
        run_id: str | None = None,
        outcome: str = "ok",
        detail: dict[str, Any] | None = None,
    ) -> None:
        if not self.audit_enabled:
            return
        async with self.factory() as session:
            session.add(
                AuditRow(
                    actor=actor,
                    action=action,
                    resource=resource,
                    session_id=session_id,
                    run_id=run_id,
                    outcome=outcome,
                    detail_json=json.dumps(redact_mapping(detail or {}), ensure_ascii=False),
                )
            )
            await session.commit()

    async def purge_expired(
        self, *, retention_days: int, purge_events: bool = True, event_retention_days: int = 14
    ) -> dict[str, int]:
        """删除超过保留期的审计与（可选）运行事件记录。

        审计按 audit.retention_days（合规口径，默认 90 天）；run_events 是
        重放用的操作遥测，体量大、价值随时间衰减快，单独用更短保留期。
        返回各类删除行数。
        """
        import time as _time

        audit_cutoff = _time.time() - retention_days * 86400
        event_cutoff = _time.time() - event_retention_days * 86400
        async with self.factory() as session:
            audit_count = (await session.execute(delete(AuditRow).where(AuditRow.created_at < audit_cutoff))).rowcount
            event_count = 0
            if purge_events:
                event_count = (await session.execute(delete(RunEventRow).where(RunEventRow.created_at < event_cutoff))).rowcount
            await session.commit()
        return {"audit": audit_count or 0, "run_events": event_count or 0}

    async def list_audit(
        self, *, limit: int = 100, action: str | None = None, outcome: str | None = None, actor: str | None = None
    ) -> list[dict[str, Any]]:
        """审计读取（全库核对五 中-3）：非 admin 按 actor 收窄——审计行含 run_id/
        session_id/工具与参数，跨属主可见与「会话属主私有」的隔离口径矛盾
        （实测：editor bob 可读 editor alice 的全部审计行，而同一 bob 访问
        alice 的 run/session 分别是 404/403）。"""
        query = select(AuditRow).order_by(AuditRow.created_at.desc()).limit(limit)
        if action:
            query = query.where(AuditRow.action == action)
        if outcome:
            query = query.where(AuditRow.outcome == outcome)
        if actor:
            query = query.where(AuditRow.actor == actor)
        async with self.factory() as session:
            rows = (await session.execute(query)).scalars().all()
        return [
            {
                "id": row.id,
                "created_at": row.created_at,
                "actor": row.actor,
                "action": row.action,
                "resource": row.resource,
                "session_id": row.session_id,
                "run_id": row.run_id,
                "outcome": row.outcome,
                "detail": json.loads(row.detail_json or "{}"),
            }
            for row in rows
        ]

    # ───────────────────────── feedback ─────────────────────────
    async def add_feedback(
        self, run_id: str, rating: int, comment: str = "", subject: str = "", session_id: str | None = None
    ) -> None:
        async with self.factory() as session:
            session.add(FeedbackRow(run_id=run_id, rating=rating, comment=comment, subject=subject, session_id=session_id))
            await session.commit()

    # ───────────────────────── eval persistence ─────────────────────────
    async def save_eval_results(self, eval_id: str, dataset: str, agent: str, results: list[dict[str, Any]]) -> None:
        async with self.factory() as session:
            for result in results:
                session.add(
                    EvalResultRow(
                        eval_id=eval_id,
                        dataset=dataset,
                        agent=agent,
                        case_id=str(result.get("case_id", "")),
                        score_json=json.dumps(result.get("scores", {}), ensure_ascii=False),
                        passed=bool(result.get("passed")),
                        output=result.get("output", "")[:8000],
                        latency_ms=float(result.get("latency_ms", 0.0)),
                        cost_usd=float(result.get("cost_usd", 0.0)),
                        # 逐用例工具清单（全库核对七 低项）：历史报告的工具列原先恒空
                        tool_calls_json=json.dumps(result.get("tool_calls", []), ensure_ascii=False),
                    )
                )
            await session.commit()

    async def get_eval_results(self, eval_id: str) -> list[dict[str, Any]]:
        """取回一次评测的逐用例结果（趋势对比用）。"""
        async with self.factory() as session:
            rows = (
                (await session.execute(select(EvalResultRow).where(EvalResultRow.eval_id == eval_id).order_by(EvalResultRow.id)))
                .scalars()
                .all()
            )
        return [
            {
                "case_id": row.case_id,
                "passed": row.passed,
                "scores": json.loads(row.score_json or "{}"),
                "output": row.output[:2000],
                "latency_ms": row.latency_ms,
                "cost_usd": row.cost_usd,
                "tool_calls": json.loads(row.tool_calls_json or "[]"),
            }
            for row in rows
        ]

    async def list_eval_runs(self, limit: int = 20) -> list[dict[str, Any]]:
        async with self.factory() as session:
            rows = (
                await session.execute(
                    select(
                        EvalResultRow.eval_id,
                        EvalResultRow.dataset,
                        EvalResultRow.agent,
                        func.count(EvalResultRow.id).label("cases"),
                        func.sum(func.cast(EvalResultRow.passed, type_=Integer)).label("passed"),
                        func.avg(EvalResultRow.latency_ms).label("latency"),
                        func.sum(EvalResultRow.cost_usd).label("cost"),
                        func.max(EvalResultRow.created_at).label("last"),
                    )
                    .group_by(EvalResultRow.eval_id, EvalResultRow.dataset, EvalResultRow.agent)
                    .order_by(func.max(EvalResultRow.created_at).desc())
                    .limit(limit)
                )
            ).all()
        return [
            {
                "eval_id": row.eval_id,
                "dataset": row.dataset,
                "agent": row.agent,
                "cases": row.cases,
                "passed": int(row.passed or 0),
                "avg_latency_ms": float(row.latency or 0),
                "cost_usd": float(row.cost or 0),
                "created_at": row.last,
            }
            for row in rows
        ]


# ───────────────────────── row ↔ record converters ─────────────────────────
def _message_to_row(message: Message, session_id: str, index: int) -> MessageRow:
    return MessageRow(
        id=message.id,
        session_id=session_id,
        idx=index,
        role=message.role.value,
        content=message.content,
        tool_calls_json=json.dumps([call.model_dump(mode="json") for call in message.tool_calls], ensure_ascii=False),
        tool_call_id=message.tool_call_id,
        name=message.name,
        reasoning=message.reasoning,
        agent=message.agent,
        metadata_json=json.dumps(message.metadata, ensure_ascii=False, default=str),
        created_at=message.created_at,
    )


def _row_to_message(row: MessageRow) -> Message:
    calls = [ToolCall.model_validate(item) for item in json.loads(row.tool_calls_json or "[]")]
    return Message(
        id=row.id,
        role=Role(row.role),
        content=row.content,
        tool_calls=calls,
        tool_call_id=row.tool_call_id,
        name=row.name,
        reasoning=row.reasoning,
        agent=row.agent,
        metadata=json.loads(row.metadata_json or "{}"),
        created_at=row.created_at,
    )


def _run_to_row(run: RunRecord) -> RunRow:
    return RunRow(
        id=run.id,
        session_id=run.session_id,
        agent=run.agent,
        status=run.status.value,
        input=run.input,
        output=run.output,
        error=run.error,
        pending_call_json=run.pending_call.model_dump_json() if run.pending_call else None,
        citations_json=json.dumps(run.citations, ensure_ascii=False),
        handoffs_json=json.dumps(run.handoffs, ensure_ascii=False),
        plan_json=json.dumps(run.plan, ensure_ascii=False),
        usage_json=json.dumps(run.usage, ensure_ascii=False),
        routed_model=run.routed_model,
        principal_roles_json=json.dumps(run.principal_roles, ensure_ascii=False) if run.principal_roles else None,
        principal_tenant=run.principal_tenant,
        created_at=run.created_at,
        finished_at=run.finished_at,
    )


def _row_to_run(row: RunRow, event_rows: list[Any]) -> RunRecord:
    events = [
        AgentEvent(
            run_id=row.id, seq=e.seq, type=e.type, agent=e.agent, timestamp=e.created_at, data=json.loads(e.data_json or "{}")
        )
        for e in event_rows
    ]
    pending_raw = row.pending_call_json
    return RunRecord(
        id=row.id,
        session_id=row.session_id,
        agent=row.agent,
        status=RunStatus(row.status),
        input=row.input,
        output=row.output,
        error=row.error,
        pending_call=ToolCall.model_validate(json.loads(pending_raw)) if pending_raw else None,
        citations=json.loads(row.citations_json or "[]"),
        handoffs=json.loads(row.handoffs_json or "[]"),
        plan=json.loads(row.plan_json or "[]"),
        usage=json.loads(row.usage_json or "{}"),
        routed_model=row.routed_model,
        principal_roles=json.loads(row.principal_roles_json) if row.principal_roles_json else None,
        principal_tenant=row.principal_tenant,
        created_at=row.created_at,
        finished_at=row.finished_at,
        events=events,
    )


__all__ = ["DatabaseStore"]
