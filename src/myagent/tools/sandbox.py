"""Isolated Python execution for data analysis (pandas, plotting, file munging).

Threat model and mitigations (the model writes the code, so treat it as hostile):

* **separate process** – crashes and ``sys.exit`` cannot take down the API;
* **per-session working directory** – sessions cannot read each other's files;
* **resource limits** via ``resource.setrlimit`` in the child (CPU seconds, address
  space, file size, number of processes) on Unix;
* **wall-clock timeout** – the process group is killed when the deadline passes;
* **scrubbed environment** – no API keys or other secrets leak into the child;
* **output caps** – stdout/stderr are truncated before they reach the model.

This is *not* a strong sandbox against a determined attacker: for untrusted
multi-tenant deployments run the same tool inside a container/gVisor/Firecracker
and keep network egress disabled there.
"""

from __future__ import annotations

import contextlib
import logging
import os
import shutil
import signal
import subprocess
import sys
import tempfile
from pathlib import Path

from ..core.tools.base import Artifact, RiskLevel, ToolAnnotations, ToolContext, ToolResult, tool
from ..utils import truncate_text
from .builtin import sandbox_root

logger = logging.getLogger(__name__)

_MAX_OUTPUT_CHARS = 20_000
_ARTIFACT_EXTENSIONS = {".png", ".jpg", ".jpeg", ".svg", ".csv", ".xlsx", ".json", ".html", ".txt", ".pdf", ".md"}

# Note: RLIMIT_NPROC is deliberately NOT set — it counts all processes of the
# real UID and starves OpenBLAS/numpy thread creation on busy hosts.
_LIMITS = """
import resource
# soft limit delivers SIGXCPU (detectable); hard limit one second later backs it up
resource.setrlimit(resource.RLIMIT_CPU, ({cpu}, {cpu} + 1))
resource.setrlimit(resource.RLIMIT_AS, ({mem}, {mem}))
resource.setrlimit(resource.RLIMIT_FSIZE, ({fsize}, {fsize}))
resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
"""

# 杀掉任何比沙箱进程活得久的后代进程（含 setsid() 脱离进程组的"孤儿"）。
# 沙箱承诺墙钟内终止：模型代码不允许留下后台进程（审计 P1-3）。不经过
# .format（避免与 rlimits 模板的占位符互相转义花括号）。
_SURVIVOR_GUARD = '''
import atexit as _atexit, os as _os, signal as _signal

def _myagent_kill_survivors():
    try:
        candidates = [int(e) for e in _os.listdir("/proc") if e.isdigit()]
    except OSError:
        return
    ppids = {}
    for pid in candidates:
        try:
            with open(f"/proc/{pid}/stat", "rb") as fh:
                stat = fh.read().decode("utf-8", "replace")
        except OSError:
            continue
        close = stat.rfind(")")
        if close < 0:
            continue
        fields = stat[close + 2:].split()
        try:
            ppids[pid] = int(fields[1])
        except (IndexError, ValueError):
            continue
    parent = _os.getpid()
    frontier = [parent]
    while frontier:
        current = frontier.pop()
        for pid, ppid in ppids.items():
            if ppid == current:
                frontier.append(pid)
                try:
                    _os.kill(pid, _signal.SIGKILL)
                except OSError:
                    pass

_atexit.register(_myagent_kill_survivors)
'''


def _descendant_pids(root: int) -> list[int]:
    """Collect all descendant pids of ``root`` by walking /proc PPID chains."""
    try:
        entries = [e for e in os.listdir("/proc") if e.isdigit()]
    except OSError:
        return []
    ppid_of: dict[int, int] = {}
    for entry in entries:
        try:
            with open(f"/proc/{entry}/stat", "rb") as fh:
                stat = fh.read().decode("utf-8", "replace")
        except OSError:
            continue
        close = stat.rfind(")")
        if close < 0:
            continue
        fields = stat[close + 2 :].split()
        try:
            ppid_of[int(entry)] = int(fields[1])
        except (IndexError, ValueError):
            continue
    descendants: list[int] = []
    frontier = [root]
    while frontier:
        current = frontier.pop()
        for pid, ppid in ppid_of.items():
            if ppid == current:
                descendants.append(pid)
                frontier.append(pid)
    return descendants


def _kill_tree(process: subprocess.Popen) -> None:
    """SIGKILL every descendant first (setsid() escapes the process group),
    then the process group itself."""
    for pid in _descendant_pids(process.pid):
        with contextlib.suppress(ProcessLookupError):
            os.kill(pid, signal.SIGKILL)
    with contextlib.suppress(ProcessLookupError):
        os.killpg(process.pid, signal.SIGKILL)


_UNSHARE_PATH: str | None | bool = None  # None=未探测；False=不可用；str=可执行文件路径


def _unshare_path() -> str | None:
    """探测 `unshare -r -n` 是否可用（结果缓存）。独立网络命名空间是沙箱代码
    无法绕过 SSRF 防护外联的唯一可靠手段（审计 P1-2）。"""
    global _UNSHARE_PATH
    if _UNSHARE_PATH is None:
        unshare = shutil.which("unshare")
        if unshare is None:
            _UNSHARE_PATH = False
        else:
            try:
                probe = subprocess.run(  # noqa: S603 - fixed argv probe
                    [unshare, "-r", "-n", "true"], capture_output=True, timeout=5
                )
                _UNSHARE_PATH = unshare if probe.returncode == 0 else False
            except Exception:
                _UNSHARE_PATH = False
    return _UNSHARE_PATH or None


def _netns_prefix(isolate_net: str) -> tuple[list[str], str | None]:
    """返回（argv 前缀, 降级警告）。``auto`` 可用则隔离、不可用降级并告警；
    ``on`` 强制隔离（不可用即抛错）；``off`` 不隔离。"""
    if isolate_net == "off":
        return [], None
    unshare = _unshare_path()
    if unshare is not None:
        return [unshare, "-r", "-n"], None
    if isolate_net == "on":
        raise RuntimeError(
            "sandbox_isolate_net=on 但 `unshare -r -n` 不可用（缺 util-linux 或内核禁用 user namespaces）；"
            "请安装 unshare / 启用 userns，或显式改为 auto/off"
        )
    return [], "unshare 不可用，沙箱代码将可访问宿主网络（sandbox_isolate_net=auto 降级直跑）"


def _limits_script(cpu: int, mem: int, fsize: int) -> str:
    return _LIMITS.format(cpu=cpu, mem=mem, fsize=fsize)


def _child_env(home: Path) -> dict[str, str]:
    keep = ("PATH", "LANG", "LC_ALL", "PYTHONPATH", "VIRTUAL_ENV")
    env = {key: os.environ[key] for key in keep if key in os.environ}
    env.update(
        {
            "HOME": str(home),
            "PYTHONIOENCODING": "utf-8",
            "MPLBACKEND": "Agg",  # headless matplotlib
            "MPLCONFIGDIR": str(home / ".mpl"),
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONUNBUFFERED": "1",
        }
    )
    return env


def run_python(code: str, cwd: Path, *, timeout: float = 60.0, memory_mb: int = 1024, isolate_net: str = "auto") -> dict:
    """Execute ``code`` in a fresh interpreter inside ``cwd``. Returns stdout/stderr/exit code.

    ``isolate_net``（审计 P1-2）：``auto`` —— 有可用 unshare 时在独立网络命名空间
    运行（沙箱代码无法外联，包括 127.0.0.1/云元数据），不可用则降级直跑；
    ``on`` —— 强制隔离，unshare 不可用即报错；``off`` —— 不隔离（旧行为）。
    """
    prefix, degraded = _netns_prefix(isolate_net)
    if degraded:
        logger.warning("%s", degraded)
    cwd.mkdir(parents=True, exist_ok=True)
    script = Path(tempfile.mkstemp(prefix="run_", suffix=".py", dir=cwd)[1])
    script.write_text(
        _limits_script(cpu=max(1, int(timeout)), mem=memory_mb * 1024 * 1024, fsize=50 * 1024 * 1024)
        + _SURVIVOR_GUARD
        + "\nimport sys\nsys.argv = ['sandbox']\n"
        + code,
        encoding="utf-8",
    )
    try:
        process = subprocess.Popen(  # noqa: S603 - fixed argv, user code lives in the file
            [*prefix, sys.executable, "-I", "-B", str(script)],
            cwd=cwd,
            env=_child_env(cwd),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,  # own process group → kill children too
            text=True,
            encoding="utf-8",
            errors="replace",
        )
    except Exception:
        script.unlink(missing_ok=True)
        raise
    try:
        out, err = process.communicate(timeout=timeout + 5)
    except subprocess.TimeoutExpired:
        _kill_tree(process)
        try:
            out, err = process.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            # setsid 孙进程仍持有管道（继承 fd）：关闭本端读端并放弃读取，
            # 保证 run_python 有界返回（审计 P1-3：原第二次 communicate()
            # 无超时，会被拖到孙进程自愿退出）。
            for stream in (process.stdout, process.stderr):
                with contextlib.suppress(Exception):
                    stream.close()
            out, err = "", ""
            with contextlib.suppress(Exception):
                process.wait(timeout=5)
        err += f"\n[myagent] execution timed out after {timeout}s"
    finally:
        script.unlink(missing_ok=True)
    # RLIMIT_CPU may kill a compute-bound child before the wall clock does.
    cpu_limited = process.returncode == -signal.SIGXCPU
    if cpu_limited:
        err += f"\n[myagent] terminated by the CPU limit ({int(timeout)}s)"
    wall_timed_out = "[myagent] execution timed out" in err
    return {
        "stdout": out,
        "stderr": err,
        "exit_code": process.returncode,
        "timed_out": wall_timed_out or cpu_limited,
        "cpu_limited": cpu_limited,
    }


def _collect_artifacts(cwd: Path, before: set[str]) -> list[Artifact]:
    artifacts: list[Artifact] = []
    for path in sorted(cwd.rglob("*")):
        if (
            path.is_file()
            and path.suffix.lower() in _ARTIFACT_EXTENSIONS
            and f"{path.stat().st_mtime_ns}:{path.stat().st_size}" not in before
        ):
            rel = path.relative_to(cwd)
            kind = "image" if path.suffix.lower() in {".png", ".jpg", ".jpeg", ".svg"} else "file"
            artifacts.append(Artifact(kind=kind, name=str(rel), path=str(rel)))
    return artifacts[:20]


def _snapshot(cwd: Path) -> set[str]:
    if not cwd.exists():
        return set()
    return {f"{p.stat().st_mtime_ns}:{p.stat().st_size}" for p in cwd.rglob("*") if p.is_file()}


@tool(
    risk_level=RiskLevel.WRITE,
    category="code",
    timeout_s=90,
    annotations=ToolAnnotations(open_world_hint=False),
)
def python_execute(code: str, ctx: ToolContext = None) -> ToolResult:  # type: ignore[assignment]
    """Run Python code in an isolated sandbox (pandas, numpy, matplotlib available).
    Files can be read/written in the workspace; print() output is returned."""
    root = sandbox_root(ctx)
    settings = ctx.services.settings if ctx.services else None
    timeout = float(settings.tools.python_timeout) if settings else 60.0
    # duck-typed：旧 Settings 快照可能没有该字段（AGENTS 约定）
    isolate_net = getattr(getattr(settings, "tools", None), "sandbox_isolate_net", "auto") if settings else "auto"
    before = _snapshot(root)
    result = run_python(code, root, timeout=timeout, isolate_net=isolate_net)
    report = []
    if result["stdout"].strip():
        report.append("STDOUT:\n" + truncate_text(result["stdout"].strip(), _MAX_OUTPUT_CHARS))
    if result["stderr"].strip():
        report.append("STDERR:\n" + truncate_text(result["stderr"].strip(), _MAX_OUTPUT_CHARS))
    if not report:
        report.append("(no output)")
    if result["exit_code"] != 0:
        report.append(f"[process exited with code {result['exit_code']}]")
    artifacts = _collect_artifacts(root, before)
    if artifacts:
        report.append("Files created/updated: " + ", ".join(a.name for a in artifacts))
    success = result["exit_code"] == 0 and not result["timed_out"]
    return ToolResult(
        output="\n\n".join(report),
        success=success,
        error=None if success else (result["stderr"][-1500:] or f"exit code {result['exit_code']}"),
        artifacts=artifacts,
        metadata={"exit_code": result["exit_code"], "timed_out": result["timed_out"]},
    )


def clean_workspace(root: Path, keep_last: int = 50) -> int:
    """Delete the oldest session workspaces once there are more than ``keep_last``."""
    if not root.exists():
        return 0
    dirs = sorted((d for d in root.iterdir() if d.is_dir()), key=lambda d: d.stat().st_mtime)
    removed = 0
    for directory in dirs[:-keep_last] if len(dirs) > keep_last else []:
        shutil.rmtree(directory, ignore_errors=True)
        removed += 1
    return removed


__all__ = ["clean_workspace", "python_execute", "run_python"]
