"""Built-in tools.

Each tool is small, typed and fails loudly (raising), because the registry
turns exceptions into model-visible ``ToolResult`` failures. Security-relevant
tools (HTTP, files) confine what the model can reach:

* ``http_request`` blocks private/link-local/metadata addresses (SSRF) and
  re-checks every redirect hop;
* file tools are jailed to the per-session sandbox directory;
* the knowledge/memory tools forward the caller's permissions to the service.
"""

from __future__ import annotations

import ast
import asyncio
import ipaddress
import json
import math
import operator
import socket
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx2
from pydantic import BaseModel

from ..core.tools.base import RiskLevel, ToolAnnotations, ToolContext, ToolResult, tool
from ..utils import truncate_text

# ───────────────────────── calculator ─────────────────────────
_BINOPS = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
    ast.FloorDiv: operator.floordiv,
    ast.Mod: operator.mod,
}
_FUNCS: dict[str, Callable[..., Any]] = {
    "sqrt": math.sqrt,
    "abs": abs,
    "round": round,
    "min": min,
    "max": max,
    "log": math.log,
    "log10": math.log10,
    "log2": math.log2,
    "exp": math.exp,
    "sin": math.sin,
    "cos": math.cos,
    "tan": math.tan,
    "floor": math.floor,
    "ceil": math.ceil,
}
_CONSTS = {"pi": math.pi, "e": math.e}


def safe_eval(expression: str) -> float:
    """Evaluate an arithmetic expression with an AST whitelist (no ``eval``)."""
    tree = ast.parse(expression.replace("^", "**").replace("×", "*").replace("÷", "/"), mode="eval")

    def ev(node: ast.AST, depth: int = 0) -> Any:
        if depth > 50:
            raise ValueError("expression nesting too deep")
        if isinstance(node, ast.Expression):
            return ev(node.body, depth)
        if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)):
            return node.value
        if isinstance(node, ast.BinOp):
            if isinstance(node.op, ast.Pow):
                base, exponent = ev(node.left, depth + 1), ev(node.right, depth + 1)
                if abs(exponent) > 10_000 or abs(base) > 10_6:
                    raise ValueError("power operation too large")
                return base**exponent
            if type(node.op) in _BINOPS:
                return _BINOPS[type(node.op)](ev(node.left, depth + 1), ev(node.right, depth + 1))
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.UAdd, ast.USub)):
            value = ev(node.operand, depth + 1)
            return -value if isinstance(node.op, ast.USub) else value
        if isinstance(node, ast.Name) and node.id in _CONSTS:
            return _CONSTS[node.id]
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and not node.keywords and node.func.id in _FUNCS:
            return _FUNCS[node.func.id](*[ev(arg, depth + 1) for arg in node.args])
        raise ValueError(f"unsupported element in expression: {type(node).__name__}")

    return ev(tree)


@tool(risk_level=RiskLevel.SAFE, category="utility", annotations=ToolAnnotations(read_only_hint=True))
def calculator(expression: str) -> str:
    """Evaluate an arithmetic expression, e.g. '(1200*0.85+35)/4' or 'sqrt(144)'.
    Supports + - * / // % ^ and common math functions."""
    value = safe_eval(expression)
    return f"{expression} = {value:g}"


@tool(risk_level=RiskLevel.SAFE, category="utility", annotations=ToolAnnotations(read_only_hint=True))
def current_time(timezone: str = "Asia/Shanghai") -> str:
    """Get the current date and time in an IANA timezone (e.g. 'Asia/Shanghai', 'UTC', 'America/New_York')."""
    try:
        now = datetime.now(ZoneInfo(timezone))
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ValueError(f"unknown timezone '{timezone}'") from exc
    return now.strftime("%Y-%m-%d %H:%M:%S %A (%Z)") + f" | unix={int(now.timestamp())} | utc={datetime.now(UTC).isoformat()}"


# ───────────────────────── HTTP (SSRF-guarded) ─────────────────────────
def _is_private(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    # CGNAT 100.64.0.0/10（list.md 低-32）：Tailscale/运营商 NAT 等 overlay 内网，
    # is_private 不覆盖——解析到该段的 host 不应放行
    if isinstance(ip, ipaddress.IPv4Address) and ip in ipaddress.ip_network("100.64.0.0/10"):
        return True
    return ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast or ip.is_unspecified


def _resolve(host: str) -> list[str]:
    try:
        infos = socket.getaddrinfo(host, None)
    except socket.gaierror as exc:
        raise ValueError(f"cannot resolve host '{host}'") from exc
    return [info[4][0] for info in infos]


def check_host(host: str, allowed_hosts: list[str] | tuple[str, ...] = ()) -> None:
    """Reject hosts that resolve to private/reserved ranges unless explicitly allowed."""
    if any(host == rule or host.endswith(f".{rule}") for rule in allowed_hosts):
        return
    try:
        addresses = _resolve(host)
    except (socket.gaierror, OSError) as exc:
        raise ValueError(f"cannot resolve host '{host}'") from exc
    for address in addresses:
        ip = ipaddress.ip_address(address)
        if _is_private(ip):
            raise PermissionError(f"host '{host}' resolves to a non-public address ({ip}); blocked to prevent SSRF")


def _split_url(url: str) -> httpx2.URL:
    parsed = httpx2.URL(url)
    if parsed.scheme not in ("http", "https") or not parsed.host:
        raise ValueError("only http(s) URLs are allowed")
    return parsed


@tool(
    risk_level=RiskLevel.WRITE,
    category="web",
    timeout_s=25,
    annotations=ToolAnnotations(open_world_hint=True),
)
async def http_request(
    url: str,
    method: str = "GET",
    body: dict[str, Any] | str | None = None,
    headers: dict[str, str] | None = None,
    max_chars: int = 4000,
    ctx: ToolContext = None,  # type: ignore[assignment]
) -> ToolResult:
    """Call an HTTP API (GET/POST/PUT/PATCH/DELETE). Use it for REST endpoints, webhooks and public web pages."""
    settings = ctx.services.settings if ctx.services else None
    allowed = list(settings.tools.http_allowed_hosts) if settings else []
    timeout = settings.tools.http_timeout if settings else 20.0
    method = method.upper()
    if method not in ("GET", "POST", "PUT", "PATCH", "DELETE", "HEAD"):
        raise ValueError(f"unsupported method '{method}'")
    payload = body if isinstance(body, str | None) or body is None else json.dumps(body, ensure_ascii=False)
    request_headers = {"User-Agent": "myagent/0.1"}
    if headers:
        request_headers.update(headers)
    if payload is not None:
        request_headers.setdefault("Content-Type", "application/json")
    async with httpx2.AsyncClient(timeout=timeout, follow_redirects=False) as client:
        target = _split_url(url)
        for _hop in range(4):  # manual redirects so every hop is re-checked
            await asyncio.to_thread(check_host, target.host, allowed)
            response = await client.request(method, str(target), content=payload, headers=request_headers)
            # DNS rebinding 缓解（list.md 低-8）：check_host 与连接之间窗口很小但仍
            # 存在——校验实际对端 IP 归属，命中私网即中止
            peer = getattr(response, "peer_addr", None) or getattr(getattr(response, "extensions", None) or {}, "peer_addr", None)
            if peer is not None:
                import ipaddress as _ip

                peer_ip = _ip.ip_address(peer[0])
                if _is_private(peer_ip):
                    raise PermissionError(f"connected peer {peer_ip} is a non-public address; blocked (DNS rebinding guard)")
            if response.status_code in (301, 302, 303, 307, 308) and response.headers.get("location"):
                target = _split_url(str(target.join(response.headers["location"])))
                if response.status_code == 303 or (response.status_code in (301, 302) and method == "POST"):
                    method, payload = "GET", None
                continue
            break
        else:
            raise ValueError("too many redirects")
        text = response.text
    return ToolResult.ok(
        f"HTTP {response.status_code} {response.reason_phrase}\n{truncate_text(text, max_chars)}",
        data={"status": response.status_code, "content_type": response.headers.get("content-type")},
    )


# ───────────────────────── web search ─────────────────────────
class SearchHit(BaseModel):
    title: str
    url: str
    snippet: str
    source: str = "web"


class SearchBackend:
    """Interface for search providers (Tavily, SerpAPI, an internal engine...)."""

    name = "none"

    async def search(self, query: str, max_results: int = 5) -> list[SearchHit]:
        raise PermissionError("no web search backend is configured (set MYAGENT_TOOLS__TAVILY_API_KEY)")


class TavilySearchBackend(SearchBackend):
    name = "tavily"

    def __init__(self, api_key: str, timeout: float = 20.0) -> None:
        self.api_key = api_key
        self.timeout = timeout

    async def search(self, query: str, max_results: int = 5) -> list[SearchHit]:
        async with httpx2.AsyncClient(timeout=self.timeout) as client:
            response = await client.post(
                "https://api.tavily.com/search",
                json={"api_key": self.api_key, "query": query, "max_results": max_results, "include_answer": False},
            )
            response.raise_for_status()
            data = response.json()
        return [
            SearchHit(title=item.get("title", ""), url=item.get("url", ""), snippet=item.get("content", ""))
            for item in data.get("results", [])
        ]


class StaticSearchBackend(SearchBackend):
    """Offline/demo backend: keyword search over a fixed list of documents."""

    name = "static"

    def __init__(self, hits: list[dict[str, str]] | None = None, path: Path | None = None) -> None:
        raw = hits or []
        if path and path.exists():
            raw = json.loads(path.read_text(encoding="utf-8"))
        self.hits = [SearchHit.model_validate(item) for item in raw]

    async def search(self, query: str, max_results: int = 5) -> list[SearchHit]:
        terms = [term for term in query.lower().split() if len(term) > 1]

        def score(hit: SearchHit) -> int:
            text = f"{hit.title} {hit.snippet}".lower()
            return sum(text.count(term) for term in terms)

        ranked = sorted(self.hits, key=score, reverse=True)
        return [hit for hit in ranked if score(hit) > 0][:max_results]


def format_hits(hits: list[SearchHit]) -> str:
    if not hits:
        return "No results found."
    return "\n\n".join(f"[{i}] {hit.title}\n{hit.url}\n{hit.snippet}" for i, hit in enumerate(hits, 1))


def web_search_tool(backend: SearchBackend | None) -> Any:
    @tool(
        risk_level=RiskLevel.READ,
        category="web",
        timeout_s=30,
        annotations=ToolAnnotations(read_only_hint=True, open_world_hint=True),
    )
    async def web_search(query: str, max_results: int = 5) -> ToolResult:
        """Search the web for up-to-date information. Returns titles, URLs and snippets."""
        if backend is None:
            return ToolResult.failed("web search is not available: no search backend is configured")
        hits = await backend.search(query, max(1, min(max_results, 10)))
        return ToolResult.ok(format_hits(hits), data=[hit.model_dump() for hit in hits])

    return web_search


# ───────────────────────── files (sandbox-jailed) ─────────────────────────
def resolve_in_sandbox(root: Path, path: str) -> Path:
    """Resolve ``path`` under ``root`` and refuse anything escaping it."""
    root = root.resolve()
    candidate = (root / path).resolve() if not Path(path).is_absolute() else Path(path).resolve()
    if candidate != root and root not in candidate.parents:
        raise PermissionError(f"path '{path}' escapes the sandbox directory")
    return candidate


def sandbox_root(ctx: ToolContext) -> Path:
    services = ctx.services
    if services is None or not hasattr(services, "workspace_for"):
        raise PermissionError("no sandbox is configured")
    return Path(services.workspace_for(ctx.session_id or "default"))


@tool(risk_level=RiskLevel.READ, category="files", annotations=ToolAnnotations(read_only_hint=True))
def read_file(path: str, ctx: ToolContext = None) -> str:  # type: ignore[assignment]
    """Read a UTF-8 text file from the sandbox workspace (max 200KB)."""
    target = resolve_in_sandbox(sandbox_root(ctx), path)
    if not target.is_file():
        raise FileNotFoundError(f"'{path}' does not exist")
    if target.stat().st_size > 200_000:
        raise ValueError(f"'{path}' is larger than 200KB; read it in chunks or summarise it with python_execute")
    return truncate_text(target.read_text(encoding="utf-8", errors="replace"), 60_000)


@tool(risk_level=RiskLevel.WRITE, category="files", annotations=ToolAnnotations(idempotent_hint=True))
def write_file(path: str, content: str, ctx: ToolContext = None) -> str:  # type: ignore[assignment]
    """Create or overwrite a UTF-8 text file (markdown, csv, json, html...) in the sandbox workspace."""
    if len(content.encode("utf-8")) > 2_000_000:
        raise ValueError("file content exceeds 2MB")
    target = resolve_in_sandbox(sandbox_root(ctx), path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    return f"wrote {len(content)} chars to {path}"


@tool(risk_level=RiskLevel.READ, category="files", annotations=ToolAnnotations(read_only_hint=True))
def list_dir(path: str = ".", ctx: ToolContext = None) -> str:  # type: ignore[assignment]
    """List files and folders in the sandbox workspace."""
    target = resolve_in_sandbox(sandbox_root(ctx), path)
    if not target.is_dir():
        raise NotADirectoryError(f"'{path}' is not a directory")
    entries = sorted(target.iterdir(), key=lambda p: (p.is_file(), p.name))
    if not entries:
        return "(empty)"
    return "\n".join(f"{'d' if entry.is_dir() else '-'} {entry.name}" for entry in entries[:500])


# ───────────────────────── knowledge base & memory ─────────────────────────
def _service(ctx: ToolContext, name: str) -> Any:
    service = getattr(ctx.services, name, None) if ctx.services else None
    if service is None:
        raise PermissionError(f"the {name.replace('_', ' ')} service is not available in this deployment")
    return service


@tool(
    risk_level=RiskLevel.READ,
    category="knowledge",
    permissions=("kb:read",),
    annotations=ToolAnnotations(read_only_hint=True),
)
async def knowledge_search(query: str, k: int = 5, ctx: ToolContext = None) -> ToolResult:  # type: ignore[assignment]
    """Search the knowledge base (policies, manuals, FAQs). Cite sources as [n] in your answer."""
    knowledge = _service(ctx, "knowledge")
    results = await knowledge.search(query, principal=ctx.principal, top_k=max(1, min(k, 10)))
    if not results:
        return ToolResult.ok("No relevant documents found in the knowledge base.", data={"results": []})
    ctx.scratchpad.setdefault("citations", {})
    lines = []
    for index, hit in enumerate(results, 1):
        body = getattr(hit, "text", None) or getattr(hit, "content", "")
        citation = {
            "index": index,
            "document_id": hit.document_id,
            "title": hit.title,
            "source": hit.source,
            "page": hit.page,
            "chunk_id": hit.chunk_id,
            "score": round(hit.score, 4),
            "snippet": body[:200],
        }
        ctx.scratchpad["citations"][str(index)] = citation
        lines.append(f"[{index}] ({hit.title}{f' p.{hit.page}' if hit.page else ''})\n{body}")
    return ToolResult.ok(
        "\n\n".join(lines),
        data={"results": [hit.to_dict() for hit in results]},
        metadata={"citations": list(ctx.scratchpad["citations"].values())},
    )


@tool(
    risk_level=RiskLevel.READ, category="memory", permissions=("memory:read",), annotations=ToolAnnotations(read_only_hint=True)
)
async def memory_recall(query: str, k: int = 5, ctx: ToolContext = None) -> ToolResult:  # type: ignore[assignment]
    """Recall long-term facts about the current user (preferences, history, earlier decisions)."""
    memory = _service(ctx, "memory")
    items = await memory.recall(ctx.subject, query, k=max(1, min(k, 10)))
    if not items:
        return ToolResult.ok("No memories found.", data=[])
    return ToolResult.ok(
        "\n".join(f"- {item.text}" for item in items),
        data=[item.to_dict() for item in items],
    )


@tool(
    risk_level=RiskLevel.WRITE,
    category="memory",
    permissions=("memory:write",),
    annotations=ToolAnnotations(idempotent_hint=True),
)
async def memory_save(text: str, kind: str = "fact", importance: float = 0.6, ctx: ToolContext = None) -> ToolResult:  # type: ignore[assignment]
    """Save a durable fact about the user for future conversations. Use for preferences and stable facts only."""
    if len(text) > 1000:
        raise ValueError("memory text must be under 1000 chars")
    memory = _service(ctx, "memory")
    item = await memory.remember(ctx.subject, text, kind=kind, importance=max(0.0, min(importance, 1.0)))
    return ToolResult.ok(f"remembered: {item.text}", data=item.to_dict())
