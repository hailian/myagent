"""第二轮审计修复（list.md 第二轮）回归测试：db / server / config / cli。

只覆盖本轮改动面；测试一律离线（SQLite + stub / 进程内 ASGI 假服务，无真实网络）。
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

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


# ───────────────────────── 低-19：run_events 落库脱敏 ─────────────────────────
async def test_run_events_redact_tool_call_arguments(settings, tmp_path):
    """TOOL_CALL 事件的 arguments 落库前按审计同口径脱敏（list.md 低-19）。"""
    from myagent.core.events import AgentEvent
    from myagent.core.runtime.runner import RunRecord
    from myagent.db import DatabaseStore, make_session_factory

    settings.database_url = f"sqlite+aiosqlite:///{tmp_path / 'redact.db'}"
    engine = make_engine(settings.database_url)
    await init_db(engine)
    store = DatabaseStore(make_session_factory(engine))
    session = await store.create_session("alice", "general")
    run = RunRecord(id="run-redact", session_id=session.id, agent="general")
    await store.create_run(run)
    run.events = [
        AgentEvent(
            type="tool.call",
            seq=1,
            run_id=run.id,
            data={
                "tool": "http_request",
                "tool_call_id": "c1",
                "arguments": {"api_key": "plain-secret-value", "url": "https://example.com"},
            },
        ),
        AgentEvent(type="tool.result", seq=2, run_id=run.id, data={"tool": "http_request", "output": "ok"}),
    ]
    await store.update_run(run)
    stored = await store.get_run("run-redact")
    tool_call_event = next(e for e in stored.events if e.type == "tool.call")
    assert tool_call_event.data["arguments"]["api_key"] == "***"
    assert tool_call_event.data["arguments"]["url"] == "https://example.com"
    # 非 TOOL_CALL 事件不受脱敏影响
    result_event = next(e for e in stored.events if e.type == "tool.result")
    assert result_event.data == {"tool": "http_request", "output": "ok"}
    await engine.dispose()


# ───────────────────────── 低-22：负数 limit 钳制 ─────────────────────────
async def test_negative_limit_clamped_to_zero(tmp_path: Path):
    """limit=-1 不再绕过上限（SQLite LIMIT -1 = 无上限）（list.md 低-22）。"""
    from tests.test_api import _live_server, make_settings

    settings = make_settings(tmp_path)
    async with _live_server(settings) as (http, _state):
        headers = {"X-API-Key": ADMIN_KEY}
        # 造两条审计记录
        await http.post("/api/v1/sessions", headers=headers, json={"agent": "general"})
        await http.post("/api/v1/sessions", headers=headers, json={"agent": "general"})
        all_records = (await http.get("/api/v1/audit", headers=headers)).json()["records"]
        assert len(all_records) >= 2
        negative = (await http.get("/api/v1/audit", headers=headers, params={"limit": -1})).json()["records"]
        assert len(negative) < len(all_records), "负数 limit 不应返回全表"
        # /runs 同样钳制：limit=-1 钳到 0（不再无上限）
        negative_runs = (await http.get("/api/v1/runs", headers=headers, params={"limit": -1})).json()["runs"]
        assert negative_runs == []
        # 正常 limit 不受影响
        assert len((await http.get("/api/v1/audit", headers=headers, params={"limit": 1})).json()["records"]) == 1


# ───────────────────────── 低-23：production 沙箱目录护栏 ─────────────────────────
def test_production_refuses_derived_default_sandbox_dir(tmp_path: Path):
    """production + 自定义 data_dir 未显式设 sandbox_dir → 拒绝启动（list.md 低-23）。

    原检查只匹配字面量 Path("data/sandbox")，自定义 data_dir 的派生沙箱目录漏网。
    """
    from myagent.config import ApiKeySpec, Settings

    base: dict = {
        "environment": "production",
        "data_dir": tmp_path / "custom-data",
        "cors_origins": ["https://console.example.com"],
        "auth": {"api_keys": {"prod": ApiKeySpec(key="p" * 32, subject="prod", roles=["admin"])}},
        "_env_file": None,
    }
    with pytest.raises(ValueError, match="sandbox"):
        Settings(**base)
    # 显式设置独立 sandbox_dir 后放行
    ok = Settings(**base, tools={"sandbox_dir": str(tmp_path / "boxes")})
    assert ok.sandbox_dir == tmp_path / "boxes"


# ───────────────────────── 低-31：data_dir 与 database_url 解耦 ─────────────────────────
def test_explicit_data_dir_moves_default_sqlite_url(tmp_path: Path):
    """显式 data_dir 时默认 SQLite 库跟随（list.md 低-31）；显式 database_url 不被覆盖。"""
    from myagent.config import Settings

    moved = Settings(_env_file=None, data_dir=tmp_path / "custom-data")
    assert moved.database_url == f"sqlite+aiosqlite:///{tmp_path / 'custom-data' / 'myagent.db'}"

    # 未显式设置 data_dir：保持原默认（CWD 相对）
    untouched = Settings(_env_file=None)
    assert untouched.database_url == "sqlite+aiosqlite:///./data/myagent.db"

    # 用户显式配了 database_url：绝不覆盖
    explicit = Settings(
        _env_file=None,
        data_dir=tmp_path / "custom-data",
        database_url=f"sqlite+aiosqlite:///{tmp_path / 'keep.db'}",
    )
    assert explicit.database_url == f"sqlite+aiosqlite:///{tmp_path / 'keep.db'}"


async def test_make_engine_creates_missing_sqlite_parent_dir(tmp_path: Path):
    """make_engine 对 sqlite URL 先建库文件父目录（list.md 低-31）：全新 CWD 首启不再报错。"""
    deep = tmp_path / "a" / "b" / "c" / "myagent.db"
    assert not deep.parent.exists()
    engine = make_engine(f"sqlite+aiosqlite:///{deep}")
    assert deep.parent.exists(), "建引擎时应创建库文件父目录"
    await init_db(engine)  # 全新深路径首启可直接建表
    await engine.dispose()
    assert deep.exists()
