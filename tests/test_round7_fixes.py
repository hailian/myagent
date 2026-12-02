"""第七轮全库核对回归测试（条目编号对应 list.md「第七轮」，2026-12-02）。

每条对应第七轮清单一个编号；复现口径与该轮审查脚本一致（/tmp/audit7/exp*.py），全部离线。
"""

from __future__ import annotations

import logging
from pathlib import Path

import pytest

from myagent.config import Settings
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
