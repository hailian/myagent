"""第二轮审计修复（list.md 第二轮）回归测试：db / server / config / cli。

只覆盖本轮改动面；测试一律离线（SQLite + stub / 进程内 ASGI 假服务，无真实网络）。
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from myagent.db.models import _add_missing_columns, init_db, make_engine

ADMIN_KEY = "test-admin-key"
EDITOR_KEY = "test-editor-key"
VIEWER_KEY = "test-viewer-key"
ZERO_KEY = "test-zero-perm-key"  # roles=[] permissions=[]：只认证、不授权


def _settings_with_zero_key(tmp_path: Path):
    from myagent.config import ApiKeySpec
    from tests.test_api import make_settings

    settings = make_settings(tmp_path)
    settings.auth.api_keys["zero"] = ApiKeySpec(key=ZERO_KEY, subject="zero-user", roles=[], permissions=[])
    return settings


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


# ───────────────────────── 中-16：chat 需要 agent:run ─────────────────────────
async def test_chat_requires_agent_run_permission(tmp_path: Path):
    """零权限 key 不能发起 run（list.md 中-16）；viewer 等默认角色不受影响。"""
    from tests.test_api import _live_server

    settings = _settings_with_zero_key(tmp_path)
    async with _live_server(settings) as (http, _state):
        zero = await http.post("/api/v1/chat", headers={"X-API-Key": ZERO_KEY}, json={"content": "你好", "agent": "general"})
        assert zero.status_code == 403
        assert zero.json()["error"]["code"] == "permission_denied"
        # viewer 角色持有 agent:run：chat 正常发起（离线演示模型，"你好"不触发工具）
        viewer = await http.post(
            "/api/v1/chat", headers={"X-API-Key": VIEWER_KEY}, json={"content": "你好", "agent": "general"}
        )
        assert viewer.status_code == 200, viewer.text
        # admin 通配同样放行
        assert (
            await http.post("/api/v1/chat", headers={"X-API-Key": ADMIN_KEY}, json={"content": "你好", "agent": "general"})
        ).status_code == 200


def test_zero_permission_principal_lacks_agent_run():
    """单元级：roles=[] permissions=[] 的 principal 不含 agent:run。"""
    from myagent.security.permissions import Principal, has_permission

    principal = Principal(subject="zero", roles=frozenset(), permissions=frozenset())
    assert not has_permission(principal, "agent:run")
    for role in ("admin", "editor", "viewer"):
        assert has_permission(Principal.from_roles("u", [role]), "agent:run"), role


# ───────────────────────── 低-18：端点权限缺口 ─────────────────────────
async def test_kb_documents_and_evals_require_permissions(tmp_path: Path):
    """GET /kb/documents 需 kb:read、GET /evals 需 eval:run（list.md 低-18）。"""
    from tests.test_api import _live_server

    settings = _settings_with_zero_key(tmp_path)
    async with _live_server(settings) as (http, _state):
        zero_docs = await http.get("/api/v1/kb/documents", headers={"X-API-Key": ZERO_KEY})
        assert zero_docs.status_code == 403
        zero_evals = await http.get("/api/v1/evals", headers={"X-API-Key": ZERO_KEY})
        assert zero_evals.status_code == 403
        # viewer 持有 kb:read：文档列表照常可读
        viewer_docs = await http.get("/api/v1/kb/documents", headers={"X-API-Key": VIEWER_KEY})
        assert viewer_docs.status_code == 200
        # /evals 与兄弟端点 /evals/{id} 同用 eval:run（viewer 不持有，editor/admin 持有）
        assert (await http.get("/api/v1/evals", headers={"X-API-Key": EDITOR_KEY})).status_code == 200
        assert (await http.get("/api/v1/evals", headers={"X-API-Key": ADMIN_KEY})).status_code == 200
