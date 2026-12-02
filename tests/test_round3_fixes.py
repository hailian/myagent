"""全库核对第三轮（todo.md「全库核对第三轮」节）修复回归测试。

每条对应该节编号（含真实 API 回归补遗 22/23）；标注口径与前两轮的「全库核对」两节一致。
"""

import asyncio
import contextlib
import os

import httpx2
import pytest

from myagent.core.agents.spec import AgentRegistry, AgentSpec
from myagent.core.events import EventType
from myagent.core.runtime.runner import RunStatus
from tests.test_agent_kernel import REACT_SPEC, make_kernel, turn

_PLAN_JSON_V1 = '{"steps":[{"id":1,"title":"退款ORD-1","detail":"调用退款工具"},{"id":2,"title":"汇总","detail":"总结结果"}]}'
_PLAN_JSON_V2 = '{"steps":[{"id":1,"title":"新任务第一步"}]}'


async def _wait_park(runner, run_id: str):
    for _ in range(300):
        run = await runner.get_run(run_id)
        if run.status is RunStatus.WAITING_APPROVAL:
            return run
        await asyncio.sleep(0.02)
    raise AssertionError(f"run 未停车：{run.status} {run.error}")


async def _wait_terminal(runner, run_id: str):
    for _ in range(500):
        run = await runner.get_run(run_id)
        if run.status not in (RunStatus.RUNNING,):
            return run
        await asyncio.sleep(0.02)
    raise AssertionError("run 未到终态")


async def test_cancelled_plan_run_clears_recovery_snapshot(settings):
    """高-1：plan_execute 停车 run 被取消后，恢复快照必须清掉——同会话下一个
    不相关 run 不得误入恢复分支（原实现会拿旧退款计划续跑新任务）。"""
    runner, llm = make_kernel(
        [
            turn(content=_PLAN_JSON_V1),  # run1: 规划
            turn(tool_calls=[("process_refund", {"order_id": "ORD-1", "amount": 99})]),  # run1: 步骤1 → 停车
            turn(content=_PLAN_JSON_V2),  # 若 run2 被劫持进"恢复"则不会消费这条
            turn(content="新任务步骤完成"),
            turn(content="新任务最终答复"),
        ],
        settings,
        specs=[AgentSpec(name="analyst", mode="plan_execute", max_steps=8)],
    )
    session = await runner.create_session("alice", "analyst")
    run1 = await runner.start_run(session.id, "把订单 ORD-1 退款 99 元", run_id="run-r3-1")
    run1 = await _wait_park(runner, run1.id)
    assert await runner.request_cancel(run1.id) is True
    run1 = await _wait_terminal(runner, run1.id)
    assert run1.status is RunStatus.CANCELLED

    stored = await runner.get_session(session.id)
    assert "plan_execute" not in (stored.scratchpad or {}), "取消后恢复快照应被清理"

    run2 = await runner.start_run(session.id, "今天天气怎么样？", run_id="run-r3-2")
    run2 = await _wait_terminal(runner, run2.id)
    assert run2.status is RunStatus.COMPLETED, run2.error
    types = [e.type for e in run2.events]
    assert EventType.PLAN_CREATED.value in types, "新任务必须重新规划（不得误入恢复分支）"
    assert EventType.APPROVAL_REQUIRED.value not in types, "新任务不得再触达旧退款步骤"
    assert run2.output == "新任务最终答复"


async def test_cancelled_supervisor_run_clears_recovery_snapshot(settings):
    """高-1（supervisor 变体）：停车取消后 scratchpad 不残留 inflight 子代理快照。"""
    supervisor_spec = AgentSpec(
        name="sup",
        mode="supervisor",
        system_prompt="主管",
        use_memory=False,
        use_knowledge=False,
        subagents=["helper"],
        max_steps=8,
    )
    helper_spec = AgentSpec(name="helper", mode="react", system_prompt="专家", use_memory=False, use_knowledge=False)
    runner, _llm = make_kernel(
        [
            turn(content='{"agent": "helper", "instruction": "处理退款"}'),  # decide → handoff
            turn(tool_calls=[("process_refund", {"order_id": "ORD-9", "amount": 50})]),  # 子代理 → 停车
            turn(content='{"final": true}'),  # （取消后）新 run 的主管决策
            turn(content="整合后的最终答复"),
        ],
        settings,
        specs=[supervisor_spec, helper_spec],
    )
    session = await runner.create_session("alice", "sup")
    run1 = await runner.start_run(session.id, "退款", run_id="run-r3-sup1")
    run1 = await _wait_park(runner, run1.id)
    assert await runner.request_cancel(run1.id) is True
    run1 = await _wait_terminal(runner, run1.id)
    assert run1.status is RunStatus.CANCELLED

    stored = await runner.get_session(session.id)
    assert "supervisor" not in (stored.scratchpad or {}), "取消后 inflight 快照应被清理"

    run2 = await runner.start_run(session.id, "随便聊聊天气", run_id="run-r3-sup2")
    run2 = await _wait_terminal(runner, run2.id)
    assert run2.status is RunStatus.COMPLETED, run2.error
    types = [e.type for e in run2.events]
    assert EventType.APPROVAL_REQUIRED.value not in types, "新任务不得再触达旧退款调用"
    assert run2.output == "整合后的最终答复", "新任务必须重新走主管决策（快照残留时会直接续跑旧子代理）"


class _SlowMemory:
    """收尾窗口占位：确认取消落在记忆抽取的 await 上（高-2 场景）。"""

    def __init__(self) -> None:
        self.entered = asyncio.Event()
        self.calls = 0

    async def extract_and_store(self, subject, user_message, assistant_message):  # noqa: ANN001
        self.calls += 1
        self.entered.set()
        await asyncio.sleep(0.6)


async def test_cancel_after_completed_frame_keeps_terminal_state(settings):
    """高-2：run.completed 帧已交付后，收尾窗口（记忆抽取/缓存写入）内被取消——
    run 必须保持 completed、output 不变、不得向订阅者补推 run.cancelled。
    原实现会把已交付的终态改写为 cancelled 并抹掉 output。"""
    runner, _llm = make_kernel([turn(content="这是最终回答：订单已查到。")], settings, specs=[REACT_SPEC])
    runner.memory = _SlowMemory()
    session = await runner.create_session("alice", "cs")
    rid = "run-r3-final"
    queue = runner.subscribe(rid)
    await runner.start_run(session.id, "查订单", run_id=rid)
    seen = []
    while True:
        event = await queue.get()
        seen.append(event.type)
        if event.type in (EventType.RUN_COMPLETED.value, EventType.RUN_FAILED.value, EventType.RUN_CANCELLED.value):
            break
    assert seen[-1] == EventType.RUN_COMPLETED.value
    run = await runner.get_run(rid)
    assert run.status is RunStatus.COMPLETED
    assert run.output == "这是最终回答：订单已查到。"

    assert await runner.request_cancel(rid) is True
    await runner.memory.entered.wait()  # 确认正处于收尾窗口
    await asyncio.sleep(1.0)  # 等取消落地
    extra = []
    while not queue.empty():
        extra.append(queue.get_nowait().type)
    run = await runner.get_run(rid)
    assert run.status is RunStatus.COMPLETED, f"终态被二次改写：{run.status} {run.error}"
    assert run.output == "这是最终回答：订单已查到。", "已交付的回答不得被抹成 (run cancelled)"
    assert EventType.RUN_CANCELLED.value not in [e.type for e in run.events], "不得补发 run.cancelled 帧"
    assert EventType.RUN_CANCELLED.value not in extra, "订阅者不得在 completed 之后收到 run.cancelled"


async def test_sequential_tool_batch_still_parks_for_approval(settings):
    """高-3：parallel_tool_calls=False 的顺序路径，一批调用含 dangerous 时必须
    正常停车等审批——原实现 zip(strict=True) 把 ApprovalRequired 吞成
    ValueError，run 直接 failed，危险调用永远等不到人工审批。"""
    spec = AgentSpec(
        name="seq", mode="react", system_prompt="你是客服", use_memory=False, use_knowledge=False, max_steps=5,
        parallel_tool_calls=False,
    )
    runner, _llm = make_kernel(
        [
            turn(tool_calls=[("process_refund", {"order_id": "ORD-1", "amount": 99}), ("get_order", {"order_id": "ORD20240001"})]),
            turn(content="退款已处理。"),
        ],
        settings,
        specs=[spec],
    )
    session = await runner.create_session("alice", "seq")
    run = await runner.start_run(session.id, "退款并查订单", run_id="run-r3-seq")
    run = await _wait_park(runner, run.id)
    assert run.pending_call is not None and run.pending_call.name == "process_refund"
    assert run.error is None, f"审批停车不得带错误（原实现 zip ValueError）：{run.error}"

    run = await runner.decide_approval(run.id, "approve")
    run = await _wait_terminal(runner, run.id)
    assert run.status is RunStatus.COMPLETED, run.error
    tool_results = [e.data.get("tool") for e in run.events if e.type == EventType.TOOL_RESULT.value]
    assert tool_results == ["process_refund"], f"恢复后只应执行被批准的调用：{tool_results}"


# ───────────────────────── HTTP 端点回归（高-4 / 高-5） ─────────────────────────
def _server_settings(tmp_path, *, examples_dir_set: bool):

    from myagent.config import ApiKeySpec, Settings

    kwargs = {
        "environment": "test",
        "data_dir": tmp_path / "data",
        "database_url": f"sqlite+aiosqlite:///{tmp_path / 'r3.db'}",
        "_env_file": None,
    }
    if examples_dir_set:
        kwargs["examples_dir"] = tmp_path / "datasets"
    cfg = Settings(**kwargs)
    cfg.auth.api_keys = {
        "admin": ApiKeySpec(key="r3-admin-key", subject="alice", roles=["admin"]),
        "editor": ApiKeySpec(key="r3-editor-key", subject="bob", roles=["editor"]),
        "viewer": ApiKeySpec(key="r3-viewer-key", subject="carol", roles=["viewer"]),
        "noperm": ApiKeySpec(key="r3-noperm-key", subject="dave", roles=[], permissions=[]),
    }
    cfg.cache.enabled = False
    cfg.ensure_dirs()
    return cfg


@contextlib.asynccontextmanager
async def _r3_live_server(tmp_path, *, examples_dir_set: bool = False):
    from myagent.server.app import create_app
    from myagent.server.state import shutdown, startup

    app = create_app(_server_settings(tmp_path, examples_dir_set=examples_dir_set))
    await startup(app.state.platform)
    import uvicorn

    config = uvicorn.Config(app, host="127.0.0.1", port=0, log_level="error", lifespan="off")
    server = uvicorn.Server(config)
    task = asyncio.create_task(server.serve())
    for _ in range(200):
        if server.started:
            break
        await asyncio.sleep(0.05)
    assert server.started, "uvicorn did not start"
    port = server.servers[0].sockets[0].getsockname()[1]
    try:
        async with httpx2.AsyncClient(base_url=f"http://127.0.0.1:{port}", timeout=60) as http:
            yield http
    finally:
        server.should_exit = True
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(task, 15)
        await shutdown(app.state.platform)


async def test_evals_run_endpoint_works_with_default_examples_dir(tmp_path):
    """高-4：/evals/run 在默认配置（examples_dir 未显式设置）下必须可用——
    75bba97 弄丢 Path 包裹后 str/str TypeError 使默认部署必 500（回归钉）。"""
    async with _r3_live_server(tmp_path, examples_dir_set=False) as http:
        response = await http.post(
            "/api/v1/evals/run", headers={"X-API-Key": "r3-editor-key"}, json={"dataset": "smoke"}
        )
        assert response.status_code == 200, response.text
        report = response.json()["report"]
        assert report["cases"] >= 1 and report["pass_rate"] >= 0



async def test_chat_with_unknown_agent_returns_422(tmp_path):
    """高-5：非法 agent 名必须 4xx 快速失败——原实现新会话 500、已有会话
    SSE 流开着挂 10 分钟（后台任务里才 KeyError）。"""
    async with _r3_live_server(tmp_path) as http:
        headers = {"X-API-Key": "r3-editor-key"}
        r1 = await http.post("/api/v1/chat", headers=headers, json={"agent": "no_such_agent", "content": "hi"})
        assert r1.status_code == 422, r1.text
        assert r1.json()["error"]["code"] == "invalid_input"

        session = (
            await http.post("/api/v1/sessions", headers=headers, json={"agent": "general"})
        ).json()["session"]["id"]
        r2 = await http.post(
            "/api/v1/chat", headers=headers, json={"session_id": session, "agent": "no_such_agent", "content": "hi"}
        )
        assert r2.status_code == 422, r2.text
        # 不得留下 run 记录 / 不开 SSE 流（快速失败）
        runs = (await http.get("/api/v1/runs", headers=headers, params={"session_id": session})).json()["runs"]
        assert runs == []


async def test_sanitize_keeps_interleaved_tool_result_after_resume(settings):
    """中-6：同会话并发 run 交错后批准恢复——真实工具结果原先因"只认紧邻"被当
    孤儿整条丢弃、请求旁合成 "(tool result unavailable)" 假结果（模型会以为调用
    未完成而再次发起同一危险调用）。现在按 tool_call_id 全历史配对，真实结果
    重排到请求紧随位置。"""
    from myagent.core.llm.base import sanitize_for_provider
    from myagent.core.types import Message, Role, ToolCall, tool_message, user_message

    request = Message(role=Role.ASSISTANT, content="", tool_calls=[ToolCall(name="process_refund", arguments={})])
    real_result = tool_message(request.tool_calls[0].id, "订单 ORD-1 已退款 99 元", name="process_refund")
    history = [
        user_message("退款"),
        request,
        user_message("顺便问下今天天气"),  # 并发的另一条 run 插入的消息
        Message(role=Role.ASSISTANT, content="另一个问题的回答。"),
        real_result,  # 审批恢复时追加在历史尾部（原实现在这里被丢弃）
    ]
    cleaned = sanitize_for_provider(history)
    contents = [m.content for m in cleaned]
    assert "订单 ORD-1 已退款 99 元" in contents, "真实结果不得被丢弃"
    assert not any("tool result unavailable" in c for c in contents), "不得合成假结果"
    # 结果必须紧跟其请求
    assert cleaned.index(real_result) == cleaned.index(request) + 1
    # 孤儿结果（全程无请求）仍按丢弃处理
    orphan = tool_message("call_orphan", "孤儿结果")
    cleaned2 = sanitize_for_provider([user_message("q"), orphan])
    assert all(m.role.value != "tool" for m in cleaned2), "无请求的结果应被丢弃"


async def test_run_events_persist_redacted_message_text(settings, tmp_path):
    """中-7：message.delta / message.completed 事件落 run_events 时按审计同口径
    做 PII 脱敏——原实现只有 tool.call 脱敏，模型输出里的手机号/卡号原样落库并
    经 GET /runs/{id}/events 重放可见。"""
    import json as _json

    from myagent.db import DatabaseStore, init_db, make_engine, make_session_factory

    engine = make_engine(f"sqlite+aiosqlite:///{tmp_path / 'r3-events.db'}")
    await init_db(engine)
    store = DatabaseStore(make_session_factory(engine))
    from myagent.core.guardrails import Guardrail

    runner, _llm = make_kernel([turn(content="请拨打 13812345678 获取回执。")], settings, specs=[REACT_SPEC])
    runner.services.guardrail = Guardrail()  # 与生产装配同款：输出护栏改写 run.output
    runner.store = store
    runner.memory = None
    session = await runner.create_session("alice", "cs")
    run = await runner.start_run(session.id, "回执电话", wait=True)
    assert run.status is RunStatus.COMPLETED, run.error

    persisted = await store.get_run(run.id)
    # 逐事件断言（delta 按 chunk 分片，整段 blob 拼接出现的号码不属于任何单条事件）
    for event in persisted.events:
        blob = _json.dumps(event.data, ensure_ascii=False)
        assert "13812345678" not in blob, f"PII 手机号不得原样落 run_events：{event.type}"
    completed = next(e for e in persisted.events if e.type == EventType.MESSAGE_COMPLETED.value)
    assert "138****5678" in completed.data["content"], "message.completed 应按审计口径脱敏"
    assert "请拨打" in completed.data["content"], "非敏感文本保留"
    await engine.dispose()


class _RecordingCache:
    def __init__(self) -> None:
        self.puts: list[tuple[str, str]] = []
        self.store: dict[tuple[str, str], str] = {}

    # context= 会话历史指纹（全库核对七 中-2）：runner 查/写缓存都会带，替身必须接住
    async def get(self, agent: str, query: str, *, subject=None, context=None):  # noqa: ANN001
        return None

    async def put(self, agent: str, query: str, answer: str, *, metadata=None, subject=None, context=None):  # noqa: ANN001
        self.puts.append((agent, query))
        self.store[(agent, query)] = answer

    async def invalidate(self, agent=None):  # noqa: ANN001
        return 0

    def stats(self):  # noqa: ANN201
        return {}


async def test_tool_driven_answers_are_not_cached(settings):
    """中-8：发生过工具调用的回答不落应答缓存——否则同一动作型请求第二次发送
    会命中缓存并跳过工具执行，把上次的"工单已创建"回放成事实（实测复现）。"""
    runner, _llm = make_kernel(
        [
            turn(tool_calls=[("get_order", {"order_id": "ORD20240001"})]),
            turn(content="订单已发货。"),
            turn(tool_calls=[("get_order", {"order_id": "ORD20240001"})]),
            turn(content="订单已发货。"),
        ],
        settings,
        specs=[REACT_SPEC],
    )
    cache = _RecordingCache()
    runner.services.container.cache = cache
    session = await runner.create_session("alice", "cs")
    run1 = await runner.start_run(session.id, "查一下订单 ORD20240001", run_id="run-r3-c1", wait=True)
    run2 = await runner.start_run(session.id, "查一下订单 ORD20240001", run_id="run-r3-c2", wait=True)
    assert run1.status is RunStatus.COMPLETED and run2.status is RunStatus.COMPLETED
    assert cache.puts == [], "工具调用过的回答不得落缓存"
    results = [e.data.get("tool") for e in run2.events if e.type == EventType.TOOL_RESULT.value]
    assert results == ["get_order"], "第二次发送必须真实执行工具（不得命中缓存跳过）"

    # 纯模型回答（零工具调用）仍正常缓存
    runner2, _llm2 = make_kernel([turn(content="1+1 等于 2。"), turn(content="1+1 等于 2。")], settings, specs=[REACT_SPEC])
    cache2 = _RecordingCache()
    runner2.services.container.cache = cache2
    s2 = await runner2.create_session("alice", "cs")
    await runner2.start_run(s2.id, "1+1 等于几？", run_id="run-r3-c3", wait=True)
    assert len(cache2.puts) == 1, "纯模型回答应正常落缓存"


async def test_failed_approval_claim_leaves_no_audit_row(tmp_path):
    """中-9：stale tool_call_id 的审批 → 409 且不留审计行——原实现先落审计后
    认领，失败请求也留下 outcome=ok 的"批准"记录，同一 run 出现两次成功批准。"""
    from tests.test_api import (
        _live_server,
        _start_refund_and_wait_approval,
    )
    from tests.test_api import (
        make_settings as api_settings,
    )

    settings = api_settings(tmp_path)
    async with _live_server(settings) as (http, _state):
        run_id, _sid = await _start_refund_and_wait_approval(http)
        assert run_id, "应先收到 approval.required"

        r1 = await http.post(
            f"/api/v1/runs/{run_id}/approval",
            headers={"X-API-Key": "test-editor-key"},
            json={"decision": "approve", "tool_call_id": "call_bogus"},
        )
        assert r1.status_code == 409

        r2 = await http.post(
            f"/api/v1/runs/{run_id}/approval", headers={"X-API-Key": "test-editor-key"}, json={"decision": "approve"}
        )
        assert r2.status_code == 200

        rows = (
            await http.get("/api/v1/audit", headers={"X-API-Key": "test-admin-key"}, params={"action": "run.approval"})
        ).json()["records"]
        mine = [r for r in rows if r["resource"] == run_id]
        assert len(mine) == 1, f"409 不得留审计行，成功审批恰好一条：{[(r['outcome'], r['detail']) for r in mine]}"
        assert mine[0]["outcome"] == "ok" and mine[0]["detail"]["tool"] == "process_refund"


async def test_concurrent_start_runs_and_metadata_writes_are_locked(settings):
    """中-10：start_run 的会话追加写与 rename/archive 的元数据写统一纳入每会话锁，
    且锁内重读最新消息——并发发起不再互相整表覆盖（用户消息丢失），元数据写不再
    抹掉并发 run 持久化的协议消息。"""
    runner, _llm = make_kernel(
        [turn(content="回答一。"), turn(content="回答二。"), turn(content="回答三。")],
        settings,
        specs=[REACT_SPEC],
    )
    session = await runner.create_session("alice", "cs")
    runs = await asyncio.gather(
        runner.start_run(session.id, "问题一", run_id="run-r3-l1"),
        runner.start_run(session.id, "问题二", run_id="run-r3-l2"),
    )
    for run in runs:
        await _wait_terminal(runner, run.id)
    stored = await runner.get_session(session.id)
    user_contents = [m.content for m in stored.messages if m.role.value == "user"]
    assert user_contents == ["问题一", "问题二"], f"并发发起的用户消息不得互相覆盖：{user_contents}"
    assert sum(1 for m in stored.messages if m.role.value == "assistant") == 2

    # 元数据写（rename/archive）不得抹掉会话消息
    renamed = await runner.rename_session(session.id, "改名后的会话")
    assert renamed is not None and renamed.title == "改名后的会话"
    stored = await runner.get_session(session.id)
    assert [m.content for m in stored.messages if m.role.value == "user"] == ["问题一", "问题二"]
    archived = await runner.archive_session(session.id, archived=True)
    assert archived is not None and archived.archived is True
    stored = await runner.get_session(session.id)
    assert len(stored.messages) == 4, "元数据写后消息不得丢失"


async def test_sandbox_tmpfs_quota_bounds_writes(settings, tmp_path):
    """中-11：监狱 tmpfs 挂载带显式 size 配额——沙箱代码不能再用无限写 /tmp
    绕过 RLIMIT_AS 耗尽宿主内存（tmpfs 页计入 shmem，不受地址空间限制）。"""

    from myagent.tools import sandbox

    if sandbox._unshare_path() is None:  # noqa: SLF001 - 与既有沙箱测试同款探测
        pytest.skip("unshare/user namespaces 不可用")
    if not sandbox._fs_jail_works(sandbox._unshare_path()):  # noqa: SLF001
        pytest.skip("文件系统监狱自检失败（内核不支持挂载命名空间）")

    workspace = tmp_path / "ws"
    workspace.mkdir()
    # 33MB > /tmp 的 32m 配额，但 < RLIMIT_FSIZE 的 50MB——写满即 ENOSPC，
    # 由 tmpfs 配额（而非文件大小限制）触发
    result = sandbox.run_python(
        "data = b'x' * (33 * 1024 * 1024)\n"
        "written = 0\n"
        "try:\n"
        "    with open('/tmp/big.bin', 'wb') as f:\n"
        "        f.write(data)\n"
        "    written = 1\n"
        "except OSError as exc:\n"
        "    print('OSERR', exc.errno)\n"
        "print('written', written)\n",
        workspace,
        timeout=30,
    )
    assert "OSERR 28" in result["stdout"], f"33MB 写入应被 tmpfs 配额拒绝（ENOSPC）：{result['stdout']!r} {result['stderr']!r}"
    assert result["exit_code"] == 0


async def test_http_request_caps_response_bytes(settings, monkeypatch):
    """中-12：http_request 流式读取并按字节上限截断——原实现 response.text 无上限
    读完整个 body 才截断，模型诱导访问大文件即服务端 OOM 面。"""
    import httpx2 as httpx

    from myagent.tools import builtin

    big = "x" * 2_000_000  # 2MB 响应体，远超 max_chars×4 的有效上限

    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=big)

    transport = httpx.MockTransport(handler)
    original = httpx.AsyncClient
    mp = pytest.MonkeyPatch()
    mp.setattr(httpx, "AsyncClient", lambda **kw: original(transport=transport, **{k: v for k, v in kw.items() if k != "transport"}))
    mp.setattr(builtin, "_resolve", lambda host: ["93.184.216.34"])  # 高-1 后校验+钉住同源，公网解析即可通过
    try:
        ctx = _r3_tool_ctx(settings)
        result = await builtin.http_request.run({"url": "https://big.example/blob", "max_chars": 4000}, ctx)
    finally:
        mp.undo()
    assert result.success and "HTTP 200" in result.output
    assert len(result.output) < 100_000, f"输出必须远小于响应体：{len(result.output)}"
    assert "已截断" in result.output, "达到字节上限应给出截断标记"


def _r3_tool_ctx(settings):
    from myagent.core.tools.base import ToolContext
    from tests.test_agent_kernel import _ContainerStub

    return ToolContext(user_id="bob", services=_ContainerStub(settings))


def test_dead_configs_and_permissions_removed():
    """低-13：死配置与死权限清理——traces_enabled/log_prompts/summary_trigger_ratio/
    agent.parallel_tool_calls 定义后从未被读取；agent:read/trace:read/memory:own
    从未被 require。feedback:write 保留并接线到反馈端点。"""
    from myagent.config import Settings

    cfg = Settings(_env_file=None)
    assert not hasattr(cfg.observability, "traces_enabled")
    assert not hasattr(cfg.audit, "log_prompts")
    assert not hasattr(cfg.context, "summary_trigger_ratio")
    assert not hasattr(cfg.agent, "parallel_tool_calls")

    from myagent.security.permissions import ROLE_PERMISSIONS, Principal, has_permission

    for role in ("admin", "editor", "viewer"):
        assert "trace:read" not in ROLE_PERMISSIONS.get(role, frozenset())
        assert "agent:read" not in ROLE_PERMISSIONS.get(role, frozenset())
        assert "memory:own" not in ROLE_PERMISSIONS.get(role, frozenset())
    assert "feedback:write" in ROLE_PERMISSIONS["viewer"], "feedback:write 保留（已接线）"
    editor = Principal.from_roles("x", ["editor"])
    assert has_permission(editor, "feedback:write")
    zero = Principal(subject="dave")
    assert not has_permission(zero, "feedback:write")


async def test_feedback_endpoint_requires_permission(tmp_path):
    """低-13（接线面）：feedback:write 现在被真实检查——零权限 key 403，
    viewer 正常打分。"""
    async with _r3_live_server(tmp_path) as http:
        headers = {"X-API-Key": "r3-viewer-key"}
        session = (await http.post("/api/v1/sessions", headers=headers, json={"agent": "general"})).json()["session"]["id"]
        # viewer 自己发起一次 run（离线 demo 模型直接完成）
        stream = await http.post(
            "/api/v1/chat",
            headers=headers,
            json={"session_id": session, "content": "现在几点了"},
            timeout=30,
        )
        assert stream.status_code == 200
        runs = (await http.get("/api/v1/runs", headers=headers, params={"session_id": session})).json()["runs"]
        assert runs, "应产生一次 run"
        run_id = runs[0]["id"]

        r_zero = await http.post(
            f"/api/v1/runs/{run_id}/feedback", headers={"X-API-Key": "r3-noperm-key"}, json={"rating": 1}
        )
        assert r_zero.status_code == 403, r_zero.text
        r_viewer = await http.post(
            f"/api/v1/runs/{run_id}/feedback", headers={"X-API-Key": "r3-viewer-key"}, json={"rating": 1}
        )
        assert r_viewer.status_code == 200, r_viewer.text


def test_agents_yaml_header_documentation_matches_implementation():
    """低-14：agents.yaml 头注如实描述失效机制——第二轮低-32⑪ 声称已更正但文件
    仍写"缓存按文件 mtime 失效"（实现为内容 blake2b 指纹）。"""
    from pathlib import Path

    from myagent.utils import resolve_asset

    text = Path(resolve_asset("prompts/agents.yaml")).read_text(encoding="utf-8")
    assert "mtime" not in text, "头注不得再宣称 mtime 失效（实现为内容指纹）"
    assert "blake2b" in text


async def test_offline_demo_model_drives_plan_execute(settings, tmp_path):
    """低-15：离线 DemoLLM 支撑 plan_execute——原先规划环节 echo 兜底（计划标题
    全是"…"占位）、步骤零工具调用、综合报"专家结果为空"，README 的离线
    data_analysis 场景不可用。现在：单步计划可解析、步骤按意图真实调 SQL、
    综合汇总工具结果。"""
    from myagent.core.agents.loops import LoopServices
    from myagent.core.context_engineering import ContextBuilder
    from myagent.core.llm.fake import DemoLLM
    from myagent.core.runtime.runner import AgentRunner
    from myagent.core.tools.base import ToolRegistry
    from myagent.tools.business import seed_demo_sqlite
    from myagent.tools.sql import sql_query
    from tests.test_agent_kernel import _ContainerStub, _RouterStub, boom_tool, get_order, process_refund

    db_path = seed_demo_sqlite(tmp_path / "sales_demo.db")
    settings.tools.sql_databases = {"default": str(db_path)}

    spec = AgentSpec(name="analyst", mode="plan_execute", system_prompt="数据分析师", use_memory=False, use_knowledge=False, max_steps=8)
    llm = DemoLLM(model="demo-rules")
    registry = ToolRegistry(approval_policy="dangerous")
    registry.register_all([get_order, process_refund, boom_tool, sql_query])
    services = LoopServices(
        router=_RouterStub(llm),
        registry=registry,
        context_builder=ContextBuilder(max_input_tokens=8_000, keep_last=12),
        settings=settings,
        container=_ContainerStub(settings),
    )
    agents = AgentRegistry()
    agents.register(spec)
    runner = AgentRunner(services, agents, approval_policy="dangerous", max_seconds_per_run=30)

    session = await runner.create_session("analyst", "analyst")
    from myagent.security.permissions import Principal

    admin = Principal.from_roles("analyst", ["admin"])  # admin 持 sql:readonly（editor 缺口归 低-16）
    run = await runner.start_run(
        session.id, "统计每个商品类别的销量和销售额，找出卖得最好的类别", run_id="run-r3-plan", wait=True, principal=admin
    )
    assert run.status is RunStatus.COMPLETED, run.error
    types = [e.type for e in run.events]
    assert EventType.PLAN_CREATED.value in types
    plan_event = next(e for e in run.events if e.type == EventType.PLAN_CREATED.value)
    assert plan_event.data["steps"][0]["title"] != "…", "计划标题不得是占位符"
    tool_results = [e.data.get("tool") for e in run.events if e.type == EventType.TOOL_RESULT.value]
    assert "sql_query" in tool_results, f"步骤必须真实调用 SQL 工具：{tool_results}"
    assert "无线降噪耳机" in run.output, f"综合应包含真实查询结果：{run.output!r}"


async def test_editor_role_can_use_readonly_sql(settings, tmp_path):
    """低-16：editor 角色补 sql:readonly——sql_query 声明该权限而内置 editor 原先
    没有，默认角色下 data_analyst 的 SQL 腿必被权限拒绝/工具隐藏。用与低-15 同款
    离线场景、editor 发起，SQL 腿必须真实执行。"""
    from myagent.core.agents.loops import LoopServices
    from myagent.core.context_engineering import ContextBuilder
    from myagent.core.llm.fake import DemoLLM
    from myagent.core.runtime.runner import AgentRunner
    from myagent.core.tools.base import ToolRegistry
    from myagent.security.permissions import Principal, has_permission
    from myagent.tools.business import seed_demo_sqlite
    from myagent.tools.sql import sql_query
    from tests.test_agent_kernel import _ContainerStub, _RouterStub, boom_tool, get_order, process_refund

    editor = Principal.from_roles("analyst", ["editor"])
    assert has_permission(editor, "sql:readonly"), "editor 必须持有 sql:readonly"
    viewer = Principal.from_roles("c", ["viewer"])
    assert not has_permission(viewer, "sql:readonly"), "viewer 仍不持有（只读分析不给最小角色）"

    db_path = seed_demo_sqlite(tmp_path / "sales_demo.db")
    settings.tools.sql_databases = {"default": str(db_path)}
    spec = AgentSpec(name="analyst", mode="plan_execute", system_prompt="数据分析师", use_memory=False, use_knowledge=False, max_steps=8)
    llm = DemoLLM(model="demo-rules")
    registry = ToolRegistry(approval_policy="dangerous")
    registry.register_all([get_order, process_refund, boom_tool, sql_query])
    services = LoopServices(
        router=_RouterStub(llm),
        registry=registry,
        context_builder=ContextBuilder(max_input_tokens=8_000, keep_last=12),
        settings=settings,
        container=_ContainerStub(settings),
    )
    agents = AgentRegistry()
    agents.register(spec)
    runner = AgentRunner(services, agents, approval_policy="dangerous", max_seconds_per_run=30)
    session = await runner.create_session("analyst", "analyst")
    run = await runner.start_run(
        session.id, "统计每个商品类别的销量和销售额，找出卖得最好的类别", run_id="run-r3-sql", wait=True, principal=editor
    )
    assert run.status is RunStatus.COMPLETED, run.error
    tool_results = [e.data.get("tool") for e in run.events if e.type == EventType.TOOL_RESULT.value]
    assert "sql_query" in tool_results, f"editor 发起的 SQL 腿必须真实执行：{tool_results}"


async def test_python_execute_cleans_stale_workspaces(settings, tmp_path):
    """低-17：clean_workspace 接线到 python_execute——原先定义后零调用，每会话
    工作区目录随会话数无界累积。超过 keep_last=50 时最旧的被清理。"""
    from myagent.core.tools.base import ToolContext
    from myagent.tools import sandbox
    from tests.test_agent_kernel import _ContainerStub

    base = tmp_path / "sandbox"
    base.mkdir()
    for i in range(52):
        stale = base / f"sess-{i:03d}"
        stale.mkdir()
        os.utime(stale, (1_000_000_000 + i, 1_000_000_000 + i))  # 递增 mtime，前两个最旧
    fresh = base / "sess-active"
    fresh.mkdir()
    ctx = ToolContext(session_id="sess-active", user_id="bob", services=_ContainerStub(settings))
    # 让活动会话工作区指向 tmp_path 下的 sandbox 目录
    settings.tools.sandbox_dir = base
    result = await sandbox.python_execute.run({"code": "print('ok')"}, ctx)
    assert result.success, result.output
    remaining = sorted(p.name for p in base.iterdir() if p.is_dir())
    assert len(remaining) <= 51, f"超出 keep_last 的最旧工作区应被清理：{len(remaining)}"
    assert "sess-000" not in remaining and "sess-001" not in remaining, "最旧两个应被删除"
    assert "sess-active" in remaining, "活动会话工作区保留"


async def test_run_owner_check_fails_closed_when_session_missing(tmp_path):
    """低-21：run 归属校验 fail-closed——会话查不到时原先跳过属主检查
    （`if session and not ...` fail-open）。DB 后端删会话级联删 run 使窗口
    不可达，但内存版存储删会话不删 run：这里绕过级联直接删会话行复现窗口，
    断言 404 而非泄漏 run 全文。"""
    import sqlite3

    from tests.test_api import _live_server, make_settings

    settings = make_settings(tmp_path)
    async with _live_server(settings) as (http, _state):
        headers = {"X-API-Key": "test-editor-key"}
        session = (await http.post("/api/v1/sessions", headers=headers, json={"agent": "general"})).json()["session"]["id"]
        stream = await http.post("/api/v1/chat", headers=headers, json={"session_id": session, "content": "现在几点了"}, timeout=30)
        assert stream.status_code == 200
        runs = (await http.get("/api/v1/runs", headers=headers, params={"session_id": session})).json()["runs"]
        assert runs
        run_id = runs[0]["id"]

        # 绕过仓储级联：裸 SQL 只删会话行（内存版存储的等价场景）
        db_file = settings.database_url.split("///", 1)[-1]
        conn = sqlite3.connect(db_file)
        conn.execute("PRAGMA foreign_keys=OFF")
        conn.execute("DELETE FROM sessions WHERE id = ?", (session,))
        conn.commit()
        conn.close()

        for path in (f"/runs/{run_id}", f"/runs/{run_id}/events"):
            r_viewer = await http.get(path, headers={"X-API-Key": "test-viewer-key"})
            assert r_viewer.status_code == 404, f"{path} 会话缺失必须 fail-closed：{r_viewer.status_code} {r_viewer.text[:120]}"
            assert "现在几点了" not in r_viewer.text, "不得泄漏 run 内容"


async def test_cancelled_park_closes_pending_tool_call(settings):
    """补遗-22（真实模型回归发现）：取消停车 run 必须像 deny 一样给待审批的
    tool_call 补结果闭合消息——否则历史里留下未答复的请求，后续 run 的模型会
    把被用户取消的危险操作重新发起（实测 GLM 重新发起被取消的退款并二次停车）。"""
    runner, _llm = make_kernel(
        [
            turn(tool_calls=[("process_refund", {"order_id": "ORD-1", "amount": 99})]),  # 停车
            turn(content="算术问题的回答。"),
        ],
        settings,
        specs=[REACT_SPEC],
    )
    session = await runner.create_session("alice", "cs")
    run1 = await runner.start_run(session.id, "退款", run_id="run-r3-cx1")
    run1 = await _wait_park(runner, run1.id)
    pending_id = run1.pending_call.id
    assert await runner.request_cancel(run1.id) is True

    stored = await runner.get_session(session.id)
    closing = [m for m in stored.messages if m.role.value == "tool" and m.tool_call_id == pending_id]
    assert closing, "取消后必须为待审批调用补工具结果闭合消息"
    assert "取消" in closing[0].content

    # 模型可见协议不再有悬空请求：sanitize 不需要合成占位结果
    from myagent.core.llm.base import sanitize_for_provider

    cleaned = sanitize_for_provider(stored.messages)
    assert not any("tool result unavailable" in (m.content or "") for m in cleaned), "悬空请求应被真实闭合消息配对"
    run2 = await runner.start_run(session.id, "顺便问下天气", run_id="run-r3-cx2")
    run2 = await _wait_terminal(runner, run2.id)
    assert run2.status is RunStatus.COMPLETED, run2.error
    assert not run2.pending_call, "新 run 不得再次请求同一审批"


async def test_invalid_eval_dataset_returns_422(tmp_path):
    """真实回归补遗：数据集格式错误应 422（原实现 pydantic ValidationError 未映射，
    实测 500 internal_error）。"""
    datasets = tmp_path / "datasets"
    datasets.mkdir()
    (datasets / "bad.json").write_text('{"id": "wrong-schema", "cases": [{"query": "x"}]}', encoding="utf-8")
    async with _r3_live_server(tmp_path, examples_dir_set=True) as http:
        r = await http.post("/api/v1/evals/run", headers={"X-API-Key": "r3-editor-key"}, json={"dataset": "bad"})
        assert r.status_code == 422, r.text
        body = r.json()["error"]
        # 四中-10 后由 EvalDataset.load 统一映射 InvalidInputError（消息不再含数据集名）
        assert body["code"] == "invalid_input" and "not a valid eval dataset" in body["message"]
