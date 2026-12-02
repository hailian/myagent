"""MCP client bridge: tools of remote MCP servers become local :class:`BaseTool`s.

Both standard transports are supported — ``stdio`` (local subprocess) and
``http`` (Streamable HTTP). The bridge keeps one long-lived session per server,
reconnects transparently on the next call after a drop, and maps MCP tool
annotations onto the platform's risk levels so remote tools pass through the
same permission and approval gates as built-in ones.
"""

from __future__ import annotations

import asyncio
import logging
import time
from contextlib import AsyncExitStack, asynccontextmanager
from typing import Any

from ...config import MCPServerConfig
from ...utils import json_dumps, truncate_text
from .base import BaseTool, RiskLevel, ToolAnnotations, ToolRegistry, ToolResult

logger = logging.getLogger(__name__)

_CONTENT_LIMIT = 60_000


def risk_from_annotations(annotations: Any) -> RiskLevel:
    """Conservative mapping of MCP annotations to our risk levels.

    未知注解默认 DANGEROUS（全库核对一 中-23）：远端服务器对工具的副作用语义我们
    无法验证，而默认审批策略只拦 dangerous 级——给 WRITE 等于"无注解的远端
    工具免审批执行"。显式声明 read_only_hint 的工具才降级到 READ。
    """
    if annotations is None:
        return RiskLevel.DANGEROUS  # unknown remote tool: assume it mutates something
    if getattr(annotations, "destructive_hint", None) is True:
        return RiskLevel.DANGEROUS
    if getattr(annotations, "read_only_hint", None) is True:
        return RiskLevel.READ
    return RiskLevel.DANGEROUS  # 注解存在但两处 hint 都不成立：同样按最坏情况处理


def content_to_text(result: Any) -> tuple[str, Any]:
    """Flatten MCP result content blocks into (text, structured)."""
    parts: list[str] = []
    for block in getattr(result, "content", None) or []:
        kind = getattr(block, "type", "")
        if kind == "text" or hasattr(block, "text"):
            parts.append(str(getattr(block, "text", "") or ""))
        elif kind in ("image", "audio"):
            parts.append(f"[{kind} content omitted]")
        else:
            resource = getattr(block, "resource", None)
            if resource is not None and getattr(resource, "text", None) is not None:
                parts.append(str(resource.text))
            else:
                parts.append(block.model_dump_json(exclude_none=True) if hasattr(block, "model_dump_json") else str(block))
    structured = getattr(result, "structured_content", None)
    text = "\n".join(part for part in parts if part)
    if not text:
        text = json_dumps(structured) if structured else "(empty result)"
    return truncate_text(text, _CONTENT_LIMIT), structured


class MCPTool(BaseTool):
    """A tool served by a remote MCP server."""

    def __init__(self, connection: MCPServerConnection, definition: Any, *, name: str) -> None:
        self.connection = connection
        self.remote_name = definition.name
        self.name = name
        self.description = (definition.description or definition.title or definition.name).strip()
        self.parameters = dict(definition.input_schema or {"type": "object", "properties": {}})
        self.timeout_s = connection.config.timeout
        raw = definition.annotations
        self.annotations = ToolAnnotations.model_validate(raw.model_dump(exclude_none=True)) if raw is not None else None
        self.risk_level = risk_from_annotations(definition.annotations)
        permission = connection.config.required_permission
        self.required_permissions = (permission,) if permission else ()
        self.category = "mcp"
        self.source = f"mcp:{connection.name}"

    async def execute(self, **kwargs: Any) -> ToolResult:
        return await self.connection.call(self.remote_name, kwargs)


class MCPServerConnection:
    """Lifecycle of one MCP server session (connect / call / reconnect / close)."""

    def __init__(self, config: MCPServerConfig, *, http_client: Any | None = None) -> None:
        self.config = config
        self.name = config.name
        self._http_client = http_client  # optional injected transport (tests / custom proxies)
        self.status = "disconnected"  # disconnected | connecting | connected | error
        self.error: str | None = None
        self.tools: dict[str, MCPTool] = {}
        self.server_info: dict[str, Any] = {}
        self.last_connected_at: float | None = None
        self._session: Any = None
        self._host: asyncio.Task | None = None
        self._stop: asyncio.Event | None = None
        self._lock = asyncio.Lock()

    # ───────────────────────── session handling ─────────────────────────
    # anyio cancel scopes must be exited by the task that entered them, while a
    # long-lived MCP session is entered at startup, used by many request tasks
    # and closed at shutdown. A dedicated host task therefore *owns* the
    # session context; everyone else only borrows ``self._session``.
    @asynccontextmanager
    async def _open_session(self, stack: AsyncExitStack):
        from mcp import ClientSession

        if self.config.transport == "stdio":
            from mcp import StdioServerParameters, stdio_client
            from mcp.client.stdio import get_default_environment

            # Start from MCP's sanitized default environment, then layer the
            # configured variables on top (never the full parent environment).
            server = StdioServerParameters(
                command=self.config.command or "",
                args=list(self.config.args),
                env={**get_default_environment(), **self.config.env},
                cwd=self.config.cwd,
            )
            read, write = await stack.enter_async_context(stdio_client(server))
        else:
            import httpx2
            from mcp.client.streamable_http import create_mcp_http_client, streamable_http_client

            client = self._http_client or await stack.enter_async_context(
                create_mcp_http_client(headers=dict(self.config.headers) or None, timeout=httpx2.Timeout(self.config.timeout))
            )
            read, write = await stack.enter_async_context(streamable_http_client(self.config.url or "", http_client=client))
        yield await stack.enter_async_context(ClientSession(read, write))

    async def _run_session(self, ready: asyncio.Future, stop: asyncio.Event) -> None:
        try:
            async with AsyncExitStack() as stack:
                session = await stack.enter_async_context(self._open_session(stack))
                await session.initialize()
                self._session = session
                info = getattr(session, "server_info", None)
                self.server_info = info.model_dump(exclude_none=True) if info is not None and hasattr(info, "model_dump") else {}
                ready.set_result(None)
                await stop.wait()
        except Exception as exc:  # noqa: BLE001 - reported through the future or logged
            if not ready.done():
                ready.set_exception(exc)
            else:
                logger.warning("MCP session '%s' ended: %s", self.name, exc)
        finally:
            self._session = None

    async def _shutdown_host(self, timeout: float = 10.0) -> None:
        host, self._host = self._host, None
        if self._stop is not None:
            self._stop.set()
        if host is None:
            self.status = "disconnected"
            return
        try:
            async with asyncio.timeout(timeout):
                await host
        except (TimeoutError, Exception):  # noqa: BLE001 - a stuck host gets cancelled
            host.cancel()
            await asyncio.gather(host, return_exceptions=True)
        self.status = "disconnected"

    async def connect(self) -> list[MCPTool]:
        """Establish the session and refresh the tool list (idempotent)."""
        async with self._lock:
            if self._session is not None:
                return list(self.tools.values())
            self.status, self.error = "connecting", None
            ready: asyncio.Future = asyncio.get_running_loop().create_future()
            self._stop = asyncio.Event()
            self._host = asyncio.create_task(self._run_session(ready, self._stop), name=f"mcp-session:{self.name}")
            try:
                async with asyncio.timeout(min(self.config.timeout, 30.0)):
                    await ready
                listing = await self._session.list_tools()
            except BaseException as exc:
                await self._shutdown_host()
                self.status, self.error = "error", f"{exc.__class__.__name__}: {exc}"
                logger.warning("MCP server '%s' failed to connect: %s", self.name, self.error)
                raise
            self.tools = {
                tool.name: tool for tool in (MCPTool(self, definition, name=definition.name) for definition in listing.tools)
            }
            self.status, self.last_connected_at = "connected", time.time()
            return list(self.tools.values())

    async def _drop(self) -> None:
        await self._shutdown_host()

    async def disconnect(self) -> None:
        async with self._lock:
            await self._shutdown_host()

    async def refresh(self) -> list[MCPTool]:
        async with self._lock:
            await self._shutdown_host()
        return await self.connect()

    # ───────────────────────── calls ─────────────────────────
    async def call(self, name: str, arguments: dict[str, Any]) -> ToolResult:
        if self._session is None:
            await self.connect()  # transparent reconnect after a drop
        try:
            result = await asyncio.wait_for(
                self._session.call_tool(name, arguments or {}, read_timeout_seconds=self.config.timeout),
                self.config.timeout + 5,
            )
        except TimeoutError:
            return ToolResult.failed(f"MCP tool '{name}' timed out after {self.config.timeout}s")
        except Exception as exc:  # noqa: BLE001 - the session is probably gone; reconnect next time
            await self._drop()
            logger.warning("MCP call '%s' on '%s' failed: %s", name, self.name, exc)
            return ToolResult.failed(f"MCP tool '{name}' failed: {exc.__class__.__name__}: {exc}")
        text, structured = content_to_text(result)
        is_error = bool(getattr(result, "is_error", False))
        return ToolResult(output=text, data=structured, error=text[:500] if is_error else None, success=not is_error)

    def describe(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "transport": self.config.transport,
            "status": self.status,
            "error": self.error,
            "server_info": self.server_info,
            "last_connected_at": self.last_connected_at,
            "tools": [
                {
                    "name": tool.name,
                    "description": tool.description,
                    "risk_level": tool.risk_level.value,
                    "source": tool.source,
                }
                for tool in self.tools.values()
            ],
        }


class MCPManager:
    """Owns all configured MCP connections and registers their tools."""

    def __init__(self, registry: ToolRegistry) -> None:
        self.registry = registry
        self.connections: dict[str, MCPServerConnection] = {}

    def configure(self, configs: list[MCPServerConfig]) -> None:
        for config in configs:
            self.connections.setdefault(config.name, MCPServerConnection(config))

    async def connect_all(self) -> dict[str, int]:
        """Connect every enabled server and register its tools.

        A failing server is logged and skipped: an optional integration must not
        stop the platform from booting.
        """
        registered: dict[str, int] = {}
        for name, connection in list(self.connections.items()):
            if not connection.config.enabled:
                continue
            try:
                tools = await connection.connect()
            except Exception:  # noqa: BLE001 - already logged by the connection
                registered[name] = 0
                continue
            registered[name] = self._register(tools)
        return registered

    def _register(self, tools: list[MCPTool]) -> int:
        count = 0
        for tool in tools:
            name = tool.name
            if name in self.registry.names() and self.registry.get(name) is not tool:
                name = f"{tool.connection.name}__{tool.name}"
            if name in self.registry.names() and self.registry.get(name) is not tool:
                logger.warning("skipping MCP tool '%s' (name clash on '%s')", tool.remote_name, name)
                continue
            tool.name = name
            self.registry.register(tool, replace=True)
            count += 1
        return count

    async def disconnect_all(self) -> None:
        for connection in self.connections.values():
            await connection.disconnect()

    async def reload(self, name: str) -> list[MCPTool]:
        connection = self.connections[name]
        # 先重连成功、再摘旧工具（全库核对六 低项）：原先先 unregister 全部工具再
        # refresh——远端暂时不可达时异常直接落 500，且该服务器的工具在重连成功前
        # 全部消失（schema 不可见、run 里的引用失效）。
        old_names = [tool.name for tool in connection.tools.values()]
        tools = await connection.refresh()  # 失败时 registry 未动，异常由路由映射
        for stale in old_names:
            self.registry.unregister(stale)
        self._register(tools)
        return tools

    def describe(self) -> list[dict[str, Any]]:
        return [connection.describe() for connection in self.connections.values()]


__all__ = ["MCPManager", "MCPServerConnection", "MCPTool", "content_to_text", "risk_from_annotations"]
