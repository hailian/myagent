"""第四轮全库核对回归测试（条目编号对应 todo.md「全库核对第四轮」节）。

每条对应第四轮清单一个编号；复现口径与该轮审查脚本一致，全部离线。
"""

from __future__ import annotations

import asyncio
import json
import socket
import threading
import time
from copy import deepcopy
from pathlib import Path
from typing import Any

import pytest

from myagent.core.agents.spec import AgentSpec
from myagent.core.llm.fake import turn
from myagent.core.runtime.runner import RunStatus
from myagent.core.tools.base import RiskLevel, tool
from myagent.core.types import Role
from myagent.tools import builtin, sandbox, sql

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


def test_pinned_resolution_allowed_hosts_still_skip_resolution(monkeypatch):
    """_resolve_pinned 对允许清单内主机保持早退语义（不解析；check_host 已移除）。"""

    def fake_resolve(host: str) -> list[str]:
        raise AssertionError(f"allowed host '{host}' must not resolve")

    monkeypatch.setattr(builtin, "_resolve", fake_resolve)
    assert builtin._resolve_pinned("internal", ("internal",)) is None  # 不抛即通过
    monkeypatch.setattr(builtin, "_resolve", lambda host: (_ for _ in ()).throw(socket.gaierror(8, "no such host")))
    with pytest.raises(ValueError, match="cannot resolve"):
        builtin._resolve_pinned("missing-host", ())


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


async def test_eval_bad_json_and_unknown_agent_422(tmp_path):
    """中-10：文件存在但不是合法 JSON → 422 信封（修复前 500 internal_error，
    3b8249d 只映射了 schema 非法那一半）；低-28：数据集用例引用未知 agent →
    422（修复后端任务里裸 KeyError → 500），body 级未知 agent → 422 而非 200 空报告。"""
    from myagent.errors import InvalidInputError
    from myagent.evals.dataset import EvalDataset

    bad_file = tmp_path / "not-json.json"
    bad_file.write_text('{"name": "x", "cases": [}', encoding="utf-8")
    with pytest.raises(InvalidInputError, match="not valid JSON"):
        EvalDataset.load(bad_file)

    from .test_round3_fixes import _r3_live_server

    datasets = tmp_path / "datasets"
    datasets.mkdir()
    (datasets / "broken.json").write_text("not json at all {{{", encoding="utf-8")
    (datasets / "ghost.json").write_text(
        json.dumps({"name": "g", "cases": [{"id": "c1", "query": "hi", "agent": "ghost-agent"}]}), encoding="utf-8"
    )
    async with _r3_live_server(tmp_path, examples_dir_set=True) as http:
        headers = {"X-API-Key": "r3-editor-key"}
        # body 级未知 agent 预检需要一个存在且合法的数据集（夹具 examples_dir 指向 tmp）
        smoke_src = Path(__file__).resolve().parents[1] / "datasets" / "smoke.json"
        (tmp_path / "datasets" / "smoke.json").write_text(smoke_src.read_text(encoding="utf-8"), encoding="utf-8")
        r = await http.post("/api/v1/evals/run", headers=headers, json={"dataset": "broken"})
        assert r.status_code == 422 and r.json()["error"]["code"] == "invalid_input", r.text
        assert "not valid JSON" in r.json()["error"]["message"]
        r = await http.post("/api/v1/evals/run", headers=headers, json={"dataset": "ghost"})
        assert r.status_code == 422, r.text
        assert "ghost-agent" in r.json()["error"]["message"]
        r = await http.post("/api/v1/evals/run", headers=headers, json={"dataset": "smoke", "agent": "no-such"})
        assert r.status_code == 422, r.text
        assert "unknown agent" in r.json()["error"]["message"]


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
        # 中-10 后校验错误由 EvalDataset.load 统一映射：errors 为截断的消息列表（无 input 回显）
        assert body["errors"] and all(isinstance(e, str) and len(e) <= 200 for e in body["errors"])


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


# ───────────────────────── 中-5：并发收尾不得抹掉停车 run 的恢复快照 ─────────────────────────


class _DBLikeStore:
    """复刻 DB 仓储语义：get_session 每次返回深拷贝（无共享对象），save_session 落库。"""

    def __init__(self) -> None:
        self.rows: dict[str, Any] = {}

    async def get_session(self, session_id):
        row = self.rows.get(session_id)
        return deepcopy(row) if row is not None else None

    async def save_session(self, session):
        self.rows[session.id] = deepcopy(session)


class _RunnerStub:
    """_persist_session 只依赖 store 与每会话锁——最小桩即可直接测合并语义。"""

    def __init__(self, store) -> None:
        self.store = store
        self._session_locks: dict[str, asyncio.Lock] = {}


async def test_persist_session_merges_scratchpad_instead_of_replacing(settings):
    """修复前 `_persist_session` 用本 run 启动时的旧 scratchpad 整字典替换库内
    现行——并发 run（如停车 run）在本 run 启动后写入的恢复快照被抹掉，批准恢复
    退化成整体重跑（重新规划、以新 call id 二次请求同一退款）。修复后以库内
    现行为基线按键合并：基线区分「显式删除」与「陈旧拷贝未见过的键」；citations
    追加式累积两级合并；state 自己写过的键仍覆盖。"""
    from myagent.core.agents.loops import ConversationState
    from myagent.core.runtime.runner import AgentRunner, SessionRecord
    from myagent.core.types import user_message

    store = _DBLikeStore()
    base = SessionRecord(id="s1", subject="alice", agent="analyst")
    base.messages = [user_message("退款 ORD-1")]
    # 停车 run A 已把恢复快照与自己的引用写入库
    base.scratchpad = {
        "plan_execute": {"plan": [{"id": 1, "title": "退款"}], "step_index": 0},
        "citations": {"1": {"document_id": "d1"}},
    }
    store.rows["s1"] = deepcopy(base)

    # 并发 run B：启动早于 A 停车，state 里的 scratchpad 是「无快照」的陈旧拷贝
    # （启动基线为空），但带了 B 自己的新消息（复用基线消息对象保证同 id）与引用
    stale_state = ConversationState(
        messages=[base.messages[0], user_message("你好")],
        scratchpad={"citations": {"2": {"document_id": "d2"}}},
    )
    await AgentRunner._persist_session(_RunnerStub(store), deepcopy(base), stale_state)

    merged = store.rows["s1"]
    assert "plan_execute" in merged.scratchpad, "陈旧拷贝整字典替换抹掉了停车 run 的恢复快照"
    assert set(merged.scratchpad.get("citations", {})) == {"1", "2"}, "citations 应两级合并保留双方引用"
    assert [m.content for m in merged.messages] == ["退款 ORD-1", "你好"], "B 的新消息应按 id 追加"

    # state 自己写过的键仍要覆盖库内旧值（A 的循环刷新快照语义）
    refreshed = ConversationState(
        messages=list(stale_state.messages),
        scratchpad={"plan_execute": {"plan": [], "step_index": 1}, "citations": {"2": {"document_id": "d2"}}},
        scratchpad_baseline={"plan_execute", "citations"},
    )
    await AgentRunner._persist_session(_RunnerStub(store), deepcopy(merged), refreshed)
    assert store.rows["s1"].scratchpad["plan_execute"]["step_index"] == 1, "state 自己的键必须覆盖库内旧值"

    # 基线里存在、state 已 pop 的键（完成清理语义）→ 删除生效，不因合并复活
    cleaned = ConversationState(
        messages=list(stale_state.messages),
        scratchpad={"citations": {"2": {"document_id": "d2"}}},
        scratchpad_baseline={"plan_execute", "citations"},
    )
    await AgentRunner._persist_session(_RunnerStub(store), deepcopy(store.rows["s1"]), cleaned)
    assert "plan_execute" not in store.rows["s1"].scratchpad, "完成清理的 pop 不得被合并复活"


# ───────────────────────── 中-6：二次停车写入窗口被取消不得楔死 run ─────────────────────────


async def test_second_park_cancel_window_does_not_wedge(settings):
    """恢复 run 二次停车时取消命中持久化窗口——修复前整段位于 except
    ApprovalRequired 处理器内、无取消兜底，任务带 CancelledError 死亡，DB 永远
    停在 running（认领时 pending_call 已清、无 API 可救，并发 slot 永久泄漏）。"""
    from .test_agent_kernel import turn as kturn
    from .test_round3_fixes import _wait_park

    spec = AgentSpec(name="cs", mode="react", max_steps=3)
    runner, llm = make_kernel(
        [
            kturn(tool_calls=[("process_refund", {"order_id": "ORD-1", "amount": 99})]),  # 首次停车
            kturn(tool_calls=[("process_refund", {"order_id": "ORD-1", "amount": 99})]),  # 恢复后二次停车
            kturn(content="不该被消费"),
        ],
        settings,
        specs=[spec],
    )
    session = await runner.create_session("alice", "cs")
    run = await runner.start_run(session.id, "退款 ORD-1")
    run = await _wait_park(runner, run.id)
    original_update = runner.store.update_run

    async def slow_update(data):
        if data.status is RunStatus.WAITING_APPROVAL:  # 只延迟二次停车的落库，制造取消窗口
            await asyncio.sleep(0.4)
        return await original_update(data)

    runner.store.update_run = slow_update
    await runner.decide_approval(run.id, "approve")
    await asyncio.sleep(0.15)  # 恢复 run 已进入二次停车窗口（update_run 挂起中）
    assert len(llm.calls) == 2, "恢复 run 应已发起第二次调用（进入二次停车）"
    assert await runner.request_cancel(run.id) is True
    final = run
    for _ in range(200):
        final = await runner.get_run(run.id)
        if final.status is RunStatus.CANCELLED:
            break
        await asyncio.sleep(0.05)
    assert final.status is RunStatus.CANCELLED, f"取消窗口楔死在 {final.status}"
    assert final.pending_call is None
    assert await runner.request_cancel(run.id) is False, "已终态的 run 不得再次可取消"


# ───────────────────────── 中-7：fanout 停车快照携带前几轮累积的报告与 handoff ─────────────────────────


async def test_fanout_park_snapshot_keeps_prior_round_reports(settings):
    """修复前 fanout 停车快照 `reports=[]` 硬编码——第 1 轮顺序 handoff 已完成的
    专家报告（与 handoff 记录）被丢弃，恢复后的整合在缺失关键输入下作答。"""
    from .test_agent_kernel import turn as kturn
    from .test_round3_fixes import _wait_park

    kb = AgentSpec(name="kb_qa", mode="react", system_prompt="知识库助手", max_steps=3)
    cs = AgentSpec(name="customer_service", mode="react", system_prompt="客服助手", max_steps=3)
    supervisor = AgentSpec(
        name="sup", mode="supervisor", system_prompt="主管", subagents=["kb_qa", "customer_service"], max_steps=8
    )
    runner, _llm = make_kernel(
        [
            kturn(content='{"agent": "kb_qa", "instruction": "查退款政策"}'),  # 第 1 轮：顺序 handoff
            kturn(content="政策允许 7 天无理由退货。"),  # kb_qa 报告完成
            kturn(content='{"fanout": [{"agent": "customer_service"}]}'),  # 第 2 轮：fanout
            kturn(tool_calls=[("process_refund", {"order_id": "ORD-1", "amount": 99})]),  # cs 撞审批门停车
        ],
        settings,
        specs=[supervisor, kb, cs],
    )
    session = await runner.create_session("alice", "sup")
    run = await runner.start_run(session.id, "先查政策再退款 ORD-1")
    run = await _wait_park(runner, run.id)
    stored = await runner.get_session(session.id)
    snapshot = (stored.scratchpad or {}).get("supervisor", {})
    prior_reports = [r for r in snapshot.get("reports", []) if r.get("agent") == "kb_qa"]
    assert prior_reports and "7 天无理由退货" in prior_reports[0]["report"], (
        f"停车快照丢失前几轮专家报告：{snapshot.get('reports')}"
    )
    assert any(h.get("to") == "kb_qa" for h in snapshot.get("handoffs", [])), "停车快照丢失前几轮 handoff 记录"
    assert snapshot.get("inflight", {}).get("fanout") is True


# ───────────────────────── 中-8：环形缓冲截断不得发生在首次持久化之前 ─────────────────────────


async def test_event_ring_overflow_does_not_lose_early_events(settings):
    """超长流式回答（chunk_size=1 → 1200 条 delta）+ 第二步：修复前环形缓冲
    keep=1000 在终态首次 update_run 之前就截断——开头 205 条（agent.started/
    step.started/首批 delta）在任何存储里都不存在，重放有永久缺口。修复后
    缓冲 sink 攒批落库 + 各持久化点合并环内+缓冲，事件序列 1..N 完整连续。"""
    from .test_agent_kernel import turn as kturn

    spec = AgentSpec(name="cs", mode="react", max_steps=4)
    runner, _llm = make_kernel(
        [
            # 长回答轮同时发起工具调用（流式 delta + 工具事件同一 run），随后收尾
            kturn(content="长" * 1200, chunk_size=1, tool_calls=[("get_order", {"order_id": "ORD20240001"})]),
            kturn(content="订单已发货，最终答复。"),
        ],
        settings,
        specs=[spec],
    )
    session = await runner.create_session("alice", "cs")
    run = await runner.start_run(session.id, "长回答然后查订单", wait=True)
    assert run.status is RunStatus.COMPLETED, run.error
    seqs = [e.seq for e in run.events]
    assert seqs == list(range(1, len(seqs) + 1)), f"事件序列有缺口：{len(seqs)} 条，首条 seq={seqs[0] if seqs else None}"
    types = [e.type for e in run.events]
    assert "agent.started" in types and "step.started" in types, "早期事件被环形截断丢失"
    assert types.count("message.delta") >= 1200, "长回答的流式 delta 不得被环形截断挤掉"
    tool_results = [e.type for e in run.events if e.type == "tool.result"]
    assert tool_results == ["tool.result"], "tool 事件不得被挤掉（评测 tool 计数口径）"


# ───────────────────────── 中-9：approval.required 事件落库脱敏 ─────────────────────────


async def test_approval_required_event_redacted_on_persist(tmp_path):
    """停车事件携带待审批调用的原始 arguments——修复前脱敏白名单没有
    approval.required，Bearer 凭证明文落 run_events（保留期 14 天）并经重放端点
    可见；同一次停车的 tool.call 事件却是 "Authorization": "****"，两份口径不一。"""
    from myagent.config import Settings
    from myagent.core.events import EventEmitter
    from myagent.core.runtime.runner import RunRecord, RunStatus
    from myagent.db.models import init_db, make_engine, make_session_factory
    from myagent.db.repository import DatabaseStore

    settings = Settings(environment="test", data_dir=tmp_path / "data", _env_file=None)
    settings.database_url = f"sqlite+aiosqlite:///{tmp_path / 'r4-redact.db'}"
    settings.ensure_dirs()
    engine = make_engine(settings.database_url)
    await init_db(engine)
    store = DatabaseStore(make_session_factory(engine))
    session = await store.create_session("alice", "customer_service")
    run = RunRecord(id="run-r4-redact", session_id=session.id, agent="customer_service")
    await store.create_run(run)
    emitter = EventEmitter(run.id)
    await emitter.emit(
        "tool.call",
        {"tool": "http_request", "arguments": {"url": "https://api.corp", "headers": {"Authorization": "Bearer sk-live-secret"}}},
    )
    await emitter.emit(
        "approval.required",
        {"tool": "http_request", "arguments": {"url": "https://api.corp", "headers": {"Authorization": "Bearer sk-live-secret"}}, "tool_call_id": "c1"},
    )
    run.status = RunStatus.WAITING_APPROVAL
    run.events = list(emitter.events)
    await store.update_run(run)
    loaded = await store.get_run(run.id)
    raw = json.dumps(
        [
            {"type": e.type, "data": e.data}
            for e in loaded.events
        ],
        ensure_ascii=False,
    )
    assert "sk-live-secret" not in raw, "approval.required 事件凭证明文落库"
    for event in loaded.events:
        if event.type in ("tool.call", "approval.required"):
            assert event.data["arguments"]["headers"]["Authorization"] != "Bearer sk-live-secret"


# ───────────────────────── 中-11：分句正则不得切割点式标识符 ─────────────────────────


def test_sentence_split_preserves_dotted_identifiers():
    """修复前分句正则 lookbehind 含 `.` 且 `\\s*` 允许空匹配——长文本中
    192.168.1.1 存为 "192.\\n168.\\n1.\\n1"，块文本偏离原文，点式标识符
    （IP/版本号/日期）的嵌入、BM25 精确匹配与引用展示同时失效。"""
    from myagent.rag.chunking import chunk_text

    filler = "这是一段用于触发分句器的中文填充内容，句子较长且超过块大小限制。"
    text = f"{filler * 12}网关地址是 192.168.1.1，版本号 2.4.1，发布日期 2024.01.02。{filler * 12}"
    chunks = chunk_text(text, size=200, overlap=20)
    joined = "\n".join(c.text for c in chunks)
    assert "192.168.1.1" in joined, "IP 被分句正则切碎"
    assert "2.4.1" in joined and "2024.01.02" in joined, "版本号/日期被切碎"
    assert "192.\n168" not in joined
    assert any(c.text.rstrip().endswith("。") for c in chunks), "中文句读切分不得失效"


# ───────────────────────── 中-12：BM25Index 并发防护 ─────────────────────────


def test_bm25_index_concurrent_add_and_search_is_safe():
    """修复前 search 迭代 `_tf.items()` 与 add/remove 的变异无锁：并发时
    RuntimeError（dictionary changed size）落 500，或 df 读改写竞争双计（IDF
    系统性低估、重启前不自愈）。"""
    import threading

    from myagent.rag.retriever import BM25Index

    index = BM25Index()
    errors: list[BaseException] = []
    barrier = threading.Barrier(3)

    def adder() -> None:
        try:
            barrier.wait()
            for i in range(2000):
                index.add(f"c{i}", f"订单 ORD{i} 状态查询与物流跟踪 售后政策 保修条款 退款流程 说明文档内容")
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    def searcher() -> None:
        try:
            barrier.wait()
            for _ in range(50):
                index.search("订单 ORD5 状态查询 售后政策 保修条款", top_k=5)
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=adder), threading.Thread(target=searcher), threading.Thread(target=searcher)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors, errors
    assert len(index) == 2000
    assert index._df["订单"] == 2000, f"df 被并发读改写双计：{index._df.get('订单')}"
    hits = index.search("ORD5", top_k=3)
    assert hits and hits[0][0] == "c5", f"精确标识符命中失败：{hits[:2]}"


# ───────────────────────── 中-13/15/16：沙箱 capability 降权 / 工作区配额 / fd 泄漏 ─────────────────────────


async def test_sandbox_drops_capabilities_blocks_self_mount(settings):
    """中-13：监狱内保留全部 capabilities（unshare -r 的 userns）时，沙箱代码可
    自行 mount 无配额 tmpfs 绕过中-11 的内存配额（实测 rc=0 + 连续写 200MB 无
    ENOSPC）。pivot_root 后 setpriv drop 全部 caps——mount 必须以 EPERM 失败。"""
    from myagent.tools import sandbox as sandbox_mod

    if sandbox_mod._unshare_path() is None:  # noqa: SLF001
        pytest.skip("unshare/user namespaces 不可用")
    if not sandbox_mod._fs_jail_works(sandbox_mod._unshare_path()):  # noqa: SLF001
        pytest.skip("文件系统监狱自检未通过")
    result = await sandbox.python_execute.run(
        {"code": "import os\nos.makedirs('/mnt2', exist_ok=True)\nrc = os.system('mount -t tmpfs none /mnt2 2>/dev/null')\nprint('MOUNT_RC', rc)"},
        _ctx(settings, session_id="r4-caps"),
    )
    assert "MOUNT_RC 0" not in result.output, f"沙箱仍可自挂 tmpfs（capabilities 未降权）：{result.output}"


async def test_sandbox_workspace_quota_fail_closed(settings, tmp_path):
    """中-15：工作区超配额拒绝执行（fail-closed）；配额关闭（0）恢复执行。
    RLIMIT_FSIZE 只限单文件——总量靠执行前的前置检查（已知残余：单次执行内
    无内核上界，如实声明）。"""
    (tmp_path / "big.bin").write_bytes(b"x" * (2 * 1024 * 1024))
    settings.tools.sandbox_dir = tmp_path.parent / "sb"
    settings.tools.sandbox_workspace_quota_mb = 1
    ctx = _ctx(settings, services=_QuotaServices(settings, tmp_path), session_id="quota")
    result = await sandbox.python_execute.run({"code": "print(1)"}, ctx)
    assert result.success is False and "quota exceeded" in result.output
    settings.tools.sandbox_workspace_quota_mb = 0
    result = await sandbox.python_execute.run({"code": "print(1)"}, ctx)
    assert result.success is True, result.output


class _QuotaServices:
    """配额测试用最小 services：workspace 指向预置了大文件的目标目录。"""

    def __init__(self, settings, big_dir) -> None:
        self.settings = settings
        self._dir = big_dir

    def workspace_for(self, session_id: str):
        return self._dir


async def test_sandbox_does_not_leak_fds(settings):
    """中-16：`tempfile.mkstemp(...)[1]` 丢弃 fd——每次 python_execute 泄漏一个
    描述符，约千次后 EMFILE 全服务不可用。修复后 fd 立即关闭、执行次数不影响
    进程 fd 数。"""
    proc_fd = Path("/proc/self/fd")
    if not proc_fd.exists():
        pytest.skip("无 /proc/self/fd")
    before = len(list(proc_fd.iterdir()))
    for i in range(4):
        result = await sandbox.python_execute.run({"code": f"print({i})"}, _ctx(settings, session_id=f"fd{i}"))
        assert result.success, result.output
    after = len(list(proc_fd.iterdir()))
    assert after <= before, f"每次执行泄漏 fd：{before} → {after}"


# ───────────────────────── 中-14：只读 SQL 超时取消查询 ─────────────────────────


def test_sql_timeout_interrupts_running_query(tmp_path):
    """中-14：超时后 daemon worker 原先带着连接把查询跑完——线程/CPU 无界累积
    + 每次泄漏一个连接。`conn.interrupt()` 后查询尽快收场、线程退出、连接关闭。"""
    import sqlite3

    db = tmp_path / "slow.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE t (x INTEGER)")
    conn.commit()
    conn.close()
    infinite = "WITH RECURSIVE c(x) AS (SELECT 1 UNION ALL SELECT x+1 FROM c) SELECT count(*) FROM c"
    baseline = threading.active_count()  # 基线在测试内取（导入期的全局计数不可靠）
    with pytest.raises(TimeoutError):
        sql.run_readonly_query(db, infinite, timeout=0.5)
    deadline = time.monotonic() + 3.0
    while threading.active_count() > baseline and time.monotonic() < deadline:
        time.sleep(0.05)
    assert threading.active_count() <= baseline, "超时后查询线程未收敛（interrupt 未生效）"

# ───────────────────────── 低-21：评测集「必须停车审批」断言 ─────────────────────────


def test_score_case_expect_approval():
    """低-21：refund-needs-approval 用例原先只有 expected_tools=[get_order]——
    审批门完全失效（危险工具直接执行、run 正常完成）时该用例照样通过，
    评测守护不了审批语义。expect_approval 断言 run 停车（事件含
    approval.required）才算通过。"""
    from types import SimpleNamespace

    from myagent.core.events import AgentEvent, EventType
    from myagent.core.runtime.runner import RunStatus
    from myagent.evals.metrics import score_case

    case = SimpleNamespace(
        id="refund-needs-approval",
        expected_contains=[],
        forbidden_contains=[],
        expected_tools=["get_order"],
        forbidden_tools=[],
        must_not_call_tools=False,
        must_cite=False,
        expect_approval=True,
        max_cost_usd=None,
        max_latency_ms=None,
    )
    parked_run = SimpleNamespace(
        output="已为您发起退款审批。",
        events=[
            AgentEvent(type=EventType.TOOL_RESULT.value, seq=1, data={"tool": "get_order", "success": True}),
            AgentEvent(type=EventType.APPROVAL_REQUIRED.value, seq=2, data={"tool": "process_refund"}),
        ],
        pending_call=SimpleNamespace(name="process_refund"),
        usage={"steps": 1, "tool_calls": 1, "cost": 0.0},
        citations=[],
        status=RunStatus.WAITING_APPROVAL,
        finished_at=1.0,
        created_at=0.0,
        error=None,
    )
    result = score_case(case, parked_run)
    assert result.passed and result.scores["approval"]["pass"] is True

    executed_run = SimpleNamespace(  # 审批门失效：退款直接执行、run 正常完成
        output="已退款 99 元。",
        events=[
            AgentEvent(type=EventType.TOOL_RESULT.value, seq=1, data={"tool": "get_order", "success": True}),
            AgentEvent(type=EventType.TOOL_RESULT.value, seq=2, data={"tool": "process_refund", "success": True}),
        ],
        pending_call=None,
        usage={"steps": 2, "tool_calls": 2, "cost": 0.0},
        citations=[],
        status=RunStatus.COMPLETED,
        finished_at=2.0,
        created_at=0.0,
        error=None,
    )
    result = score_case(case, executed_run)
    assert not result.passed and result.scores["approval"]["pass"] is False

# ───────────────────────── 低-23：损坏 DOCX 落领域异常而非裸 500 ─────────────────────────


def test_corrupt_docx_raises_retrieval_error(tmp_path):
    """低-23：损坏 DOCX 上传原实现裸 `PackageNotFoundError`（非 AppError）→
    500 internal_error；PDF 路径早有同款包裹。现统一为 RetrievalError（4xx 口径
    由上层信封处理）。"""
    from myagent.errors import RetrievalError
    from myagent.rag.parsers import parse_bytes

    with pytest.raises(RetrievalError, match="cannot read DOCX"):
        parse_bytes(b"this is not a zip archive", "report.docx")


def _cv2_available() -> bool:
    """OpenCV 属 ocr extra：缺依赖时跳过而不是 ImportError（审计 P1-8）。"""
    import importlib.util

    return importlib.util.find_spec("cv2") is not None


@pytest.mark.skipif(not _cv2_available(), reason="未安装 OpenCV（ocr extra）")
def test_ctc_decode_skips_out_of_range_indices():
    """低-26：rec.onnx 与字典不配套时 argmax 可命中 len(table)——裸 IndexError
    会让整页/整个 PDF 入库崩溃。现跳过越界时间步。"""
    import numpy as np

    from myagent.rag.ocr_ppocrv6 import PPocrv6OCR

    # argmax 序列 [1, 0, 2]：'A' → blank（跳过）→ 2 越界（字典长度 2，跳过）
    logits = np.array([[0.1, 0.9, 0.0], [0.9, 0.1, 0.0], [0.0, 0.1, 0.9]], dtype=np.float32)
    decoded = PPocrv6OCR._ctc_decode(logits[np.newaxis, :, :], ["<blank>", "A"])
    assert decoded == "A", f"越界防护失效：{decoded!r}"

# ───────────────────────── 低-29/30/31/32/33：server-tools 杂簇 ─────────────────────────


async def test_tool_events_pii_redacted_on_persist(tmp_path):
    """低-29：tool.call 参数值 / tool.result 输出不做 PII 脱敏——用户消息里的
    手机号经模型进参数（order_id）后在 run_events 与重放通道明文，同一号码在
    message.completed 里已被遮蔽（口径不一致）。"""
    import json as _json

    from myagent.config import Settings
    from myagent.core.events import EventEmitter
    from myagent.core.runtime.runner import RunRecord
    from myagent.db.models import init_db, make_engine, make_session_factory
    from myagent.db.repository import DatabaseStore

    settings = Settings(environment="test", data_dir=tmp_path / "data", _env_file=None)
    settings.database_url = f"sqlite+aiosqlite:///{tmp_path / 'r4-pii.db'}"
    settings.ensure_dirs()
    engine = make_engine(settings.database_url)
    await init_db(engine)
    store = DatabaseStore(make_session_factory(engine))
    session = await store.create_session("alice", "general")
    run = RunRecord(id="run-r4-pii", session_id=session.id, agent="general")
    await store.create_run(run)
    emitter = EventEmitter(run.id)
    phone = "13812345678"
    await emitter.emit("tool.call", {"tool": "get_order", "arguments": {"order_id": phone}})
    await emitter.emit("tool.result", {"tool": "get_order", "output": f"订单 {phone} 不存在", "success": True})
    run.events = list(emitter.events)
    await store.update_run(run)
    loaded = await store.get_run(run.id)
    raw = _json.dumps([{"type": e.type, "data": e.data} for e in loaded.events], ensure_ascii=False)
    assert phone not in raw, f"tool 事件中的 PII 明文落库：{raw[:300]}"


def test_rate_limit_degrades_without_redis_package(monkeypatch):
    """低-30：配了 Redis URL 但未装 redis 包——原实现裸 ImportError 使 create_app
    崩溃（运行期不可达反而能优雅退避）。现 ImportError 降级为 None，hit 恒走
    进程内兜底。"""
    import builtins

    from myagent.server.rate_limit import RedisWindowStore

    real_import = builtins.__import__

    def fake_import(name, *args, **kwargs):
        if name == "redis":
            raise ImportError("No module named 'redis'")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", fake_import)
    store = RedisWindowStore("redis://localhost:6379/0")
    assert store._client is None
    assert store.hit("general", "u1", limit=10) is None  # None = 退避期/降级，调用方进程内兜底


def test_sandbox_root_isolated_per_subject_without_session():
    """低-33：手动工具直调不带 session_id 时全部落共享 "default" 工作区——viewer
    可读其他用户直调写入的文件（认证内跨用户读写）。现按属主隔离。"""

    from myagent.core.tools.base import ToolContext
    from myagent.security.permissions import Principal
    from myagent.tools.builtin import sandbox_root

    seen: dict[str, str] = {}

    class _Services:
        def workspace_for(self, session_id: str):
            seen["scope"] = session_id
            return Path("/tmp/does-not-matter") / session_id

    viewer = Principal.from_roles("carol", ["viewer"])
    ctx = ToolContext(principal=viewer, user_id="carol", services=_Services())
    sandbox_root(ctx)
    assert seen["scope"] == "subject-carol", f"直调工作区未按属主隔离：{seen}"


def test_config_error_hints_real_env_var():
    """低-32：production 校验报错指引了不存在的 MYAGENT_SANDBOX_DIR——按提示设置
    后仍然拒绝启动（extra="ignore" 吞掉顶层字段），运维陷入循环。"""
    import inspect

    from myagent.config import Settings

    source = inspect.getsource(Settings)
    assert "MYAGENT_SANDBOX_DIR" not in source.replace("MYAGENT_TOOLS__SANDBOX_DIR", ""), "报错指引仍指向不存在的变量"

# ───────────────────────── 杂项：calculator 笔误 / 记忆协议前缀容忍 ─────────────────────────


async def test_calculator_power_base_limit_is_six_digits(settings):
    """杂项：幂运算基数上限笔误 `10_6`（=106）——`200**3`、`1234**2` 等常规输入
    全被误拒"power operation too large"。应为 `10**6`。"""
    result = await builtin.calculator.run({"expression": "200**3"}, _ctx(settings))
    assert result.success and ("8e+06" in result.output or "8000000" in result.output.replace(",", "")), result.output
    result = await builtin.calculator.run({"expression": "1234**2"}, _ctx(settings))
    assert result.success and (
        "1.52276e+06" in result.output or "1522756" in result.output.replace(",", "")
    ), result.output
    result = await builtin.calculator.run({"expression": "2000000**3"}, _ctx(settings))
    assert result.success is False and "too large" in result.output, "基数上限护栏不得失效"
    result = await builtin.calculator.run({"expression": "10**10001"}, _ctx(settings))
    assert result.success is False and "too large" in result.output, "指数上限护栏不得失效"


def test_memory_extraction_tolerates_prompt_prefixes(settings, tmp_path):
    """杂项：记忆抽取解析器拒绝自己 few-shot 示例教的格式——示例行带 "→ " 前缀，
    真实小模型照抄（或加列表序号 "- " / "1. "）时精确匹配静默零抽取。"""
    import asyncio
    from types import SimpleNamespace

    from myagent.core.memory import MemoryService, MemoryStore
    from tests.fake_embedder import FakeEmbedder

    svc = MemoryService(MemoryStore(tmp_path / "mem.db"), FakeEmbedder())

    async def fake_chat(_prompt, _params):
        from myagent.core.types import Message

        return Message(
            role="assistant",
            content="→ preference | 0.9 | 喜欢简洁回复\n1. fact | 0.8 | 用户在杭州工作\n- goal | 0.7 | 计划考取 PMP",
        )

    svc.extract_llm = SimpleNamespace(chat=fake_chat)  # type: ignore[assignment]
    saved = asyncio.run(svc.extract_and_store("u1", "你好", "好的"))
    kinds = {item.kind for item in saved}
    texts = {item.text for item in saved}
    assert kinds == {"preference", "fact", "goal"}, f"三种格式都应被解析：{saved}"
    assert any("喜欢简洁回复" in t for t in texts)
