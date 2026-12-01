"""第六轮全库核对回归测试（条目编号对应 list.md「第六轮」，2026-12-01）。

每条对应第六轮清单一个编号；复现口径与该轮审查脚本一致（/tmp/audit6/），全部离线。
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

from myagent.security.permissions import Principal

# ───────────────────────── 高-1：工作区目录名白名单 ─────────────────────────


def test_workspace_name_sanitized(settings):
    """高-1：subject 含路径别名/引号元字符时目录名落哈希，不再别名越权或注入 bootstrap。"""
    from myagent.runtime.services import AppServices, _safe_workspace_name

    services = SimpleNamespace(settings=settings)
    root = settings.sandbox_dir.resolve()

    # 路径别名：'x/..' 原先解析后恰为沙箱根（read_file 越界读到他会话）
    ws = AppServices.workspace_for(services, "subject-x/..")
    assert ws != root and root in ws.parents
    assert "/" not in ws.name and ".." not in ws.name

    # 引号注入：原先字符串替换进 sh -c 双引号可在宿主侧执行命令
    evil = 'subject-q"; cat /etc/hostname > /tmp/pwned; echo "'
    ws2 = AppServices.workspace_for(services, evil)
    assert '"' not in ws2.name and ";" not in ws2.name and root in ws2.parents

    # 正常会话 id 原样保留（行为不变）
    assert AppServices.workspace_for(services, "sess_abc-123").name == "sess_abc-123"
    assert _safe_workspace_name("subject-alice") == "subject-alice"


def test_python_execute_with_malicious_subject(settings):
    """高-1 黑盒：恶意 subject 直调 python_execute 正常执行且工作区目录名安全。"""
    from myagent.core.tools.base import ToolContext
    from myagent.runtime.services import AppServices
    from myagent.tools import sandbox

    services = SimpleNamespace(settings=settings)
    ctx = ToolContext(
        principal=Principal(subject='q"; id; echo "', roles=frozenset({"editor"})),
        user_id='q"; id; echo "',
        services=SimpleNamespace(settings=settings, workspace_for=lambda sid: AppServices.workspace_for(services, sid)),
    )
    result = sandbox.python_execute.run  # type: ignore[attr-defined]
    r = asyncio.run(result({"code": "print('user code ran')"}, ctx))
    assert r.success, r.output
    assert "user code ran" in r.output
    # 工作区目录名不含任何 shell 元字符
    dirs = [p.name for p in settings.sandbox_dir.iterdir()]
    assert dirs and all('"' not in d and ";" not in d and "/" not in d for d in dirs)
