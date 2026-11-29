"""MCP integration: bridging remote servers (stdio + Streamable HTTP) and serving our own tools.

HTTP tests start a real uvicorn server (the Streamable HTTP transport needs its
lifespan to run); stdio tests cover cross-task usage and transparent reconnect.
"""

from __future__ import annotations

import asyncio
import contextlib
import importlib.util
import sys
from pathlib import Path
from typing import Any

import pytest

from myagent.config import MCPServerConfig
from myagent.core.tools.base import ToolContext, ToolRegistry, tool
from myagent.core.tools.mcp_client import (
    MCPManager,
    MCPServerConnection,
    content_to_text,
    risk_from_annotations,
)
from myagent.core.tools.mcp_server import mcp_http_app
from myagent.errors import ApprovalRequired
from myagent.security.permissions import Principal
from myagent.tools import builtin

ROOT = Path(__file__).resolve().parents[1]
SERVER_SCRIPT = str(ROOT / "examples" / "mcp" / "enterprise_tools_server.py")
ADMIN = ToolContext(principal=Principal.admin())
STEP_TIMEOUT = 30


def _demo_server_app() -> Any:
    """Import the example server module and return its Streamable HTTP app."""
    spec = importlib.util.spec_from_file_location("enterprise_tools_server", SERVER_SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.http_app()


@contextlib.asynccontextmanager
async def _running_uvicorn(app: Any) -> Any:
    """Serve ``app`` on a random local port; yields the base URL."""
    import uvicorn

    config = uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning", lifespan="on")
    server = uvicorn.Server(config)
    task = asyncio.create_task(server.serve())
    for _ in range(200):
        if server.started:
            break
        await asyncio.sleep(0.05)
    assert server.started, "uvicorn did not start"
    port = server.servers[0].sockets[0].getsockname()[1]
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        await asyncio.wait_for(task, 15)


async def _exercise_bridge(connection: MCPServerConnection) -> None:
    tools = await connection.connect()
    by_name = {tool.name: tool for tool in tools}
    assert set(by_name) == {"get_weather", "get_quote", "reset_quote_cache"}
    assert by_name["get_weather"].risk_level.value == "read"  # readOnlyHint → read
    assert by_name["reset_quote_cache"].risk_level.value == "dangerous"  # destructiveHint → dangerous
    assert by_name["get_quote"].source == f"mcp:{connection.name}"
    assert by_name["get_weather"].parameters["properties"]["city"]["type"] == "string"

    registry = ToolRegistry()
    registry.register_all(tools)
    hit = await registry.invoke("get_weather", {"city": "北京"}, ADMIN)
    assert hit.success and "北京" in hit.output and "°C" in hit.output
    miss = await registry.invoke("get_quote", {"ticker": "NOPE"}, ADMIN)
    # remote is_error → failed ToolResult (mcp 2.x servers may hide the detail)
    assert miss.success is False and miss.error
    with pytest.raises(ApprovalRequired):
        await registry.invoke("reset_quote_cache", {"confirm": True}, ADMIN)
    assert connection.status == "connected"


async def test_stdio_transport():
    connection = MCPServerConnection(MCPServerConfig(name="ent", transport="stdio", command=sys.executable, args=[SERVER_SCRIPT]))
    try:
        async with asyncio.timeout(90):
            await _exercise_bridge(connection)
            # Call from a *different* task than the one that connected, then reconnect after a drop.
            registry = ToolRegistry()
            registry.register_all(list(connection.tools.values()))
            weather = await registry.invoke("get_weather", {"city": "上海"}, ADMIN)
            assert weather.success
            await connection.disconnect()
            assert connection.status == "disconnected"
            quote = await registry.invoke("get_quote", {"ticker": "AAPL"}, ADMIN)  # transparent reconnect
            assert quote.success and "189.40" in quote.output
    finally:
        await connection.disconnect()


async def test_http_streamable_transport():
    app = _demo_server_app()
    async with _running_uvicorn(app) as base_url:
        config = MCPServerConfig(name="ent-http", transport="http", url=f"{base_url}/mcp")
        connection = MCPServerConnection(config)
        try:
            async with asyncio.timeout(90):
                await _exercise_bridge(connection)
                assert connection.server_info.get("name") == "enterprise-tools"
        finally:
            await connection.disconnect()


async def test_platform_registry_is_an_mcp_server():
    """Other agents can drive our tools over MCP: list → call → approval-gated call."""
    registry = ToolRegistry(approval_policy="dangerous")
    registry.register_all([builtin.calculator, builtin.current_time])

    @tool(name="refund", risk_level="dangerous")
    def refund(order_id: str) -> str:
        return f"refunded {order_id}"

    registry.register(refund)
    app = mcp_http_app(registry, principal=Principal.from_roles("mcp", ["editor"]))
    async with _running_uvicorn(app) as base_url:
        connection = MCPServerConnection(
            MCPServerConfig(name="platform", transport="http", url=f"{base_url}/mcp", required_permission=None)
        )
        try:
            tools = await connection.connect()
            assert sorted(t.name for t in tools) == ["calculator", "current_time", "refund"]
            assert next(t for t in tools if t.name == "refund").risk_level.value == "dangerous"
            session = connection._session
            result = await asyncio.wait_for(session.call_tool("calculator", {"expression": "6*7"}), STEP_TIMEOUT)
            assert content_to_text(result)[0].endswith("= 42")
            # A dangerous tool without an approved call id is refused with an error result.
            denied = await asyncio.wait_for(session.call_tool("refund", {"order_id": "A1"}), STEP_TIMEOUT)
            assert denied.is_error is True
            broken = await asyncio.wait_for(session.call_tool("calculator", {"expression": "__import__('os')"}), STEP_TIMEOUT)
            assert broken.is_error is True
        finally:
            await connection.disconnect()


async def test_manager_survives_unreachable_server():
    registry = ToolRegistry()
    registry.register(builtin.calculator)
    manager = MCPManager(registry)
    manager.configure(
        [
            MCPServerConfig(name="broken", transport="stdio", command=str(ROOT / "does-not-exist"), args=[]),
            MCPServerConfig(name="disabled", transport="stdio", command="python", args=[], enabled=False),
            MCPServerConfig(name="ent", transport="stdio", command=sys.executable, args=[SERVER_SCRIPT]),
        ]
    )
    try:
        counts = await manager.connect_all()
        assert counts == {"broken": 0, "ent": 3}
        assert manager.connections["broken"].status == "error" and "does-not-exist" in (manager.connections["broken"].error or "")
        assert "disabled" not in counts
        # Name clash with a built-in is resolved with a server prefix.
        manager2 = MCPManager(registry)
        clash = MCPServerConnection(
            MCPServerConfig(name="clash", transport="stdio", command=sys.executable, args=[SERVER_SCRIPT])
        )
        manager2.connections["clash"] = clash
        remote = await clash.connect()
        renamed = list(remote)
        renamed[0].name = "calculator"
        assert manager2._register(renamed) == 3
        assert "clash__calculator" in registry.names() and registry.get("calculator") is builtin.calculator
    finally:
        await manager.disconnect_all()
        with contextlib.suppress(Exception):
            await clash.disconnect()  # manager2 的 stdio 子进程同样要回收（审计测试卫生）


def test_annotation_mapping_and_content_flattening():
    from types import SimpleNamespace

    from myagent.core.tools.base import RiskLevel

    # 未知/无有效 hint 的远端工具默认 DANGEROUS（list.md 中-23）：默认审批策略
    # 只拦 dangerous 级，给 WRITE 等于无注解远端工具免审批执行
    assert risk_from_annotations(None) is RiskLevel.DANGEROUS
    assert risk_from_annotations(SimpleNamespace(read_only_hint=False, destructive_hint=False)) is RiskLevel.DANGEROUS
    assert risk_from_annotations(SimpleNamespace(read_only_hint=True, destructive_hint=False)) is RiskLevel.READ
    assert risk_from_annotations(SimpleNamespace(read_only_hint=False, destructive_hint=True)) is RiskLevel.DANGEROUS
    block = SimpleNamespace(type="text", text="hello")
    image = SimpleNamespace(type="image", data="...")
    text, structured = content_to_text(SimpleNamespace(content=[block, image], structured_content={"a": 1}))
    assert text == "hello\n[image content omitted]" and structured == {"a": 1}
    assert content_to_text(SimpleNamespace(content=[], structured_content=None))[0] == "(empty result)"
