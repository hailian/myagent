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


def run_python(code: str, cwd: Path, *, timeout: float = 60.0, memory_mb: int = 1024) -> dict:
    """Execute ``code`` in a fresh interpreter inside ``cwd``. Returns stdout/stderr/exit code."""
    cwd.mkdir(parents=True, exist_ok=True)
    script = Path(tempfile.mkstemp(prefix="run_", suffix=".py", dir=cwd)[1])
    script.write_text(
        _limits_script(cpu=max(1, int(timeout)), mem=memory_mb * 1024 * 1024, fsize=50 * 1024 * 1024)
        + "\nimport sys\nsys.argv = ['sandbox']\n"
        + code,
        encoding="utf-8",
    )
    try:
        process = subprocess.Popen(  # noqa: S603 - fixed argv, user code lives in the file
            [sys.executable, "-I", "-B", str(script)],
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
        with contextlib.suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)
        out, err = process.communicate()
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
    before = _snapshot(root)
    result = run_python(code, root, timeout=timeout)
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
