"""llm.request 输入快照（list.md 面试缺口 #17）：最终 Prompt 快照事件化。"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from myagent.config import Settings
from myagent.core.agents.loops import LoopServices
from myagent.core.agents.spec import AgentSpec
from myagent.core.context_engineering import ContextBuilder
from myagent.core.llm.fake import ScriptedLLM, turn
from myagent.core.memory import MemoryService, MemoryStore
from myagent.core.runtime.runner import AgentRunner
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


def _run(script: list, *, prompt_snapshot: bool | None = None, tmp_path=None) -> AgentRunner:
    settings = Settings(_env_file=None)
    if prompt_snapshot is not None:
        settings.observability.prompt_snapshot = prompt_snapshot
    llm = ScriptedLLM(script)
    registry = ToolRegistry(approval_policy="never")
    registry.register_all(business_tools())
    memory = MemoryService(
        MemoryStore(tmp_path / "m.db") if tmp_path else MemoryStore(":memory:"),
        FakeEmbedder(128),
    )
    services = LoopServices(
        router=_RouterStub(llm),  # type: ignore[arg-type]
        registry=registry,
        context_builder=ContextBuilder(max_input_tokens=8_000, keep_last=12),
        memory=memory,
        settings=settings,
        container=None,
    )
    return AgentRunner(services, AgentRegistryStub(), approval_policy="never")


class AgentRegistryStub:
    def get(self, name: str) -> AgentSpec:
        return AgentSpec(name=name, description="d", persona="p")

    def register(self, spec: AgentSpec) -> None:
        pass

    def names(self) -> list[str]:
        return ["test"]


async def test_llm_request_event_carries_full_messages_snapshot(tmp_path):
    """每次模型调用发 llm.request 事件：含发送给模型的完整消息（含系统提示）。"""
    from myagent.core.events import EventType

    runner = _run([turn(content="answer")], tmp_path=tmp_path)
    session = await runner.create_session("alice", "test")
    session_id = session.id
    run = await runner.start_run(session_id, "my question", principal=Principal.admin(), agent="test", wait=True)
    requests = [e for e in run.events if e.type == EventType.LLM_REQUEST.value]
    assert len(requests) >= 1
    snapshot = requests[0].data["messages"]
    # 系统提示在快照里（模型实际看到的第一个消息）
    assert snapshot[0]["role"] == "system"
    assert "my question" in json_dumps(snapshot)
    assert snapshot[-1]["role"] == "user"
    assert snapshot[-1]["content"] == "my question"


async def test_snapshot_disabled_emits_no_event(tmp_path):
    """开关关闭（PROMPT_SNAPSHOT=false）时不发 llm.request——零开销路径。"""
    from myagent.core.events import EventType

    runner = _run([turn(content="answer")], prompt_snapshot=False, tmp_path=tmp_path)
    session = await runner.create_session("alice", "test")
    run = await runner.start_run(session.id, "q", principal=Principal.admin(), agent="test", wait=True)
    assert not [e for e in run.events if e.type == EventType.LLM_REQUEST.value]


async def test_snapshot_enabled_by_default(tmp_path):
    """默认开启：MYAGENT_OBSERVABILITY__PROMPT_SNAPSHOT 未配置时走快照路径。"""
    from myagent.core.events import EventType

    runner = _run([turn(content="answer")], tmp_path=tmp_path)
    session = await runner.create_session("alice", "test")
    run = await runner.start_run(session.id, "q", principal=Principal.admin(), agent="test", wait=True)
    assert [e for e in run.events if e.type == EventType.LLM_REQUEST.value]


async def test_snapshot_pii_redacted_on_persist(tmp_path):
    """llm.request 快照落库与 message.* 同口径脱敏——用户消息里的手机号等
    PII 不落 run_events（14 天保留期进 DB 备份）。"""
    import json as _json

    from myagent.core.events import EventEmitter, EventType
    from myagent.core.runtime.runner import RunRecord, RunStatus
    from myagent.db.models import init_db, make_engine, make_session_factory
    from myagent.db.repository import DatabaseStore

    engine = make_engine(f"sqlite+aiosqlite:///{tmp_path / 'snap-redact.db'}")
    await init_db(engine)
    store = DatabaseStore(make_session_factory(engine))
    session = await store.create_session("alice", "test")
    run = RunRecord(id="run-snap-redact", session_id=session.id, agent="test")
    await store.create_run(run)
    emitter = EventEmitter(run.id)
    await emitter.emit(
        EventType.LLM_REQUEST.value,
        {
            "model": "test-model",
            "messages": [
                {"role": "system", "content": "sys"},
                {"role": "user", "content": "我的手机号是 13800001234，帮我查一下"},
            ],
            "tools_count": 0,
        },
    )
    run.status = RunStatus.COMPLETED
    run.events = list(emitter.events)
    await store.update_run(run)
    loaded = await store.get_run(run.id)
    raw = _json.dumps([{"type": e.type, "data": e.data} for e in loaded.events], ensure_ascii=False)
    assert "13800001234" not in raw, "llm.request 快照手机号明文落库"
    request = next(e for e in loaded.events if e.type == EventType.LLM_REQUEST.value)
    assert "138****1234" in request.data["messages"][-1]["content"]


def json_dumps(obj: Any) -> str:
    import json

    return json.dumps(obj, ensure_ascii=False, default=str)
