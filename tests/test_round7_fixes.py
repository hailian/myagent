"""第七轮全库核对回归测试（条目编号对应 list.md「第七轮」，2026-12-02）。

每条对应第七轮清单一个编号；复现口径与该轮审查脚本一致（/tmp/audit7/exp*.py），全部离线。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from myagent.config import Settings
from myagent.core.llm.fake import turn
from myagent.core.llm.pricing import Pricing
from myagent.core.tools.base import ToolContext, ToolRegistry, ToolResult, tool
from myagent.errors import ToolPermissionDeniedError
from myagent.security.permissions import Principal

ADMIN = Principal.from_roles("alice", ["admin"])


def make_settings(tmp_path: Path, **overrides) -> Settings:
    base = {
        "environment": "test",
        "data_dir": tmp_path / "data",
        "database_url": f"sqlite+aiosqlite:///{tmp_path / 'x.db'}",
    }
    base.update(overrides)
    # _env_file=None：仓库根目录的 .env（真实 key）不得渗入测试
    return Settings(_env_file=None, **base)


# ───────────────────────── 中-4：TOOLS__ENABLED/DISABLED、AGENT__MAX_STEPS、MEMORY__EXTRACT_TIER 接线 ─────────────────────────


async def test_tools_enabled_disabled_are_wired(tmp_path: Path):
    """中-4：原实现两个字段零消费方——配置禁用沙箱/外联工具后仍注册 18 个工具且沙箱照常执行。"""
    from myagent.server.state import build_state
    from myagent.tools import sandbox

    settings = make_settings(tmp_path, tools={"disabled": ["python_execute", "http_request"], "enabled": ["calculator", "get_order"]})
    state = build_state(settings, with_db=False)
    try:
        registry = state.services.registry
        assert registry.names() == ["calculator", "get_order"]
        ctx = ToolContext(principal=ADMIN, user_id="alice", services=state.services)
        assert (await registry.invoke("calculator", {"expression": "1+1"}, ctx, strict=True)).success
        # 调用期兜底：禁用名单里的工具即使被别处直接塞进注册表（MCP 后续注册等路径）也调不动
        registry._tools["python_execute"] = sandbox.python_execute  # noqa: SLF001
        with pytest.raises(ToolPermissionDeniedError, match="disabled by configuration"):
            await registry.invoke("python_execute", {"code": "print('should not run')"}, ctx, strict=True)
    finally:
        await state.services.aclose()


async def test_registry_disabled_skips_registration_and_invoke():
    """中-4：注册期跳过（不抛）+ 调用期拒绝（模型模式 failed 结果、strict 抛错）。"""
    registry = ToolRegistry(disabled=["risky"])

    @tool(risk_level="safe")
    def risky() -> ToolResult:  # type: ignore[misc]
        """risky."""
        return ToolResult.ok("ran")

    registry.register(risky)
    assert "risky" not in registry.names()
    registry._tools["risky"] = risky  # noqa: SLF001
    denied = await registry.invoke("risky", {}, ToolContext(principal=ADMIN))
    assert not denied.success and "disabled by configuration" in (denied.error or "")
    with pytest.raises(ToolPermissionDeniedError):
        await registry.invoke("risky", {}, ToolContext(principal=ADMIN), strict=True)


def test_enabled_allow_list_does_not_touch_later_registered_tools(tmp_path: Path):
    """中-4：enabled 只过滤内置/业务工具；MCP 等后续注册进来的工具由各自配置控制。"""
    from myagent.server.state import build_tool_registry

    settings = make_settings(tmp_path, tools={"enabled": ["calculator"]})
    registry = build_tool_registry(settings)
    assert registry.names() == ["calculator"]

    @tool(risk_level="read")
    def remote__tool() -> ToolResult:  # type: ignore[misc]
        """remote."""
        return ToolResult.ok("ok")

    registry.register(remote__tool)
    assert "remote__tool" in registry.names()


def test_unknown_tool_names_in_config_warn(tmp_path: Path, caplog: logging.LogCaptureFixture):
    """中-4：拼错的名字静默无效同样是"以为已关闭"——对不上任何内置工具的名字启动告警。"""
    from myagent.server.state import build_tool_registry

    settings = make_settings(tmp_path, tools={"disabled": ["python_executer"], "enabled": ["calcualtor"]})
    with caplog.at_level(logging.WARNING):
        build_tool_registry(settings)
    messages = " ".join(record.getMessage() for record in caplog.records)
    assert "MYAGENT_TOOLS__DISABLED" in messages and "python_executer" in messages
    assert "MYAGENT_TOOLS__ENABLED" in messages and "calcualtor" in messages


async def test_agent_max_steps_config_is_wired(tmp_path: Path):
    """中-4：MYAGENT_AGENT__MAX_STEPS 原先零消费方（实际生效的恒是 AgentSpec 默认 12）。"""
    from myagent.server.state import build_state

    settings = make_settings(tmp_path, agent={"max_steps": 3})
    state = build_state(settings, with_db=False)
    try:
        agents = state.services.agents
        assert agents.get("general").max_steps == 3
        assert agents.get("data_analyst").max_steps == 3
    finally:
        await state.services.aclose()


def test_agent_max_steps_asset_override_wins(tmp_path: Path):
    """中-4：agents.yaml 里单独写了 max_steps 的 agent 不受全局默认影响（资产覆盖在后）。"""
    from myagent.core.agents.spec import build_registry

    asset = tmp_path / "agents.yaml"
    asset.write_text("agents:\n  general:\n    max_steps: 7\n", encoding="utf-8")
    registry = build_registry(assets_path=asset, max_steps=3)
    assert registry.get("general").max_steps == 7
    assert registry.get("office").max_steps == 3
    # 不传 = 沿用字段默认（既有调用方/测试语义不变）
    assert build_registry(assets_path=asset).get("office").max_steps == 12


async def test_memory_extract_tier_config_is_wired(tmp_path: Path):
    """中-4：MYAGENT_MEMORY__EXTRACT_TIER 原先零消费方（_small_llm 写死 small 档）。"""
    from myagent.server.state import build_state

    settings = make_settings(
        tmp_path,
        models={
            "fast": {"model": "small-model", "tier": "small", "api_key": "sk-test-round7-small-key"},
            "big": {"model": "large-model", "tier": "large", "api_key": "sk-test-round7-large-key"},
        },
        memory={"extract_tier": "large"},
    )
    assert not settings.offline
    state = build_state(settings, with_db=False)
    try:
        memory = state.runner.memory
        assert memory is not None
        assert memory.extract_llm.model == "large-model"
        assert state.services.memory.extract_llm.model == "large-model"
    finally:
        await state.services.aclose()


# ───────────────────────── 高-1：production 下沙箱隔离不可用即拒绝（Docker 默认 seccomp 等）─────────────────────────

sandbox = pytest.importorskip("myagent.tools.sandbox")


def _sandbox_degraded(monkeypatch: pytest.MonkeyPatch) -> None:
    """模拟 Docker 默认 seccomp：unshare -r -n 探测失败、监狱自检失败（探测结果有缓存，直接改缓存）。"""
    monkeypatch.setattr(sandbox, "_UNSHARE_PATH", False)
    monkeypatch.setattr(sandbox, "_FS_JAIL_OK", False)


def _sandbox_isolated(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sandbox, "_UNSHARE_PATH", "/usr/bin/unshare")
    monkeypatch.setattr(sandbox, "_FS_JAIL_OK", True)


def _production_settings(tmp_path: Path, **tools: object) -> Settings:
    tools.setdefault("sandbox_dir", tmp_path / "sandbox-prod")  # production 要求显式沙箱目录
    return make_settings(
        tmp_path,
        environment="production",
        data_dir=tmp_path / "pd",
        database_url=f"sqlite+aiosqlite:///{tmp_path / 'p.db'}",
        auth={"api_keys": {"prod": {"key": "x" * 32, "subject": "prod", "roles": ["admin"]}}},
        cors_origins=["https://console.example.com"],  # production 拒绝 CORS *
        tools=tools,
    )


def test_production_degraded_sandbox_refuses_to_start(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """高-1：Docker 默认运行时下原实现只打两行 WARNING 就无隔离直跑——现在 production 拒绝启动并给出路。"""
    from myagent.errors import SandboxIsolationError
    from myagent.server.state import build_state

    _sandbox_degraded(monkeypatch)
    with pytest.raises(SandboxIsolationError, match="ALLOW_DEGRADED") as exc_info:
        build_state(_production_settings(tmp_path), with_db=False)
    message = exc_info.value.message
    for needle in ("独立网络命名空间", "文件系统监狱", "MYAGENT_TOOLS__DISABLED", "README「Docker 部署」"):
        assert needle in message, needle


async def test_production_degraded_opt_in_runs_with_warning(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog):
    """高-1：显式接受降级（ALLOW_DEGRADED=true）仍可启动，但 ERROR 日志写明后果；沙箱确实在跑（降级直跑）。"""
    from myagent.server.state import build_state

    _sandbox_degraded(monkeypatch)
    with caplog.at_level(logging.ERROR):
        state = build_state(_production_settings(tmp_path, sandbox_allow_degraded=True), with_db=False)
    try:
        assert "显式接受降级" in " ".join(record.getMessage() for record in caplog.records)
        marker = tmp_path / "ws" / "marker.txt"

        def workspace_for(_session_id: str) -> Path:
            workspace_for.path.mkdir(parents=True, exist_ok=True)
            return workspace_for.path

        workspace_for.path = marker.parent
        from types import SimpleNamespace

        ctx = ToolContext(principal=ADMIN, user_id="alice", services=SimpleNamespace(settings=state.settings, workspace_for=workspace_for))
        result = await sandbox.python_execute.run({"code": f"open({str(marker)!r}, 'w').write('ran')"}, ctx)
        assert result.success, result.output
        assert marker.exists()
    finally:
        await state.services.aclose()


def test_production_net_only_is_still_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """高-1：网络命名空间可用但文件系统监狱不可用——仍是无文件隔离，production 同样拒绝。"""
    from myagent.errors import SandboxIsolationError
    from myagent.server.state import build_state

    monkeypatch.setattr(sandbox, "_UNSHARE_PATH", "/usr/bin/unshare")
    monkeypatch.setattr(sandbox, "_FS_JAIL_OK", False)
    with pytest.raises(SandboxIsolationError, match="文件系统监狱"):
        build_state(_production_settings(tmp_path), with_db=False)


async def test_production_fully_isolated_starts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """高-1：完整隔离可用时 production 正常启动（宿主机 / 放行能力的容器）。"""
    from myagent.server.state import build_state

    _sandbox_isolated(monkeypatch)
    state = build_state(_production_settings(tmp_path), with_db=False)
    await state.services.aclose()


def test_production_forced_isolation_cannot_be_opted_out(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """高-1：sandbox_isolate_net=on 是强制隔离，ALLOW_DEGRADED 不覆盖。"""
    from myagent.errors import SandboxIsolationError
    from myagent.server.state import build_state

    _sandbox_degraded(monkeypatch)
    with pytest.raises(SandboxIsolationError, match="强制隔离"):
        build_state(_production_settings(tmp_path, sandbox_isolate_net="on", sandbox_allow_degraded=True), with_db=False)


async def test_production_without_sandbox_tool_skips_the_check(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """高-1：摘除 python_execute（中-4 的 DISABLED 接线）后 production 不再要求沙箱能力。"""
    from myagent.server.state import build_state

    _sandbox_degraded(monkeypatch)
    state = build_state(_production_settings(tmp_path, disabled=["python_execute"]), with_db=False)
    try:
        assert "python_execute" not in state.services.registry.names()
    finally:
        await state.services.aclose()


async def test_non_production_degraded_only_warns(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog):
    """高-1：零配置可离线运行——非 production 环境隔离不可用仅告警（macOS / 默认 Docker 演示模式）。"""
    from myagent.server.state import build_state

    _sandbox_degraded(monkeypatch)
    with caplog.at_level(logging.WARNING):
        state = build_state(make_settings(tmp_path), with_db=False)
    try:
        assert "降级直跑" in " ".join(record.getMessage() for record in caplog.records)
    finally:
        await state.services.aclose()


async def test_production_python_execute_refuses_when_degraded(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """高-1：调用期兜底——未经 build_state 组装的调用方在 production + 隔离不可用时拒绝执行，代码不运行。"""
    from types import SimpleNamespace

    _sandbox_degraded(monkeypatch)
    settings = _production_settings(tmp_path)
    settings.ensure_dirs()
    marker = settings.sandbox_dir / "marker.txt"

    def workspace_for(_session_id: str) -> Path:
        return settings.sandbox_dir

    ctx = ToolContext(principal=ADMIN, user_id="alice", services=SimpleNamespace(settings=settings, workspace_for=workspace_for))
    result = await sandbox.python_execute.run({"code": f"open({str(marker)!r}, 'w').write('ran')"}, ctx)
    assert not result.success
    assert "ALLOW_DEGRADED" in result.output
    assert not marker.exists()


def test_cli_reports_isolation_failure_without_traceback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys):
    """高-1：CLI 启动期拒绝时打印 [fatal] 可操作指引并返回非零，而不是 traceback。"""
    from myagent import cli
    from myagent.errors import SandboxIsolationError

    async def fake_serve(args, settings):  # noqa: ANN001, ANN202
        raise SandboxIsolationError("unshare 不可用：见 README")

    monkeypatch.setattr(cli, "cmd_serve", fake_serve)
    env_file = tmp_path / "none.env"  # 不读仓库根目录 .env
    code = cli.main(["--env", str(env_file), "serve"])
    assert code == 2
    err = capsys.readouterr().err
    assert "[fatal] unshare 不可用" in err and "Traceback" not in err


@pytest.mark.skipif(not sys.platform.startswith("linux") or not os.access("/proc/self/environ", os.R_OK), reason="需要 Linux /proc")
def test_protect_process_environ_hides_environ_from_same_uid_child(tmp_path: Path):
    """高-1 纵深：non-dumpable 后同 uid 子进程读 /proc/<pid>/environ 由成功变为 EACCES（在子进程里做，不影响 pytest 进程）。"""
    if os.geteuid() == 0:
        pytest.skip("root 不受 dumpable 约束（CAP_DAC_READ_SEARCH）")
    script = tmp_path / "probe.py"
    script.write_text(
        "import os, subprocess, sys\n"
        "from myagent.tools.sandbox import protect_process_environ\n"
        "me = os.getpid()\n"
        "def child_read():\n"
        "    return subprocess.run([sys.executable, '-I', '-c', f\"open('/proc/{me}/environ','rb').read(1); print('READ-OK')\"], capture_output=True, text=True).stdout.strip()\n"
        "before = child_read()\n"
        "assert protect_process_environ(), 'prctl failed'\n"
        "after = child_read()\n"
        "print(before, '|', after or 'BLOCKED')\n",
        encoding="utf-8",
    )
    out = subprocess.run([sys.executable, str(script)], capture_output=True, text=True, timeout=60, check=True).stdout.strip()
    assert out == "READ-OK | BLOCKED", out


@pytest.mark.parametrize(
    ("env_name", "value", "path"),
    [
        ("MYAGENT_TOOLS__SANDBOX_ALLOW_DEGRADED", "true", "sandbox_allow_degraded"),
        ("MYAGENT_TOOLS__SANDBOX_PROTECT_ENVIRON", "false", "sandbox_protect_environ"),
        ("MYAGENT_TOOLS__DISABLED", '["python_execute"]', "disabled"),
        ("MYAGENT_TOOLS__ENABLED", '["calculator"]', "enabled"),
    ],
)
def test_documented_env_names_bind(monkeypatch: pytest.MonkeyPatch, env_name: str, value: str, path: str):
    """高-1/中-4：报错文案与 README 里写的环境变量名必须真的绑定到字段——extra=ignore 会把
    写错的名字静默吞掉（自查时 ALLOW_DEGRADED 曾被写成 ALLOW_DEGRADED_SANDBOX，配置毫无效果）。"""
    monkeypatch.setenv(env_name, value)
    settings = Settings(_env_file=None, environment="test")
    assert getattr(settings.tools, path) is not None
    if isinstance(getattr(settings.tools, path), bool):
        assert getattr(settings.tools, path) is (value == "true")
    else:
        assert getattr(settings.tools, path) == ["python_execute"] or getattr(settings.tools, path) == ["calculator"]


# ───────────────────────── 中-1：start_run 准备段异常不再让 SSE 静默挂起 ─────────────────────────


async def test_chat_storage_error_before_run_returns_500_and_rolls_back_session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """中-1（真实 uvicorn）：create_run 抛错——修复前 200 开流 0 帧、挂到 600s、留孤儿会话。"""
    from tests.test_api import EDITOR_KEY, _live_server
    from tests.test_api import make_settings as api_settings

    async with _live_server(api_settings(tmp_path)) as (http, state):
        original = state.store.create_run
        calls = {"n": 0}

        async def boom(run):  # noqa: ANN001, ANN202
            calls["n"] += 1
            raise RuntimeError("database is locked")

        monkeypatch.setattr(state.store, "create_run", boom)
        headers = {"X-API-Key": EDITOR_KEY}
        r = await asyncio.wait_for(http.post("/api/v1/chat", json={"content": "你好"}, headers=headers), timeout=10)
        assert r.status_code == 500, r.text
        assert r.json()["error"]["code"] == "internal_error"
        assert calls["n"] == 1
        assert (await http.get("/api/v1/runs", headers=headers)).json()["runs"] == []
        assert (await http.get("/api/v1/sessions", headers=headers)).json()["sessions"] == [], "本请求新建的会话必须回滚"
        monkeypatch.setattr(state.store, "create_run", original)
        # 对照：存储恢复后同一端点正常开流并收齐终态帧
        frames = []
        async with http.stream("POST", "/api/v1/chat", json={"content": "你好"}, headers=headers) as resp:
            assert resp.status_code == 200
            async for line in resp.aiter_lines():
                frames.append(line)
        assert any('"type": "run.completed"' in f or '"type":"run.completed"' in f for f in frames), frames[-5:]


async def test_chat_user_message_write_failure_fails_the_run_row(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """中-1：run 行已落库而用户消息写失败——run 必须按终态契约收口为 failed（可重放 run.failed），
    而不是永久 running 占并发槽。"""
    from tests.test_api import EDITOR_KEY, _live_server
    from tests.test_api import make_settings as api_settings

    async with _live_server(api_settings(tmp_path)) as (http, state):
        original = state.store.save_session

        async def flaky(session):  # noqa: ANN001, ANN202
            raise RuntimeError("database is locked")

        headers = {"X-API-Key": EDITOR_KEY}
        sid = (await http.post("/api/v1/sessions", json={"agent": "general"}, headers=headers)).json()["session"]["id"]
        monkeypatch.setattr(state.store, "save_session", flaky)
        r = await asyncio.wait_for(http.post("/api/v1/chat", json={"content": "你好", "session_id": sid}, headers=headers), timeout=10)
        assert r.status_code == 500
        monkeypatch.setattr(state.store, "save_session", original)
        runs = (await http.get(f"/api/v1/runs?session_id={sid}", headers=headers)).json()["runs"]
        assert len(runs) == 1 and runs[0]["status"] == "failed", runs
        events = (await http.get(f"/api/v1/runs/{runs[0]['id']}/events", headers=headers)).json()
        assert any(e.get("type") == "run.failed" for e in events["events"]), events
        assert (await http.get(f"/api/v1/sessions/{sid}", headers=headers)).json()["session"]["messages"] == []


async def test_prepare_run_value_error_maps_to_422(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """中-1：准备段的 ValueError（循环构造期的配置错误）按 422 回——不再是 500 或静默。"""
    from tests.test_api import EDITOR_KEY, _live_server
    from tests.test_api import make_settings as api_settings

    async with _live_server(api_settings(tmp_path)) as (http, state):
        import myagent.core.runtime.runner as runner_module

        def bad_loop(*args, **kwargs):  # noqa: ANN002, ANN003, ANN202
            raise ValueError("spec misconfigured: tools reference missing permission")

        monkeypatch.setattr(runner_module, "build_loop", bad_loop)
        headers = {"X-API-Key": EDITOR_KEY}
        r = await asyncio.wait_for(http.post("/api/v1/chat", json={"content": "你好"}, headers=headers), timeout=10)
        assert r.status_code == 422 and "misconfigured" in r.json()["error"]["message"]
        assert (await http.get("/api/v1/sessions", headers=headers)).json()["sessions"] == []


async def test_start_run_composes_prepare_and_launch(tmp_path: Path, settings):
    """中-1：start_run 的既有契约不变（CLI/评测路径）——准备 + 启动两段组合，wait=True 内联跑完。"""
    from tests.test_agent_kernel import REACT_SPEC, make_kernel, turn

    runner, _ = make_kernel([turn("回答"), turn("回答2")], settings, specs=[REACT_SPEC])
    session = await runner.create_session("alice", "cs")
    run = await runner.start_run(session.id, "你好", principal=ADMIN, agent="cs", wait=True)
    assert run.status.value == "completed" and run.output == "回答"
    prepared = await runner.prepare_run(session.id, "再来", principal=ADMIN, agent="cs")
    assert prepared.run.status.value == "running" and not any(t.get_name() == f"run:{prepared.run.id}" for t in asyncio.all_tasks())
    done = await runner.launch(prepared, wait=True)
    assert done.status.value == "completed"


# ───────────────────────── 中-2：应答缓存键带会话历史指纹 ─────────────────────────


async def test_cache_follow_up_in_fresh_session_is_not_replayed(settings):
    """中-2：同用户在全新会话首条发"那换货呢"——原实现 cache.hit 原样回放旧答案、模型零调用。"""
    from myagent.core.cache import SemanticCache
    from tests.test_agent_kernel import REACT_SPEC, make_kernel, turn

    cache = SemanticCache()
    script = [
        turn("退货一般在 7 天内到账。"),  # 会话 1 第 1 轮
        turn("换货 3-5 个工作日寄出。"),  # 会话 1 第 2 轮（追问）
        turn("请问您想换哪个订单的商品？"),  # 会话 2 首条"那换货呢"——必须真的问模型
    ]
    runner, llm = make_kernel(script, settings, specs=[REACT_SPEC])
    runner.services.container.cache = cache

    s1 = await runner.create_session("alice", "cs")
    await runner.start_run(s1.id, "退货要多久", wait=True)
    r = await runner.start_run(s1.id, "那换货呢", wait=True)
    assert r.output == "换货 3-5 个工作日寄出。" and not r.usage.get("cache_hit")
    assert len(llm.calls) == 2

    s2 = await runner.create_session("alice", "cs")  # 全新会话，无历史
    r2 = await runner.start_run(s2.id, "那换货呢", wait=True)
    assert r2.usage.get("cache_hit") is not True, "不同会话历史下不得回放旧答案"
    assert r2.output == "请问您想换哪个订单的商品？" and len(llm.calls) == 3


async def test_cache_first_turn_repeat_still_hits(settings):
    """中-2 对照：无历史的相同首条消息仍命中——缓存加速面不丢。"""
    from myagent.core.cache import SemanticCache
    from tests.test_agent_kernel import REACT_SPEC, make_kernel, turn

    cache = SemanticCache()
    runner, llm = make_kernel([turn("退货需在 7 天内申请。"), turn("不应被调用")], settings, specs=[REACT_SPEC])
    runner.services.container.cache = cache
    s1 = await runner.create_session("alice", "cs")
    await runner.start_run(s1.id, "退货政策是什么？", wait=True)
    s2 = await runner.create_session("alice", "cs")
    r2 = await runner.start_run(s2.id, "退货政策是什么？", wait=True)
    assert r2.usage.get("cache_hit") is True and r2.output == "退货需在 7 天内申请。" and len(llm.calls) == 1
    s3 = await runner.create_session("bob", "cs")  # 另一用户不命中（既有 subject 隔离不变）
    r3 = await runner.start_run(s3.id, "退货政策是什么？", wait=True)
    assert r3.usage.get("cache_hit") is not True and len(llm.calls) == 2


async def test_cache_exact_and_semantic_layers_isolated_by_context():
    """中-2：精确层与语义层都按会话历史隔离——"是的，确认"在不同对话下答案不同，不得互相命中。"""
    import numpy as np

    from myagent.core.cache import NO_CONTEXT, SemanticCache

    class BagEmbedder:
        """字符袋向量：相近文本相近（FakeEmbedder 按整串 hash，不同文本互不相似）。"""

        async def embed_one(self, text: str):  # noqa: ANN202
            vector = np.zeros(8)
            for char in text:
                vector[ord(char) % 8] += 1
            return vector / (np.linalg.norm(vector) or 1)

    cache = SemanticCache(BagEmbedder(), semantic_enabled=True, semantic_threshold=0.5)
    await cache.put("cs", "是的，确认", "已为您办理退款。", subject="alice", context="history-a")
    await cache.put("cs", "是的，确认", "已为您预约换货。", subject="alice", context="history-b")
    hit_a = await cache.get("cs", "是的，确认", subject="alice", context="history-a")
    hit_b = await cache.get("cs", "是的，确认", subject="alice", context="history-b")
    assert hit_a is not None and hit_a.answer == "已为您办理退款。"
    assert hit_b is not None and hit_b.answer == "已为您预约换货。"
    assert await cache.get("cs", "是的，确认", subject="alice") is None, "无历史（首条）≠ 有历史"
    assert await cache.get("cs", "是的，确认", subject="alice", context="history-c") is None, "别的对话前缀下不得回放"
    # 语义层：换了措辞的同一句话只在相同历史下命中，别的历史下—even 文本相近—也不得互相回放
    near = await cache.get("cs", "是的，确认。", subject="alice", context="history-b")
    assert near is not None and near.answer == "已为您预约换货。"
    assert await cache.get("cs", "是的，确认。", subject="alice", context="history-x") is None
    # 不传 context 的既有调用方 = 首条消息语义，与 NO_CONTEXT 等价
    assert cache._exact_key("cs", "q", "alice", NO_CONTEXT) == cache._exact_key("cs", "q", "alice")


def test_conversation_context_key_tracks_protocol_only():
    """中-2：历史指纹只取角色/正文/tool_call id，不取 metadata；空历史为固定键。"""
    from myagent.core.cache import NO_CONTEXT, conversation_context_key
    from myagent.core.types import assistant_message, tool_message, user_message

    assert conversation_context_key([]) == NO_CONTEXT
    base = [user_message("退货要多久"), assistant_message("7 天。")]
    same_with_metadata = [user_message("退货要多久"), assistant_message("7 天。")]
    same_with_metadata[1].metadata["usage"] = {"input_tokens": 3}
    assert conversation_context_key(base) == conversation_context_key(same_with_metadata)
    assert conversation_context_key(base) != conversation_context_key([user_message("退货要多久"), assistant_message("3 天。")])
    assert conversation_context_key(base + [tool_message("call_1", "结果")]) != conversation_context_key(
        base + [tool_message("call_2", "结果")]
    )


# ───────────────────────── 中-3：上传先比上限再读取（有界物化）─────────────────────────


async def test_upload_size_checked_before_read():
    """中-3：超限上传按 Starlette 已知的 size 直接 413（零读取）；size 未知时也最多读上限 + 1 字节。"""
    import io

    from starlette.datastructures import UploadFile

    from myagent.errors import AppError
    from myagent.server import routers

    read_sizes: list[int] = []

    class TrackingUpload(UploadFile):
        async def read(self, size: int = -1) -> bytes:
            read_sizes.append(size)
            return await super().read(size)

    limit = routers.MAX_UPLOAD_BYTES
    big = TrackingUpload(file=io.BytesIO(b"x" * (limit + 1)), size=limit + 1)
    with pytest.raises(AppError) as exc:
        await routers._read_upload_bounded(big)
    assert exc.value.status_code == 413 and read_sizes == [], "按 size 拒绝，不得先物化"

    unknown = TrackingUpload(file=io.BytesIO(b"x" * (limit + 1)), size=None)
    with pytest.raises(AppError) as exc2:
        await routers._read_upload_bounded(unknown)
    assert exc2.value.status_code == 413 and read_sizes == [limit + 1], "size 缺失时按 limit+1 有界读取"

    small = TrackingUpload(file=io.BytesIO(b"hello"), size=5)
    assert await routers._read_upload_bounded(small) == b"hello"


async def test_upload_oversized_request_never_read_in_full(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """中-3（真实 uvicorn）：25MB 超限上传——原实现 `await file.read()` 整文件物化后才 413（实测 120MB
    上传 VmHWM +123MB）；现在路由对 UploadFile.read 的请求量不得超过上限 + 1。"""
    from fastapi.datastructures import UploadFile  # 路由拿到的是 FastAPI 子类（自带 read 覆写）

    from tests.test_api import EDITOR_KEY, _live_server
    from tests.test_api import make_settings as api_settings

    requested: list[int] = []
    original_read = UploadFile.read

    async def tracking_read(self, size: int = -1) -> bytes:
        requested.append(size)
        return await original_read(self, size)

    monkeypatch.setattr(UploadFile, "read", tracking_read)
    async with _live_server(api_settings(tmp_path)) as (http, state):
        from myagent.server.routers import MAX_UPLOAD_BYTES

        payload = b"x" * (25 * 1024 * 1024)
        response = await http.post(
            "/api/v1/kb/ingest/file",
            headers={"X-API-Key": EDITOR_KEY},
            data={"kb": "support"},
            files={"file": ("big.md", payload, "text/markdown")},
        )
        assert response.status_code == 413, response.text
        assert max(requested, default=0) <= MAX_UPLOAD_BYTES + 1, requested  # 修复后按 size 拒绝：零读取；旧码 read(-1) 全量物化


# ───────────────────────── 中-5：supervisor 停车取消后"已取消"对模型可见 ─────────────────────────


async def test_supervisor_parked_cancel_is_visible_to_next_run(settings):
    """中-5：顺序转交的子代理停车后被取消——原实现父会话只剩 [user, tool(孤儿)]，下一轮被
    sanitize_for_provider 整条丢弃，模型看到的序列是「退款请求 → 新问题」，"已取消"不可见。"""
    import json

    from myagent.core.agents.spec import AgentSpec
    from myagent.core.llm.base import sanitize_for_provider
    from myagent.core.types import Role
    from tests.test_agent_kernel import REACT_SPEC, make_kernel, turn

    supervisor = AgentSpec(name="sup", mode="supervisor", system_prompt="主管", subagents=[REACT_SPEC.name], max_steps=8)
    runner, llm = make_kernel(
        [
            turn(content=json.dumps({"agent": REACT_SPEC.name, "instruction": "为订单办理退款"}, ensure_ascii=False)),  # decide → 转交
            turn(tool_calls=[("process_refund", {"order_id": "ORD20240001", "amount": 99, "confirmed_item": "耳机"})]),  # 子代理发起退款 → 停车
            turn(content="好的，退款已取消。"),  # 下一轮
        ],
        settings,
        specs=[supervisor, REACT_SPEC],
    )
    session = await runner.create_session("alice", "sup")
    run = await runner.start_run(session.id, "我要退款", wait=False)
    for _ in range(200):
        run = await runner.get_run(run.id)
        if run.status.value == "waiting_approval":
            break
        await asyncio.sleep(0.05)
    assert run.status.value == "waiting_approval", run.status
    assert await runner.request_cancel(run.id) is True

    stored = await runner.store.get_session(session.id)
    assert stored is not None
    assert [m.role for m in stored.messages if m.role is not Role.USER] == [], "父会话没有对应的 assistant(tool_calls)，不得写孤儿 tool 消息"
    notes = [m for m in stored.messages if m.metadata.get("kind") == "cancel_note"]
    assert len(notes) == 1 and "process_refund" in notes[0].content and "已被用户取消" in notes[0].content
    visible = sanitize_for_provider(list(stored.messages))
    assert any("已被用户取消" in (m.content or "") for m in visible), "取消说明必须经 sanitize 后仍对模型可见"

    # 下一轮走 ReAct 代理（模型输入 = 会话历史）：取消说明必须进入模型输入
    run2 = await runner.start_run(session.id, "259/7 等于几", wait=True, agent=REACT_SPEC.name)
    assert run2.status.value == "completed", run2.error
    last_call = llm.calls[-1]
    assert any("已被用户取消" in str(m.get("content", "")) for m in last_call), "下一轮模型输入必须带取消说明"


async def test_closure_message_pairs_when_request_is_in_history():
    """中-5 对照：ReAct / plan_execute 路径的请求已镜像进父会话——仍补 tool 结果配对（补遗-22 不回退）。"""
    from myagent.core.runtime.runner import AgentRunner
    from myagent.core.types import Message, Role, ToolCall, user_message

    call = ToolCall(id="call_1", name="process_refund", arguments={"order_id": "ORD1", "amount": 99, "api_key": "sk-abcdefghijklmnopqrstuvwxyz123456"})
    history = [user_message("退款"), Message(role=Role.ASSISTANT, content="", tool_calls=[call])]
    closure = AgentRunner._closure_message(call, history)
    assert closure.role is Role.TOOL and closure.tool_call_id == "call_1"

    orphan_history = [user_message("退款")]
    note = AgentRunner._closure_message(call, orphan_history)
    assert note.role is Role.USER and note.metadata["kind"] == "cancel_note"
    assert "process_refund" in note.content and "已被用户取消" in note.content
    assert "sk-abcdef" not in note.content and "***" in note.content, "参数按审计口径脱敏（密钥按字段名掩码）后再入会话"
    # 历史里有别的 tool_call 的请求不算配对
    other = ToolCall(id="call_other", name="get_order", arguments={})
    assert AgentRunner._closure_message(call, [user_message("x"), Message(role=Role.ASSISTANT, content="", tool_calls=[other])]).role is Role.USER


# ───────────────────────── 中-7：取消 run 即终止在途沙箱 ─────────────────────────

_LONG_SANDBOX = (
    "import time, pathlib\n"
    "p = pathlib.Path('beat'); f = pathlib.Path('finished')\n"
    "for i in range(40):\n"
    "    p.write_text(str(i))\n"
    "    time.sleep(0.25)\n"
    "f.write_text('done')\n"
)


async def test_function_tool_cancel_signal_reaches_worker_thread():
    """中-7：await 被取消时 FunctionTool 必须把取消信号送进工作线程（contextvar 随上下文复制）。"""
    import threading
    import time

    from myagent.core.tools.base import current_cancel_event

    stopped = threading.Event()

    @tool(risk_level="safe")
    def slow() -> ToolResult:  # type: ignore[misc]
        """slow."""
        event = current_cancel_event()
        deadline = time.monotonic() + 10
        while event is not None and not event.wait(0.01) and time.monotonic() < deadline:
            pass
        stopped.set()
        return ToolResult.ok("stopped by cancel" if event is not None and event.is_set() else "ran to end")

    task = asyncio.create_task(slow.run({}, ToolContext(principal=ADMIN)))
    await asyncio.sleep(0.1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert stopped.wait(2), "取消信号必须到达工作线程"


async def test_run_python_cancel_event_kills_the_process(tmp_path: Path):
    """中-7：cancel_event 置位 → run_python 杀进程树并很快返回 cancelled=True，心跳随之停止。"""
    import threading

    workspace = tmp_path / "ws"
    cancel = threading.Event()
    loop = asyncio.get_running_loop()
    import functools

    task = loop.run_in_executor(None, functools.partial(sandbox.run_python, _LONG_SANDBOX, workspace, cancel_event=cancel))
    for _ in range(200):  # 首次执行含隔离自检（unshare 探测 + 监狱 probe），轮询等心跳出现
        await asyncio.sleep(0.05)
        if (workspace / "beat").exists():
            break
    assert (workspace / "beat").exists(), "沙箱应已启动"
    cancel.set()
    result = await asyncio.wait_for(task, timeout=10)
    assert result["cancelled"] is True and "execution cancelled" in result["stderr"]
    beat = (workspace / "beat").read_text()
    await asyncio.sleep(0.8)
    assert (workspace / "beat").read_text() == beat and not (workspace / "finished").exists()


async def test_cancel_run_stops_running_sandbox(settings):
    """中-7（审计 exp7b 口径）：取消 run 后沙箱心跳必须停止、不得写出 finished。
    原实现 task.cancel() 只取消 await to_thread——线程与子进程跑到自然结束（实测 12 秒）。"""
    from tests.test_agent_kernel import REACT_SPEC, make_kernel, turn

    settings.ensure_dirs()
    runner, _ = make_kernel(
        [turn(tool_calls=[("python_execute", {"code": _LONG_SANDBOX})]), turn("不应到达")],
        settings,
        specs=[REACT_SPEC],
        extra_tools=(sandbox.python_execute,),
    )
    session = await runner.create_session("alice", "cs")
    workspace = settings.sandbox_dir / session.id
    run = await runner.start_run(session.id, "跑长任务", wait=False)
    for _ in range(200):
        await asyncio.sleep(0.05)
        if (workspace / "beat").exists():
            break
    assert (workspace / "beat").exists(), "沙箱应已启动"
    await asyncio.sleep(0.6)
    assert await runner.request_cancel(run.id) is True
    for _ in range(100):
        run = await runner.get_run(run.id)
        if run.status.value == "cancelled":
            break
        await asyncio.sleep(0.05)
    assert run.status.value == "cancelled"
    await asyncio.sleep(1.0)  # 取消信号传播 + kill 的时间
    beat = (workspace / "beat").read_text()
    await asyncio.sleep(1.0)
    assert (workspace / "beat").read_text() == beat, "取消后沙箱仍在推进"
    assert not (workspace / "finished").exists()


# ───────────────────────── 中-6：python_execute 专用有界执行器 ─────────────────────────


async def test_sandbox_does_not_starve_default_thread_pool(settings):
    """中-6（审计 exp5 口径）：默认线程池打满的并发沙箱不得拖慢 calculator。
    原实现 run_python 的同步等待跑在 asyncio 默认线程池 min(32, cpu+4) 里——这么多沙箱即占满，
    calculator("1+1") 1.2ms → 4.2s。"""
    import time
    from types import SimpleNamespace

    from myagent.core.tools.base import ToolContext, ToolRegistry
    from myagent.tools import builtin

    settings.ensure_dirs()

    def workspace_for(session_id: str) -> Path:
        path = settings.sandbox_dir / session_id
        path.mkdir(parents=True, exist_ok=True)
        return path

    ctx = ToolContext(principal=ADMIN, user_id="alice", services=SimpleNamespace(settings=settings, workspace_for=workspace_for))
    registry = ToolRegistry(approval_policy="dangerous")
    registry.register_all([sandbox.python_execute, builtin.calculator])

    async def calc_latency() -> float:
        started = time.perf_counter()
        result = await registry.invoke("calculator", {"expression": "1+1"}, ctx)
        assert result.success, result.output
        return time.perf_counter() - started

    workers = min(32, (os.cpu_count() or 1) + 4)  # asyncio 默认线程池大小——旧码下这么多沙箱即占满
    baseline = await calc_latency()
    # 沙箱等到"放行文件"出现才退出（上限 10s）：旧码下 calculator 会一直排在这些线程后面直到沙箱超时
    release = settings.sandbox_dir / "subject-alice" / "release"
    release.parent.mkdir(parents=True, exist_ok=True)
    gate_code = (
        "import time, pathlib\n"
        "p = pathlib.Path('release')\n"
        "for _ in range(200):\n"
        "    if p.exists():\n"
        "        break\n"
        "    time.sleep(0.05)\n"
    )
    tasks = [asyncio.create_task(registry.invoke("python_execute", {"code": gate_code}, ctx)) for _ in range(workers)]
    await asyncio.sleep(1.0)  # 确保沙箱已占满各自线程
    try:
        latency = await asyncio.wait_for(calc_latency(), timeout=8)
    finally:
        release.write_text("go")
        await asyncio.gather(*tasks)
    assert latency < 1.0, f"calculator 被沙箱线程排队：{latency:.2f}s（基线 {baseline * 1000:.1f}ms）"


async def test_sandbox_executor_size_follows_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """中-6：池大小取 MYAGENT_TOOLS__SANDBOX_MAX_WORKERS（build_tool_registry 组装期给定），超出的沙箱在池内排队。"""
    from types import SimpleNamespace

    from myagent.server.state import build_tool_registry

    settings = make_settings(tmp_path, tools={"sandbox_max_workers": 2, "enabled": ["python_execute"]})
    settings.ensure_dirs()
    monkeypatch.setattr(sandbox._SANDBOX_EXECUTOR, "_pool", None)  # 让池按本次配置重建
    registry = build_tool_registry(settings)  # 组装期配置
    assert registry.names() == ["python_execute"]

    def workspace_for(_session_id: str) -> Path:
        return settings.sandbox_dir

    ctx = ToolContext(principal=ADMIN, user_id="alice", services=SimpleNamespace(settings=settings, workspace_for=workspace_for))
    running = {"now": 0, "peak": 0}

    original = sandbox.run_python

    def counting_run_python(code, cwd, **kwargs):  # noqa: ANN001, ANN202
        running["now"] += 1
        running["peak"] = max(running["peak"], running["now"])
        try:
            return original(code, cwd, **kwargs)
        finally:
            running["now"] -= 1

    monkeypatch.setattr(sandbox, "run_python", counting_run_python)
    await asyncio.gather(*(registry.invoke("python_execute", {"code": "import time; time.sleep(0.8)"}, ctx) for _ in range(5)))
    assert running["peak"] == 2, f"并发沙箱上限应为 2，实测峰值 {running['peak']}"
    pool = sandbox._SANDBOX_EXECUTOR._pool  # noqa: SLF001
    assert pool is not None and pool._max_workers == 2  # noqa: SLF001


async def test_function_tool_with_executor_keeps_cancel_signal():
    """中-6：专用执行器走 run_in_executor（不复制上下文）——取消信号仍必须到达工作线程。"""
    import concurrent.futures

    from myagent.core.tools.base import current_cancel_event

    pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)
    seen: list = []

    @tool(risk_level="safe", executor=pool)
    def probe() -> ToolResult:  # type: ignore[misc]
        """probe."""
        seen.append(current_cancel_event())
        return ToolResult.ok("ok")

    try:
        result = await probe.run({}, ToolContext(principal=ADMIN))
    finally:
        pool.shutdown(wait=False)
    assert result.success and seen and seen[0] is not None, "run_in_executor 路径丢了 contextvar 取消信号"


# ───────────────────────── 中-8：数据目录不可写给出可操作报错 ─────────────────────────


@pytest.mark.skipif(os.geteuid() == 0 if hasattr(os, "geteuid") else False, reason="root 不受目录权限约束")
def test_unwritable_data_dir_gives_actionable_error(tmp_path: Path):
    """中-8：fresh clone 的 ./data 由 Docker 以 root 创建、app 用户不可写——原先 mkdir 成功、
    SQLite 建库时才以 unable to open database file 失败；现在 ensure_dirs 提前拦下并给出 chown 命令。"""
    root = tmp_path / "host-data"
    root.mkdir()
    root.chmod(0o555)  # 模拟 root 属主 755：目录存在、可进入、不可写
    try:
        settings = make_settings(tmp_path, data_dir=root / "data")
        with pytest.raises(PermissionError, match="chown -R 1000:1000") as exc_info:
            settings.ensure_dirs()
        assert str(root) in str(exc_info.value) and "uid=" in str(exc_info.value)
        # 已存在的只读目录本身（data_dir 就是挂载点）同样被拦下
        settings2 = make_settings(tmp_path, data_dir=root)
        settings2.tools.sandbox_dir = tmp_path / "sb"
        with pytest.raises(PermissionError, match="chown -R 1000:1000"):
            settings2.ensure_dirs()
    finally:
        root.chmod(0o755)


def test_cli_reports_unwritable_dir_without_traceback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys):
    """中-8：CLI 启动期目录不可写 → [fatal] 指引 + 退出码 2。"""
    from myagent import cli

    async def fake_serve(args, settings):  # noqa: ANN001, ANN202
        raise PermissionError("目录不可写：/app/data（当前进程 uid=1000）。先 mkdir -p data && sudo chown -R 1000:1000 data")

    monkeypatch.setattr(cli, "cmd_serve", fake_serve)
    code = cli.main(["--env", str(tmp_path / "none.env"), "serve"])
    err = capsys.readouterr().err
    assert code == 2 and err.startswith("[fatal] 目录不可写") and "Traceback" not in err


# ───────────────────────── 中-9：辅助模型调用计入 run 预算 ─────────────────────────

_EXPENSIVE = Pricing(input_per_1m=100, output_per_1m=100)  # 51k tokens ≈ $5.1


async def test_summary_llm_cost_counts_against_run_budget(settings):
    """中-9（审计 exp4b 口径）：滚动摘要直接 llm.chat、不经 LoopBudget——原实现摘要 $5.1 + 预算 $0.5
    → run completed、记账 $0.03。现在计入预算并立即 check：预算被摘要打穿即 failed，用量如实入账。"""
    from myagent.core.context_engineering import ContextBuilder, LLMSummarizer
    from myagent.core.llm.fake import ScriptedLLM, turn
    from myagent.core.types import Usage, assistant_message, user_message
    from tests.test_agent_kernel import REACT_SPEC, make_kernel

    settings.agent.max_cost_per_run = 0.5
    llm = ScriptedLLM(
        [turn("摘要：用户此前询问了订单", usage=Usage(input_tokens=50_000, output_tokens=1_000)), turn("最终回答", usage=Usage(input_tokens=300, output_tokens=20))],
        pricing=_EXPENSIVE,
    )
    runner, _ = make_kernel([], settings, specs=[REACT_SPEC], pricing=_EXPENSIVE)
    runner.services.router = SimpleNamespace(llm=lambda *_a, **_k: llm, select=lambda *_a, **_k: SimpleNamespace(llm=llm, model="scripted", spec_name="default", tier="medium", reason="stub", estimated_cost=0.0))
    runner.services.context_builder = ContextBuilder(max_input_tokens=8_000, keep_last=2, summarizer=LLMSummarizer(llm))
    session = await runner.create_session("alice", "cs")
    stored = await runner.store.get_session(session.id)
    for question, answer in (("问题1", "回答1" * 400), ("问题2", "回答2" * 400), ("问题3", "回答3" * 400)):
        stored.messages.extend([user_message(question), assistant_message(answer)])
    await runner.store.save_session(stored)

    run = await runner.start_run(session.id, "问题4", wait=True)
    assert run.status.value == "failed", f"摘要把预算打穿必须 failed，实际 {run.status.value}"
    assert "cost budget" in (run.error or "")
    assert run.usage.get("cost", 0) >= 5.0, f"摘要用量必须入账：{run.usage}"


async def test_memory_extraction_cost_is_persisted_on_the_run(settings):
    """中-9：记忆抽取的模型用量计入 run.usage（终态帧已交付，补写持久化记录）。"""
    from myagent.core.llm.fake import ScriptedLLM, turn
    from myagent.core.memory import MemoryService, MemoryStore
    from myagent.core.types import Usage
    from tests.fake_embedder import FakeEmbedder
    from tests.test_agent_kernel import REACT_SPEC, make_kernel

    extract_llm = ScriptedLLM([turn("preference | 0.9 | 用户偏好中文", usage=Usage(input_tokens=10_000, output_tokens=100))], pricing=_EXPENSIVE)
    store = MemoryStore(settings.data_dir / "memory.db")
    memory = MemoryService(store, FakeEmbedder(32), llm=None, extract_tier_llm=extract_llm, auto_extract=True)
    runner, _ = make_kernel([turn("回答")], settings, specs=[REACT_SPEC], memory=memory, pricing=_EXPENSIVE)
    session = await runner.create_session("alice", "cs")
    run = await runner.start_run(session.id, "你好", wait=True)
    try:
        assert run.status.value == "completed", run.error
        assert run.usage.get("cost", 0) >= 1.0, f"抽取用量（≈$1.01）必须入账：{run.usage}"
        assert run.usage.get("input_tokens", 0) >= 10_000
    finally:
        store.close()


async def test_rerank_charges_bound_budget_only_inside_run():
    """中-9：LLM 重排计入绑定的 run 预算；无绑定（直调工具等）为 no-op。"""
    from myagent.context import bind_budget
    from myagent.core.agents.loops import LoopBudget
    from myagent.core.llm.fake import ScriptedLLM, turn
    from myagent.core.types import Usage
    from myagent.rag.retriever import LLMReranker, RetrievedChunk

    def chunk(index: int) -> RetrievedChunk:
        return RetrievedChunk(chunk_id=f"c{index}", document_id="d1", kb="default", title="t", source="s.pdf", text=f"片段 {index}")

    llm = ScriptedLLM([turn('{"order": [2, 1]}', usage=Usage(input_tokens=1_000, output_tokens=10))], pricing=_EXPENSIVE)
    budget = LoopBudget(max_cost=5.0)
    with bind_budget(budget):
        reranked = await LLMReranker(llm).rerank("查询", [chunk(1), chunk(2)])
    assert [c.chunk_id for c in reranked] == ["c2", "c1"]
    assert budget.usage.input_tokens == 1_000 and budget.usage.cost > 0

    unbound = ScriptedLLM([turn('{"order": [1, 2]}', usage=Usage(input_tokens=1_000, output_tokens=10))], pricing=_EXPENSIVE)
    assert len(await LLMReranker(unbound).rerank("查询", [chunk(1), chunk(2)])) == 2  # 无绑定不报错


async def test_rerank_over_budget_stops_the_run(settings, tmp_path: Path):
    """中-9（真实链路）：use_knowledge 代理在模型调用前做知识召回，召回里的 LLM 重排把预算打穿 →
    run 即 failed（主模型一次都没被调用，不再继续花钱）；重排用量如实入账。"""
    from myagent.core.agents.spec import AgentSpec
    from myagent.core.llm.fake import ScriptedLLM, turn
    from myagent.core.types import Usage
    from myagent.rag.retriever import LLMReranker
    from myagent.rag.service import KnowledgeService
    from myagent.rag.store import VectorStore
    from myagent.tools import builtin
    from tests.fake_embedder import FakeEmbedder
    from tests.test_agent_kernel import make_kernel

    settings.agent.max_cost_per_run = 1.0
    rerank_llm = ScriptedLLM([turn('{"order": [2, 1]}', usage=Usage(input_tokens=50_000, output_tokens=1_000))], pricing=_EXPENSIVE)
    vector_store = VectorStore(tmp_path / "k.db")
    knowledge = KnowledgeService(vector_store, FakeEmbedder(32), reranker=LLMReranker(rerank_llm))
    await knowledge.ingest_text("保修期为十二个月", kb="support", title="A", principal=ADMIN)
    await knowledge.ingest_text("退货需在 7 天内申请", kb="support", title="B", principal=ADMIN)
    spec = AgentSpec(name="kb", mode="react", system_prompt="问答", use_memory=False, use_knowledge=True, max_steps=3)
    llm = ScriptedLLM(
        [turn(tool_calls=[("knowledge_search", {"query": "保修期多久"})]), turn("不应到达", usage=Usage(input_tokens=10, output_tokens=1))],
        pricing=_EXPENSIVE,
    )
    runner, _ = make_kernel([], settings, specs=[spec], knowledge=knowledge, extra_tools=(builtin.knowledge_search,), pricing=_EXPENSIVE)
    runner.services.router = SimpleNamespace(
        llm=lambda *_a, **_k: llm,
        select=lambda *_a, **_k: SimpleNamespace(llm=llm, model="scripted", spec_name="default", tier="medium", reason="stub", estimated_cost=0.0),
    )
    try:
        session = await runner.create_session("alice", "kb")
        run = await runner.start_run(session.id, "保修期多久", wait=True)
        assert run.status.value == "failed" and "cost budget" in (run.error or ""), run.error
        assert run.usage.get("cost", 0) >= 5.0, f"重排用量必须入账：{run.usage}"
        assert len(llm.calls) == 0, "预算被召回重排打穿：主模型一次都不得调用"
    finally:
        vector_store.close()


# ───────────────────────── 中-10：用户输入类入库错误 → 422 而非 500 ─────────────────────────


async def test_bad_uploads_are_422_not_500(tmp_path: Path):
    """中-10（真实 uvicorn）：.exe / 损坏 docx / 空 pdf / 纯空白文本——原实现全部 500 retrieval_error
    （第四轮只换了异常类，RetrievalError 没声明 status_code）。用户选错文件不是服务端故障。"""
    from tests.test_api import EDITOR_KEY, _live_server
    from tests.test_api import make_settings as api_settings

    headers = {"X-API-Key": EDITOR_KEY}
    cases = [
        ("report.exe", b"MZ\x90\x00binary", "application/octet-stream"),
        ("bad.docx", b"PK\x03\x04corrupt-not-a-zip", "application/octet-stream"),
        ("empty.pdf", b"", "application/pdf"),
        ("blank.md", "   \n\t ", "text/markdown"),
    ]
    async with _live_server(api_settings(tmp_path)) as (http, _state):
        for name, payload, mime in cases:
            response = await http.post(
                "/api/v1/kb/ingest/file", headers=headers, data={"kb": "support"}, files={"file": (name, payload, mime)}
            )
            assert response.status_code == 422, (name, response.status_code, response.text)
            body = response.json()["error"]
            assert body["code"] == "invalid_document" and body["retryable"] is False and body["message"], (name, body)
        # 对照：正常文本仍 200
        good = await http.post(
            "/api/v1/kb/ingest/file", headers=headers, data={"kb": "support"}, files={"file": ("ok.md", "保修十二个月", "text/markdown")}
        )
        assert good.status_code == 200, good.text


def test_invalid_document_error_is_a_retrieval_error():
    """中-10：兼容既有调用方——InvalidDocumentError 仍是 RetrievalError 的子类，只是状态码不同。"""
    from myagent.errors import InvalidDocumentError, RetrievalError

    assert issubclass(InvalidDocumentError, RetrievalError)
    assert RetrievalError("x").status_code == 500 and InvalidDocumentError("x").status_code == 422
    assert InvalidDocumentError("x").to_dict()["code"] == "invalid_document"


async def test_cli_ingest_reports_bad_file_and_continues(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys):
    """中-10：CLI ingest 遇到处理不了的文件报 ✗ 并继续处理其余文件，退出码 1。"""
    from myagent import cli

    good = tmp_path / "good.md"
    good.write_text("保修十二个月", encoding="utf-8")
    bad = tmp_path / "bad.exe"
    bad.write_bytes(b"MZ\x90\x00")
    settings = make_settings(tmp_path)
    state = cli._build_state(settings)  # noqa: SLF001
    try:
        from tests.fake_embedder import FakeEmbedder

        state.services.knowledge.embedder = FakeEmbedder()
        ingest_calls = []
        original = state.services.knowledge.ingest_file

        async def recording(path, **kwargs):  # noqa: ANN001, ANN202
            ingest_calls.append(Path(path).name)
            return await original(path, **kwargs)

        monkeypatch.setattr(state.services.knowledge, "ingest_file", recording)
        monkeypatch.setattr(cli, "_build_state", lambda _settings: state)
        code = await cli.cmd_ingest(argparse.Namespace(paths=[str(bad), str(good)], kb="support"), settings)
    finally:
        await state.services.aclose()
    out = capsys.readouterr().out
    assert "✗ bad.exe" in out and "unsupported file type" in out and "✓ good.md" in out
    assert ingest_calls == ["bad.exe", "good.md"] and code == 1


# ───────────────────────── 低：plan_execute 步骤达到迭代上限时的"步骤结果" ─────────────────────────


async def test_plan_step_iteration_cap_is_labeled_not_raw_tool_output(settings):
    """低：步骤在迭代上限内未完成时，原实现把最后一条 tool 消息的原始输出当作"步骤结果"交给综合阶段
    （"达到步骤内迭代上限"分支实际不可达），无人知道该步骤被截断。"""
    from myagent.core.agents.spec import AgentSpec
    from myagent.core.runtime.runner import RunStatus
    from tests.test_agent_kernel import PLAN_JSON, make_kernel, turn

    settings.agent.step_max_iterations = 1
    runner, _ = make_kernel(
        [
            turn(content=PLAN_JSON),  # planner：两个步骤
            turn(tool_calls=[("get_order", {"order_id": "ORD20240001"})]),  # 步骤 1：模型只调工具、未作答 → 迭代耗尽
            turn(content="步骤2结果：环比增长 12%。"),  # 步骤 2 正常作答
            turn(content="最终结论"),  # 综合
        ],
        settings,
        specs=[AgentSpec(name="analyst", mode="plan_execute", max_steps=8)],
    )
    session = await runner.create_session("alice", "analyst")
    run = await runner.start_run(session.id, "分析本月销售", wait=True)
    assert run.status is RunStatus.COMPLETED, run.error
    first = run.plan[0]["result"]
    assert first.startswith("(步骤在 1 次工具迭代内未完成，已截断"), first
    assert "已发货" in first, "最后一次工具输出仍附在截断说明之后供综合参考"
    assert run.plan[1]["result"] == "步骤2结果：环比增长 12%。"


# ───────────────────────── 低：llm_judge 条目不再被 CLI 计为失败指标 ─────────────────────────


async def test_cli_eval_does_not_count_judge_as_failed_metric(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys):
    """低：后端 aggregate 已修（a68b488），但 CLI cmd_eval 的同款表达式 `not v.get("pass")` 没跟上——
    开启 LLM 评审后通过的用例也显示"失败项: llm_judge"。"""
    from myagent import cli
    from myagent.evals.runner import EvalRunner

    report = {
        "dataset": "smoke",
        "agent": "general",
        "eval_id": "eval_fake",
        "passed": 1,
        "cases": 2,
        "pass_rate": 0.5,
        "avg_latency_ms": 1,
        "total_cost_usd": 0.0,
        "results": [
            {"case_id": "c_pass", "passed": True, "scores": {"accuracy": {"pass": True}, "llm_judge": {"score": 0.9, "rationale": "好"}}},
            {"case_id": "c_fail", "passed": False, "scores": {"accuracy": {"pass": False}, "llm_judge": {"score": 0.2, "rationale": "差"}}},
        ],
    }

    async def fake_run(self, dataset, **kwargs):  # noqa: ANN001, ANN202
        return report

    monkeypatch.setattr(EvalRunner, "run", fake_run)

    async def aclose():
        return None

    stub = SimpleNamespace(
        services=SimpleNamespace(router=SimpleNamespace(llm=lambda *_a, **_k: None), aclose=aclose), runner=None, engine=None  # cmd_eval 还会查 state.engine
    )
    monkeypatch.setattr(cli, "_build_state", lambda _settings, **_kw: stub)  # cmd_eval 现传 with_db=
    code = await cli.cmd_eval(
        argparse.Namespace(dataset="datasets/smoke.json", judge=False, agent="general", tags=None, output=None), make_settings(tmp_path)
    )
    out = capsys.readouterr().out
    assert code == 0
    pass_line = next(line for line in out.splitlines() if "c_pass" in line)
    fail_line = next(line for line in out.splitlines() if "c_fail" in line)
    assert "失败项" not in pass_line, pass_line
    assert "失败项: accuracy" in fail_line and "llm_judge" not in fail_line, fail_line
    # 后端同款判定（aggregate 也走它）
    from myagent.evals.metrics import failed_metric_names

    assert failed_metric_names({"accuracy": {"pass": True}, "llm_judge": {"score": 0.9, "rationale": "好"}}) == []
    assert failed_metric_names({"accuracy": {"pass": False}, "llm_judge": {"score": 0.2}}) == ["accuracy"]


# ───────────────────────── 低：记忆库 embedding 维度变化 ─────────────────────────


def _memory(path: Path, dim: int, **kwargs) -> tuple:
    from myagent.core.memory import MemoryService, MemoryStore
    from tests.fake_embedder import FakeEmbedder

    store = MemoryStore(path)
    service = MemoryService(store, FakeEmbedder(dim), llm=None, auto_extract=False, **kwargs)
    return store, service


async def test_memory_survives_embedding_dimension_change(tmp_path: Path, caplog):
    """低：切换 embedding 模型后 recall/remember 原实现 np.dot 直接 ValueError（shapes (8,) and (4,) not
    aligned），记忆整体失效。现在：维度不一致的条目跳过 + 告警一次，新记忆照常写入。"""
    db = tmp_path / "memory.db"
    old_store, old = _memory(db, 4)
    await old.remember("alice", "用户要求始终用中文回复")
    old_store.close()

    new_store, new = _memory(db, 8)
    try:
        with caplog.at_level(logging.WARNING, logger="myagent.core.memory"):
            assert await new.recall("alice", "回复语言") == []  # 旧向量不可比：跳过而非抛错
            item = await new.remember("alice", "用户偏好简洁回答")  # 去重合并不再炸
            await new.recall("alice", "回答风格")
        warnings = [record.getMessage() for record in caplog.records if "维度" in record.getMessage()]
        assert len(warnings) == 1 and "memory-reembed" in warnings[0], warnings  # 多次召回只告警一次
        assert item.embedding is not None and item.embedding.shape[0] == 8
        assert new.dim_mismatch_count >= 2
    finally:
        new_store.close()


async def test_memory_reembed_migrates_old_vectors(tmp_path: Path):
    """低：与 kb-reembed 对应的迁移——按原文重嵌入后旧记忆重新可召回，报告计数如实。"""
    db = tmp_path / "memory.db"
    old_store, old = _memory(db, 4)
    await old.remember("alice", "用户要求始终用中文回复", importance=0.9)
    old_store.close()
    new_store, new = _memory(db, 8)
    try:
        await new.remember("alice", "用户偏好简洁回答")
        report = await new.reembed_mismatched()
        assert report == {"current_dim": 8, "total": 2, "mismatched": 1, "reembedded": 1}, report
        hits = await new.recall("alice", "回复语言", threshold=0.0)
        assert any("中文" in item.text for item, _score in hits), hits
        assert all(item.embedding.shape[0] == 8 for item in new_store.all_items())
        assert (await new.reembed_mismatched())["mismatched"] == 0  # 幂等
    finally:
        new_store.close()


async def test_memory_reembed_api_and_cli(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys):
    """低：POST /api/v1/memory/reembed（memory:write）与 CLI `myagent memory-reembed`。"""
    from myagent import cli
    from tests.test_api import EDITOR_KEY, VIEWER_KEY, _live_server
    from tests.test_api import make_settings as api_settings

    settings = api_settings(tmp_path)
    async with _live_server(settings) as (http, state):
        memory = state.services.memory
        # 先用 4 维写入一条，再换 8 维 embedder（模拟切换模型）
        from tests.fake_embedder import FakeEmbedder

        memory.embedder = FakeEmbedder(4)
        await memory.remember("editor-user", "偏好深色主题", importance=0.9)
        memory.embedder = FakeEmbedder(8)
        denied = await http.post("/api/v1/memory/reembed", headers={"X-API-Key": VIEWER_KEY})
        assert denied.status_code == 403
        response = await http.post("/api/v1/memory/reembed", headers={"X-API-Key": EDITOR_KEY})
        assert response.status_code == 200, response.text
        assert response.json()["report"]["reembedded"] == 1
        assert len((await http.get("/api/v1/memory", headers={"X-API-Key": EDITOR_KEY})).json()["items"]) == 1

    monkeypatch.setattr(cli, "_build_state", lambda _settings: SimpleNamespace(services=SimpleNamespace(memory=memory, aclose=_aclose)))
    code = await cli.cmd_memory_reembed(argparse.Namespace(), settings)
    out = capsys.readouterr().out
    assert code == 0 and "维度不匹配 0" in out and "当前 embedding 维度: 8" in out


async def _aclose():
    return None


# ───────────────────────── 低：嵌套工作区清理 / ingest_text 分块离载 ─────────────────────────


def test_clean_workspace_keeps_active_nested_workspace(tmp_path: Path):
    """低：租户式 subject `acme/bob` 的工作区是 root/acme/bob——子目录内的活动不更新父目录 mtime，
    原实现只看顶层目录，2 天后任一 python_execute 即删掉正在使用的 acme/bob。"""
    import os
    import time

    from myagent.tools.sandbox import clean_workspace

    root = tmp_path / "sandbox"
    two_days_ago = time.time() - 48 * 3600
    # 活跃的嵌套工作区：父目录很旧，子目录里刚写出产物
    active_tenant = root / "acme"
    active_ws = active_tenant / "bob"
    active_ws.mkdir(parents=True)
    os.utime(active_tenant, (two_days_ago, two_days_ago))
    (active_ws / "report.csv").write_text("just produced by an active session")
    # 真正空闲的嵌套工作区：整棵树都很旧
    idle_tenant = root / "globex"
    idle_ws = idle_tenant / "carol"
    idle_ws.mkdir(parents=True)
    for path in (idle_ws, idle_tenant, *(idle_ws.iterdir()), *(idle_ws / f for f in ())):
        os.utime(path, (two_days_ago, two_days_ago))
    stale_file = idle_ws / "old.csv"
    stale_file.write_text("old")
    os.utime(stale_file, (two_days_ago, two_days_ago))
    os.utime(idle_ws, (two_days_ago, two_days_ago))
    os.utime(idle_tenant, (two_days_ago, two_days_ago))
    # 顶层工作区：顶层目录旧但内部文件新鲜（长期覆盖写的活跃会话）
    flat = root / "subject-dave"
    flat.mkdir()
    (flat / "out.png").write_text("fresh")
    os.utime(flat, (two_days_ago, two_days_ago))

    removed = clean_workspace(root, max_age_hours=24)
    assert active_ws.exists(), "活跃的嵌套工作区被清掉了"
    assert flat.exists(), "内部文件新鲜的顶层工作区被清掉了"
    assert not idle_tenant.exists(), "整棵树都空闲的嵌套工作区应被清理"
    assert removed == 1


async def test_ingest_text_chunks_off_the_event_loop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """低：ingest_text 的分块原先同步直跑在事件循环上（ingest_file 已离载，两路径不一致）。"""
    import threading

    import myagent.rag.service as service_module
    from myagent.rag.service import KnowledgeService
    from myagent.rag.store import VectorStore
    from tests.fake_embedder import FakeEmbedder

    loop_thread = threading.get_ident()
    seen: list[int] = []
    original = service_module.chunk_with_metadata

    def recording_chunk(*args, **kwargs):  # noqa: ANN002, ANN003, ANN202
        seen.append(threading.get_ident())
        return original(*args, **kwargs)

    monkeypatch.setattr(service_module, "chunk_with_metadata", recording_chunk)
    store = VectorStore(tmp_path / "k.db")
    try:
        knowledge = KnowledgeService(store, FakeEmbedder(32))
        await knowledge.ingest_text("保修期为十二个月。" * 50, kb="support", title="手册", principal=ADMIN)
        assert seen and all(ident != loop_thread for ident in seen), "分块必须在事件循环线程之外执行"
    finally:
        store.close()


# ───────────────────────── 低：CLI eval 落库并打印评测 ID ─────────────────────────


async def test_cli_eval_persists_and_prints_eval_id(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys):
    """低：CLI eval 原先走无库状态——EvalRunner 的 save_eval_results 分支静默跳过，报告里有
    eval_id 但 stdout 不打印，eval-compare 对它永远"评测 ID 不存在"。"""
    from myagent import cli
    from myagent.evals.runner import EvalRunner

    settings = make_settings(tmp_path)
    # 数据集放仓库自带 smoke（resolve_asset 按 CWD 找；测试里用绝对路径注入）
    state = cli._build_state(settings, with_db=True)  # noqa: SLF001
    try:
        from tests.fake_embedder import FakeEmbedder

        state.services.knowledge.embedder = FakeEmbedder()

        original_run = EvalRunner.run

        async def fast_run(self, dataset, **kwargs):  # noqa: ANN001, ANN202
            # 复用真实 runner 但只跑一个用例：不改动数据集文件的离线加速
            from myagent.evals.dataset import EvalDataset

            small = EvalDataset(cases=dataset.cases[:1], name=dataset.name)
            return await original_run(self, small, **kwargs)

        monkeypatch.setattr(EvalRunner, "run", fast_run)
        code = await cli.cmd_eval(
            argparse.Namespace(dataset=str(Path(__file__).resolve().parents[1] / "datasets" / "smoke.json"), judge=False, agent=None, tags=None, output=None),
            settings,
        )
    finally:
        engine = state.engine
        await state.services.aclose()
    assert code == 0
    out = capsys.readouterr().out
    eval_id = next((line.split(":", 1)[1].split("（")[0].strip() for line in out.splitlines() if line.startswith("评测 ID:")), None)
    assert eval_id, f"stdout 必须打印评测 ID：\n{out[-400:]}"

    # 落库可查：eval-compare 用同一 ID 两次不再"评测 ID 不存在"
    from myagent.db import DatabaseStore, init_db, make_engine, make_session_factory

    engine = make_engine(settings.database_url)
    await init_db(engine)
    store = DatabaseStore(make_session_factory(engine))
    rows = await store.get_eval_results(eval_id)
    listed = await store.list_eval_runs()
    await engine.dispose()
    assert rows and rows[0]["case_id"], "评测结果必须落库"
    assert any(row["eval_id"] == eval_id for row in listed), "GET /evals 列表必须可见"
    code2 = await cli.cmd_eval_compare(argparse.Namespace(current=eval_id, baseline=eval_id), settings)
    out2 = capsys.readouterr().out
    assert code2 == 0 and "评测 ID 不存在" not in out2, out2[-400:]


# ───────────────────────── 低：版本字符串漂移 ─────────────────────────


def test_user_agent_tracks_package_version():
    """低：HTTP 工具的 User-Agent 原硬编码 myagent/0.1（包已 0.4.0）——必须从包版本派生。"""
    from myagent import __version__
    from myagent.tools import builtin

    assert "myagent/0.1" not in (builtin.http_request.description or "")
    # 版本升级只改 __init__.py 一处：UA 与包版本同源

    source = Path(builtin.__file__).read_text(encoding="utf-8")
    assert 'f"myagent/{__version__}"' in source and 'User-Agent": "myagent/0.1"' not in source
    assert __version__ == "0.4.0"


async def test_health_reports_package_version(tmp_path: Path):
    """低：/health 返回包版本（控制台页脚的单一来源，页脚曾硬编码 v0.2.0）。"""
    from tests.test_api import _live_server
    from tests.test_api import make_settings as api_settings

    async with _live_server(api_settings(tmp_path)) as (http, _state):
        body = (await http.get("/health")).json()
    assert body["version"] == "0.4.0"


# ───────────────────────── 低：PG 列长度在输入层校验 ─────────────────────────


def test_column_lengths_match_input_validation():
    """低：模型列长度与输入约束一致（SQLite 不强制长度，超长输入只在 PG 上 500）。"""
    from myagent.config import ApiKeySpec
    from myagent.db.models import MessageRow, SessionRow

    assert SessionRow.__table__.c.subject.type.length == 128
    assert SessionRow.__table__.c.title.type.length == 200
    assert MessageRow.__table__.c.tool_call_id.type.length == 200
    with pytest.raises(ValueError, match="128"):
        ApiKeySpec(key="k" * 20, subject="s" * 129)
    assert ApiKeySpec(key="k" * 20, subject="s" * 128).subject == "s" * 128


async def test_long_title_is_422_not_silent(tmp_path: Path):
    """低：5000 字符标题原先被接受（SQLite 畅通），PG 上 INSERT 即 500——现在请求校验 422。"""
    from tests.test_api import EDITOR_KEY, _live_server
    from tests.test_api import make_settings as api_settings

    headers = {"X-API-Key": EDITOR_KEY}
    async with _live_server(api_settings(tmp_path)) as (http, _state):
        created = await http.post("/api/v1/sessions", json={"agent": "general", "title": "T" * 5000}, headers=headers)
        assert created.status_code == 422
        renamed = await http.patch(
            "/api/v1/sessions/x", json={"title": "T" * 5000}, headers=headers
        )
        assert renamed.status_code == 422
        ok = await http.post("/api/v1/sessions", json={"agent": "general", "title": "正常标题"}, headers=headers)
        assert ok.status_code == 200


def test_jwt_subject_over_128_is_rejected_at_auth(tmp_path: Path):
    """低：超长 sub 的 JWT 在 SQLite 上畅通、PG 上建会话即 500——认证期拒绝（401）。"""
    import jwt as pyjwt

    from myagent.config import Settings
    from myagent.errors import AuthenticationError
    from myagent.security.auth import Authenticator

    settings = Settings(_env_file=None, environment="test", auth={"jwt_secret": "round7-jwt-secret-0123456789-abcdef"})
    token = pyjwt.encode(
        {"sub": "x" * 200, "roles": ["editor"], "exp": 4102444800}, settings.auth.jwt_secret, algorithm=settings.auth.jwt_algorithm
    )
    with pytest.raises(AuthenticationError, match="128"):
        Authenticator(settings.auth).authenticate({"authorization": f"Bearer {token}"})  # 与 Starlette 同款小写键
    short = pyjwt.encode(
        {"sub": "user-ok", "roles": ["editor"], "exp": 4102444800}, settings.auth.jwt_secret, algorithm=settings.auth.jwt_algorithm
    )
    principal = Authenticator(settings.auth).authenticate({"authorization": f"Bearer {short}"})
    assert principal.subject == "user-ok"


# ───────────────────────── 低：启动收口补终态事件 ─────────────────────────


async def test_reconciled_orphan_run_gets_a_terminal_event(tmp_path: Path):
    """低：启动收口原先只改 status——被收口的 run 在 GET /runs/{id}/events 里永远没有
    run.failed 帧，按重放判断结束的消费方（SSE 断线重连、评测回放）会一直等。"""
    from myagent.core.runtime.runner import RunRecord
    from myagent.db import DatabaseStore, init_db, make_engine, make_session_factory

    settings = make_settings(tmp_path)
    settings.database_url = f"sqlite+aiosqlite:///{tmp_path / 'reconcile.db'}"
    engine = make_engine(settings.database_url)
    await init_db(engine)
    store = DatabaseStore(make_session_factory(engine))
    session = await store.create_session("alice", "general")
    from myagent.core.events import AgentEvent

    await store.create_run(RunRecord(id="run-orphan", session_id=session.id, agent="general"))
    started = AgentEvent(type="run.started", seq=1, run_id="run-orphan", agent="general", data={})
    await store.update_run(RunRecord(id="run-orphan", session_id=session.id, agent="general", events=[started]))
    assert await store.reconcile_orphan_runs() == 1
    stored = await store.get_run("run-orphan")
    assert stored is not None
    terminal = [event for event in stored.events if event.type == "run.failed"]
    assert len(terminal) == 1 and terminal[0].seq == 2, [(e.type, e.seq) for e in stored.events]
    assert "restart" in (terminal[0].data.get("error") or "")
    # 幂等：再跑一遍不再收口任何 run
    assert await store.reconcile_orphan_runs() == 0
    await engine.dispose()


# ───────────────────────── 低：评测逐用例 tool_calls 落库（历史报告工具列）─────────────────────────


async def test_eval_tool_calls_persist_and_replay(tmp_path: Path):
    """低：save_eval_results 原先不存工具清单——GET /evals/{id} 不返回 tool_calls，历史报告工具列恒空。"""
    from myagent.db import DatabaseStore, init_db, make_engine, make_session_factory

    settings = make_settings(tmp_path)
    settings.database_url = f"sqlite+aiosqlite:///{tmp_path / 'eval.db'}"
    engine = make_engine(settings.database_url)
    await init_db(engine)
    store = DatabaseStore(make_session_factory(engine))
    await store.save_eval_results(
        "eval_r7",
        "smoke",
        "general",
        [{"case_id": "c1", "passed": True, "scores": {}, "output": "ok", "latency_ms": 1.0, "cost_usd": 0.0, "tool_calls": ["get_order"]}],
    )
    rows = await store.get_eval_results("eval_r7")
    assert rows[0]["tool_calls"] == ["get_order"], rows[0]
    await engine.dispose()


# ───────────────────────── 低：死代码清理（防回潮守卫）─────────────────────────


def test_dead_symbols_stay_removed():
    """低：清单列出的零生产调用方符号不得回潮（连同各自的单测一起删除）。"""
    import myagent.errors as errors_module
    import myagent.observability as obs
    import myagent.security.auth as auth_module
    import myagent.security.redact as redact_module
    import myagent.utils as utils_module

    for name in ("GraphInterrupted", "WorkflowError", "PlanError", "EvalError", "MemoryStoreError"):
        assert not hasattr(errors_module, name), name
    for name in ("TraceRecorder", "Span"):
        assert not hasattr(obs, name) and not hasattr(obs.tracing, name), name
    assert not hasattr(obs, "NullMetrics") and not hasattr(obs.metrics, "NullMetrics")
    for name in ("safe_json_loads", "clamp"):
        assert not hasattr(utils_module, name), name
    assert not hasattr(redact_module, "looks_secret")
    assert not hasattr(auth_module.Authenticator, "issue_jwt")
    from myagent.db.repository import DatabaseStore
    from myagent.rag.service import KnowledgeService
    from myagent.rag.store import VectorStore

    assert not hasattr(DatabaseStore, "feedback_stats")
    assert not hasattr(KnowledgeService, "list_chunks")
    assert not hasattr(VectorStore, "rename_document")


# ───────────────────────── 在线验证补充：两个停车/审批竞态的真实缺陷 ─────────────────────────


async def _db_supervisor_runner(tmp_path: Path, script):
    """DatabaseStore 上的 supervisor 停车环境（真实 GLM 在线验证的离线复现基座）。"""
    from types import SimpleNamespace

    from myagent.core.agents.loops import LoopServices
    from myagent.core.agents.spec import AgentRegistry, AgentSpec
    from myagent.core.context_engineering import ContextBuilder
    from myagent.core.llm.fake import ScriptedLLM
    from myagent.core.runtime.runner import AgentRunner
    from myagent.core.tools.base import ToolRegistry
    from myagent.db import DatabaseStore, init_db, make_engine, make_session_factory
    from myagent.tools.business import reset_business_state
    from tests.test_agent_kernel import REACT_SPEC, get_order, process_refund

    reset_business_state()
    settings = make_settings(tmp_path)
    settings.ensure_dirs()
    engine = make_engine(settings.database_url)
    await init_db(engine)
    store = DatabaseStore(make_session_factory(engine))
    llm = ScriptedLLM(script, pricing=None)
    registry = ToolRegistry(approval_policy="dangerous")
    registry.register_all([get_order, process_refund])
    services = LoopServices(
        router=SimpleNamespace(llm=lambda *_a, **_k: llm, select=lambda *_a, **_k: SimpleNamespace(llm=llm, model="scripted", spec_name="default", tier="medium", reason="stub", estimated_cost=0.0)),
        registry=registry,
        context_builder=ContextBuilder(max_input_tokens=8_000, keep_last=12),
        memory=None,
        knowledge=None,
        settings=settings,
        container=SimpleNamespace(settings=settings, workspace_for=lambda sid: settings.sandbox_dir / sid),
    )
    supervisor = AgentSpec(name="sup", mode="supervisor", system_prompt="主管", subagents=[REACT_SPEC.name], max_steps=8)
    agents = AgentRegistry()
    agents.register(supervisor)
    agents.register(REACT_SPEC)
    runner = AgentRunner(services, agents, approval_policy="dangerous", max_seconds_per_run=60, store=store)
    return runner, store, engine, settings


def _db_status(db_url: str, run_id: str) -> str:
    import sqlite3

    path = db_url.split("///", 1)[1]
    conn = sqlite3.connect(path)
    row = conn.execute("select status from runs where id = ?", (run_id,)).fetchone()
    conn.close()
    return row[0] if row else None


def _db_events(db_url: str, run_id: str) -> list[tuple[int, str, dict]]:
    import sqlite3

    path = db_url.split("///", 1)[1]
    conn = sqlite3.connect(path)
    rows = conn.execute("select seq, type, data_json from run_events where run_id = ? order by seq", (run_id,)).fetchall()
    conn.close()
    return [(seq, typ, json.loads(data)) for seq, typ, data in rows]


async def _wait_db_status(db_url: str, run_id: str, status: str, timeout: float = 15.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        if _db_status(db_url, run_id) == status:
            return
        await asyncio.sleep(0.02)
    raise AssertionError(f"run 未在 {timeout}s 内进入 {status}（当前 {_db_status(db_url, run_id)}）")


_REFUND_ARGS = {"order_id": "ORD20240001", "amount": 1299.0, "confirmed_item": "无线降噪耳机"}
_PLAN = json.dumps({"agent": "cs", "instruction": "办理退款"}, ensure_ascii=False)


async def test_cancel_during_parking_window_still_writes_closure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """在线验证发现：客户端"见帧即取消"与停车分支的事件落库并发 → task.cancel() 走协作取消
    （"cancelled while parking" 分支）→ 绕过 _cancel_parked 的闭合消息——在线实测取消后追问，
    真实 GLM 并行重发 process_refund 并二次停车。修复后该分支同样补闭合消息。"""
    from myagent.tools import business  # 模块级演示订单状态：用 reset_business_state 清理
    runner, store, engine, settings = await _db_supervisor_runner(
        tmp_path,
        [
            turn(content=_PLAN),
            turn(tool_calls=[("process_refund", dict(_REFUND_ARGS))]),  # 子代理发起退款 → 停车
        ],
    )
    try:
        original_update_run = store.update_run

        async def slow_parking_update(record):  # noqa: ANN001, ANN202
            if record.status.value == "waiting_approval" and any(e.type == "approval.required" for e in record.events):
                await asyncio.sleep(0.4)  # 模拟事件落库在途——取消请求正好落进这个窗口
            return await original_update_run(record)

        monkeypatch.setattr(store, "update_run", slow_parking_update)
        session = await runner.create_session("alice", "sup")
        run = await runner.start_run(session.id, "帮我把订单 ORD20240001 办理退款。", principal=ADMIN, wait=False)
        await _wait_db_status(settings.database_url, run.id, "waiting_approval")
        assert await runner.request_cancel(run.id) is True
        await _wait_db_status(settings.database_url, run.id, "cancelled")

        events = _db_events(settings.database_url, run.id)
        assert events and events[-1][1] == "run.cancelled", events[-3:]
        # 闭合消息带退避重试：与被取消的 in-flight update_run 的写锁竞争可能延迟数秒
        import sqlite3

        path = settings.database_url.split("///", 1)[1]
        deadline = asyncio.get_running_loop().time() + 8.0
        notes = 0
        while asyncio.get_running_loop().time() < deadline:
            conn = sqlite3.connect(path)
            notes = conn.execute(
                "select count(*) from messages where session_id = ? and metadata_json like '%cancel_note%'", (session.id,)
            ).fetchone()[0]
            conn.close()
            if notes:
                break
            await asyncio.sleep(0.25)
        assert notes == 1, "取消说明必须最终落库（supervisor 路径无配对请求 → USER 位平台记录）"
    finally:
        business.reset_business_state()
        await engine.dispose()


async def test_approval_race_keeps_resumed_execution_events(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """在线验证发现：approve 与停车分支的事件落库并发时，decide_approval 的 get_run 读到截断
    事件表 → 恢复 emitter 的 seq 种子偏低 → 恢复期事件（含批准执行的 tool.call/tool.result）
    被 seq>stored_max 过滤器静默丢弃（在线实测：批准执行段在 run_events 里永久丢失）。
    修复：认领后重读事件；停车分支 stage→落库→flush。"""
    from myagent.tools import business

    runner, store, engine, settings = await _db_supervisor_runner(
        tmp_path,
        [
            turn(content=_PLAN),
            turn(tool_calls=[("process_refund", dict(_REFUND_ARGS))]),  # 停车
            turn("退款已完成。"),  # 恢复后的收尾回答
            turn('{"final": true}'),  # supervisor 决定收口
            turn("综合各专家结果：退款已办理。"),  # 整合回答
        ],
    )
    try:
        session = await runner.create_session("alice", "sup")
        run = await runner.start_run(session.id, "帮我把订单 ORD20240001 办理退款。", principal=ADMIN, wait=False)
        await _wait_db_status(settings.database_url, run.id, "waiting_approval")

        # 模拟竞态：decide_approval 的首次 get_run 读到截断事件表（少最后 2 条——
        # 即停车分支尚未提交的 tool.call 与 approval.required）
        original_get_run = store.get_run
        truncated = {"armed": True, "fired": False}

        async def truncating_get_run(run_id, *args, **kwargs):  # noqa: ANN001, ANN002, ANN003, ANN202
            record = await original_get_run(run_id, *args, **kwargs)
            if record is not None and truncated["armed"] and record.status.value == "waiting_approval" and len(record.events) >= 2:
                truncated["armed"] = False
                truncated["fired"] = True
                record.events = record.events[:-2]
            return record

        monkeypatch.setattr(store, "get_run", truncating_get_run)
        await runner.decide_approval(run.id, "approve")
        await _wait_db_status(settings.database_url, run.id, "completed")
        assert truncated["fired"], "竞态模拟必须生效"

        events = _db_events(settings.database_url, run.id)
        results = [e for e in events if e[1] == "tool.result" and e[2].get("tool") == "process_refund"]
        assert results and results[0][2].get("success") is True, "批准执行的 tool.result 必须落库（旧码上被撞号过滤）"
        approval_seq = next(seq for seq, typ, _d in events if typ == "approval.required")
        assert results[0][0] > approval_seq, "恢复执行的事件 seq 必须接在 approval.required 之后（不撞号）"
    finally:
        business.reset_business_state()
        await engine.dispose()
