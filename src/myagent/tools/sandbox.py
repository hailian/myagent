"""Isolated Python execution for data analysis (pandas, plotting, file munging).

Threat model and mitigations (the model writes the code, so treat it as hostile):

* **separate process** – crashes and ``sys.exit`` cannot take down the API;
* **per-session working directory** – sessions cannot read each other's files;
* **filesystem jail** – mount namespace + tmpfs root + bind mirrors: host paths
  (repo ``.env``, databases, other directories) are invisible to sandbox code,
  system dirs are mounted read-only (全库核对一 高-2; degrades to net-only when
  the kernel lacks userns/mountns and warns);
* **production fail-closed** – both namespaces need ``unshare`` (unprivileged user
  namespaces). Docker's default seccomp profile and userns-disabled hosts have
  neither: ``auto`` would silently degrade to "run with no isolation at all"
  (model code read the API's ``/proc/1/environ`` incl. the LLM key, saw every
  database and reached the internet — 全库核对七 高-1). In ``production`` an
  unavailable isolation now refuses to start unless explicitly accepted
  (``MYAGENT_TOOLS__SANDBOX_ALLOW_DEGRADED=true``), and the API process
  is made non-dumpable so its environ stays unreadable even then;
* **network namespace** – unshare-based egress block, incl. loopback/metadata;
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

import codecs
import concurrent.futures
import contextlib
import logging
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..core.tools.base import (
    Artifact,
    RiskLevel,
    ToolAnnotations,
    ToolContext,
    ToolResult,
    current_cancel_event,
    tool,
)
from ..errors import SandboxIsolationError
from ..utils import truncate_text
from .builtin import sandbox_root

logger = logging.getLogger(__name__)

_MAX_OUTPUT_CHARS = 20_000


# python_execute 专用有界线程池（全库核对七 中-6）：run_python 在调用线程里同步等待子进程，
# 原先经 FunctionTool.execute → asyncio.to_thread 跑在 asyncio 默认线程池 min(32, cpu+4)——
# N 个并发沙箱（4 核机器 8 个）打满默认池，calculator/业务工具/嵌入/向量库/记忆的全部
# to_thread 排队（实测 calculator("1+1") 1.2ms → 4.2s）。独立线程池把"等沙箱"与"跑同步工具"
# 隔开；池大小即并发沙箱上限，超出的在池内排队，不影响其他工具。duck-typed ``submit``
# 供 loop.run_in_executor 使用，首次提交时才建池（导入期无配置可读）。
_SANDBOX_MAX_WORKERS: int | None = None  # 由 configure_sandbox_executor 在组装期设置；None/<=0 = 默认


def configure_sandbox_executor(max_workers: int | None) -> None:
    """设置专用线程池大小（``build_tool_registry`` 调用）。池在首次提交时才创建并读取此值；
    池已存在则不改（ThreadPoolExecutor 不支持缩放）并告警——改动需重启进程生效。"""
    global _SANDBOX_MAX_WORKERS
    _SANDBOX_MAX_WORKERS = max_workers
    pool = _SANDBOX_EXECUTOR._pool  # noqa: SLF001
    if pool is not None and pool._max_workers != (max_workers if max_workers and max_workers > 0 else _default_max_workers()):  # noqa: SLF001
        logger.warning("sandbox_max_workers=%s ignored: the sandbox executor already exists (restart to apply)", max_workers)


def _default_max_workers() -> int:
    return max(2, min(8, (os.cpu_count() or 2) * 2))


class _SandboxExecutor:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._pool: concurrent.futures.ThreadPoolExecutor | None = None

    def submit(self, fn, /, *args, **kwargs):  # noqa: ANN001, ANN002, ANN003, ANN202
        with self._lock:
            if self._pool is None:
                size = _SANDBOX_MAX_WORKERS if _SANDBOX_MAX_WORKERS and _SANDBOX_MAX_WORKERS > 0 else _default_max_workers()
                self._pool = concurrent.futures.ThreadPoolExecutor(max_workers=size, thread_name_prefix="myagent-sandbox")
                logger.info("python_execute dedicated executor started (max_workers=%d)", size)
            return self._pool.submit(fn, *args, **kwargs)


_SANDBOX_EXECUTOR = _SandboxExecutor()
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
# pidns 的 1 号进程不会收到无 handler 的默认信号（全库核对一 高-2 引入 -p 后）——
# 显式安装 SIGXCPU handler 才能在软限制处及时退出；恶意代码改挂 SIG_IGN 的
# 兜底是硬限制在 cpu+1s 的 SIGKILL，CPU 依然有界。
import signal as _sg
import sys as _sys


def _myagent_on_cpu_limit(*_args):
    _sys.stderr.write("[myagent] CPU limit exceeded\\n")
    raise SystemExit(99)


try:
    _sg.signal(_sg.SIGXCPU, _myagent_on_cpu_limit)
except (ValueError, OSError):
    pass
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


# 沙箱输出读侧上限（全库核对六 中-4）：单流累计超过即杀进程收场。
# 截断语义在 python_execute 的 truncate_text 保持不变——这里只保证**物化前**有界。
_MAX_PIPE_BYTES = 4 * 1024 * 1024


def _read_bounded(fd: int, sink: list[str], overflow: threading.Event) -> None:
    """Read a pipe fd into ``sink`` until EOF or the byte cap; set ``overflow`` past the cap.

    直接 ``os.read`` 原始 fd（质量复查）：经 TextIOWrapper 读取时主线程 ``close()``
    与读线程阻塞中的 ``read()`` 存在解释器级锁纠缠；原始 fd 的 close 是裸系统调用。
    UTF-8 用增量解码——按块 ``decode`` 会把跨块的多字节字符切成替换符。"""
    decoder = codecs.getincrementaldecoder("utf-8")("replace")
    total = 0
    while True:
        try:
            chunk = os.read(fd, 65536)
        except OSError:
            return
        if not chunk:
            tail = decoder.decode(b"", final=True)
            if tail:
                sink.append(tail)
            return
        total += len(chunk)
        text = decoder.decode(chunk)
        if text:
            sink.append(text)
        if total > _MAX_PIPE_BYTES:
            overflow.set()
            return  # 停止读取；调用方杀进程，写满的管道让子进程 write 收场


# 非监狱模式（无 pidns）专用的收割包装器（全库核对六 低项，质量复查改版）：
# setsid 脱离进程组的孙进程在主进程退出后成为孤儿；`os._exit` 又会绕过子侧 atexit。
# 包装器把自己登记为 child subreaper——孤儿被收养为**包装器**的子进程，主进程一退出
# 即逐个 SIGKILL 并收割，确定性的、不依赖 /proc 轮询采样。原先的做法是给 API 进程
# 本身设 subreaper（进程级全局副作用：此后所有被遗弃的后代都挂到 API 进程名下）
# 并每 50ms 全量扫描 /proc（本机实测 ~10% 单核/次执行，进程多的主机线性放大）。
# 信号死亡按 128+N 透传（与 unshare 包装层约定一致）。
_REAPER_WRAPPER = r"""
import ctypes, os, signal, subprocess, sys

ctypes.CDLL(None, use_errno=True).prctl(36, 1, 0, 0, 0)  # PR_SET_CHILD_SUBREAPER
child = subprocess.Popen(sys.argv[1:])
rc = child.wait()
me = os.getpid()
for entry in os.listdir("/proc"):
    if not entry.isdigit() or int(entry) == child.pid:
        continue
    try:
        with open(f"/proc/{entry}/stat", "rb") as handle:
            stat = handle.read().decode("utf-8", "replace")
    except OSError:
        continue
    close = stat.rfind(")")
    try:
        ppid = int(stat[close + 2 :].split()[1])
    except (IndexError, ValueError):
        continue
    if ppid != me:
        continue
    try:
        os.kill(int(entry), signal.SIGKILL)
    except OSError:
        pass
    try:
        os.waitpid(int(entry), os.WNOHANG)
    except ChildProcessError:
        pass
sys.exit(rc if rc >= 0 else 128 - rc)
"""


_UNSHARE_PATH: str | None | bool = None  # None=未探测；False=不可用；str=可执行文件路径
_FS_JAIL_OK: bool | None = None  # None=未探测；文件系统监狱自检结果（缓存）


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


# 文件系统监狱（全库核对一 高-2）：挂载命名空间内以 tmpfs 为根，只读绑定系统目录
# （/usr /lib /lib64 /bin /etc），venv 与工作区按**原绝对路径**镜像（pivot_root 后
# 绝对路径不变，脚本与 venv 无需改写）。宿主其余路径（仓库 .env、数据库、
# 其他目录）不在挂载表里 → 对沙箱代码彻底不可见。占位符用 replace 而非
# .format（sh 花括号与模板占位符互不干扰，对齐 _SURVIVOR_GUARD 的做法）。
_JAIL_BOOTSTRAP = """\
set -eu
mount --make-rprivate /
# 监狱目录由父进程创建并传入（全库核对六 低项）：原 mktemp 在命名空间内建目录、
# 而 pivot_root 之后 "$J" 就是新根——trap 里的 umount/rm 指向新根中不存在的路径，
# 宿主 /tmp 的目录（tmpfs 挂载点）从来清不掉，每次执行残留一个。现在父进程
# mkdtemp、等待进程退出（命名空间随之销毁、tmpfs 卸载）后 rmtree 挂载点。
# 监狱目录/venv/工作区/解释器/脚本一律经环境变量传入（全库核对六 高-1 质量复查）：
# 原先是字符串替换进 sh -c 的源码文本——路径里的引号/元字符即注入面，只能靠上游
# 白名单兜。环境变量不参与 shell 解析，从根上消除该注入面；用户代码启动前 unset。
J="$MYAGENT_JAIL"
cleanup() { umount -R "$J" 2>/dev/null || true; rm -rf "$J" 2>/dev/null || true; }
trap cleanup EXIT
mkdir -p "$J"
# tmpfs 一律显式 size= 配额（全库核对三 中-11）：默认值为物理内存一半，而
# RLIMIT_AS 只约束进程地址空间、tmpfs 页计入 shmem/页缓存——不设上限时沙箱
# 代码可以写任意多个 50MB（RLIMIT_FSIZE 单文件上限）文件把宿主内存耗尽。
# 根 tmpfs 只承载挂载点（16m）；/tmp 与 /dev/shm 是沙箱代码可写的临时区（32m）。
# 大产物走宿主盘上的工作区 bind——RLIMIT_FSIZE 只限**单文件**（50MB），bind 挂载
# 无内核级总量配额；总量靠 python_execute 每次执行前的工作区配额前置检查
# （MYAGENT_TOOLS__SANDBOX_WORKSPACE_QUOTA_MB，中-15），单次执行内的写量无内核
# 上界，强对抗多租户需容器级隔离——如实声明，不再声称"受 RLIMIT_FSIZE 约束"。
mount -t tmpfs -o size=16m tmpfs "$J"
mkdir -p "$J/usr" "$J/lib" "$J/lib64" "$J/bin" "$J/etc" "$J/dev/shm" "$J/tmp" "$J/run" "$J/proc"
# 先做 tmpfs 覆盖、再做 bind——覆盖会遮住挂在其下的 bind 目标
mount -t tmpfs -o size=32m tmpfs "$J/tmp"
mount -t tmpfs -o size=32m tmpfs "$J/dev/shm"
mount -t tmpfs -o size=16m tmpfs "$J/run"
chmod 1777 "$J/tmp" "$J/dev/shm" || true
# 系统目录与 venv 一律只读绑定（全库核对二 高-2：可写 bind = 沙箱代码可写真实
# venv 的 site-packages——塞一个 .pth 即宿主持久化代码执行）。ro 绑定失败时
# 跳过该目录：宁缺勿滥，绝不回退到可写绑定。
mount --bind -o ro /usr "$J/usr" 2>/dev/null || true
mount --bind -o ro /lib "$J/lib" 2>/dev/null || true
mount --bind -o ro /lib64 "$J/lib64" 2>/dev/null || true
mount --bind -o ro /bin "$J/bin" 2>/dev/null || true
mount --bind -o ro /etc "$J/etc" 2>/dev/null || true
# /proc 由 unshare --mount-proc 在新 pidns 挂载（只见监狱内进程）——bind 进监狱，
# 子侧 atexit 的后代清理才能工作（全库核对一 高-2：宿主进程列表同样不可见）
mount --bind /proc "$J/proc"
mkdir -p "$J$MYAGENT_WORKSPACE"
if [ -n "${MYAGENT_VENV:-}" ]; then
  mkdir -p "$J$MYAGENT_VENV"
  mount --bind -o ro "$MYAGENT_VENV" "$J$MYAGENT_VENV"
fi
mount --bind "$MYAGENT_WORKSPACE" "$J$MYAGENT_WORKSPACE"
touch "$J/dev/null" "$J/dev/urandom" "$J/dev/zero"
mount --bind /dev/null "$J/dev/null"
mount --bind /dev/urandom "$J/dev/urandom"
mount --bind /dev/zero "$J/dev/zero"
# pivot_root 替代 chroot（全库核对二 高-1：经典 double-chroot 逃逸——CAP_SYS_CHROOT
# 在 unshare -r 的命名空间里始终可用，chroot 子目录后 cwd 位于新根之外，向上爬
# ".." 即回到宿主挂载树）。pivot_root 把 tmpfs 提升为本命名空间的**根挂载**并把
# 旧根挪到 /.old_root 立即卸载：此后向上爬到 tmpfs 根的 ".." 在根挂载处被内核
# 钉住，宿主挂载树不再可达，逃逸失效。
cd "$J"
mkdir -p "$J/.old_root"
pivot_root "$J" "$J/.old_root"
cd /
umount -l /.old_root 2>/dev/null || true
rmdir /.old_root 2>/dev/null || true
# capabilities 降权不在这里做（setpriv 依赖宿主 libcap-ng 版本，实测过旧时报
# "libcap-ng 太旧" exit 127 使监狱路径整体失效）——由用户脚本前部的 _CAPS_GUARD
# 用 ctypes prctl/capset 在用户代码执行前降权，无外部依赖（全库核对四 中-13）。
# 不用 exec（全库核对六 低项）：exec 用内层 sh 替换本 shell 后，上方 trap cleanup
# EXIT 永不触发——宿主 /tmp 每次执行残留一个 .myagent-jail-* 目录（实测 1847→1848
# 只增不减）。改为普通调用：内层 sh exec python，python 退出后本 shell 继续、
# trap 清理挂载与目录，退出状态透传 python 的。宿主路径变量在用户代码启动前 unset。
W="$MYAGENT_WORKSPACE" P="$MYAGENT_PYTHON" S="$MYAGENT_SCRIPT"
unset MYAGENT_JAIL MYAGENT_VENV MYAGENT_WORKSPACE MYAGENT_PYTHON MYAGENT_SCRIPT
/bin/sh -c 'cd "$1" && exec "$2" -I -B "$3"' sh "$W" "$P" "$S"
"""

_JAIL_PROBE_SCRIPT = """\
set -eu
mount --make-rprivate /
J="$MYAGENT_JAIL"
cleanup() { umount -R "$J" 2>/dev/null || true; rm -rf "$J" 2>/dev/null || true; }
trap cleanup EXIT
mkdir -p "$J"
mount -t tmpfs tmpfs "$J"
mkdir -p "$J/usr" "$J/lib" "$J/lib64" "$J/bin" "$J/proc" "$J/.old_root"
mount --bind -o ro /usr "$J/usr"
mount --bind -o ro /lib "$J/lib" 2>/dev/null || true
mount --bind -o ro /lib64 "$J/lib64" 2>/dev/null || true
mount --bind -o ro /bin "$J/bin"
mount --bind /proc "$J/proc"
cd "$J"
pivot_root "$J" "$J/.old_root"
cd /
umount -l /.old_root 2>/dev/null || true
rmdir /.old_root 2>/dev/null || true
/bin/sh -c 'echo jail-ok'
"""


def _fs_jail_works(unshare: str) -> bool:
    """一次性自检：挂载命名空间 + tmpfs 根 + bind + chroot 全链路可用（缓存）。"""
    global _FS_JAIL_OK
    if _FS_JAIL_OK is None:
        probe_ws = tempfile.mkdtemp(prefix="myagent-jail-probe-")
        jail_dir = Path(tempfile.mkdtemp(prefix=".myagent-jail-probe-"))
        try:
            probe = subprocess.run(  # noqa: S603 - fixed argv probe
                [unshare, "-r", "-n", "-m", "-p", "-f", "--mount-proc", "/bin/sh", "-c", _JAIL_PROBE_SCRIPT],
                capture_output=True,
                timeout=20,
                env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "MYAGENT_JAIL": str(jail_dir)},
            )
            _FS_JAIL_OK = probe.returncode == 0
        except Exception:
            _FS_JAIL_OK = False
        finally:
            shutil.rmtree(probe_ws, ignore_errors=True)
            shutil.rmtree(jail_dir, ignore_errors=True)  # 命名空间销毁后 tmpfs 已卸载，挂载点可删
    return _FS_JAIL_OK


def _isolation_prefix(
    isolate_net: str, isolate_fs: str, workspace: Path, script: Path, jail_dir: Path
) -> tuple[list[str], bool, list[str]]:
    """组装沙箱隔离前缀，返回 (argv 前缀, 是否启用文件系统监狱, 降级警告列表)。

    netns（-n）与文件系统监狱（-m + pivot_root bootstrap）共用一次 unshare：
    ``unshare -r [-n] [-m] [sh -c <bootstrap>]``。监狱模式下解释器与脚本路径
    由 bootstrap 经环境变量读取（见 ``_jail_env``），调用方 argv 不再追加 python；
    jail_dir 由父进程创建，退出后由父进程回收（低项）。
    """
    warnings: list[str] = []
    unshare = _unshare_path()
    want_net = isolate_net != "off"
    want_fs = isolate_fs != "off"
    if unshare is None:
        if want_net:
            if isolate_net == "on":
                raise RuntimeError(
                    "sandbox_isolate_net=on 但 `unshare -r -n` 不可用（缺 util-linux 或内核禁用 user namespaces）；"
                    "请安装 unshare / 启用 userns，或显式改为 auto/off"
                )
            warnings.append("unshare 不可用，沙箱代码将可访问宿主网络（sandbox_isolate_net=auto 降级直跑）")
            want_net = False
        if want_fs:
            if isolate_fs == "on":
                raise RuntimeError("sandbox_isolate_fs=on 但 `unshare` 不可用；请安装 util-linux 或显式改为 auto/off")
            warnings.append("unshare 不可用，沙箱仅进程级隔离（sandbox_isolate_fs=auto 降级）")
            want_fs = False
    fs_ready = False
    if want_fs and unshare is not None:
        if _fs_jail_works(unshare):
            fs_ready = True
        elif isolate_fs == "on":
            raise RuntimeError(
                "sandbox_isolate_fs=on 但文件系统监狱自检失败（挂载命名空间/绑定挂载/chroot 不可用）；"
                "请检查内核配置，或显式改为 auto/off"
            )
        else:
            warnings.append("文件系统监狱自检失败，沙箱降级为仅网络隔离（sandbox_isolate_fs=auto）")
    flags = ["-r"]
    if want_net:
        flags.append("-n")
    if fs_ready:
        # -m 挂载命名空间：监狱挂载只存在于沙箱自己的命名空间里；
        # -p -f --mount-proc：独立 pidns + 全新 /proc（只见监狱内进程，宿主
        # 进程列表不可见；子侧 atexit 的后代清理依赖它）
        flags += ["-m", "-p", "-f", "--mount-proc"]
    if not (want_net or fs_ready):
        return [], False, warnings
    if fs_ready:
        return [unshare, *flags, "/bin/sh", "-c", _JAIL_BOOTSTRAP], True, warnings
    return [unshare, *flags], False, warnings


# ───────────────────────── 隔离能力自检与 production fail-closed（全库核对七 高-1）─────────────────────────
# 实测：项目 Dockerfile 构建的镜像按 docker-compose.yml 等价参数（无 security_opt/cap_add）
# 起容器，Docker 默认 seccomp 禁止 unshare → 上方 auto 静默降级为"无隔离直跑"，仅两行
# WARNING；python_execute 内读到 /proc/1/environ 的 MYAGENT_LLM__API_KEY、看到全部数据库、
# 直连外网 200/401。python_execute 是 WRITE 级默认免审批——这条链不需要任何审批。


@dataclass(frozen=True)
class IsolationStatus:
    """当前运行环境能提供的沙箱隔离能力（只做自检，不执行用户代码）。"""

    net_mode: str
    fs_mode: str
    net: bool  # 独立网络命名空间（unshare -r -n）可用
    fs: bool  # 文件系统监狱（挂载命名空间 + pivot_root + pidns）可用

    @property
    def unmet(self) -> list[tuple[str, str]]:
        """配置要求、环境却给不了的能力：``[(模式, 名称)]``；模式 ``off`` = 不要求。"""
        out: list[tuple[str, str]] = []
        if self.net_mode != "off" and not self.net:
            out.append((self.net_mode, "独立网络命名空间（unshare -r -n）"))
        if self.fs_mode != "off" and not self.fs:
            out.append((self.fs_mode, "文件系统监狱（挂载命名空间 + pivot_root + pidns）"))
        return out


def isolation_status(isolate_net: str = "auto", isolate_fs: str = "auto") -> IsolationStatus:
    """探测走与执行路径相同的缓存（``_unshare_path`` / ``_fs_jail_works``），两处判定一致。"""
    unshare = _unshare_path()
    return IsolationStatus(
        net_mode=isolate_net,
        fs_mode=isolate_fs,
        net=isolate_net != "off" and unshare is not None,
        fs=isolate_fs != "off" and unshare is not None and _fs_jail_works(unshare),
    )


_DEGRADED_HINT = (
    "production 拒绝启动：沙箱隔离不可用——{what}。当前运行环境禁止非特权 user namespace"
    "（Docker 默认 seccomp/AppArmor、禁用 unshare 的主机均如此）；python_execute 若降级直跑，"
    "模型代码可读 API 进程环境变量（含 LLM key）与全部数据库文件并直连外网。任选其一："
    "① 在容器外层提供隔离（gVisor runsc / Firecracker 等），并显式接受降级 "
    "MYAGENT_TOOLS__SANDBOX_ALLOW_DEGRADED=true；"
    "② 给容器放行所需能力（docker-compose.yml 注释里的 cap_add/security_opt 组合或 --privileged"
    "——等于放弃容器自身的大部分隔离，见 README「Docker 部署」）；"
    "③ 摘除工具 MYAGENT_TOOLS__DISABLED=[\"python_execute\"]；"
    "④ 宿主机启用非特权 user namespace 后重启。{forced}"
)


def check_sandbox_policy(settings: Any, *, registered: bool = True) -> IsolationStatus | None:
    """启动期（build_state）与每次 python_execute 共用的隔离策略。

    production：配置要求的隔离能力不可用即拒绝（fail-closed），除非显式
    ``MYAGENT_TOOLS__SANDBOX_ALLOW_DEGRADED=true`` 接受降级；``on``（强制隔离）
    不可被该开关覆盖。非 production：仅告警——零配置可离线运行，macOS / 默认 Docker
    本就没有 unshare。``registered=False``（python_execute 已被摘除）时跳过探测。
    """
    tools = getattr(settings, "tools", None)
    net_mode = getattr(tools, "sandbox_isolate_net", "auto") if tools is not None else "auto"
    fs_mode = getattr(tools, "sandbox_isolate_fs", "auto") if tools is not None else "auto"
    if not registered or (net_mode == "off" and fs_mode == "off"):
        return None
    status = isolation_status(net_mode, fs_mode)
    if not status.unmet:
        return status
    what = "、".join(label for _, label in status.unmet)
    forced = [label for mode, label in status.unmet if mode == "on"]
    if getattr(settings, "environment", "development") == "production":
        if forced or not getattr(tools, "sandbox_allow_degraded", False):
            note = (
                " 另：sandbox_isolate_net/fs=on 是强制隔离，不接受 ALLOW_DEGRADED 覆盖——请改回 auto 或补齐环境能力。"
                if forced
                else ""
            )
            raise SandboxIsolationError(_DEGRADED_HINT.format(what=what, forced=note))
        logger.error(
            "production：沙箱隔离不可用（%s），已按 MYAGENT_TOOLS__SANDBOX_ALLOW_DEGRADED=true 显式接受降级"
            "——python_execute 将无隔离直跑（可读 API 进程可见的全部文件、可外联）",
            what,
        )
    elif forced:
        logger.warning("沙箱隔离不可用（%s）且配置为 on：python_execute 调用将报错（非 production 不阻止启动）", what)
    else:
        logger.warning("沙箱隔离不可用（%s）：python_execute 将降级直跑（仅告警，非 production 环境）", what)
    return status


def protect_process_environ() -> bool:
    """把当前（API）进程设为 non-dumpable：``prctl(PR_SET_DUMPABLE, 0)``。

    之后 ``/proc/<pid>/environ`` 等 0400 文件改归 root，同 uid 的其他进程（含降级直跑的
    沙箱）读取得到 EACCES——实测 Docker 28.1.1 uid 1000：子进程读 /proc/1/environ 由成功变为
    Permission denied。这是隔离不可用时的纵深防御：文件与网络仍无隔离，只是环境变量里的
    key 不再可读。副作用：同用户调试器 / py-spy 无法 attach。非 Linux / 调用失败返回 False。
    """
    if not sys.platform.startswith("linux"):
        return False
    try:
        import ctypes

        _PR_SET_DUMPABLE = 4
        return ctypes.CDLL(None, use_errno=True).prctl(_PR_SET_DUMPABLE, 0, 0, 0, 0) == 0
    except Exception:  # noqa: BLE001 - 纵深防御尽力而为，失败不影响启动
        return False


def _jail_env(env: dict[str, str], jail_dir: Path, workspace: Path, script: Path) -> dict[str, str]:
    """bootstrap 读取的宿主路径（全库核对六 高-1 质量复查：经环境变量、不做字符串替换）。
    非 venv 环境（系统 Python）不设 MYAGENT_VENV——/usr 绑定已覆盖解释器。"""
    env["MYAGENT_JAIL"] = str(jail_dir)
    venv = Path(sys.prefix).resolve()
    if venv != Path(sys.base_prefix).resolve():
        env["MYAGENT_VENV"] = str(venv)
    env["MYAGENT_WORKSPACE"] = str(workspace)
    env["MYAGENT_PYTHON"] = sys.executable
    env["MYAGENT_SCRIPT"] = str(script)
    return env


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


# capability 降权守卫（全库核对四 中-13）：unshare -r 的 userns 内进程保留全部
# caps（含 CAP_SYS_ADMIN），tmpfs 属 FS_USERNS_MOUNT——沙箱代码可自行 mount 无
# 配额 tmpfs（默认 size=物理内存一半）绕过中-11 的内存配额，亦可用 ctypes 直接
# 调 mount()。在用户代码执行前：逐位 drop bounding set（阻塞后续 exec 重获）、
# PR_SET_NO_NEW_PRIVS（setuid 二进制无法提权）、capset 清空
# effective/permitted/inheritable（当前进程立即失去 mount/chroot 等特权）。
# drop 需 CAP_SETPCAP，故顺序为先 bounding 后 capset；用户代码无需任何
# capability；ctypes 失败（非 userns root 等场景）静默跳过，不影响正常执行。
_CAPS_GUARD = '''
def _myagent_drop_caps():
    try:
        import ctypes as _ct

        libc = _ct.CDLL(None, use_errno=True)
        PR_SET_NO_NEW_PRIVS, PR_CAPBSET_DROP = 38, 24
        libc.prctl(PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0)
        for _cap in range(64):
            libc.prctl(PR_CAPBSET_DROP, _cap, 0, 0, 0)

        class _Header(_ct.Structure):
            _fields_ = [("version", _ct.c_uint32), ("pid", _ct.c_int32)]

        class _Data(_ct.Structure):
            _fields_ = [
                ("effective", _ct.c_uint32),
                ("permitted", _ct.c_uint32),
                ("inheritable", _ct.c_uint32),
            ]

        libc.capset(
            _ct.byref(_Header(0x19980330, 0)),
            _ct.byref(_Data(0, 0, 0)),
        )
    except Exception:  # noqa: BLE001 - 降权尽力而为，失败不影响正常代码执行
        pass

_myagent_drop_caps()
del _myagent_drop_caps
'''


def run_python(
    code: str,
    cwd: Path,
    *,
    timeout: float = 60.0,
    memory_mb: int = 1024,
    isolate_net: str = "auto",
    isolate_fs: str = "auto",
    cancel_event: threading.Event | None = None,
) -> dict:
    """Execute ``code`` in a fresh interpreter inside ``cwd``. Returns stdout/stderr/exit code.

    ``cancel_event``（全库核对七 中-7）：置位即杀进程树并返回 ``cancelled=True``——
    FunctionTool 在 await 被取消（run 取消 / 工具超时）时置位；None 表示不可取消。

    ``isolate_net``（审计 P1-2）：``auto`` —— 有可用 unshare 时在独立网络命名空间
    运行（沙箱代码无法外联，包括 127.0.0.1/云元数据），不可用则降级直跑；
    ``on`` —— 强制隔离，unshare 不可用即报错；``off`` —— 不隔离（旧行为）。
    ``isolate_fs``（全库核对一 高-2）：``auto`` —— 挂载命名空间 + tmpfs 根 + bind 镜像
    的文件系统监狱，宿主任意路径不可见，自检失败降级为仅网络隔离；``on`` 强制；
    ``off`` 仅网络隔离。
    """
    cwd.mkdir(parents=True, exist_ok=True)
    fd, script_path = tempfile.mkstemp(prefix="run_", suffix=".py", dir=cwd)
    os.close(fd)  # 只需路径——丢弃 fd 会随每次执行累积到 EMFILE（全库核对四 中-16）
    script = Path(script_path)
    script.write_text(
        _limits_script(cpu=max(1, int(timeout)), mem=memory_mb * 1024 * 1024, fsize=50 * 1024 * 1024)
        + _SURVIVOR_GUARD
        + _CAPS_GUARD
        + "\nimport sys\nsys.argv = ['sandbox']\n"
        + code,
        encoding="utf-8",
    )
    try:
        # 监狱根目录由父进程创建（全库核对六 低项）：命名空间内 mktemp + trap 清理
        # 从来清不掉宿主挂载点（pivot 后 "$J" 即新根）——进程退出、命名空间销毁、
        # tmpfs 卸载之后由父进程 rmtree。
        jail_dir = Path(tempfile.mkdtemp(prefix=".myagent-jail-"))
        prefix, jailed, degraded = _isolation_prefix(isolate_net, isolate_fs, cwd, script, jail_dir)
        for message in degraded:
            logger.warning("%s", message)
        if not jailed:
            shutil.rmtree(jail_dir, ignore_errors=True)  # 未启用监狱：目录立即回收
        # 监狱模式下 bootstrap 内部已携带 chroot + python -I -B script
        argv = [*prefix] if jailed else [*prefix, sys.executable, "-I", "-B", str(script)]
        env = _child_env(cwd)
        if jailed:
            _jail_env(env, jail_dir, cwd, script)
        else:
            # 无 pidns：套收割包装器（孤儿收养 + 补杀，见 _REAPER_WRAPPER）
            argv = [sys.executable, "-I", "-S", "-c", _REAPER_WRAPPER, *argv]
        process = subprocess.Popen(  # noqa: S603 - fixed argv, user code lives in the file
            argv,
            cwd=cwd,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,  # own process group → kill children too
        )
    except Exception:
        script.unlink(missing_ok=True)
        raise
    try:
        # 读侧字节上限（全库核对六 中-4）：communicate() 无上限地读完整个管道，
        # stdout 300MB 的模型代码让 API 进程峰值内存 +859MB，截断发生在物化之后。
        # 两个读线程各自累计，超过上限即置位并停止读取；由外层杀进程收场
        # （写满的管道读端停止后子进程 write 阻塞/收到 EPIPE）。
        overflow = threading.Event()
        out_parts: list[str] = []
        err_parts: list[str] = []
        readers = [
            threading.Thread(target=_read_bounded, args=(process.stdout.fileno(), out_parts, overflow), daemon=True),
            threading.Thread(target=_read_bounded, args=(process.stderr.fileno(), err_parts, overflow), daemon=True),
        ]
        for reader_thread in readers:
            reader_thread.start()
        # 三种收场：正常退出 / 读侧溢出 / 墙钟到期——溢出时子进程多半阻塞在
        # write 上（读端已停止），必须主动杀而不能等它退出（实测干等满 timeout）。
        # 孤儿收场不在这里轮询：监狱模式 pidns 随 init 退出清空，降级模式由包装器收割。
        deadline = time.monotonic() + timeout + 5
        cancelled = False
        while process.poll() is None:
            if overflow.is_set():
                _kill_tree(process)
                with contextlib.suppress(Exception):
                    process.wait(timeout=5)
                limit_mb = _MAX_PIPE_BYTES // 1024 // 1024
                err_parts.append(f"\n[myagent] output exceeded the capture limit ({limit_mb}MB); terminated")
                break
            if time.monotonic() > deadline:
                _kill_tree(process)
                with contextlib.suppress(Exception):
                    process.wait(timeout=5)
                err_parts.append(f"\n[myagent] execution timed out after {timeout}s")
                break
            # 四种收场（全库核对七 中-7 新增取消）：等待用 Event.wait 而非 sleep——溢出/取消
            # 置位即刻醒来；原先 50ms 轮询只看溢出与墙钟，run 取消后线程与子进程照跑。
            if cancel_event is not None and cancel_event.wait(0.05):
                _kill_tree(process)
                with contextlib.suppress(Exception):
                    process.wait(timeout=5)
                err_parts.append("\n[myagent] execution cancelled (run cancelled or tool timeout)")
                cancelled = True
                break
            overflow.wait(0.05)
        # 进程树已收场 → 管道写端全部关闭 → 读线程见 EOF 退出；之后才关 fd。
        # 仍有后代持有管道的病态情形：不 close 正被读的 fd（留一条告警，让线程自便）。
        for reader_thread in readers:
            reader_thread.join(timeout=5)
        for stream, reader_thread in zip((process.stdout, process.stderr), readers, strict=True):
            if reader_thread.is_alive():
                logger.warning("sandbox pipe reader did not reach EOF; leaving fd %d open", stream.fileno())
            else:
                with contextlib.suppress(OSError):
                    stream.close()
        out, err = "".join(out_parts), "".join(err_parts)
    finally:
        script.unlink(missing_ok=True)
        shutil.rmtree(jail_dir, ignore_errors=True)  # 命名空间已随进程销毁，挂载点可删（低项）
    # RLIMIT_CPU may kill a compute-bound child before the wall clock does.
    # 三种死亡形态：直接信号死亡（非 pidns）；unshare 包装层转成的 128+N；
    # pidns 下子进程 handler 主动退出（sandbox.py 的 SIGXCPU handler，exit 99）。
    cpu_limited = (
        process.returncode == -signal.SIGXCPU
        or process.returncode == 128 + signal.SIGXCPU
        or "[myagent] CPU limit exceeded" in err
    )
    if cpu_limited:
        err += f"\n[myagent] terminated by the CPU limit ({int(timeout)}s)"
    wall_timed_out = "[myagent] execution timed out" in err
    return {
        "stdout": out,
        "stderr": err,
        "exit_code": process.returncode,
        "timed_out": wall_timed_out or cpu_limited,
        "cpu_limited": cpu_limited,
        "cancelled": cancelled,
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


def _workspace_usage_bytes(cwd: Path) -> int:
    """工作区总字节数（中-15 的配额前置检查用；大目录 rglob 有成本，但仅每次
    python_execute 前一次，可接受）。"""
    if not cwd.exists():
        return 0
    total = 0
    for path in cwd.rglob("*"):
        with contextlib.suppress(OSError):
            if path.is_file():
                total += path.stat().st_size
    return total


@tool(
    risk_level=RiskLevel.WRITE,
    category="code",
    timeout_s=90,
    annotations=ToolAnnotations(open_world_hint=False),
    executor=_SANDBOX_EXECUTOR,  # 专用有界线程池（中-6）：不与 calculator/嵌入等同步工具抢默认池
)
def python_execute(code: str, ctx: ToolContext = None) -> ToolResult:  # type: ignore[assignment]
    """Run Python code in an isolated sandbox (pandas, numpy, matplotlib available).
    Files can be read/written in the workspace; print() output is returned."""
    root = sandbox_root(ctx)
    settings = ctx.services.settings if ctx.services else None
    # 顺手清理空闲超时的工作区（全库核对三 低-17 接线；全库核对六 中-6 改空闲
    # 时长淘汰——"最旧 N 个"口径可被刷目录挤掉活跃会话的工作区）。
    with contextlib.suppress(Exception):
        retention = getattr(getattr(settings, "tools", None), "sandbox_workspace_retention_hours", 24) if settings else 24
        removed = clean_workspace(root.parent, max_age_hours=float(retention or 0))
        if removed:
            logger.info("cleaned %d idle sandbox workspace(s) under %s", removed, root.parent)
    timeout = float(settings.tools.python_timeout) if settings else 60.0
    # duck-typed：旧 Settings 快照可能没有该字段（AGENTS 约定）
    tools_settings = getattr(settings, "tools", None) if settings else None
    isolate_net = getattr(tools_settings, "sandbox_isolate_net", "auto") if settings else "auto"
    isolate_fs = getattr(tools_settings, "sandbox_isolate_fs", "auto") if settings else "auto"
    # production fail-closed（全库核对七 高-1）：隔离不可用且未显式接受降级时拒绝执行——
    # 启动期 build_state 已拒绝，这里兜住未经 build_state 组装的调用方与启动后能力变化。
    if settings is not None and getattr(settings, "environment", "development") == "production":
        try:
            check_sandbox_policy(settings)
        except SandboxIsolationError as exc:
            return ToolResult(
                output=f"[myagent] {exc.message}",
                success=False,
                error="sandbox isolation unavailable in production",
                metadata={"sandbox_isolation": "unavailable"},
            )
    # 工作区总量配额（全库核对四 中-15）：fail-closed——超配额拒绝执行并提示清理。
    # 已知残余：RLIMIT_FSIZE 只限单文件、检查在运行前，单次执行内敌意代码仍可写满
    # 磁盘（内核对 bind 无总量配额）；强对抗多租户需容器级隔离。
    quota_mb = getattr(tools_settings, "sandbox_workspace_quota_mb", 512) if settings else 512
    used = _workspace_usage_bytes(root)
    if quota_mb and quota_mb > 0 and used > quota_mb * 1024 * 1024:
        return ToolResult(
            output=(
                f"[myagent] workspace quota exceeded: {used / 1024 / 1024:.1f} MB in use, "
                f"limit {quota_mb} MB. Clean up files in the workspace and retry."
            ),
            success=False,
            error="workspace quota exceeded",
            metadata={"quota_mb": quota_mb, "used_bytes": used},
        )
    before = _snapshot(root)
    result = run_python(
        code,
        root,
        timeout=timeout,
        isolate_net=isolate_net,
        isolate_fs=isolate_fs,
        cancel_event=current_cancel_event(),  # run 取消 / 工具超时即杀在途沙箱（中-7）
    )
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
        metadata={
            "exit_code": result["exit_code"],
            "timed_out": result["timed_out"],
            **({"cancelled": True} if result.get("cancelled") else {}),
        },
    )


def _last_activity(path: Path, cutoff: float) -> float:
    """目录树里最新的 mtime；一旦发现不早于 cutoff 的活动即提前返回。

    嵌套工作区（全库核对七 低项）：租户式 subject `acme/bob` 的工作区是 root/acme/bob，
    子目录内的活动不更新父目录 mtime——只看顶层目录会把正在使用的 acme/bob 当空闲清掉。
    不跟随符号链接（沙箱里可植入指向大目录的链接拖慢清理，也不是工作区自身的活动）。
    """
    newest = path.stat().st_mtime
    if newest >= cutoff:
        return newest
    stack = [path]
    while stack:
        current = stack.pop()
        try:
            entries = list(os.scandir(current))
        except OSError:
            continue
        for entry in entries:
            try:
                modified = entry.stat(follow_symlinks=False).st_mtime
            except OSError:
                continue
            if modified > newest:
                newest = modified
                if newest >= cutoff:
                    return newest
            if entry.is_dir(follow_symlinks=False):
                stack.append(Path(entry.path))
    return newest


def clean_workspace(root: Path, *, max_age_hours: float = 24.0) -> int:
    """Delete workspaces idle beyond the retention window（全库核对六 中-6）。

    原实现按目录 mtime 淘汰"最旧的 N 个"——viewer 用 list_dir 刷 51 个新目录
    即可把活跃会话的工作区挤进淘汰区（实测受害会话的产物被删除、随后读取报
    FileNotFoundError）。改为空闲时长淘汰：目录 mtime 早于保留期才删。
    python_execute 每次执行都会在工作区创建/删除运行脚本，活跃会话的目录
    mtime 天然新鲜；max_age_hours<=0 表示不清理。
    空闲判定取整个目录树的最新 mtime（全库核对七 低项）：嵌套工作区只在子目录内活动时
    父目录 mtime 不变，原实现 2 天后即删掉正在使用的 acme/bob。顶层 mtime 已新鲜时
    不遍历（常见路径零额外开销）。
    """
    if not root.exists() or max_age_hours <= 0:
        return 0
    cutoff = time.time() - max_age_hours * 3600
    removed = 0
    for directory in root.iterdir():
        if not directory.is_dir():
            continue
        with contextlib.suppress(OSError):
            if _last_activity(directory, cutoff) >= cutoff:
                continue
        shutil.rmtree(directory, ignore_errors=True)
        removed += 1
    return removed


__all__ = ["clean_workspace", "python_execute", "run_python"]
