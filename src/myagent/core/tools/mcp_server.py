"""Expose the platform's tool registry as an MCP *server*.

Two mounts are provided so other agents/IDEs can drive this platform:

* stdio — ``myagent mcp serve`` (standard for local tools);
* Streamable HTTP — mount ``mcp_http_app(registry)`` under a path.

Calls arrive without a model-facing loop, so they run with a service
:class:`Principal` chosen by the operator and go through the very same
permission and approval checks as model-initiated calls.
"""

from __future__ import annotations

from typing import Any

from ...security.permissions import Principal
from ..types import ToolCall
from .base import ToolContext, ToolRegistry


def build_mcp_server(registry: ToolRegistry, *, name: str = "myagent", principal: Principal | None = None) -> Any:
    """Create a low-level ``mcp.server.lowlevel.Server`` over ``registry``."""
    import mcp.types as mt
    from mcp.server.lowlevel import Server

    service_principal = principal or Principal.from_roles("mcp-service", ["viewer"])
    ctx = ToolContext(principal=service_principal, user_id=service_principal.subject)

    async def list_tools(_context: Any, _params: Any = None) -> Any:
        tools = [
            mt.Tool(
                name=tool.name,
                description=tool.description,
                input_schema=tool.parameters,
                annotations=mt.ToolAnnotations(
                    readOnlyHint=tool.annotations.read_only_hint
                    if tool.annotations
                    else tool.risk_level.value in ("safe", "read"),
                    destructiveHint=tool.annotations.destructive_hint
                    if tool.annotations
                    else tool.risk_level.value == "dangerous",
                    openWorldHint=tool.annotations.open_world_hint if tool.annotations else None,
                ),
            )
            for tool in registry.visible(service_principal)
        ]
        return mt.ListToolsResult(tools=tools)

    async def call_tool(_context: Any, params: Any) -> Any:
        from ...errors import ApprovalRequired

        try:
            result = await registry.invoke(
                ToolCall(name=params.name, arguments=dict(params.arguments or {})), ctx=ctx, strict=False
            )
        except ApprovalRequired as exc:
            # Model-facing MCP callers have no approval loop here: surface it as an
            # error result instead of a protocol error.
            return mt.CallToolResult(
                content=[mt.TextContent(type="text", text=f"approval required: {exc}")],
                is_error=True,
            )
        content = [mt.TextContent(type="text", text=result.output)]
        if result.data is not None:
            content.append(mt.TextContent(type="text", text=f"data: {result.data}"))
        return mt.CallToolResult(content=content, is_error=not result.success)

    server = Server(
        name,
        instructions="Tools exposed by the myagent platform.",
        on_list_tools=list_tools,
        on_call_tool=call_tool,
    )
    return server


async def serve_stdio(registry: ToolRegistry, *, name: str = "myagent", principal: Principal | None = None) -> None:
    """Run the registry as an MCP server over stdio (blocks until EOF)."""
    import mcp

    server = build_mcp_server(registry, name=name, principal=principal)
    async with mcp.stdio_server() as (read, write):
        await server.run(read, write, server.create_initialization_options())


def mcp_http_app(registry: ToolRegistry, *, name: str = "myagent", principal: Principal | None = None) -> Any:
    """ASGI sub-application speaking Streamable HTTP (mount it under a path)."""
    server = build_mcp_server(registry, name=name, principal=principal)
    return server.streamable_http_app()


__all__ = ["build_mcp_server", "mcp_http_app", "serve_stdio"]
