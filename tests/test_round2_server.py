"""第二轮审计修复（全库核对二 第二轮）回归测试：db / server / config / cli。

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
    """PG 启动必崩修复（全库核对二 高-6）：非 sqlite 方言不执行 PRAGMA，直接跳过。"""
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
    """零权限 key 不能发起 run（全库核对二 中-16）；viewer 等默认角色不受影响。"""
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


async def test_resume_requires_agent_run_permission(tmp_path: Path):
    """续跑会重新进入执行循环（可触发写工具），零权限 key 不得续跑 failed run。"""
    from myagent.core.runtime.runner import RunRecord, RunStatus
    from tests.test_api import _live_server

    settings = _settings_with_zero_key(tmp_path)
    async with _live_server(settings) as (http, platform):
        session = await platform.runner.create_session("zero-user", "general")
        crashed = RunRecord(
            id="run-perm", session_id=session.id, agent="general", input="q", status=RunStatus.FAILED
        )
        await platform.store.create_run(crashed)

        zero = await http.post("/api/v1/runs/run-perm/resume", headers={"X-API-Key": ZERO_KEY})
        assert zero.status_code == 403
        assert zero.json()["error"]["code"] == "permission_denied"


def test_zero_permission_principal_lacks_agent_run():
    """单元级：roles=[] permissions=[] 的 principal 不含 agent:run。"""
    from myagent.security.permissions import Principal, has_permission

    principal = Principal(subject="zero", roles=frozenset(), permissions=frozenset())
    assert not has_permission(principal, "agent:run")
    for role in ("admin", "editor", "viewer"):
        assert has_permission(Principal.from_roles("u", [role]), "agent:run"), role


# ───────────────────────── 低-18：端点权限缺口 ─────────────────────────
async def test_kb_documents_and_evals_require_permissions(tmp_path: Path):
    """GET /kb/documents 需 kb:read、GET /evals 需 eval:run（全库核对二 低-18）。"""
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
    """TOOL_CALL 事件的 arguments 落库前按审计同口径脱敏（全库核对二 低-19）。"""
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
    """limit=-1 不再绕过上限（SQLite LIMIT -1 = 无上限）（全库核对二 低-22）。"""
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
    """production + 自定义 data_dir 未显式设 sandbox_dir → 拒绝启动（全库核对二 低-23）。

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
    """显式 data_dir 时默认 SQLite 库跟随（全库核对二 低-31）；显式 database_url 不被覆盖。"""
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
    """make_engine 对 sqlite URL 先建库文件父目录（全库核对二 低-31）：全新 CWD 首启不再报错。"""
    deep = tmp_path / "a" / "b" / "c" / "myagent.db"
    assert not deep.parent.exists()
    engine = make_engine(f"sqlite+aiosqlite:///{deep}")
    assert deep.parent.exists(), "建引擎时应创建库文件父目录"
    await init_db(engine)  # 全新深路径首启可直接建表
    await engine.dispose()
    assert deep.exists()


# ───────────────────────── 低-32a：server 杂项 ─────────────────────────
async def test_shutdown_disposes_db_engine():
    """shutdown 释放 DB engine 连接池（全库核对二 低-32a①），不再拖到进程退出。"""
    from myagent.server.state import shutdown

    class _Runner:
        async def aclose(self) -> None:
            return None

    class _Services:
        async def aclose(self) -> None:
            return None

    class _Engine:
        def __init__(self) -> None:
            self.disposed = 0

        async def dispose(self) -> None:
            self.disposed += 1

    state = SimpleNamespace(runner=_Runner(), services=_Services(), engine=_Engine())
    await shutdown(state)
    assert state.engine.disposed == 1


def test_create_app_reuses_existing_otel_bridge(settings, monkeypatch):
    """create_app 复用 build_state 已创建的 OTelBridge（全库核对二 低-32a②），不再孤儿进程器。"""
    settings.observability.otlp_endpoint = "http://127.0.0.1:4318"
    from myagent.server import app as server_app

    created: list[object] = []

    class _CountingBridge:
        def __init__(self, *_args, **_kwargs) -> None:
            created.append(self)

    monkeypatch.setattr(server_app, "OTelBridge", _CountingBridge)
    app = server_app.create_app(settings)
    assert app.state.platform.services.extra.get("otel") is not None
    assert created == [], "create_app 不应再新建 OTelBridge（build_state 已创建）"


async def test_session_run_cap_returns_rate_limited_with_retry_after(tmp_path: Path):
    """会话并发超限走限流语义：code=rate_limited + Retry-After（全库核对二 低-32a③）。"""
    from tests.test_api import _live_server, make_settings

    settings = make_settings(tmp_path)
    settings.rate_limit.enabled = True
    settings.rate_limit.max_runs_per_session = 1
    settings.rate_limit.chat_per_minute = 100
    settings.rate_limit.requests_per_minute = 100
    async with _live_server(settings) as (http, _state):
        headers = {"X-API-Key": EDITOR_KEY}
        session = (
            await http.post("/api/v1/sessions", headers=headers, json={"agent": "customer_service"})
        ).json()["session"]
        run_id = None
        async with http.stream(
            "POST", "/api/v1/chat", headers=headers, json={"content": "给订单 ORD20240002 退款", "session_id": session["id"]}
        ) as response:
            buffer = ""
            async for chunk in response.aiter_text():
                buffer += chunk
                if "approval.required" in buffer:
                    break
        for line in buffer.splitlines():
            if line.startswith("id: "):
                run_id = line[4:].split(":")[0]
        assert run_id, "应先收到 approval.required（占住并发 slot）"
        second = await http.post("/api/v1/chat", headers=headers, json={"content": "随便说点什么", "session_id": session["id"]})
        assert second.status_code == 429
        error = second.json()["error"]
        assert error["code"] == "rate_limited", error
        assert int(second.headers.get("retry-after", "0")) >= 1
        # 收尾：deny 占位 run，让它走到终态释放 slot（不泄漏后台任务）
        await http.post(f"/api/v1/runs/{run_id}/approval", headers=headers, json={"decision": "deny"})


def test_chat_request_dead_field_removed():
    """ChatRequest.create_session 死字段已删（全库核对二 低-32a⑤）；额外字段默认忽略不破坏客户端。"""
    from myagent.server.routers import ChatRequest

    assert "create_session" not in ChatRequest.model_fields
    body = ChatRequest(content="hi", create_session=False)  # 旧客户端多传的字段被忽略
    assert body.content == "hi"


async def test_run_task_holds_strong_reference(tmp_path: Path):
    """chat 发起的执行任务被强引用持有（全库核对二 低-32a④），完成后移除。

    机制迁移（全库核对七 中-1）：任务不再由 routers 的模块级集合持有——start_run 拆成
    prepare_run + launch 后由 Runner._tasks 持有（done_callback 移除）。这里在 run 进行中
    直接观察登记，流结束后确认已清理。"""
    import asyncio

    from tests.test_api import _live_server, make_settings, parse_sse

    settings = make_settings(tmp_path)
    async with _live_server(settings) as (http, state):
        runner = state.runner
        seen: list[asyncio.Task] = []
        original_launch = runner.launch

        async def observing_launch(prepared, **kwargs):  # noqa: ANN001, ANN202
            record = await original_launch(prepared, **kwargs)
            task = runner._tasks.get(prepared.run.id)  # noqa: SLF001
            if task is not None:  # run 尚未跑完时任务已在登记表里（强引用）
                seen.append(task)
            return record

        runner.launch = observing_launch
        try:
            response = await http.post(
                "/api/v1/chat", headers={"X-API-Key": EDITOR_KEY}, json={"content": "帮我算 12*8+5", "agent": "general"}
            )
        finally:
            runner.launch = original_launch
        assert response.status_code == 200
        run_id = parse_sse(response.text)[-1]["run_id"]
        assert run_id, "应从 SSE 取到 run_id"
        assert seen and all(t.get_name() == f"run:{run_id}" for t in seen), "执行期间任务应被 Runner._tasks 强引用"
        deadline = asyncio.get_running_loop().time() + 5
        while asyncio.get_running_loop().time() < deadline:
            if run_id not in runner._tasks:  # noqa: SLF001
                break
            await asyncio.sleep(0.05)
        assert run_id not in runner._tasks, "任务完成后应从登记表移除"  # noqa: SLF001


# ───────────────────────── 低-32b：列迁移 callable default ─────────────────────────
async def test_column_migration_literalizes_callable_default(tmp_path: Path):
    """带 callable default 的缺列不再生成 DEFAULT <function …> 非法 DDL（全库核对二 低-32b）。"""
    import sqlite3
    from datetime import datetime

    from sqlalchemy import Column, DateTime, Float, Integer, String, Table

    from myagent.db.models import Base

    db = tmp_path / "callable-default.db"
    engine = make_engine(f"sqlite+aiosqlite:///{db}")
    # 注入一张带 callable default 的"未来版本"表，并预建旧 schema（缺列）——
    # create_all 因表已存在而跳过，补列走轻量迁移路径。
    probe = Table(
        "round2_callable_probe",
        Base.metadata,
        Column("id", Integer, primary_key=True),
        Column("created_on", DateTime, default=lambda: datetime.now()),  # callable → datetime
        Column("score", Float, default=lambda: 0.5),  # callable → float
        Column("label", String(32), default="pending", nullable=True),
    )
    raw = sqlite3.connect(db)
    raw.execute("CREATE TABLE round2_callable_probe (id INTEGER PRIMARY KEY)")
    raw.commit()
    raw.close()
    try:
        await init_db(engine)  # 修复前这里抛 OperationalError/语法错误
        await engine.dispose()
    finally:
        Base.metadata.remove(probe)
    conn = sqlite3.connect(db)
    names = [row[1] for row in conn.execute("pragma table_info(round2_callable_probe)")]
    conn.close()
    assert {"created_on", "score", "label"} <= set(names)


# ───────────────────────── 低-32c：save_session 前缀原地修改落库 ─────────────────────────
async def test_save_session_persists_mutated_prefix_row(settings, tmp_path):
    """前缀 id 相同但 content/metadata 被改写时执行 UPDATE（全库核对二 低-32c）。"""
    from myagent.core.types import Message, Role
    from myagent.db import DatabaseStore, make_session_factory

    settings.database_url = f"sqlite+aiosqlite:///{tmp_path / 'mutate.db'}"
    engine = make_engine(settings.database_url)
    await init_db(engine)
    store = DatabaseStore(make_session_factory(engine))
    session = await store.create_session("alice", "general")
    record = await store.get_session(session.id)
    record.messages = [
        Message(role=Role.USER, content="第一条"),
        Message(role=Role.USER, content="第二条"),
    ]
    await store.save_session(record)
    # 同 id 原地改写第一条 content/metadata 后再 save（前缀 id 序列完全一致）
    fetched = await store.get_session(session.id)
    fetched.messages[0].content = "第一条（改写）"
    fetched.messages[0].metadata["source"] = "revised"
    await store.save_session(fetched)
    again = await store.get_session(session.id)
    assert again.messages[0].content == "第一条（改写）"
    assert again.messages[0].metadata == {"source": "revised"}
    assert again.messages[1].content == "第二条"
    await engine.dispose()
