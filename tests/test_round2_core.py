"""全库核对第二轮：核心层修复回归测试。

测试归属：runner / loops / resilient / redact / router 等核心条目，
与第一轮既有测试（test_agent_kernel / test_llm / test_platform）互补。
"""

import asyncio
import sys
import time

import pytest

from myagent.core.agents.loops import LoopBudget, build_loop
from myagent.core.agents.spec import AgentSpec
from myagent.core.events import EventType
from myagent.core.llm.fake import ScriptedLLM
from myagent.core.runtime.runner import AgentRunner, RunStatus
from tests.test_agent_kernel import REACT_SPEC, make_kernel, turn


async def _wait_park(runner, run_id: str):
    """轮询直到 run 停车（waiting_approval）。"""
    for _ in range(200):
        run = await runner.get_run(run_id)
        if run.status is RunStatus.WAITING_APPROVAL:
            return run
        await asyncio.sleep(0.02)
    raise AssertionError(f"run 未停车：{run.status}")


async def _wait_terminal(runner, run_id: str):
    for _ in range(200):
        run = await runner.get_run(run_id)
        if run.status in (RunStatus.COMPLETED, RunStatus.FAILED):
            return run
        await asyncio.sleep(0.02)
    raise AssertionError(f"run 未终态：{run.status}")


async def test_stale_tool_call_id_does_not_wedge_run(settings):
    """全库核对二 高-3：错误的 tool_call_id 必须在原子认领**之前**被拒绝——run 保持
    waiting_approval 可继续审批，而不是卡死 running、占死并发 slot。"""
    runner, _llm = make_kernel(
        [
            turn(tool_calls=[("process_refund", {"order_id": "ORD20240001", "amount": 99})]),
            turn(content="退款已完成，99 元将在 1-3 个工作日内到账。"),
        ],
        settings,
        specs=[REACT_SPEC],
    )
    session = await runner.create_session("alice", "cs")
    run = await runner.start_run(session.id, "退款", wait=False)
    run = await _wait_park(runner, run.id)
    correct_id = run.pending_call.id

    with pytest.raises(ValueError, match="tool_call_id"):
        await runner.decide_approval(run.id, "approve", tool_call_id="call_stale_9_9")
    run = await runner.get_run(run.id)
    assert run.status is RunStatus.WAITING_APPROVAL, f"stale id 楔死了 run：{run.status}"
    assert run.pending_call is not None and run.pending_call.id == correct_id

    # 正确 id 随后仍可正常审批并执行（危险工具恰好执行一次）
    run = await runner.decide_approval(run.id, "approve", tool_call_id=correct_id)
    run = await _wait_terminal(runner, run.id)
    assert run.status is RunStatus.COMPLETED, run.error
    assert EventType.RUN_COMPLETED.value in [e.type for e in run.events]


_PLAN_JSON = '{"steps":[{"id":1,"title":"退款","detail":"调用退款工具"},{"id":2,"title":"汇总","detail":"总结结果"}]}'


async def test_plan_execute_resume_continues_from_park(settings):
    """全库核对二 高-5：plan_execute 审批恢复从停车点续跑——不重新规划、已完成
    步骤不重跑、已批准的退款不再以新 call id 二次请求审批（原实现整个编排
    从头重跑）。"""
    runner, _llm = make_kernel(
        [
            turn(content=_PLAN_JSON),  # 规划
            turn(tool_calls=[("process_refund", {"order_id": "ORD-1", "amount": 99})]),  # 步骤1 → 停车
            turn(content="退款步骤完成"),  # 恢复后：步骤1 续跑
            turn(content="步骤2完成"),  # 步骤2
            turn(content="最终汇总答复"),  # 综合
        ],
        settings,
        specs=[AgentSpec(name="analyst", mode="plan_execute", max_steps=8)],
    )
    session = await runner.create_session("alice", "analyst")
    run = await runner.start_run(session.id, "退款并汇总", wait=False)
    run = await _wait_park(runner, run.id)
    run = await runner.decide_approval(run.id, "approve")
    run = await _wait_terminal(runner, run.id)
    assert run.status is RunStatus.COMPLETED, run.error
    types = [e.type for e in run.events]
    assert types.count(EventType.APPROVAL_REQUIRED.value) == 1, "恢复后不得二次请求审批"
    assert types.count(EventType.PLAN_CREATED.value) == 1, "恢复后不得重新规划"
    tool_results = [e.data.get("tool") for e in run.events if e.type == EventType.TOOL_RESULT.value]
    assert tool_results.count("process_refund") == 1, f"退款被重复执行：{tool_results}"
    assert run.output == "最终汇总答复"
    # 步骤协议镜像进会话历史（停车时持久化、恢复可见）
    session_after = await runner.get_session(session.id)
    assert "plan_execute" not in (session_after.scratchpad or {}), "完成后应清除恢复快照"
    assert any(m.is_tool_call_request for m in session_after.messages)
    assert any(m.role.value == "tool" for m in session_after.messages)


_SUPERVISOR_SPEC = AgentSpec(
    name="sup",
    mode="supervisor",
    system_prompt="你是主管",
    subagents=["helper"],
    max_steps=8,
)


async def test_supervisor_resume_continues_inflight_subagent(settings):
    """全库核对二 高-5：supervisor 审批恢复续跑在途子代理——已完成 handoff 不重复
    派发、已批准的危险工具不二次请求审批（原实现整个编排从头重跑）。"""
    helper_spec = AgentSpec(name="helper", mode="react", system_prompt="你是退款专员", max_steps=4)
    runner, _llm = make_kernel(
        [
            turn(content='{"agent": "helper", "instruction": "处理退款"}'),  # decide → handoff
            turn(tool_calls=[("process_refund", {"order_id": "ORD-9", "amount": 50})]),  # 子代理 → 停车
            turn(content="子代理报告：退款已处理"),  # 恢复后子代理续跑完成
            turn(content='{"final": true}'),  # 主管：报告已足够
            turn(content="整合后的最终答复"),  # 整合
        ],
        settings,
        specs=[_SUPERVISOR_SPEC, helper_spec],
    )
    session = await runner.create_session("alice", "sup")
    run = await runner.start_run(session.id, "帮我退款", wait=False)
    run = await _wait_park(runner, run.id)
    run = await runner.decide_approval(run.id, "approve")
    run = await _wait_terminal(runner, run.id)
    assert run.status is RunStatus.COMPLETED, run.error
    types = [e.type for e in run.events]
    assert types.count(EventType.APPROVAL_REQUIRED.value) == 1, "恢复后不得二次请求审批"
    assert types.count(EventType.HANDOFF.value) == 1, "恢复后不得重复派发"
    tool_results = [e.data.get("tool") for e in run.events if e.type == EventType.TOOL_RESULT.value]
    assert tool_results.count("process_refund") == 1, f"退款被重复执行：{tool_results}"
    assert run.output == "整合后的最终答复"
    session_after = await runner.get_session(session.id)
    assert "supervisor" not in (session_after.scratchpad or {}), "完成后应清除恢复快照"


async def test_deny_does_not_duplicate_tool_request_message(settings):
    """全库核对二 中-9：deny 路径补写 assistant(tool_calls) 前必须去重——停车时该
    请求已随会话持久化，重复补写让模型看到两条同 id 请求 + sanitize 合成的假
    工具结果。"""
    runner, _llm = make_kernel(
        [
            turn(tool_calls=[("process_refund", {"order_id": "ORD-D", "amount": 1})]),
            turn(content="已取消该操作。"),
        ],
        settings,
        specs=[REACT_SPEC],
    )
    session = await runner.create_session("alice", "cs")
    run = await runner.start_run(session.id, "退款", wait=False)
    run = await _wait_park(runner, run.id)
    pending_id = run.pending_call.id
    run = await runner.decide_approval(run.id, "deny")
    run = await _wait_terminal(runner, run.id)
    assert run.status is RunStatus.COMPLETED, run.error
    messages = (await runner.get_session(session.id)).messages
    requests = [m for m in messages if m.is_tool_call_request and any(c.id == pending_id for c in m.tool_calls)]
    assert len(requests) == 1, f"同 id 的 tool_call 请求出现 {len(requests)} 次"
    results = [m for m in messages if m.role.value == "tool" and m.tool_call_id == pending_id]
    assert len(results) == 1, f"同 id 的 tool 结果出现 {len(results)} 条"


async def test_finalization_failure_fails_run_visibly(settings, monkeypatch):
    """全库核对二 中-10：收尾窗口的故障必须把 run 终态化为 failed——原实现
    _finalize_success 在 try/except 链之外且自身无兜底，护栏/记忆/落库抛错
    会让 run 永远停在 running、无终态事件、取消也无法补救。"""
    runner, _llm = make_kernel([turn(content="正常回答。")], settings, specs=[REACT_SPEC])

    async def boom(session, state):
        raise RuntimeError("db down during finalization")

    monkeypatch.setattr(runner, "_persist_session", boom)
    session = await runner.create_session("alice", "cs")
    run = await runner.start_run(session.id, "hi", wait=True)
    assert run.status is RunStatus.FAILED, f"收尾故障后 run 应为 failed：{run.status}"
    assert "db down" in (run.error or "")
    types = [e.type for e in run.events]
    assert EventType.RUN_FAILED.value in types, "必须发出 run.failed 终态事件"


class _SlowSessionStore:
    """get/save 之间留真实挂起点的仓储包装——给读-合并-写竞态一个确定性窗口。"""

    def __init__(self, inner):
        self._inner = inner

    def __getattr__(self, name):  # noqa: ANN204
        return getattr(self._inner, name)

    async def get_session(self, session_id):
        await asyncio.sleep(0.01)
        return await self._inner.get_session(session_id)

    async def save_session(self, session):
        await asyncio.sleep(0.01)
        return await self._inner.save_session(session)


async def test_concurrent_persist_merges_without_loss(settings):
    """全库核对二 中-11：并发收尾的"读库→合并→写回"经每会话锁串行化——两个 run
    各自的尾部消息都存活（无锁时后写者按前缀不符全量重写，先写者被抹掉）。"""
    from myagent.core.agents.loops import ConversationState
    from myagent.core.types import Message, Role, user_message

    runner, _llm = make_kernel([turn(content="x")], settings, specs=[REACT_SPEC])
    runner.store = _SlowSessionStore(runner.store)
    session = await runner.create_session("alice", "cs")
    base = await runner.store.get_session(session.id)
    state_a = ConversationState(
        messages=[*base.messages, user_message("A 的问题", id="a_user"), Message(role=Role.ASSISTANT, content="A 的回答", id="a_ans")]
    )
    state_b = ConversationState(
        messages=[*base.messages, user_message("B 的问题", id="b_user"), Message(role=Role.ASSISTANT, content="B 的回答", id="b_ans")]
    )
    await asyncio.gather(runner._persist_session(session, state_a), runner._persist_session(session, state_b))
    stored = await runner.store.get_session(session.id)
    contents = [m.content for m in stored.messages]
    assert "A 的回答" in contents and "B 的回答" in contents, f"并发收尾丢消息：{contents}"


async def test_bank_card_pii_redaction_uses_luhn(settings):
    """全库核对二 中-12：银行卡脱敏改 Luhn 校验——16/19 位真实卡号（含空格分组）
    被遮蔽，13 位毫秒时间戳/工单号不再被误改写（原正则只匹配 13-15 位，双向
    失准且与注释声称相反）。"""
    from myagent.security.redact import redact_text

    masked = redact_text("卡号4111111111111111")  # Visa 测试号，Luhn 通过
    assert masked == "卡号***-****-****-****"
    masked = redact_text("4111 1111 1111 1111")  # 空格分组同样遮蔽
    assert masked == "***-****-****-****"
    assert redact_text("ts=1751270400000") == "ts=1751270400000", "13 位时间戳不应被误改写"
    assert redact_text("TK-1751270400011") == "TK-1751270400011", "工单号不应被误改写"
    assert redact_text("order 1234567890123") == "order 1234567890123", "非 Luhn 长数字不遮蔽"


async def test_router_reports_actual_model_name():
    """全库核对二 中-17：RouteDecision.model 必须如实反映实际服务的 LLM 名——
    低-3 的修复只改了 DemoLLM 实例名，事件路径读的是这里的 spec.model，
    离线 agent.started 仍谎报 glm-4-flash。"""
    from myagent.config import ModelSpec
    from myagent.core.llm.fake import DemoLLM
    from myagent.core.llm.router import ModelRouter

    specs = {"default": ModelSpec(name="default", model="glm-4-flash", tier="medium")}

    def demo_factory(spec, fallbacks, **kwargs):
        return DemoLLM(model="demo-rules")

    router = ModelRouter(specs, llm_factory=demo_factory)  # type: ignore[arg-type]
    decision = router.select()
    assert decision.model == "demo-rules", f"应报实际模型名而非 spec.model：{decision.model}"
    assert decision.llm.model == "demo-rules"

    def real_factory(spec, fallbacks, **kwargs):
        return DemoLLM(model=spec.model)  # 真实 Provider：实例名与 spec.model 一致

    router2 = ModelRouter(specs, llm_factory=real_factory)  # type: ignore[arg-type]
    assert router2.select().model == "glm-4-flash", "真实 Provider 行为不变"


async def test_parked_run_resume_keeps_roles_across_restart(settings):
    """全库核对二 低-24：发起者角色随 run 持久化——重启后（进程内 _principals 失效）
    恢复分支用持久化快照重建 principal，不再统一回落 editor（快照含 editor
    之外的角色即可区分来源）。"""
    runner, _llm = make_kernel(
        [
            turn(tool_calls=[("process_refund", {"order_id": "ORD-P", "amount": 9})]),
            turn(content="退款已处理。"),
        ],
        settings,
        specs=[REACT_SPEC],
    )
    from myagent.security.permissions import Principal

    session = await runner.create_session("power-user", "cs")
    run = await runner.start_run(session.id, "退款", wait=False, principal=Principal.from_roles("power-user", ["editor", "auditor"]))
    run = await _wait_park(runner, run.id)
    # 模拟重启：新 runner 实例共用同一 store，进程内登记表为空
    runner2 = AgentRunner(runner.services, runner.agents, store=runner.store, approval_policy="dangerous", max_seconds_per_run=30)
    stored = await runner2.store.get_run(run.id)
    assert stored is not None and sorted(stored.principal_roles or []) == ["auditor", "editor"], f"角色快照未持久化：{stored.principal_roles if stored else None}"
    await runner2.decide_approval(run.id, "approve")
    resumed = runner2._principals.get(run.id)
    assert resumed is not None and set(resumed.roles) == {"editor", "auditor"}, f"恢复应使用持久化角色：{resumed and resumed.roles}"


def test_ssrf_blocklist_covers_cgnat():
    """全库核对二 低-32i：SSRF 私网黑名单补 CGNAT 100.64.0.0/10（Tailscale/运营商
    NAT 解析不被 is_private 覆盖）。"""
    import ipaddress

    from myagent.tools.builtin import _is_private

    assert _is_private(ipaddress.ip_address("100.64.0.1")) is True
    assert _is_private(ipaddress.ip_address("100.100.100.100")) is True
    assert _is_private(ipaddress.ip_address("169.254.169.254")) is True
    assert _is_private(ipaddress.ip_address("::1")) is True
    assert _is_private(ipaddress.ip_address("8.8.8.8")) is False, "公网地址不得误拦"


def test_jail_bootstrap_uses_unique_temp_dir():
    """全库核对二 低-32：监狱目录唯一化。第六轮 低项迁移契约——命名空间内 mktemp
    的目录 pivot 后清不掉（trap 指向新根不存在的路径），改为**父进程 mkdtemp**
    创建、退出后父进程回收（唯一性不变）。第六轮质量复查再迁移：宿主路径一律经
    环境变量（MYAGENT_JAIL/…）传入 bootstrap，不再做源码文本占位替换。"""
    from pathlib import Path

    from myagent.tools.sandbox import _JAIL_BOOTSTRAP, _JAIL_PROBE_SCRIPT, _jail_env

    for script in (_JAIL_BOOTSTRAP, _JAIL_PROBE_SCRIPT):
        assert 'J="$MYAGENT_JAIL"' in script
        assert "mktemp -d" not in script and "$$" not in script  # 无固定名/无命名空间内建目录
        for placeholder in ("@JAIL@", "@VENV@", "@WORKSPACE@", "@PYTHON@", "@SCRIPT@"):
            assert placeholder not in script  # 路径不进 shell 源码文本（高-1 注入面根除）
    env = _jail_env({"PATH": "/usr/bin"}, Path("/tmp/.jail-x"), Path("/ws"), Path("/ws/run_1.py"))
    assert env["MYAGENT_JAIL"] == "/tmp/.jail-x" and env["MYAGENT_WORKSPACE"] == "/ws"
    assert env["MYAGENT_SCRIPT"] == "/ws/run_1.py" and env["MYAGENT_PYTHON"] == sys.executable
    # 用户代码启动前 unset：沙箱内看不到宿主路径变量
    assert "unset MYAGENT_JAIL MYAGENT_VENV MYAGENT_WORKSPACE MYAGENT_PYTHON MYAGENT_SCRIPT" in _JAIL_BOOTSTRAP


async def test_usage_counted_once_per_model_call(settings):
    """全库核对二 低-32：逐 chunk 回报 usage 的兼容层不再把 token/成本按 chunk 数
    成倍计入预算——每次模型调用只计最后一次（终帧权威）。"""
    from myagent.core.events import EventEmitter
    from myagent.core.llm.base import LLMChunk
    from myagent.core.types import Usage

    class _PerChunkUsageLLM(ScriptedLLM):
        """每个 chunk 都带同一份累计 usage 的兼容层（Ollama/vLLM 形态）。"""

        async def stream(self, messages, params=None):  # type: ignore[override]
            usage = Usage(input_tokens=100, output_tokens=10, cost=0.01)
            yield LLMChunk(delta_content="你", usage=usage)
            yield LLMChunk(delta_content="好", usage=usage)
            yield LLMChunk(delta_content="", finish_reason="stop", usage=usage)

    runner, _ = make_kernel([turn(content="占位")], settings, specs=[REACT_SPEC])
    runner.services.router.llm_instance = _PerChunkUsageLLM([])
    loop = build_loop(runner.services, runner.agents.get("cs"), EventEmitter("run_test"), {})
    budget = LoopBudget(max_steps=5, max_cost=5.0, deadline=time.monotonic() + 30)
    from myagent.core.types import user_message

    await loop.call_model(messages=[user_message("hi")], tool_schemas=[], budget=budget, stream_events=False)
    assert budget.usage.input_tokens == 100, f"usage 被逐帧重复计入：{budget.usage.input_tokens}"
    assert budget.usage.output_tokens == 10
    assert abs(budget.usage.cost - 0.01) < 1e-9


async def test_http_tool_pins_validated_resolution(monkeypatch):
    """全库核对二 中-8 + 全库核对四 高-1：校验与钉住同源后的解析次数契约。

    高-1 后「校验过的解析钉进 connect」由 `_resolve_pinned` 一次解析同时完成
    （非 allowed 主机的钉住地址断言在 tests/test_round4_fixes.py 用计数器钉住）。
    本测试改钉另一条真实路径：allowed 清单内主机不解析不钉住（零工具级解析），
    连接由 httpcore2 用系统解析完成——对该主机 getaddrinfo 恰好 1 次。
    """
    import asyncio
    import socket as _socket

    import myagent.tools.builtin as builtin

    async def fake_server(reader, writer):
        try:
            await reader.read(4096)
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")
            await writer.drain()
        except Exception:  # noqa: BLE001
            pass
        finally:
            writer.close()

    class _Tools:
        http_allowed_hosts: list[str] = ["localhost"]  # allowed 主机走系统解析（高-1 后 _resolve_pinned 早退）
        http_timeout = 5.0

    class _Settings:
        tools = _Tools()

    class _Services:
        settings = _Settings()  # http_request 经 settings.tools.http_allowed_hosts 取允许清单
        tools = _Tools()

    class _Ctx:
        services = _Services()

    server = await asyncio.start_server(fake_server, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    calls: list[str] = []
    real_gai = _socket.getaddrinfo

    def counting_gai(host, *args, **kwargs):  # noqa: ANN001, ANN202
        calls.append(host)
        return real_gai(host, *args, **kwargs)

    monkeypatch.setattr(_socket, "getaddrinfo", counting_gai)
    try:
        result = await builtin.http_request.fn(f"http://localhost:{port}/", ctx=_Ctx())
        assert "HTTP 200" in result.output
        host_resolves = [h for h in calls if (h.decode() if isinstance(h, bytes) else h) == "localhost"]  # httpcore2 以 bytes 传入
        assert len(host_resolves) == 1, (
            f"allowed 主机零工具级解析，连接系统解析恰好 1 次：{calls}"
        )
    finally:
        server.close()
        await server.wait_closed()

