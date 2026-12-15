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
