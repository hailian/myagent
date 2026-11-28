"""Reference MCP server used by the examples and the integration tests.

It models an "enterprise internal system" published over MCP: a weather service
and a read-only stock quote tool. Run it directly (stdio) or mount
``http_app()`` for Streamable HTTP.

    python examples/mcp/enterprise_tools_server.py        # stdio
    python examples/mcp/enterprise_tools_server.py --http  # http://127.0.0.1:8765/mcp
"""

from __future__ import annotations

import argparse
import asyncio
import random
from datetime import UTC, datetime

from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations

mcp = MCPServer("enterprise-tools", instructions="Demo MCP server: weather + market quotes.")

_WEATHER = {
    "北京": ("晴", 24), "上海": ("多云", 22), "深圳": ("雷阵雨", 29), "广州": ("阴", 27), "杭州": ("晴", 23),
}
_QUOTES = {"AAPL": 189.4, "MSFT": 415.2, "NVDA": 118.8, "0700.HK": 352.0, "600519.SH": 1655.0}


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
def get_weather(city: str) -> str:
    """Get the current weather for a city."""
    condition, temperature = _WEATHER.get(city, ("未知", random.randint(10, 30)))
    return f"{city}: {condition}, {temperature}°C, humidity {random.randint(40, 80)}%"


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
def get_quote(ticker: str) -> str:
    """Get the latest price for a stock ticker such as 'AAPL' or '0700.HK'."""
    price = _QUOTES.get(ticker.upper())
    if price is None:
        raise ValueError(f"unknown ticker '{ticker}'")
    return f"{ticker.upper()} last price {price:.2f} at {datetime.now(UTC).isoformat()}"


@mcp.tool(annotations=ToolAnnotations(destructiveHint=True, idempotentHint=True))
def reset_quote_cache(confirm: bool) -> str:
    """Clear the quote cache (destructive; demonstrates approval-gated remote tools)."""
    if not confirm:
        raise ValueError("set confirm=true to actually reset the cache")
    return "quote cache cleared"


def http_app():
    return mcp.streamable_http_app()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--http", action="store_true", help="serve Streamable HTTP instead of stdio")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()
    if args.http:
        asyncio.run(mcp.run_streamable_http_async(host=args.host, port=args.port))
    else:
        mcp.run("stdio")


if __name__ == "__main__":
    main()
