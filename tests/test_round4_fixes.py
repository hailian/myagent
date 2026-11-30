"""第四轮全库核对（list.md）回归测试。

每条对应 list.md 一个编号；复现口径与该轮审查脚本一致，全部离线。
"""

from __future__ import annotations

import asyncio
import json
import socket
import time
from typing import Any

import pytest

from myagent.core.agents.spec import AgentSpec
from myagent.core.llm.fake import turn
from myagent.core.runtime.runner import RunStatus
from myagent.core.tools.base import RiskLevel, tool
from myagent.core.types import Role
from myagent.tools import builtin

from .test_agent_kernel import make_kernel
from .test_tools import _ctx  # noqa: F401  复用工具层同款构造；settings 夹具来自 conftest

# ───────────────────────── 高-1：SSRF 钉住解析必须来自通过校验的同一份解析 ─────────────────────────


async def test_ssrf_pin_uses_the_checked_resolution(settings, monkeypatch):
    """钉进 connect 的地址必须与通过私网校验的解析同源（TTL-0 rebinding 窗口）。

    修复前：check_host 校验解析#1（公网，通过），随后独立解析#2（rebinding 为
    私网）的首址被原样钉进 connect——两次解析、钉住未校验的那次。修复后一跳
    只解析一次，钉住地址 == 通过校验的同一份解析的首址。
    """
    resolutions = iter([["93.184.216.34"], ["127.0.0.1"]])
    resolve_calls: list[str] = []
    pinned: list[str] = []

    def fake_resolve(host: str) -> list[str]:
        resolve_calls.append(host)
        try:
            return next(resolutions)
        except StopIteration:
            return ["127.0.0.1"]

    class RecordingPinnedTransport(builtin._PinnedTransport):
        def __init__(self, ip: str) -> None:
            pinned.append(ip)
            super().__init__(ip)

    monkeypatch.setattr(builtin, "_resolve", fake_resolve)
    monkeypatch.setattr(builtin, "_PinnedTransport", RecordingPinnedTransport)
    await builtin.http_request.run({"url": "http://rebind.example/internal"}, _ctx(settings))
    # 修复关键断言：一跳恰好解析一次；钉住的正是通过校验的那份解析的首址。
    # （修复前 resolve_calls 会有 2 次、pinned 为 "127.0.0.1"——rebinding 命中。）
    assert resolve_calls == ["rebind.example"] and pinned == ["93.184.216.34"]


async def test_ssrf_pin_private_resolution_blocked_before_connect(settings, monkeypatch):
    """解析结果含私网地址时在连接前拦截（校验与钉住同源后的必然行为）。"""
    monkeypatch.setattr(builtin, "_resolve", lambda host: ["127.0.0.1"])
    result = await builtin.http_request.run({"url": "http://rebind.example/internal"}, _ctx(settings))
    assert result.success is False and "SSRF" in result.output


async def test_ssrf_pin_single_public_resolution_round_trip(settings, monkeypatch):
    """一致的公网解析照常钉住并完成请求（MockTransport 覆盖真实连接）。"""
    import httpx2 as httpx

    calls: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        return httpx.Response(200, json={"ok": True})

    transport = httpx.MockTransport(handler)
    original = httpx.AsyncClient
    monkeypatch.setattr(builtin, "_resolve", lambda host: ["93.184.216.34"])
    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **kw: original(transport=transport, **{k: v for k, v in kw.items() if k != "transport"})
    )
    result = await builtin.http_request.run({"url": "https://api.example.com/v1/x"}, _ctx(settings))
    assert result.success and result.data == {"status": 200, "content_type": "application/json"}
    assert calls == ["https://api.example.com/v1/x"]


async def test_ssrf_pin_allowed_host_still_uses_system_resolution(settings, monkeypatch):
    """允许清单内的主机不解析不钉住（管理员显式信任），直达本地服务。"""
    seen: dict[str, Any] = {}

    def fake_resolve(host: str) -> list[str]:
        seen["resolved"] = host
        return ["127.0.0.1"]

    monkeypatch.setattr(builtin, "_resolve", fake_resolve)
    settings.tools.http_allowed_hosts = ["internal.corp"]
    result = await builtin.http_request.run(
        {"url": "http://internal.corp:1/x"}, _ctx(settings)
    )
    # allowed 主机不触发解析（seen 为空）；连接失败是网络层的自然失败，不能是 SSRF 拦截
    assert "resolved" not in seen
    assert result.success is False and "SSRF" not in result.output


def test_check_host_allowed_hosts_still_skips_resolution(monkeypatch):
    """check_host 对允许清单内主机保持早退语义（不解析）。"""
    def fake_resolve(host: str) -> list[str]:
        raise AssertionError(f"allowed host '{host}' must not resolve")

    monkeypatch.setattr(builtin, "_resolve", fake_resolve)
    builtin.check_host("internal", ["internal"])  # 不抛即通过
    monkeypatch.setattr(builtin, "_resolve", lambda host: (_ for _ in ()).throw(socket.gaierror(8, "no such host")))
    with pytest.raises(ValueError, match="cannot resolve"):
        builtin.check_host("missing-host")


# ───────────────────────── 高-2：评测集名白名单 + 422 input 回显截断 ─────────────────────────


def test_eval_dataset_name_pattern_blocks_traversal():
    """dataset 参数只接受数据集名字符——"../evil" 与绝对路径在请求校验层即 422，
    不再进入 resolve_asset 的路径拼接（修复前可读宿主任意 .json）。"""
    from pydantic import ValidationError

    from myagent.server.routers import EvalRunRequest

    for bad in ("../evil", "/abs/path/evil", "a/b", "..", "x y", ""):
        with pytest.raises(ValidationError):
            EvalRunRequest(dataset=bad)
    assert EvalRunRequest(dataset="smoke").dataset == "smoke"
    assert EvalRunRequest(dataset="customer_service").dataset == "customer_service"


async def test_eval_traversal_and_input_echo(tmp_path):
    """黑盒：穿越名 → 422 且不触碰文件系统；顶层非 dict 数据集 → 422 且 details
    的 input 回显截断（修复前整个文件内容经 errors[0].input 原样回显）。"""
    from .test_round3_fixes import _r3_live_server

    datasets = tmp_path / "datasets"
    datasets.mkdir()
    # 顶层数组 + 尾部哨兵：input 回显若不截断，哨兵将出现在响应体里
    payload = [{"pad": "x" * 150} for _ in range(3)] + [{"secret": "TOPSECRET-VALUE"}]
    (datasets / "evil.json").write_text(json.dumps(payload), encoding="utf-8")
    outside = tmp_path / "outside.json"
    outside.write_text('{"marker": "OUTSIDE-LEAK"}', encoding="utf-8")

    async with _r3_live_server(tmp_path, examples_dir_set=True) as http:
        headers = {"X-API-Key": "r3-editor-key"}
        for bad in ("../outside", "../../etc/passwd", str(outside)):
            r = await http.post("/api/v1/evals/run", headers=headers, json={"dataset": bad})
            assert r.status_code == 422, f"{bad}: {r.status_code} {r.text}"
            assert "OUTSIDE-LEAK" not in r.text
        r = await http.post("/api/v1/evals/run", headers=headers, json={"dataset": "evil"})
        assert r.status_code == 422, r.text
        assert "TOPSECRET-VALUE" not in r.text, "422 明细不得回显整个文件内容"
        body = r.json()["error"]["details"]
        assert body["errors"] and all(len(str(e.get("input", ""))) <= 200 for e in body["errors"])


# ───────────────────────── 高-3：fanout 停车/取消后不得留下孤儿兄弟任务 ─────────────────────────


@tool(description="慢工具（0.8s，占用 worker 线程）", risk_level=RiskLevel.READ, name="slow_tool")
def _slow_tool() -> str:
    time.sleep(0.8)
    return "slow done"


async def test_fanout_parking_converges_sibling_tasks(settings):
    """一个专家撞审批门停车时，其余并发专家必须先被取消收敛再上抛——修复前
    兄弟成为孤儿：停车（乃至取消）后继续执行工具、发起 LLM 调用，且再次撞审批门
    会覆盖停车快照。脚本顺序无关：两个兄弟的首轮分别是慢工具与退款（审批门），
    无论谁先消费哪一轮，都恰好一个停车、另一个在慢工具中被取消，第 4 轮报告
    （孤儿的后续 LLM 调用）永远不被消费。"""
    kb = AgentSpec(name="kb_qa", mode="react", system_prompt="知识库助手", max_steps=3)
    cs = AgentSpec(name="customer_service", mode="react", system_prompt="客服助手", max_steps=3)
    supervisor = AgentSpec(
        name="sup", mode="supervisor", system_prompt="主管", subagents=["kb_qa", "customer_service"], max_steps=8
    )
    runner, llm = make_kernel(
        [
            turn(content=json.dumps({"fanout": [{"agent": "kb_qa"}, {"agent": "customer_service"}]}, ensure_ascii=False)),
            turn(tool_calls=[("slow_tool", {})]),  # 兄弟甲：进入慢工具
            turn(tool_calls=[("process_refund", {"order_id": "ORD-1", "amount": 1.0})]),  # 兄弟乙：撞审批门
            turn(content="孤儿兄弟的后续报告（修复后不应被消费）"),
        ],
        settings,
        specs=[supervisor, kb, cs],
        extra_tools=(_slow_tool,),
    )
    session = await runner.create_session("alice", "sup")
    run = await runner.start_run(session.id, "查政策并退款 ORD-1", wait=True)
    assert run.status is RunStatus.WAITING_APPROVAL and run.pending_call is not None
    assert run.pending_call.name == "process_refund"
    # 停车恰好消费 3 轮（决策 + 两个兄弟首轮）；快照标记 fanout 且转写可恢复
    assert len(llm.calls) == 3
    stored = await runner.store.get_session(session.id)
    snapshot = (stored.scratchpad or {}).get("supervisor") if isinstance(stored.scratchpad, dict) else None
    assert snapshot and snapshot["inflight"]["fanout"] is True
    assert snapshot["inflight"]["agent"] in {"kb_qa", "customer_service"}
    # 取消停车 run：收敛窗口之后不得再有任何 LLM 调用（修复前孤儿兄弟会消费第 4 轮）
    assert await runner.request_cancel(run.id) is True
    await asyncio.sleep(1.2)  # 慢工具（0.8s）完成+报告调用的时间——孤儿若存在必在此窗口出现
    assert len(llm.calls) == 3, f"取消后出现孤儿 LLM 调用：{len(llm.calls)}"
    final = await runner.get_run(run.id)
    assert final.status is RunStatus.CANCELLED


async def test_fanout_run_level_cancel_converges_all_siblings(settings):
    """run 级取消命中 fanout 等待段时，全部在途兄弟一并收敛——不留孤儿继续执行。"""
    kb = AgentSpec(name="kb_qa", mode="react", system_prompt="知识库助手", max_steps=3)
    cs = AgentSpec(name="customer_service", mode="react", system_prompt="客服助手", max_steps=3)
    supervisor = AgentSpec(
        name="sup", mode="supervisor", system_prompt="主管", subagents=["kb_qa", "customer_service"], max_steps=8
    )
    runner, llm = make_kernel(
        [
            turn(content=json.dumps({"fanout": [{"agent": "kb_qa"}, {"agent": "customer_service"}]}, ensure_ascii=False)),
            turn(tool_calls=[("slow_tool", {})], delay=0.2),  # 两个兄弟都在慢工具里
            turn(tool_calls=[("slow_tool", {})], delay=0.2),
            turn(content="不该被消费"),
        ],
        settings,
        specs=[supervisor, kb, cs],
        extra_tools=(_slow_tool,),
    )
    session = await runner.create_session("alice", "sup")
    run = await runner.start_run(session.id, "并行查询", wait=False)
    await asyncio.sleep(0.35)  # 决策完成、两个兄弟都进入慢工具
    assert len(llm.calls) == 3
    assert await runner.request_cancel(run.id) is True
    for _ in range(100):
        final = await runner.get_run(run.id)
        if final.status not in (RunStatus.RUNNING, RunStatus.WAITING_APPROVAL):
            break
        await asyncio.sleep(0.05)
    assert final.status is RunStatus.CANCELLED
    await asyncio.sleep(1.0)
    assert len(llm.calls) == 3, f"取消后兄弟仍在发起 LLM 调用：{len(llm.calls)}"


# ───────────────────────── 高-4：批准执行的结果立即落会话（恢复失败/取消不留悬空请求） ─────────────────────────


async def _park_then_approve(settings, spec):
    """停车 → 批准 → 恢复 run 因 max_steps 预算立即失败的公共路径，返回 (runner, session, run)。"""
    from .test_agent_kernel import turn as kturn
    from .test_round3_fixes import _wait_park, _wait_terminal

    runner, _llm = make_kernel(
        [kturn(tool_calls=[("process_refund", {"order_id": "ORD-1", "amount": 99})])],
        settings,
        specs=[spec],
    )
    session = await runner.create_session("alice", spec.name)
    run = await runner.start_run(session.id, "退款 ORD-1")
    run = await _wait_park(runner, run.id)
    run = await runner.decide_approval(run.id, "approve")
    return runner, session, await _wait_terminal(runner, run.id)


async def test_approved_tool_result_persisted_when_resume_fails(settings):
    """批准执行后恢复 run 收尾前失败：已执行的危险工具结果必须已在会话历史里——
    修复前结果只在内存 state，失败路径不落会话，历史留悬空 tool_call 请求，
    后续 run 的模型按 sanitize 占位提示会重新发起已执行的退款。"""
    spec = AgentSpec(name="cs", mode="react", system_prompt="客服", max_steps=1)  # 恢复后步数预算即超 → failed
    runner, session, run = await _park_then_approve(settings, spec)
    assert run.status is RunStatus.FAILED and run.pending_call is None
    pending_id = run.events and next(
        (e.data.get("tool_call_id") for e in run.events if e.type == "approval.required"), None
    )
    stored = await runner.get_session(session.id)
    tool_msgs = [m for m in stored.messages if m.role is Role.TOOL]
    assert any(
        m.tool_call_id == pending_id and "已退款" in (m.content or "") for m in tool_msgs
    ), f"已执行工具结果未落会话：{[m.role.value for m in stored.messages]}"


async def test_deny_closure_message_persisted_when_resume_fails(settings):
    """deny 闭合消息同样立即落会话（高-4 同源）——恢复 run 失败时拒绝语义不得只留在内存。"""
    from .test_agent_kernel import turn as kturn
    from .test_round3_fixes import _wait_park, _wait_terminal

    spec = AgentSpec(name="cs", mode="react", system_prompt="客服", max_steps=1)
    runner, _llm = make_kernel(
        [kturn(tool_calls=[("process_refund", {"order_id": "ORD-1", "amount": 99})])],
        settings,
        specs=[spec],
    )
    session = await runner.create_session("alice", spec.name)
    run = await runner.start_run(session.id, "退款 ORD-1")
    run = await _wait_park(runner, run.id)
    pending_id = run.pending_call.id
    run = await runner.decide_approval(run.id, "deny")
    run = await _wait_terminal(runner, run.id)
    assert run.status is RunStatus.FAILED
    stored = await runner.get_session(session.id)
    closure = [m for m in stored.messages if m.role is Role.TOOL and m.tool_call_id == pending_id]
    assert closure and "用户拒绝了该操作" in closure[-1].content, "deny 闭合消息未落会话"
