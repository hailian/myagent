"""第六轮全库核对回归测试（条目编号对应 list.md「第六轮」，2026-12-01）。

每条对应第六轮清单一个编号；复现口径与该轮审查脚本一致（/tmp/audit6/），全部离线。
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

from myagent.core.agents.spec import AgentSpec
from myagent.core.llm.fake import turn
from myagent.core.runtime.runner import RunStatus
from myagent.security.permissions import Principal

from .test_agent_kernel import REACT_SPEC, make_kernel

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


# ───────────────────────── 高-2：supervisor 空子代理快速失败 ─────────────────────────


async def test_start_run_supervisor_without_subagents_leaves_no_rows(settings):
    """高-2：空子代理在 create_run/用户消息落库**之前**抛错——不再留下孤儿 running run。"""
    from .test_agent_kernel import make_kernel

    sup = AgentSpec(name="sup", mode="supervisor", system_prompt="主管", use_memory=False, subagents=[])
    runner, _ = make_kernel([], settings, specs=[sup])

    session = await runner.create_session("alice", "sup")
    try:
        await runner.start_run(session.id, "你好")
        raise AssertionError("start_run should have raised ValueError")
    except ValueError as exc:
        assert "sub-agent" in str(exc)
    # 不留用户消息；修复前 run 行已落库且 request_cancel 返回 False（孤儿 running）
    assert (await runner.get_session(session.id)).messages == []


def test_apply_assets_rejects_empty_supervisor_subagents(settings, tmp_path, caplog):
    """高-2：热加载把 supervisor 的 subagents 改成空列表时拒绝该字段并告警（与未知名字同口径）。"""
    import logging

    from myagent.core.agents.spec import build_registry

    yaml = tmp_path / "agents.yaml"
    yaml.write_text("agents:\n  supervisor:\n    subagents: []\n", encoding="utf-8")
    with caplog.at_level(logging.WARNING, logger="myagent.core.agents.spec"):
        reg = build_registry(assets_path=yaml)
    sup = reg.get("supervisor")
    assert sup.subagents == ["customer_service", "kb_qa", "data_analyst", "office"]
    assert any("subagent" in r.message.lower() or "子代理" in r.message for r in caplog.records)


# ───────────────────────── 中-8：停车取消的终态事件落 run_events ─────────────────────────


async def test_cancel_parked_persists_terminal_event(settings):
    """中-8：停车 run 被取消后，run.cancelled 必须出现在 run.events（重放通道可见）。"""
    script = [
        turn(tool_calls=[("process_refund", {"order_id": "ORD-1", "amount": 1.0})]),
        turn(content="done"),
    ]
    runner, _ = make_kernel(script, settings, specs=[REACT_SPEC])
    session = await runner.create_session("alice", "cs")
    run = await runner.start_run(session.id, "退款", wait=True)
    assert run.status is RunStatus.WAITING_APPROVAL

    assert await runner.request_cancel(run.id)
    stored = await runner.get_run(run.id)
    assert stored.status is RunStatus.CANCELLED
    types_ = [e.type for e in stored.events]
    assert "run.cancelled" in types_, types_
    # seq 连续：终态帧排在停车事件（approval.required）之后
    cancelled = next(e for e in stored.events if e.type == "run.cancelled")
    approval = next(e for e in stored.events if e.type == "approval.required")
    assert cancelled.seq > approval.seq
