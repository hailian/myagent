"""Read-only SQL tool for data-analysis agents.

Defence in depth: the statement must be a single ``SELECT``/``WITH``/``EXPLAIN``,
the connection is opened with ``mode=ro`` + ``PRAGMA query_only``, an SQLite
authorizer denies every non-read action (including ``ATTACH``, ``PRAGMA`` writes
and user functions with side effects), rows and execution time are capped.
"""

from __future__ import annotations

import contextlib
import re
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

from ..core.tools.base import Artifact, RiskLevel, ToolAnnotations, ToolContext, ToolResult, tool
from ..utils import truncate_text

_COMMENT_RE = re.compile(r"--[^\n]*|/\*.*?\*/", re.S)
_ALLOWED_START = re.compile(r"^\s*(SELECT|WITH|EXPLAIN\s+QUERY\s+PLAN|EXPLAIN)\b", re.I)

# SQLite authorizer action codes that are read-only.
_ALLOWED_ACTIONS = (
    {
        sqlite3.SQLITE_SELECT,
        sqlite3.SQLITE_READ,
        sqlite3.SQLITE_FUNCTION,
        sqlite3.SQLITE_RECURSIVE,
        sqlite3.SQLITE_TRANSACTION,
        sqlite3.SQLITE_SAVEPOINT,
    }
    if hasattr(sqlite3, "SQLITE_SELECT")
    else set()
)


def _strip(sql: str) -> str:
    return _COMMENT_RE.sub(" ", sql).strip().rstrip(";").strip()


def validate_readonly(sql: str) -> str:
    cleaned = _strip(sql)
    if not cleaned:
        raise ValueError("empty SQL statement")
    if not _ALLOWED_START.match(cleaned):
        raise PermissionError("only SELECT / WITH / EXPLAIN queries are allowed")
    if ";" in cleaned:
        raise PermissionError("multiple SQL statements are not allowed")
    lowered = cleaned.lower()
    if re.search(r"\b(attach|detach|pragma|insert|update|delete|drop|alter|create|replace|vacuum|reindex)\b", lowered):
        raise PermissionError("statement contains a forbidden keyword")
    return cleaned


def _authorizer(action: int, arg1: str | None, arg2: str | None, _db: str | None, _trigger: str | None) -> int:
    if action in _ALLOWED_ACTIONS:
        return sqlite3.SQLITE_OK
    return sqlite3.SQLITE_DENY


def _limit(sql: str, max_rows: int) -> str:
    if re.search(r"\blimit\b", sql, re.I):
        return sql
    return f"{sql}\nLIMIT {max_rows}"


class _QueryThread(threading.Thread):
    def __init__(self, path: Path, sql: str, max_rows: int) -> None:
        super().__init__(daemon=True)
        self.path, self.sql, self.max_rows = path, sql, max_rows
        self.result: dict[str, Any] | None = None
        self.error: Exception | None = None
        self.conn: sqlite3.Connection | None = None

    def run(self) -> None:
        conn = sqlite3.connect(f"file:{self.path}?mode=ro", uri=True, timeout=5)
        self.conn = conn
        try:
            conn.execute("PRAGMA query_only = ON")
            if _ALLOWED_ACTIONS:
                conn.set_authorizer(_authorizer)
            # 单值长度上限（全库核对六 中-5）：hex(zeroblob(150MB)) 一行让 API 进程
            # 峰值内存 32→1034MB——fetchmany 不约束行内字节数，4096 字符的单元格
            # 截断发生在整值物化**之后**。连接级 SQLITE_LIMIT_LENGTH 让巨值在
            # SQLite 层即报错，物化有硬上界（1MB，远超 4096 截断口径，合法单元格
            # 不受影响）。
            try:
                conn.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 1_000_000)
            except (AttributeError, sqlite3.Error):  # pragma: no cover - 旧版 sqlite3 无 setlimit
                pass
            conn.row_factory = sqlite3.Row
            cursor = conn.execute(_limit(self.sql, self.max_rows + 1))
            rows = cursor.fetchmany(self.max_rows + 1)
            columns = list(cursor.description or ())
            truncated = len(rows) > self.max_rows
            self.result = {
                "columns": [c[0] for c in columns],
                "rows": [[_jsonable(v) for v in tuple(row)] for row in rows[: self.max_rows]],
                "truncated": truncated,
            }
        except Exception as exc:  # noqa: BLE001 - reported to the model
            self.error = exc
        finally:
            conn.close()

    def interrupt(self) -> None:
        """取消在跑的查询（全库核对四 中-14）：超时后 daemon 线程原先带着连接把
        查询跑完——慢查询反复超时 = 常驻线程/CPU 无界累积（DoS）+ 每次泄漏一个
        SQLite 连接。``conn.interrupt()`` 线程安全，使在跑查询尽快以 Operational
        Error 收场、线程走 finally 关闭连接。"""
        conn = self.conn
        if conn is not None:
            with contextlib.suppress(Exception):
                conn.interrupt()


def _jsonable(value: Any) -> Any:
    if isinstance(value, bytes):
        value = value.decode("utf-8", errors="replace")
    if isinstance(value, str):
        # 单元格截断：randomblob/group_concat 可造出巨型单值，fetchmany 不约束
        # 行内字节数——无上限地物化进 Python 字符串是内存放大面（全库核对四 中-14）。
        return truncate_text(value, 4096)
    return value


def run_readonly_query(path: Path, sql: str, *, max_rows: int = 50, timeout: float = 10.0) -> dict[str, Any]:
    if not path.exists():
        raise FileNotFoundError(f"database file '{path.name}' does not exist")
    cleaned = validate_readonly(sql)
    worker = _QueryThread(path, cleaned, max_rows)
    worker.start()
    worker.join(timeout)
    if worker.is_alive():
        # 超时先 interrupt 让查询尽快收场（中-14），再给线程一小段落地时间回收连接
        worker.interrupt()
        worker.join(2.0)
        raise TimeoutError(f"query exceeded {timeout}s")
    if worker.error is not None:
        raise worker.error
    return worker.result or {"columns": [], "rows": [], "truncated": False}


def _as_markdown(result: dict[str, Any], max_cell: int = 120) -> str:
    columns, rows = result["columns"], result["rows"]
    if not rows:
        return "Query returned no rows."
    cells = [[truncate_text("-" if v is None else str(v), max_cell) for v in row] for row in rows]
    widths = [max(len(c), *(len(row[i]) for row in cells)) for i, c in enumerate(columns)]

    def line(values: list[str]) -> str:
        return "| " + " | ".join(str(v).ljust(widths[i]) for i, v in enumerate(values)) + " |"

    out = [line(columns), "| " + " | ".join("-" * w for w in widths) + " |", *(line(row) for row in cells)]
    if result["truncated"]:
        out.append(f"(showing first {len(rows)} rows)")
    return "\n".join(out)


@tool(
    risk_level=RiskLevel.READ,
    category="data",
    permissions=("sql:readonly",),
    timeout_s=20,
    annotations=ToolAnnotations(read_only_hint=True),
)
def sql_query(sql: str, database: str = "default", max_rows: int = 50, ctx: ToolContext = None) -> ToolResult:  # type: ignore[assignment]
    """Run a read-only SQL query (SELECT/WITH) against a SQLite database and get the rows back as a table."""
    settings = ctx.services.settings if ctx.services else None
    databases = dict(settings.tools.sql_databases) if settings else {}
    if database not in databases:
        raise PermissionError(f"unknown database '{database}'. Available: {', '.join(sorted(databases)) or 'none configured'}")
    started = time.perf_counter()
    result = run_readonly_query(Path(databases[database]), sql, max_rows=max(1, min(max_rows, 500)))
    markdown = _as_markdown(result)
    return ToolResult.ok(
        f"{len(result['rows'])} row(s) in {(time.perf_counter() - started) * 1000:.0f} ms\n\n{markdown}",
        data=result,
        artifacts=[Artifact(kind="table", name="query result", mime="application/json")],
    )


__all__ = ["run_readonly_query", "sql_query", "validate_readonly"]
