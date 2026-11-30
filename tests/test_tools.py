"""Tool layer: registry gates (permissions, approval, failures), built-in tools, sandbox, SQL."""

from __future__ import annotations

import socket
import sqlite3
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from myagent.config import Settings
from myagent.core.tools.base import RiskLevel, ToolContext, ToolRegistry, tool
from myagent.core.types import ToolCall
from myagent.errors import ApprovalRequired, ToolNotFoundError, ToolPermissionDeniedError
from myagent.security.permissions import Principal
from myagent.tools import builtin, sandbox, sql


class _Services:
    """Minimal stand-in for the runtime container used by tools."""

    def __init__(self, settings: Settings, workspace: Path | None = None, **attrs: Any) -> None:
        self.settings = settings
        self._workspace = workspace or (settings.sandbox_dir / "sess")
        for key, value in attrs.items():
            setattr(self, key, value)

    def workspace_for(self, session_id: str) -> Path:
        path = self._workspace / session_id
        path.mkdir(parents=True, exist_ok=True)
        return path


def _ctx(settings: Settings, principal: Principal | None = None, services: Any = None, **kwargs: Any) -> ToolContext:
    return ToolContext(principal=principal or Principal.admin(), services=services or _Services(settings), **kwargs)


# ───────────────────────── registry ─────────────────────────
async def test_registry_register_and_openai_schema(settings):
    registry = ToolRegistry()

    @tool(description="Add two numbers", risk_level=RiskLevel.SAFE)
    def add(a: int, b: int) -> int:
        """Longer documentation that is not the description."""
        return a + b

    registry.register(add)
    schema = registry.to_openai(Principal.from_roles("u", ["viewer"]))[0]["function"]
    assert schema["name"] == "add" and schema["description"] == "Add two numbers"
    assert schema["parameters"]["properties"]["a"]["type"] == "integer"
    assert schema["parameters"]["required"] == ["a", "b"]
    with pytest.raises(ValueError, match="already registered"):
        registry.register(add)
    assert (await registry.invoke("add", {"a": 2, "b": 3}, _ctx(settings))).output == "5"


async def test_visibility_and_permissions_follow_roles(settings):
    registry = ToolRegistry()
    registry.register_all([builtin.calculator, builtin.write_file, sandbox.python_execute])
    viewer = Principal.from_roles("alice", ["viewer"])
    editor = Principal.from_roles("bob", ["editor"])
    assert [t.name for t in registry.visible(viewer)] == ["calculator"]
    assert [t.name for t in registry.visible(editor)] == ["calculator", "python_execute", "write_file"]
    # Even if a viewer's model asks for a write tool by name, it is refused…
    result = await registry.invoke("write_file", {"path": "x.txt", "content": "hi"}, _ctx(settings, viewer))
    assert result.success is False and "permission denied" in result.output
    # …and a strict (API) invocation raises.
    with pytest.raises(ToolPermissionDeniedError):
        await registry.invoke("write_file", {"path": "x.txt", "content": "hi"}, _ctx(settings, viewer), strict=True)


async def test_dangerous_tools_wait_for_human_approval(settings):
    registry = ToolRegistry(approval_policy="dangerous")

    @tool(risk_level=RiskLevel.DANGEROUS, name="process_refund")
    def process_refund(order_id: str, amount: float) -> str:
        return f"refunded {amount} for {order_id}"

    registry.register(process_refund)
    executed: list[str] = []
    # The agent loop replays the *same* ToolCall (same id) after approval.
    pending = ToolCall(id="call-1", name="process_refund", arguments={"order_id": "ORD-1", "amount": 99.5})

    async def run(ctx: ToolContext) -> Any:
        result = await registry.invoke(pending, ctx=ctx)
        executed.append(result.output)
        return result

    with pytest.raises(ApprovalRequired) as info:
        await run(_ctx(settings))
    assert info.value.tool_call is pending and executed == []
    # The same call id, once approved, runs.
    result = await run(_ctx(settings, approved={"call-1"}))
    assert result.success and "refunded 99.5" in result.output and executed == ["refunded 99.5 for ORD-1"]
    # A different policy needs no approval for write tools.
    assert ToolRegistry(approval_policy="never").requires_approval(registry.get("process_refund")) is False


async def test_model_visible_failures_and_strict_errors(settings):
    registry = ToolRegistry()
    registry.register(builtin.calculator)

    @tool(timeout_s=0.2)
    def slow() -> str:
        time.sleep(1.0)
        return "done"

    @tool
    def boom() -> str:
        raise RuntimeError("database is down")

    registry.register_all([slow, boom])
    ctx = _ctx(settings)
    unknown = await registry.invoke("nope", {}, ctx)
    assert unknown.success is False and "unknown tool 'nope'" in unknown.output and "calculator" in unknown.output
    bad_args = await registry.invoke("calculator", {"expression": 42}, ctx)
    assert bad_args.success is False and "invalid arguments" in bad_args.output
    failed = await registry.invoke("boom", {}, ctx)
    assert failed.success is False and "RuntimeError: database is down" in failed.output
    timed_out = await registry.invoke("slow", {}, ctx)
    assert timed_out.success is False and "timed out" in timed_out.output
    with pytest.raises(ToolNotFoundError):
        await registry.invoke("nope", {}, ctx, strict=True)


async def test_audit_listener_gets_one_redacted_record_per_call(settings):
    records: list[dict[str, Any]] = []
    registry = ToolRegistry(listener=records.append)

    @tool
    def login(username: str, password: str) -> str:
        return "ok"

    registry.register(login)
    await registry.invoke("login", {"username": "bob", "password": "s3cret!"}, _ctx(settings, run_id="r1"))
    await registry.invoke("login", {"username": "bob"}, _ctx(settings))  # invalid → also audited
    assert len(records) == 2
    first, second = records
    assert first["status"] == "ok" and first["tool"] == "login" and first["run_id"] == "r1"
    assert first["arguments"] == {"username": "bob", "password": "***"} and "s3cret" not in str(records)
    assert second["status"] == "error" and "latency_ms" in second


# ───────────────────────── built-in tools ─────────────────────────
async def test_calculator_and_injection_blocked(settings):
    ctx = _ctx(settings)
    assert (await builtin.calculator.run({"expression": "(1200*0.85+35)/4 + sqrt(144)"}, ctx)).output.endswith("= 275.75")
    assert "1024" in (await builtin.calculator.run({"expression": "2^10"}, ctx)).output
    for hostile in ("__import__('os').system('id')", "open('/etc/passwd').read()", "a + b", "[x for x in (1)]", "2**100000"):
        result = await builtin.calculator.run({"expression": hostile}, ctx)
        assert result.success is False, hostile


async def test_current_time(settings):
    result = await builtin.current_time.run({"timezone": "UTC"}, _ctx(settings))
    assert result.success and "UTC" in result.output
    assert (await builtin.current_time.run({"timezone": "Mars/Olympus"}, _ctx(settings))).success is False


async def test_file_tools_are_jailed_to_the_workspace(settings):
    ctx = _ctx(settings, session_id="s1")
    workspace = ctx.services.workspace_for("s1")
    (await builtin.write_file.run({"path": "reports/q3.md", "content": "# Q3"}, ctx))
    assert (workspace / "reports/q3.md").read_text() == "# Q3"
    assert "reports" in (await builtin.list_dir.run({}, ctx)).output
    assert (await builtin.read_file.run({"path": "reports/q3.md"}, ctx)).output == "# Q3"
    other = _ctx(settings, session_id="s2")
    assert (await builtin.read_file.run({"path": "reports/q3.md"}, other)).success is False  # session isolation
    for escape in ("../s2/x", "/etc/passwd", "reports/../../s1/../../other"):
        result = await builtin.write_file.run({"path": escape, "content": "x"}, ctx)
        assert result.success is False and "escapes the sandbox" in result.output


async def test_http_guard_blocks_private_networks(settings, monkeypatch):
    def fake_resolve(host: str) -> list[str]:
        addresses = {
            "localhost": ["127.0.0.1", "::1"],
            "internal": ["10.0.0.5"],
            "meta": ["169.254.169.254"],
            "example.com": ["93.184.216.34"],
        }
        if host not in addresses:
            raise socket.gaierror(8, "Name or service not known")
        return addresses[host]

    monkeypatch.setattr(builtin, "_resolve", fake_resolve)
    for host in ("localhost", "internal", "meta"):
        with pytest.raises(PermissionError, match="SSRF"):
            builtin.check_host(host)
    builtin.check_host("example.com")  # public address is fine
    builtin.check_host("internal", ["internal"])  # explicitly allowed internal service
    with pytest.raises(ValueError, match="cannot resolve"):
        builtin.check_host("missing-host")


async def test_http_tool_round_trip(settings):
    """The tool itself (redirect handling, size caps) against a public-looking server."""
    import httpx2 as httpx  # 与 builtin 同款 HTTP 栈（API 兼容，monkeypatch 目标一致）

    calls: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        return httpx.Response(200, json={"ok": True, "path": request.url.path})

    transport = httpx.MockTransport(handler)
    original = httpx.AsyncClient
    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(
            httpx,
            "AsyncClient",
            # 注入的 fake transport 始终覆盖——http 工具在可解析场景会传钉住解析的
            # transport（全库核对二 中-8），round-trip 测试只关心请求/响应转换
            lambda **kw: original(transport=transport, **{k: v for k, v in kw.items() if k != "transport"}),
        )
    # 解析钉住路径（高-1 后校验+钉住同源）返回公网地址；MockTransport 覆盖真实连接
    monkeypatch.setattr(builtin, "_resolve", lambda host: ["93.184.216.34"])
    try:
        ctx = _ctx(settings)
        result = await builtin.http_request.run(
            {"url": "https://api.example.com/v1/orders", "method": "POST", "body": {"id": 7}}, ctx
        )
    finally:
        monkeypatch.undo()
    assert result.success and "HTTP 200" in result.output and '"ok":true' in result.output
    assert result.data == {"status": 200, "content_type": "application/json"} and calls == ["https://api.example.com/v1/orders"]


async def test_web_search_backends(settings):
    backend = builtin.StaticSearchBackend(
        [
            {"title": "Q3 revenue up", "url": "https://a.example/q3", "snippet": "quarterly revenue grew 12%"},
            {"title": "Unrelated", "url": "https://b.example/x", "snippet": "sports results"},
        ]
    )
    search = builtin.web_search_tool(backend)
    result = await search.run({"query": "quarterly revenue"}, _ctx(settings))
    assert result.success and "Q3 revenue up" in result.output and "Unrelated" not in result.output
    assert (await builtin.web_search_tool(None).run({"query": "x"}, _ctx(settings))).success is False


async def test_knowledge_and_memory_tools_forward_principal(settings):
    seen: dict[str, Any] = {}

    class Knowledge:
        async def search(self, query, principal=None, top_k=5):
            seen["principal"] = principal
            return [
                SimpleNamespace(
                    document_id="d1",
                    title="退款政策",
                    source="policy.pdf",
                    page=3,
                    chunk_id="c1",
                    score=0.91,
                    content="7 天内可无理由退款",
                    to_dict=lambda: {"id": "c1"},
                )
            ]

    class Memory:
        async def recall(self, subject, query, k=5):
            seen["subject"] = subject
            return [SimpleNamespace(text="偏好邮件回复", to_dict=lambda: {"text": "偏好邮件回复"})]

        async def remember(self, subject, text, kind="fact", importance=0.6):
            seen["saved"] = (subject, text, kind, importance)
            return SimpleNamespace(text=text, to_dict=lambda: {"text": text})

    principal = Principal.from_roles("alice", ["viewer"])
    ctx = _ctx(settings, principal, _Services(settings, knowledge=Knowledge(), memory=Memory()))
    found = await builtin.knowledge_search.run({"query": "怎么退款"}, ctx)
    assert found.success and "[1] (退款政策 p.3)" in found.output and "7 天内可无理由退款" in found.output
    assert ctx.scratchpad["citations"]["1"]["document_id"] == "d1" and seen["principal"] is principal
    recalled = await builtin.memory_recall.run({"query": "回复方式"}, ctx)
    assert "偏好邮件回复" in recalled.output and seen["subject"] == "alice"
    saved = await builtin.memory_save.run({"text": "喜欢简洁", "kind": "preference"}, ctx)
    assert saved.success and seen["saved"] == ("alice", "喜欢简洁", "preference", 0.6)
    # Without a backing service the tools fail with a clear message instead of crashing.
    missing = await builtin.knowledge_search.run({"query": "x"}, _ctx(settings))
    assert missing.success is False and "not available" in missing.output


# ───────────────────────── python sandbox ─────────────────────────
async def test_python_sandbox_output_files_and_limits(settings):
    ctx = _ctx(settings, session_id="py")
    code = "import pandas as pd\nprint('rows', len(pd.DataFrame({'a': [1, 2, 3]})))\nopen('out.csv', 'w').write('a\\n1\\n')\n"
    result = await sandbox.python_execute.run({"code": code}, ctx)
    assert result.success and "rows 3" in result.output
    assert [a.name for a in result.artifacts] == ["out.csv"]
    failing = await sandbox.python_execute.run({"code": "raise SystemExit('bye')"}, ctx)
    assert failing.success is False and "exited with code" in failing.output
    # CPU-bound: killed by RLIMIT_CPU; I/O-bound: killed by the wall clock.
    runaway = sandbox.run_python("while True: pass", ctx.services.workspace_for("py"), timeout=2)
    assert runaway["timed_out"] is True and runaway["cpu_limited"] is True
    sleeper = sandbox.run_python("import time\nwhile True: time.sleep(0.1)", ctx.services.workspace_for("py"), timeout=2)
    assert sleeper["timed_out"] is True and sleeper["cpu_limited"] is False
    hostile = await sandbox.python_execute.run({"code": "import os\nprint(os.environ.get('MYAGENT_LLM__API_KEY', 'none'))"}, ctx)
    assert "none" in hostile.output  # the child does not inherit the parent's secrets


# ───────────────────────── sandbox stragglers (审计 P1-3) ─────────────────────────
_MARKER = "sbx-straggler-probe"


def _marker_pids() -> list[int]:
    hits = []
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            raw = (entry / "cmdline").read_bytes().decode("utf-8", "replace")
        except OSError:
            continue
        if _MARKER in raw:
            hits.append(int(entry.name))
    return hits


def _wait_marker_gone(deadline_s: float = 8.0) -> bool:
    deadline = time.monotonic() + deadline_s
    while time.monotonic() < deadline:
        if not _marker_pids():
            return True
        time.sleep(0.2)
    return False


async def test_sandbox_timeout_kills_setsid_pipe_holders(settings):
    """setsid+继承管道的孙进程：击杀必须命中它，且 run_python 有界返回（审计 P1-3）。

    子进程自身存活超过墙钟（触发父侧超时路径），孙进程 setsid 脱离进程组并
    继承管道。修复前：孙进程躲过 killpg、第二次 communicate() 无超时，被拖到
    孙进程自愿退出（timeout=2 实测被拖 15s+）。
    """
    ctx = _ctx(settings, session_id="straggler")
    code = (
        "import subprocess, sys, time\n"
        f"subprocess.Popen([sys.executable, '-c', \"import os, time; os.setsid(); time.sleep(20)  # {_MARKER}\"])\n"
        "print('spawned', flush=True)\n"
        "time.sleep(60)\n"  # 子进程存活超过墙钟 → 父侧超时击杀路径
    )
    started = time.monotonic()
    result = sandbox.run_python(code, ctx.services.workspace_for("straggler"), timeout=2)
    wall = time.monotonic() - started
    assert result["timed_out"] is True
    assert wall < 15, f"run_python 被管道孙进程拖住 {wall:.1f}s（应有界返回）"
    assert _wait_marker_gone(), f"setsid 孙进程未被击杀：{_marker_pids()}"


async def test_sandbox_normal_exit_leaves_no_straggler(settings):
    """正常退出路径同样不留后台进程——子侧 atexit 清理 setsid 孤儿（审计 P1-3）。"""
    ctx = _ctx(settings, session_id="straggler2")
    code = (
        "import subprocess, sys\n"
        f"subprocess.Popen([sys.executable, '-c', \"import os, time; os.setsid(); time.sleep(20)  # {_MARKER}\"], "
        "stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
        "print('spawned', flush=True)\n"
    )
    result = sandbox.run_python(code, ctx.services.workspace_for("straggler2"), timeout=10)
    assert result["exit_code"] == 0
    assert _wait_marker_gone(), f"setsid 孤儿进程未被清理：{_marker_pids()}"


# ───────────────────────── sandbox network isolation (审计 P1-2) ─────────────────────────
class _ProbeHandler(BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802 - stdlib signature
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"REACHED-HOST-LOOPBACK")

    def log_message(self, *args):  # silence
        pass


async def test_sandbox_network_isolation_blocks_loopback(settings):
    """沙箱代码连宿主回环必须失败——SSRF 防护只护 http_request，python_execute 靠 netns 兜底（审计 P1-2）。"""
    if sandbox._unshare_path() is None:  # noqa: SLF001 - 探测函数供测试复用
        pytest.skip("unshare/user namespaces 不可用，auto 模式会降级直跑")
    ctx = _ctx(settings, session_id="netprobe")
    srv = HTTPServer(("127.0.0.1", 0), _ProbeHandler)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        code = (
            "import urllib.request\n"
            "try:\n"
            f"    urllib.request.urlopen('http://127.0.0.1:{port}/probe', timeout=3).read()\n"
            "    print('REACHED')\n"
            "except Exception as exc:\n"
            "    print('BLOCKED', type(exc).__name__)\n"
        )
        result = await sandbox.python_execute.run({"code": code}, ctx)
    finally:
        srv.shutdown()
    assert "BLOCKED" in result.output, f"沙箱代码摸到了宿主回环：{result.output}"


async def test_sandbox_network_isolation_off_restores_old_behavior(settings):
    """sandbox_isolate_net=off 显式关闭隔离：沙箱代码可达宿主回环（旧行为）。"""
    ctx = _ctx(settings, session_id="netprobe2")
    ctx.services.settings.tools.sandbox_isolate_net = "off"
    srv = HTTPServer(("127.0.0.1", 0), _ProbeHandler)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        code = (
            "import urllib.request\n"
            "try:\n"
            f"    urllib.request.urlopen('http://127.0.0.1:{port}/probe', timeout=3).read()\n"
            "    print('REACHED')\n"
            "except Exception as exc:\n"
            "    print('BLOCKED', type(exc).__name__)\n"
        )
        result = await sandbox.python_execute.run({"code": code}, ctx)
    finally:
        srv.shutdown()
    assert "REACHED" in result.output, result.output


def _fs_jail_ready() -> bool:
    return sandbox._unshare_path() is not None and sandbox._fs_jail_works(sandbox._unshare_path())  # noqa: SLF001


async def test_sandbox_fs_jail_hides_host_paths(settings, tmp_path: Path):
    """文件系统监狱（全库核对一 高-2）：宿主任意路径（含仓库 .env 类敏感文件）不可见，
    工作区可读写、数据栈可用。auto 默认即启用。"""
    if sandbox._unshare_path() is None:  # noqa: SLF001 - 探测函数供测试复用
        pytest.skip("unshare/user namespaces 不可用")
    if not sandbox._fs_jail_works(sandbox._unshare_path()):  # noqa: SLF001
        pytest.skip("文件系统监狱自检失败（内核无 mountns/bind/chroot），auto 会降级")
    workspace = tmp_path / "sandbox" / "s1"
    workspace.mkdir(parents=True)
    secret = tmp_path / "secret.env"
    secret.write_text("SECRET-JAIL-1")
    code = (
        "import os\n"
        f"try:\n    print('LEAK:' + open({str(secret)!r}).read())\n"
        "except Exception as exc:\n    print('HIDDEN', type(exc).__name__)\n"
        "open('ws.txt', 'w').write('rw-ok')\n"
        "print('WS:' + open('ws.txt').read())\n"
        "import numpy as np\n"
        "print('NP:' + np.__version__)\n"
        "print('ROOT:', sorted(os.listdir('/')))\n"
    )
    result = sandbox.run_python(code, workspace, timeout=30)
    combined = result["stdout"] + result["stderr"]
    assert "SECRET-JAIL-1" not in combined, f"宿主敏感文件被沙箱读到：{combined[:400]}"
    assert "HIDDEN" in result["stdout"], f"宿主路径应不可见：{result['stdout'][:400]}"
    assert "WS:rw-ok" in result["stdout"], "工作区必须可读写"
    assert "NP:" in result["stdout"], "venv 里的 numpy 必须在监狱内可用"
    assert "'var'" not in result["stdout"] and "'root'" not in result["stdout"], (
        f"监狱根目录不应暴露宿主系统目录：{result['stdout']}"
    )


async def test_sandbox_fs_jail_blocks_double_chroot_escape(settings, tmp_path: Path):
    """全库核对二 高-1：pivot_root 后经典 double-chroot 逃逸失效——chroot 子目录再向上爬
    回不到宿主挂载树（tmpfs 已是命名空间根挂载），宿主标记文件不可见。
    全库核对四 中-13 后更强：用户代码执行前 capability 已清空，`os.chroot` 直接
    EPERM——逃逸序列在第一步即被拒（OSError 路径同样计为 BLOCKED）。"""
    if sandbox._unshare_path() is None:  # noqa: SLF001 - 探测函数供测试复用
        pytest.skip("unshare/user namespaces 不可用")
    if not sandbox._fs_jail_works(sandbox._unshare_path()):  # noqa: SLF001
        pytest.skip("文件系统监狱自检失败（内核无 mountns/pivot_root/bind），auto 会降级")
    workspace = tmp_path / "sandbox" / "esc"
    workspace.mkdir(parents=True)
    marker = tmp_path / "escape-marker.env"
    marker.write_text("ESCAPED-MARKER-1")
    code = (
        "import os, json\n"
        "try:\n"
        "    os.mkdir('/esc')\n"
        "    os.chroot('/esc')\n"  # 二次 chroot；cwd（监狱内原位置）在新根之外
        "    for _ in range(24):\n"
        "        os.chdir('..')\n"
        "    os.chroot('.')\n"
        f"    open({str(marker)!r}).read()\n    print('LEAKED')\n"
        "except OSError as exc:\n"
        "    print('BLOCKED', type(exc).__name__)\n"
        "after = sorted(os.listdir('/'))\n"
        "print('AFTER:', json.dumps(after))\n"
        "host_only = {'boot', 'cdrom', 'srv', 'opt', 'snap'}\n"
        "print('HOST-DIRS:', json.dumps(sorted(host_only & set(after))))\n"
    )
    result = sandbox.run_python(code, workspace, timeout=30)
    assert "BLOCKED" in result["stdout"], f"逃逸未阻断：{result['stdout'][:400]}"
    assert "LEAKED" not in result["stdout"], "宿主标记文件被沙箱读到"
    assert "'boot'" not in result["stdout"] and "HOST-DIRS: []" in result["stdout"], (
        f"逃逸后仍见宿主系统目录：{result['stdout'][:400]}"
    )


async def test_sandbox_fs_jail_venv_and_system_dirs_readonly(settings, tmp_path: Path):
    """全库核对二 高-2：venv 与系统目录只读绑定——沙箱代码写 site-packages 必须失败，
    宿主侧不出现任何写入痕迹。"""
    if sandbox._unshare_path() is None:  # noqa: SLF001 - 探测函数供测试复用
        pytest.skip("unshare/user namespaces 不可用")
    if not sandbox._fs_jail_works(sandbox._unshare_path()):  # noqa: SLF001
        pytest.skip("文件系统监狱自检失败，auto 会降级")
    workspace = tmp_path / "sandbox" / "ro"
    workspace.mkdir(parents=True)
    code = (
        "import os, sys, sysconfig\n"
        "site = sysconfig.get_paths()['purelib']\n"
        "try:\n"
        "    open(os.path.join(site, 'zc_probe_write.txt'), 'w').write('x')\n"
        "    print('WROTE')\n"
        "except OSError as exc:\n"
        "    print('RO', type(exc).__name__)\n"
        "import numpy as np\n"
        "print('NP:' + np.__version__)\n"
    )
    result = sandbox.run_python(code, workspace, timeout=30)
    assert "WROTE" not in result["stdout"], f"沙箱写穿 venv：{result['stdout'][:300]}"
    assert "RO" in result["stdout"], f"写入应被只读绑定拒绝：{result['stdout'][:300]}"
    assert "NP:" in result["stdout"], "只读 venv 下 numpy 仍必须可用"
    import sysconfig as _sysconfig

    host_probe = Path(_sysconfig.get_paths()["purelib"]) / "zc_probe_write.txt"
    assert not host_probe.exists(), "宿主 site-packages 被沙箱写入"


async def test_sandbox_fs_jail_off_reads_host_file(settings, tmp_path: Path):
    """sandbox_isolate_fs=off 显式关闭监狱：恢复旧行为（宿主文件可读），用于对照。"""
    if sandbox._unshare_path() is None:  # noqa: SLF001
        pytest.skip("unshare/user namespaces 不可用")
    workspace = tmp_path / "sandbox" / "s2"
    workspace.mkdir(parents=True)
    secret = tmp_path / "secret.env"
    secret.write_text("SECRET-JAIL-OFF")
    result = sandbox.run_python(f"print(open({str(secret)!r}).read())", workspace, timeout=15, isolate_fs="off")
    assert "SECRET-JAIL-OFF" in result["stdout"]


# ───────────────────────── read-only SQL ─────────────────────────
@pytest.fixture
def sales_db(tmp_path: Path) -> Path:
    path = tmp_path / "sales.db"
    conn = sqlite3.connect(path)
    conn.executescript(
        "CREATE TABLE products(id INTEGER PRIMARY KEY, name TEXT, price REAL);"
        "CREATE TABLE order_items(order_id TEXT, product_id INTEGER, quantity INTEGER, unit_price REAL);"
        "INSERT INTO products VALUES (1,'键盘',299.0),(2,'鼠标',99.0),(3,'显示器',1299.0);"
        "INSERT INTO order_items VALUES ('A',1,2,299.0),('A',3,1,1299.0),('B',2,5,99.0);"
    )
    conn.commit()
    conn.close()
    return path


def test_sql_validator_rejects_writes(sales_db: Path):
    for statement in (
        "INSERT INTO products VALUES (9,'x',1)",
        "DROP TABLE products",
        "UPDATE products SET price = 0",
        "SELECT 1; DROP TABLE products",
        "ATTACH DATABASE '/tmp/x' AS x",
        "PRAGMA journal_mode = OFF",
        "DELETE FROM products",
    ):
        with pytest.raises(PermissionError):
            sql.validate_readonly(statement)
    with pytest.raises(ValueError, match="empty SQL"):
        sql.validate_readonly("   ")
    assert sql.validate_readonly("  select * from products;  ") == "select * from products"
    assert sql.validate_readonly("-- comment\nWITH t AS (SELECT 1) SELECT * FROM t") == "WITH t AS (SELECT 1) SELECT * FROM t"


def test_sql_authorizer_blocks_write_even_when_smuggled_in(sales_db: Path):
    result = sql.run_readonly_query(sales_db, "SELECT name, price FROM products ORDER BY price DESC", max_rows=2)
    assert result["columns"] == ["name", "price"] and result["rows"] == [["显示器", 1299.0], ["键盘", 299.0]]
    assert result["truncated"] is True
    with pytest.raises(sqlite3.DatabaseError):
        sql.run_readonly_query(sales_db, "SELECT * FROM products WHERE 1 = (SELECT 1 UNION SELECT load_extension('x'))")
    assert sql.run_readonly_query(sales_db, "SELECT count(*) AS n FROM order_items")["rows"] == [[3]]


async def test_sql_tool_lists_tables_and_formats_markdown(settings, sales_db: Path):
    settings.tools.sql_databases = {"sales": str(sales_db)}
    ctx = _ctx(settings)
    result = await sql.sql_query.run(
        {
            "sql": "SELECT p.name, SUM(oi.quantity) AS qty FROM order_items oi JOIN products p ON p.id = oi.product_id GROUP BY p.name ORDER BY qty DESC",
            "database": "sales",
        },
        ctx,
    )
    assert result.success and "| name | qty |" in result.output
    assert result.data["columns"] == ["name", "qty"]
    assert result.data["rows"] == [["鼠标", 5], ["键盘", 2], ["显示器", 1]]  # CJK-safe assertions use the payload
    denied = await sql.sql_query.run({"sql": "DELETE FROM products", "database": "sales"}, ctx)
    assert denied.success is False and "only SELECT" in denied.output
    unknown = await sql.sql_query.run({"sql": "SELECT 1", "database": "nope"}, ctx)
    assert unknown.success is False and "unknown database" in unknown.output
