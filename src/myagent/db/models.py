"""SQLAlchemy models for sessions, runs, events, audit logs and feedback.

The runner talks to the :class:`~myagent.core.runtime.runner.SessionStore`
protocol; this module provides the database-backed implementation (the API
server's default) plus the audit sink. PostgreSQL works unchanged via
``MYAGENT_DATABASE_URL``; SQLite keeps development zero-config.
"""

from __future__ import annotations

import logging
import time
from datetime import date, datetime
from pathlib import Path
from typing import Any

from sqlalchemy import Boolean, Float, Index, Integer, String, Text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from ..utils import json_dumps


class Base(DeclarativeBase):
    pass


def _now() -> float:
    return time.time()


class SessionRow(Base):
    __tablename__ = "sessions"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    subject: Mapped[str] = mapped_column(String(128), index=True)
    agent: Mapped[str] = mapped_column(String(64), default="general")
    title: Mapped[str] = mapped_column(String(200), default="")
    rolling_summary: Mapped[str | None] = mapped_column(Text, nullable=True)
    scratchpad_json: Mapped[str] = mapped_column(Text, default="{}")
    archived: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[float] = mapped_column(Float, default=_now)
    updated_at: Mapped[float] = mapped_column(Float, default=_now, onupdate=_now)


class MessageRow(Base):
    __tablename__ = "messages"
    __table_args__ = (Index("ix_messages_session_idx", "session_id", "idx"),)

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    session_id: Mapped[str] = mapped_column(String(64), index=True)
    idx: Mapped[int] = mapped_column(Integer)  # position within the session
    role: Mapped[str] = mapped_column(String(16))
    content: Mapped[str] = mapped_column(Text, default="")
    tool_calls_json: Mapped[str] = mapped_column(Text, default="[]")
    # String(200)（全库核对七 低项）：部分 provider 的 tool_call id 超过 64 字符（如
    # "call_xxx" + 大模型会话序号/百度 qianfan 的长 id），PG 上 INSERT 直接截断报错。
    # SQLite 不强制长度不受影响；已有 PG 库需人工 ALTER（见 _add_missing_columns 的方言守卫）。
    tool_call_id: Mapped[str | None] = mapped_column(String(200), nullable=True)
    name: Mapped[str | None] = mapped_column(String(128), nullable=True)
    reasoning: Mapped[str | None] = mapped_column(Text, nullable=True)
    agent: Mapped[str | None] = mapped_column(String(64), nullable=True)
    metadata_json: Mapped[str] = mapped_column(Text, default="{}")
    created_at: Mapped[float] = mapped_column(Float, default=_now)


class RunRow(Base):
    __tablename__ = "runs"
    __table_args__ = (Index("ix_runs_session", "session_id"),)

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    session_id: Mapped[str] = mapped_column(String(64))
    agent: Mapped[str] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String(24), default="running", index=True)
    input: Mapped[str] = mapped_column(Text, default="")
    output: Mapped[str] = mapped_column(Text, default="")
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    pending_call_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    citations_json: Mapped[str] = mapped_column(Text, default="[]")
    handoffs_json: Mapped[str] = mapped_column(Text, default="[]")
    plan_json: Mapped[str] = mapped_column(Text, default="[]")
    usage_json: Mapped[str] = mapped_column(Text, default="{}")
    routed_model: Mapped[str | None] = mapped_column(String(128), nullable=True)
    principal_roles_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    # 发起者租户快照（多租户检索隔离）：审批恢复时按原租户重建检索作用域
    principal_tenant: Mapped[str | None] = mapped_column(String(64), nullable=True)
    trace_json: Mapped[str] = mapped_column(Text, default="[]")  # span tree for the trace viewer
    created_at: Mapped[float] = mapped_column(Float, default=_now, index=True)
    finished_at: Mapped[float | None] = mapped_column(Float, nullable=True)


class RunEventRow(Base):
    __tablename__ = "run_events"
    __table_args__ = (Index("ix_run_events_run_seq", "run_id", "seq"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    run_id: Mapped[str] = mapped_column(String(64))
    seq: Mapped[int] = mapped_column(Integer)
    type: Mapped[str] = mapped_column(String(48))
    agent: Mapped[str | None] = mapped_column(String(64), nullable=True)
    data_json: Mapped[str] = mapped_column(Text, default="{}")
    created_at: Mapped[float] = mapped_column(Float, default=_now)


class AuditRow(Base):
    __tablename__ = "audit_log"
    __table_args__ = (Index("ix_audit_created", "created_at"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    created_at: Mapped[float] = mapped_column(Float, default=_now)
    actor: Mapped[str] = mapped_column(String(128), default="")
    action: Mapped[str] = mapped_column(String(64))
    resource: Mapped[str] = mapped_column(String(200), default="")
    session_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    run_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    outcome: Mapped[str] = mapped_column(String(16), default="ok")  # ok | denied | error
    detail_json: Mapped[str] = mapped_column(Text, default="{}")


class FeedbackRow(Base):
    __tablename__ = "feedback"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    run_id: Mapped[str] = mapped_column(String(64), index=True)
    session_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    rating: Mapped[int] = mapped_column(Integer)  # +1 / -1
    comment: Mapped[str] = mapped_column(Text, default="")
    subject: Mapped[str] = mapped_column(String(128), default="")
    created_at: Mapped[float] = mapped_column(Float, default=_now)


class EvalResultRow(Base):
    __tablename__ = "eval_results"
    __table_args__ = (Index("ix_eval_run", "eval_id"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    eval_id: Mapped[str] = mapped_column(String(64), index=True)
    dataset: Mapped[str] = mapped_column(String(128))
    case_id: Mapped[str] = mapped_column(String(128))
    agent: Mapped[str] = mapped_column(String(64))
    score_json: Mapped[str] = mapped_column(Text, default="{}")
    passed: Mapped[bool] = mapped_column(Boolean, default=False)
    output: Mapped[str] = mapped_column(Text, default="")
    latency_ms: Mapped[float] = mapped_column(Float, default=0.0)
    cost_usd: Mapped[float] = mapped_column(Float, default=0.0)
    # 逐用例工具清单（全库核对七 低项）：历史报告的工具列原先恒空——行里根本没存
    # （GET /evals/{id} 不返回 tool_calls）。SQLite 由轻量列迁移自动补列。
    tool_calls_json: Mapped[str] = mapped_column(Text, default="[]")
    created_at: Mapped[float] = mapped_column(Float, default=_now)


def make_engine(database_url: str, *, echo: bool = False) -> AsyncEngine:
    """Create the async engine with SQLite concurrency safeguards.

    WAL + busy_timeout 让读写在同一进程/多 worker 下不再互相阻塞成
    "database is locked"（表现为列表/检索接口瞬时 500）；synchronous=OFF
    换取写入吞吐（WAL 下掉电最多丢最后一次事务，不损坏库文件）。
    PostgreSQL 的连接串不走这些 PRAGMA。
    """
    connect_args: dict[str, Any] = {}
    if database_url.startswith("sqlite"):
        # 全新 CWD 首启：库文件父目录不存在时 aiosqlite 直接 "unable to open
        # database file"（全库核对二 低-31）——建引擎前先补目录。:memory: 无文件。
        tail = database_url.split("///", 1)[-1].split("?", 1)[0]
        if tail and ":memory:" not in tail:
            Path(tail).parent.mkdir(parents=True, exist_ok=True)
        connect_args = {
            "timeout": 30,  # aiosqlite -> sqlite3 busy 等待秒数
        }
    engine = create_async_engine(database_url, echo=echo, pool_pre_ping=True, connect_args=connect_args)
    if database_url.startswith("sqlite"):
        from sqlalchemy import event

        @event.listens_for(engine.sync_engine, "connect")
        def _sqlite_pragmas(dbapi_connection, _record):  # pragma: no cover - exercised via runtime
            cursor = dbapi_connection.cursor()
            cursor.execute("PRAGMA journal_mode=WAL")
            cursor.execute("PRAGMA busy_timeout=5000")
            cursor.execute("PRAGMA synchronous=OFF")
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.close()

    return engine


def make_session_factory(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(engine, expire_on_commit=False)


async def init_db(engine: AsyncEngine) -> None:
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        await conn.run_sync(_add_missing_columns)


def _add_missing_columns(conn: Any) -> None:
    """轻量列迁移（全库核对一 中-18）：create_all 只建缺表、不补缺列——升级加列后
    旧库 SELECT/INSERT 直接报 OperationalError。对每个 ORM 表做 PRAGMA 对照，
    缺列以 ADD COLUMN 补齐（带 default/nullable 声明的列可安全回填）。

    覆盖不到的场景（改类型/改名/删列、需要数据搬家的迁移）仍需人工介入或
    引入 alembic——当前模型演进只加过列，此路径够用且零依赖。

    方言守卫（全库核对二 高-6）：PRAGMA 是 SQLite 专属语法，PostgreSQL 上直接
    语法错误 crashloop——非 sqlite 方言告警并跳过，PG 升级需人工或 alembic。
    """
    from sqlalchemy import text as sql_text

    if getattr(conn.dialect, "name", "") != "sqlite":
        logging.getLogger(__name__).warning(
            "轻量列迁移仅支持 SQLite（PRAGMA table_info）；当前方言为 %s，跳过自动迁移——"
            "PostgreSQL 升级请人工核对缺列或使用 alembic",
            getattr(conn.dialect, "name", "unknown"),
        )
        return

    for table in Base.metadata.sorted_tables:
        columns = [row[1] for row in conn.execute(sql_text(f"PRAGMA table_info({table.name})"))]
        if not columns:
            continue  # 新库 create_all 已建全
        for column in table.columns:
            if column.name in columns:
                continue
            ddl = f"ALTER TABLE {table.name} ADD COLUMN {column.name} {column.type.compile()}"
            if column.nullable is False and column.default is None and column.primary_key is False:
                raise RuntimeError(
                    f"表 {table.name} 新增非空且无默认值的列 {column.name}，自动迁移无法回填——请人工迁移"
                )
            default = ""
            if column.default is not None and getattr(column.default, "arg", None) is not None:
                value = column.default.arg
                if callable(value):
                    # callable default（_now/datetime.now 等）先调用取值再字面量化，
                    # 否则生成 DEFAULT <function …> 非法 DDL（全库核对二 低-32b）。
                    # SQLAlchemy 会把 callable 统一包装成接收一个执行上下文位置
                    # 参数（内部闭包忽略之），这里传 None 仅用于推导 DDL 字面量。
                    value = value(None)
                if isinstance(value, str):
                    default = f" DEFAULT {value!r}"
                elif isinstance(value, (date, datetime)):
                    # datetime 字面量转带引号的 ISO 字符串
                    default = f" DEFAULT '{value.isoformat()}'"
                else:
                    default = f" DEFAULT {value}"
            conn.execute(sql_text(ddl + default + (" NOT NULL" if column.nullable is False else "")))


__all__ = [
    "AuditRow",
    "Base",
    "EvalResultRow",
    "FeedbackRow",
    "MessageRow",
    "RunEventRow",
    "RunRow",
    "SessionRow",
    "init_db",
    "make_engine",
    "make_session_factory",
    "json_dumps",
]
