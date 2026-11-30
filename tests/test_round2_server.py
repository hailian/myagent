"""第二轮审计修复（list.md 第二轮）回归测试：db / server / config / cli。

只覆盖本轮改动面；测试一律离线（SQLite + stub / 进程内 ASGI 假服务，无真实网络）。
"""

from __future__ import annotations

from types import SimpleNamespace

from myagent.db.models import _add_missing_columns, init_db, make_engine


# ───────────────────────── 高-6：列迁移方言守卫 ─────────────────────────
class _StrictConn:
    """PG 方言的 stub 连接：任何 execute（含 PRAGMA）都视为缺陷。"""

    def __init__(self, dialect_name: str) -> None:
        self.dialect = SimpleNamespace(name=dialect_name)
        self.statements: list[str] = []

    def execute(self, stmt, *args, **kwargs):  # noqa: ANN001, ANN202
        self.statements.append(str(stmt))
        raise AssertionError(f"非 SQLite 方言不应执行任何语句: {stmt}")


def test_add_missing_columns_skips_non_sqlite_dialect():
    """PG 启动必崩修复（list.md 高-6）：非 sqlite 方言不执行 PRAGMA，直接跳过。"""
    conn = _StrictConn("postgresql")
    _add_missing_columns(conn)  # 不抛、不执行任何语句
    assert conn.statements == []


async def test_init_db_sqlite_path_still_migrates(tmp_path):
    """SQLite 路径保持既有行为：init_db 照常建表/迁移（对照高-6 不误伤）。"""
    db = tmp_path / "guard-sqlite.db"
    engine = make_engine(f"sqlite+aiosqlite:///{db}")
    await init_db(engine)  # 全新 SQLite 库建全，不抛
    await engine.dispose()
    import sqlite3

    conn = sqlite3.connect(db)
    names = [row[1] for row in conn.execute("pragma table_info(sessions)")]
    conn.close()
    assert "subject" in names
