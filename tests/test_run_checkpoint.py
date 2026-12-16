"""任意点 Checkpoint 续跑（list.md 面试缺口 #5）：failed run 从持久化检查点续跑。"""

from __future__ import annotations

from types import SimpleNamespace

from myagent.config import Settings
from myagent.core.agents.loops import LoopServices
from myagent.core.agents.spec import AgentSpec
from myagent.core.context_engineering import ContextBuilder
from myagent.core.events import EventType
from myagent.core.llm.fake import ScriptedLLM, turn
from myagent.core.memory import MemoryService, MemoryStore
from myagent.core.runtime.runner import AgentRunner, RunStatus
from myagent.core.tools.base import ToolRegistry
from myagent.security.permissions import Principal
from myagent.tools.business import business_tools
from tests.fake_embedder import FakeEmbedder


class _RouterStub:
    def __init__(self, llm: ScriptedLLM) -> None:
        self.llm_instance = llm

    def select(self, hint=None, *, tier=None, model=None):  # noqa: ANN001, ANN202
        return SimpleNamespace(
            llm=self.llm_instance,
            model=self.llm_instance.model,
            spec_name="default",
            tier="medium",
            reason="stub",
            estimated_cost=0.0,
        )


class AgentRegistryStub:
    def get(self, name: str) -> AgentSpec:
        return AgentSpec(name=name, description="d", persona="p")

    def register(self, spec: AgentSpec) -> None:
        pass

    def names(self) -> list[str]:
        return ["test"]


def _run(script: list, tmp_path) -> AgentRunner:
    settings = Settings(_env_file=None)
    llm = ScriptedLLM(script)
    registry = ToolRegistry(approval_policy="never")
    registry.register_all(business_tools())
    memory = MemoryService(MemoryStore(tmp_path / "m.db"), FakeEmbedder(128))
    services = LoopServices(
        router=_RouterStub(llm),  # type: ignore[arg-type]
        registry=registry,
        context_builder=ContextBuilder(max_input_tokens=8_000, keep_last=12),
        memory=memory,
        settings=settings,
        container=None,
    )
    return AgentRunner(services, AgentRegistryStub(), approval_policy="never")


async def _db_runner(script: list, tmp_path) -> AgentRunner:
    """HTTP 实际使用的 DB 后端：get_run 每次返回新对象，transition_run_status
    只改库不改内存对象——续跑的状态覆盖 bug 只在这条路径上复现。"""
    from myagent.db import DatabaseStore, init_db, make_engine, make_session_factory

    settings = Settings(_env_file=None, data_dir=tmp_path / "data")
    settings.ensure_dirs()
    engine = make_engine(settings.database_url)
    await init_db(engine)
    runner = _run(script, tmp_path)
    runner.store = DatabaseStore(make_session_factory(engine))
    return runner


async def test_failed_run_resumes_from_checkpoint(tmp_path):
    """崩溃模拟：会话已有两轮回合、run 是 failed——续跑从检查点继续，产出
    run.resumed 事件并完成，不重头执行（模型只被调用续跑所需轮次）。"""
    runner = _run([turn(content="answer"), turn(content="续跑答案")], tmp_path)
    session = await runner.create_session("alice", "test")
    # 首轮真跑（先让 run 走到一半：step.started 之后失败）
    crashed = await runner.start_run(session.id, "第一个问题", principal=Principal.admin(), agent="test", wait=True)
    assert crashed.status is RunStatus.COMPLETED  # 首轮正常完成
    # 第二轮模拟崩溃：直接造 failed 状态（会话里已有第一轮的完整历史）
    from myagent.core.runtime.runner import RunRecord

    crashed2 = RunRecord(id="run-crashed", session_id=session.id, agent="test", input="第二个问题", status=RunStatus.FAILED)
    await runner.store.create_run(crashed2)
    resumed = await runner.resume_run("run-crashed", wait=True)
    assert resumed.status is RunStatus.COMPLETED, resumed.error
    types = [e.type for e in resumed.events]
    assert EventType.RUN_RESUMED.value in types
    assert EventType.RUN_COMPLETED.value in types
    # 恢复事件带检查点信息（恢复的消息条数）
    resumed_event = next(e for e in resumed.events if e.type == EventType.RUN_RESUMED.value)
    assert resumed_event.data["restored_messages"] >= 2


async def test_resume_persists_running_not_failed_status(tmp_path):
    """回归：原子认领只改库不改内存对象——必须同步 run.status，否则后续的
    update_run(run) 用仍为 FAILED 的快照把状态写回（HTTP 续跑直接返回 failed，
    且状态回退让并发请求能重复认领）。"""
    runner = await _db_runner([turn(content="answer"), turn(content="续跑答案")], tmp_path)
    session = await runner.create_session("alice", "test")
    await runner.start_run(session.id, "第一个问题", principal=Principal.admin(), agent="test", wait=True)
    from myagent.core.runtime.runner import RunRecord

    crashed = RunRecord(id="run-status", session_id=session.id, agent="test", input="q", status=RunStatus.FAILED)
    await runner.store.create_run(crashed)

    written: list = []
    store_update = runner.store.update_run

    async def spy(run: RunRecord) -> None:
        written.append(run.status)
        await store_update(run)

    runner.store.update_run = spy  # type: ignore[method-assign]
    resumed = await runner.resume_run("run-status", wait=True)
    assert written and written[0] is RunStatus.RUNNING, written
    assert resumed.status is RunStatus.COMPLETED


async def test_resume_non_wait_returns_running_and_rejects_double_claim(tmp_path):
    """HTTP 端点口径（wait=False）：续跑立即返回 running 且库里也是 running；
    并发的第二次续跑被原子认领拒绝，防止危险工具被执行两次。"""
    import asyncio

    import pytest

    from myagent.core.runtime.runner import RunRecord

    # 让在途任务停在模型调用上，断言期间不会抢先跑到终态
    script = [turn(content="answer"), turn(content="续跑答案", delay=0.8)]
    runner = await _db_runner(script, tmp_path)
    session = await runner.create_session("alice", "test")
    await runner.start_run(session.id, "第一个问题", principal=Principal.admin(), agent="test", wait=True)
    crashed = RunRecord(id="run-nonwait", session_id=session.id, agent="test", input="q", status=RunStatus.FAILED)
    await runner.store.create_run(crashed)

    resumed = await runner.resume_run("run-nonwait")  # 默认 wait=False，与 POST /runs/{id}/resume 一致
    assert resumed.status is RunStatus.RUNNING, resumed.error
    assert (await runner.get_run("run-nonwait")).status is RunStatus.RUNNING
    # 第二次续跑重新读库即见 running，被状态守卫拒绝（原子认领之外的第一道闸）
    with pytest.raises(ValueError, match="not failed"):
        await runner.resume_run("run-nonwait")

    task = runner._tasks["run-nonwait"]
    await asyncio.wait_for(runner._await_task("run-nonwait", task), timeout=10)
    assert (await runner.get_run("run-nonwait")).status is RunStatus.COMPLETED


async def test_resume_prep_failure_releases_claim(tmp_path):
    """认领后准备失败（agent 已被热加载移除）必须回退到 failed——否则 run
    永久楔死在 running，既不能再续跑也占着会话并发槽。"""
    import pytest

    from myagent.core.runtime.runner import RunRecord

    runner = await _db_runner([turn(content="unused")], tmp_path)
    session = await runner.create_session("alice", "test")
    crashed = RunRecord(id="run-prep-fail", session_id=session.id, agent="test", input="q", status=RunStatus.FAILED)
    await runner.store.create_run(crashed)

    original_get = runner.agents.get

    def missing_agent(name):
        return None if name == "test" else original_get(name)

    runner.agents.get = missing_agent  # type: ignore[method-assign]
    with pytest.raises(ValueError, match="unknown agent"):
        await runner.resume_run("run-prep-fail")
    # 回退到 failed：第二次续跑不再被 "not failed" 挡住
    assert (await runner.get_run("run-prep-fail")).status is RunStatus.FAILED


async def test_resume_scratchpad_baseline_cleans_stale_snapshot(tmp_path):
    """续跑必须带 scratchpad_baseline：否则循环完成时的 plan_execute pop
    会被 _persist_session 从库内旧值回填，残留快照让下次请求误入恢复分支。"""
    from myagent.core.runtime.runner import RunRecord

    runner = await _db_runner([turn(content="unused")], tmp_path)
    session = await runner.create_session("alice", "test")
    session.scratchpad["plan_execute"] = {"plan": [{"id": 1, "title": "x"}], "progress": [], "cursor": 0}
    await runner.store.save_session(session)
    crashed = RunRecord(id="run-scratch", session_id=session.id, agent="test", input="q", status=RunStatus.FAILED)
    await runner.store.create_run(crashed)

    captured: dict = {}

    async def fake_resumed(run, session, loop, spec, principal, state, budget):
        captured["baseline"] = set(state.scratchpad_baseline)
        state.scratchpad.pop("plan_execute", None)  # 模拟循环完成时的快照清理
        await runner._persist_session(session, state)

    runner._execute_resumed = fake_resumed  # type: ignore[method-assign]
    await runner.resume_run("run-scratch", wait=True)
    assert "plan_execute" in captured["baseline"]
    assert "plan_execute" not in (await runner.get_session(session.id)).scratchpad


async def test_resume_fans_out_events_to_subscribers(tmp_path):
    """续跑期事件（run.resumed）必须推给已订阅的 SSE 队列——与首轮同款 fanout。"""
    from myagent.core.runtime.runner import RunRecord

    runner = await _db_runner([turn(content="answer")], tmp_path)
    session = await runner.create_session("alice", "test")
    crashed = RunRecord(id="run-fanout", session_id=session.id, agent="test", input="q", status=RunStatus.FAILED)
    await runner.store.create_run(crashed)
    queue = runner.subscribe("run-fanout")
    try:
        await runner.resume_run("run-fanout", wait=True)
        types = []
        while not queue.empty():
            types.append(queue.get_nowait().type)
        assert EventType.RUN_RESUMED.value in types, types
    finally:
        runner.unsubscribe("run-fanout", queue)


async def test_resume_rejects_non_failed_run(tmp_path):
    """只有 failed 可续：completed run 拒绝（不是崩溃，没有检查点语义）。"""
    runner = _run([turn(content="answer")], tmp_path)
    session = await runner.create_session("alice", "test")
    run = await runner.start_run(session.id, "q", principal=Principal.admin(), agent="test", wait=True)
    import pytest

    with pytest.raises(ValueError, match="not failed"):
        await runner.resume_run(run.id)


async def test_resume_unknown_run_raises(tmp_path):
    runner = _run([turn(content="answer")], tmp_path)
    import pytest

    with pytest.raises(KeyError):
        await runner.resume_run("run-nope")


async def test_resume_budget_continues_not_resets(tmp_path):
    """续跑预算从 run.usage 接回——不因续跑刷新（否则反复崩溃+续跑可绕过
    成本/步数约束）。"""
    runner = _run([turn(content="answer")], tmp_path)
    session = await runner.create_session("alice", "test")
    from myagent.core.runtime.runner import RunRecord

    crashed = RunRecord(
        id="run-budget",
        session_id=session.id,
        agent="test",
        input="q",
        status=RunStatus.FAILED,
        usage={"steps": 3, "tool_calls": 2, "cost": 0.01},
    )
    await runner.store.create_run(crashed)
    resumed = await runner.resume_run("run-budget", wait=True)
    assert resumed.status is RunStatus.COMPLETED
    # 预算从 3 步接回：总步数 ≥ 3（不是从 0 重来）
    assert resumed.usage.get("steps", 0) >= 3
