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
import errno
import ipaddress
import json
import math
import operator
import os
import re
import socket
import stat
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpcore2
import httpx2
from pydantic import BaseModel

from .. import __version__
from ..core.provenance import EvidencePool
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
                if abs(exponent) > 10_000 or abs(base) > 10**6:  # 10_6 是笔误（=106），常规输入全被误拒（全库核对四 杂项）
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
    # CGNAT 100.64.0.0/10（全库核对二 低-32）：Tailscale/运营商 NAT 等 overlay 内网，
    # is_private 不覆盖——解析到该段的 host 不应放行
    if isinstance(ip, ipaddress.IPv4Address) and ip in ipaddress.ip_network("100.64.0.0/10"):
        return True
    return ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast or ip.is_unspecified


def _peer_addr_of(response: Any) -> str | None:
    """传输层对端地址（全库核对二 中-8）：httpx2/httpcore 不暴露 response.peer_addr
    （原修复读的属性不存在，复检是死代码）；真实对端在 network_stream 的
    server_addr（= socket.getpeername）。取不到（如 ASGI 测试传输）返回 None，
    复检跳过（连接前的解析校验仍生效）。"""
    extensions = getattr(response, "extensions", None) or {}
    stream = extensions.get("network_stream")
    if stream is None:
        return None
    getter = getattr(stream, "get_extra_info", None) or getattr(stream, "get_extra", None)
    if not callable(getter):
        return None
    try:
        addr = getter("server_addr")
    except Exception:  # noqa: BLE001 - 传输层差异（本地/代理传输）不中断请求
        return None
    if not addr:
        return None
    return str(addr[0]) if isinstance(addr, tuple | list) else str(addr)


class _PinnedDNSBackend:
    """把已校验的解析结果钉进 TCP 连接（全库核对二 中-8）。

    connect 不再二次解析——check_host 校验与连接之间的 DNS rebinding TOCTOU
    窗口就此关闭；TLS 的 SNI/证书校验仍用域名（backend 只替换 TCP 目标 IP）。
    httpx2/httpcore2 的传输层取不到实际对端（server_addr 在常用组合下返回
    None），连接后复检在多数环境拿不到数据，钉住解析才是可靠防线。"""

    def __init__(self, ip: str) -> None:
        from httpcore2._backends.anyio import AnyIOBackend

        self._ip = ip
        self._backend = AnyIOBackend()

    async def connect_tcp(
        self, host: str, port: int, timeout: float | None = None, local_address: str | None = None, socket_options: Any = None
    ) -> Any:
        # 只替换 TCP 目标为已校验 IP——host 参数（SNI/证书校验语义）由上层保留
        return await self._backend.connect_tcp(
            self._ip, port, timeout=timeout, local_address=local_address, socket_options=socket_options
        )

    def __getattr__(self, name: str):  # noqa: ANN204 - 其余接口透传默认 backend
        return getattr(self._backend, name)


class _PinnedTransport(httpx2.AsyncHTTPTransport):
    """内部 pool 换成钉住解析 IP 的 backend（全库核对二 中-8）；请求转换逻辑不动。"""

    def __init__(self, ip: str) -> None:
        super().__init__()
        self._pool = httpcore2.AsyncConnectionPool(network_backend=_PinnedDNSBackend(ip))


def _resolve(host: str) -> list[str]:
    try:
        infos = socket.getaddrinfo(host, None)
    except socket.gaierror as exc:
        raise ValueError(f"cannot resolve host '{host}'") from exc
    return [info[4][0] for info in infos]


def _resolve_or_raise(host: str) -> list[str]:
    try:
        return _resolve(host)
    except (socket.gaierror, OSError) as exc:
        raise ValueError(f"cannot resolve host '{host}'") from exc


def _check_addresses(host: str, addresses: list[str]) -> None:
    for address in addresses:
        ip = ipaddress.ip_address(address)
        if _is_private(ip):
            raise PermissionError(f"host '{host}' resolves to a non-public address ({ip}); blocked to prevent SSRF")


def _resolve_pinned(host: str, allowed_hosts: tuple[str, ...]) -> str | None:
    """解析一次：私网校验与连接钉住落在**同一份**解析结果上（全库核对四 高-1）。

    原实现 check_host 校验解析#1 后又独立解析#2 并直接钉住其首址——TTL-0 DNS
    rebinding 可在两次解析之间切换应答，钉进 TCP 连接的地址从未过私网检查。
    现在同一份解析先校验全部地址、再把首址钉进 connect，「校验过的解析直接钉进
    连接」的承诺真正成立。允许清单内的内部 API 返回 None 走系统解析（管理员
    显式信任，可能有私有 DNS 语义）；不可解析交给 httpx2 自然失败。
    """
    if any(host == rule or host.endswith(f".{rule}") for rule in allowed_hosts):
        return None
    addresses = _resolve_or_raise(host)
    _check_addresses(host, addresses)
    return addresses[0] if addresses else None


def _split_url(url: str) -> httpx2.URL:
    parsed = httpx2.URL(url)
    if parsed.scheme not in ("http", "https") or not parsed.host:
        raise ValueError("only http(s) URLs are allowed")
    return parsed


# 响应体读取的硬字节上限（全库核对三 中-12）：response.text 无上限地读完整个
# body 才截断——模型诱导访问大文件（合法公网 URL）即服务端 OOM 面。有效上限
# 取 max_chars×4（CJK UTF-8 约 3 字节/字符，留余量）与该硬上限的较小值。
_MAX_RESPONSE_BYTES = 5_000_000

# 跨源重定向剥离的敏感头模式（全库核对六 中-11，见 http_request 内注释）。
_SENSITIVE_HEADER = re.compile(
    r"authorization|cookie|proxy-|token|secret|credential|api[-_]?key|auth|signature|session",
    re.IGNORECASE,
)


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
    request_headers = {"User-Agent": f"myagent/{__version__}"}  # 包版本单一来源（第七轮 低项：原硬编码 myagent/0.1）
    if headers:
        request_headers.update(headers)
    if payload is not None:
        request_headers.setdefault("Content-Type", "application/json")
    target = _split_url(url)
    byte_cap = min(_MAX_RESPONSE_BYTES, max(40_000, max_chars * 4))
    status_code: int | None = None
    reason_phrase = ""
    content_type = ""
    text = ""
    truncated = False
    # 每跳独立 client：钉住解析的 backend 只对该跳的目标有效
    current_origin = f"{target.scheme}://{target.netloc}"
    for _hop in range(4):  # manual redirects so every hop is re-checked
        pinned_ip = await asyncio.to_thread(_resolve_pinned, target.host, tuple(allowed))
        async with (
            httpx2.AsyncClient(
                timeout=timeout,
                follow_redirects=False,
                **({"transport": _PinnedTransport(pinned_ip)} if pinned_ip else {}),
            ) as client,
            client.stream(method, str(target), content=payload, headers=request_headers) as response,
        ):
            # DNS rebinding 纵深防御：传输层能取到实际对端时仍复核（部分平台/代理
            # 传输返回 None 则跳过——钉住解析已覆盖主路径）。
            peer = _peer_addr_of(response)
            if peer is not None and target.host not in allowed:
                try:
                    peer_ip = ipaddress.ip_address(str(peer))
                except ValueError:
                    peer_ip = None
                if peer_ip is not None and _is_private(peer_ip):
                    raise PermissionError(
                        f"connected peer {peer_ip} is a non-public address; blocked (DNS rebinding guard)"
                    )
            if response.status_code in (301, 302, 303, 307, 308) and response.headers.get("location"):
                target = _split_url(str(target.join(response.headers["location"])))
                # 跨源跳转剥离敏感头（全库核对五 中-4 + 六 中-11）：模型/用户配置的
                # 凭据类头不转发给另一源——固定三元组漏掉了最常见的 API 认证头
                # （X-Api-Key、X-Auth-Token 实测原样转发给跳转目标），改为按名称
                # 模式剥离，凭据语义的头宁枉勿纵；普通自定义头（X-Request-Id 等）
                # 不受影响。同源跳转（同 scheme+host+port）保留。
                next_origin = f"{target.scheme}://{target.netloc}"
                if next_origin != current_origin:
                    request_headers = {k: v for k, v in request_headers.items() if not _SENSITIVE_HEADER.search(k)}
                    current_origin = next_origin
                if response.status_code == 303 or (response.status_code in (301, 302) and method == "POST"):
                    method, payload = "GET", None
                continue
            status_code = response.status_code
            reason_phrase = response.reason_phrase
            content_type = response.headers.get("content-type") or ""
            encoding = getattr(response, "encoding", None) or "utf-8"
            pieces: list[bytes] = []
            received = 0
            async for piece in response.aiter_bytes():
                pieces.append(piece)
                received += len(piece)
                if received >= byte_cap:
                    break
            text = b"".join(pieces).decode(encoding, errors="replace")
            truncated = received >= byte_cap
        break
    else:
        raise ValueError("too many redirects")
    if truncated:
        text += f"\n…[响应超过 {byte_cap} 字节已截断]"

    return ToolResult.ok(
        f"HTTP {status_code} {reason_phrase}\n{truncate_text(text, max_chars)}",
        data={"status": status_code, "content_type": content_type},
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


def web_search_tool(backend: SearchBackend | None) -> Any:
    @tool(
        risk_level=RiskLevel.READ,
        category="web",
        timeout_s=30,
        annotations=ToolAnnotations(read_only_hint=True, open_world_hint=True),
    )
    async def web_search(query: str, max_results: int = 5, ctx: ToolContext = None) -> ToolResult:  # type: ignore[assignment]
        """Search the web for up-to-date information. Returns titles, URLs and snippets."""
        if backend is None:
            return ToolResult.failed("web search is not available: no search backend is configured")
        hits = await backend.search(query, max(1, min(max_results, 10)))
        # 登记进证据台账（kind=web）：编号与 KB 来源共用一个序列，引用随结果回传
        pool = getattr(ctx, "evidence", None) or EvidencePool()
        sources = pool.register(hits, kind="web", tool="web_search")
        rendered = "\n\n".join(f"[{s.index}] {s.title}\n{s.source}\n{s.snippet}" for s in sources)
        # 携带本次调用返回的来源快照；run 级全量引用由 runner 从台账收集
        return ToolResult.ok(rendered, data=[hit.model_dump() for hit in hits], citations=[pool.citation(s) for s in sources])

    return web_search


# ───────────────────────── files (sandbox-jailed) ─────────────────────────
def resolve_in_sandbox(root: Path, path: str) -> Path:
    """Resolve ``path`` under ``root`` and refuse anything escaping it."""
    root = root.resolve()
    candidate = (root / path).resolve() if not Path(path).is_absolute() else Path(path).resolve()
    if candidate != root and root not in candidate.parents:
        raise PermissionError(f"path '{path}' escapes the sandbox directory")
    return candidate


def _fd_real_path(fd: int) -> str | None:
    """fd 实际打开对象的真实路径（Linux ``/proc/self/fd``）；无 /proc 的平台返回 None。"""
    try:
        return os.readlink(f"/proc/self/fd/{fd}")
    except (OSError, ValueError, AttributeError):
        return None


def _open_verified(target: Path, root: Path, *, flags: int) -> int:
    """open 后按 fd 的真实路径复核包含性（全库核对六 中-17）。

    ``resolve_in_sandbox`` 的检查与 ``open()`` 之间存在 TOCTOU：工作区对沙箱是
    rw bind 挂载，python_execute 的代码可以在两步之间把路径分量换成指向宿主的
    符号链接（实测 4000 次并发换链读到 20 次 /etc/hostname）。fd 一旦打开，
    ``/proc/self/fd/N`` 指向的就是**实际打开的对象**——打开后再复核即可闭合
    竞态（open 之后路径再被换链也只影响名字，不影响已打开的 inode）。
    无 ``/proc`` 的平台（macOS 等）：复核跳过，resolve 阶段的检查仍生效——
    质量复查修正：初版在此平台会因 realpath 取不到而把**所有**文件访问判成越界。
    ``O_NOFOLLOW``（质量复查）：末段分量是符号链接时直接 ELOOP，写路径不会先在
    链接目标处创建出空文件再被拒绝。
    """
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    root_real = os.path.realpath(root)
    try:
        fd = os.open(target, flags | nofollow)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise PermissionError(f"path '{target}' escapes the sandbox directory") from exc
        raise
    try:
        real = _fd_real_path(fd)
        if real is None:
            return fd  # 非 Linux：无法复核（resolve 阶段检查已过）
        if real != root_real and not Path(real).is_relative_to(root_real):
            raise PermissionError(f"path '{target}' escapes the sandbox directory")
        return fd
    except BaseException:
        os.close(fd)
        raise


def sandbox_root(ctx: ToolContext) -> Path:
    services = ctx.services
    if services is None or not hasattr(services, "workspace_for"):
        raise PermissionError("no sandbox is configured")
    # 直调（POST /tools/{name}/invoke）不带 session_id——原实现全部落共享
    # "default" 目录：viewer 持 tool:invoke:read 可读其他用户直调写入的文件
    # （认证内跨用户读写，全库核对四 低-33）。无会话时按属主隔离。
    default_scope = f"subject-{ctx.principal.subject}" if ctx.principal is not None else "default"
    return Path(services.workspace_for(ctx.session_id or default_scope))


@tool(risk_level=RiskLevel.READ, category="files", annotations=ToolAnnotations(read_only_hint=True))
def read_file(path: str, ctx: ToolContext = None) -> str:  # type: ignore[assignment]
    """Read a UTF-8 text file from the sandbox workspace (max 200KB)."""
    root = sandbox_root(ctx)
    target = resolve_in_sandbox(root, path)
    fd = _open_verified(target, root, flags=os.O_RDONLY)
    try:
        st = os.fstat(fd)
        if stat.S_ISDIR(st.st_mode):
            raise FileNotFoundError(f"'{path}' does not exist")
        if st.st_size > 200_000:
            raise ValueError(f"'{path}' is larger than 200KB; read it in chunks or summarise it with python_execute")
        handle = os.fdopen(fd, "r", encoding="utf-8", errors="replace")
    except BaseException:
        os.close(fd)
        raise
    fd = -1  # 所有权已移交文件对象：之后的关闭由 with 负责，不再二次 close（fd 号可能已被复用）
    with handle:
        return truncate_text(handle.read(), 60_000)


@tool(risk_level=RiskLevel.WRITE, category="files", annotations=ToolAnnotations(idempotent_hint=True))
def write_file(path: str, content: str, ctx: ToolContext = None) -> str:  # type: ignore[assignment]
    """Create or overwrite a UTF-8 text file (markdown, csv, json, html...) in the sandbox workspace."""
    if len(content.encode("utf-8")) > 2_000_000:
        raise ValueError("file content exceeds 2MB")
    root = sandbox_root(ctx)
    target = resolve_in_sandbox(root, path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd = _open_verified(target, root, flags=os.O_WRONLY | os.O_CREAT | os.O_TRUNC)
    try:
        handle = os.fdopen(fd, "w", encoding="utf-8")
    except BaseException:
        os.close(fd)
        raise
    fd = -1  # 所有权移交文件对象
    with handle:
        handle.write(content)
    return f"wrote {len(content)} chars to {path}"


@tool(risk_level=RiskLevel.READ, category="files", annotations=ToolAnnotations(read_only_hint=True))
def list_dir(path: str = ".", ctx: ToolContext = None) -> str:  # type: ignore[assignment]
    """List files and folders in the sandbox workspace."""
    root = sandbox_root(ctx)
    target = resolve_in_sandbox(root, path)
    fd = _open_verified(target, root, flags=os.O_RDONLY | os.O_DIRECTORY)
    try:
        # 经 dir_fd 取每个条目的类型（相对已打开的目录 fd 解析，不受期间换链影响）；
        # 断链的符号链接既非目录也非普通文件——与原 Path.is_dir()/is_file() 口径一致
        entries: list[tuple[str, bool, bool]] = []  # (name, is_file, is_dir)
        for name in os.listdir(fd):
            try:
                mode = os.stat(name, dir_fd=fd).st_mode
            except OSError:
                entries.append((name, False, False))
                continue
            entries.append((name, stat.S_ISREG(mode), stat.S_ISDIR(mode)))
        # 先排序再截断（质量复查）：与原实现一致——目录优先、各自按名，再取前 500
        entries.sort(key=lambda entry: (entry[1], entry[0]))
        if not entries:
            return "(empty)"
        return "\n".join(f"{'d' if is_dir else '-'} {name}" for name, is_file, is_dir in entries[:500])
    finally:
        os.close(fd)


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
async def knowledge_search(query: str, k: int = 5, kb: str | None = None, ctx: ToolContext = None) -> ToolResult:  # type: ignore[assignment]
    """Search the knowledge base (policies, manuals, FAQs). Cite sources as [n] in your answer.

    ``kb`` 可选：进一步收窄到某个知识库（不在本代理绑定的知识库集合内会被拒绝）；
    不传则在允许范围内检索。租户由登录身份决定，无法通过本工具指定。
    """
    knowledge = _service(ctx, "knowledge")
    results = await knowledge.search(
        query,
        principal=ctx.principal,
        top_k=max(1, min(k, 10)),
        kb=kb,
        kbs=list(getattr(ctx, "kbs", ()) or ()),
    )
    if not results:
        return ToolResult.ok("No relevant documents found in the knowledge base.", data={"results": []})
    # 先登记进 run 级证据台账再渲染：编号与自动召回块 / web_search 共用一个序列
    # （原先每次调用都从 [1] 起，同一 run 里多套 [1] 让正文标记无法判定指谁）
    pool = getattr(ctx, "evidence", None) or EvidencePool()
    sources = pool.register(results, kind="kb", tool="knowledge_search")
    ctx.scratchpad.setdefault("citations", {})
    lines = []
    for source in sources:
        page = f" p.{source.page}" if source.page else ""
        ctx.scratchpad["citations"][str(source.index)] = pool.citation(source)
        lines.append(f"[{source.index}] ({source.title}{page})\n{source.text}")
    return ToolResult.ok(
        "\n\n".join(lines),
        data={"results": [hit.to_dict() for hit in results]},
        # 注意：ok() 的 **kwargs 直接进 metadata——传 citations=（平铺）而非
        # metadata={...}（会嵌套成 metadata["metadata"]，旧实现正是因此对不上消费方）。
        # 携带本次调用返回的来源快照；run 级全量引用由 runner 从台账收集
        citations=[pool.citation(s) for s in sources],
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
