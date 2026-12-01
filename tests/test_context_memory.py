"""Context engineering (budget, trimming, compaction) and long-term memory."""

from __future__ import annotations

from pathlib import Path

import pytest

from myagent.core.context_engineering import ContextBuilder, LLMSummarizer, count_tokens, split_history
from myagent.core.llm.fake import ScriptedLLM, turn
from myagent.core.memory import MemoryItem, MemoryService, MemoryStore
from myagent.core.types import Message, Role, tool_message, user_message
from tests.fake_embedder import FakeEmbedder


def _history(turns: int, filler: int = 40) -> list[Message]:
    messages: list[Message] = []
    for index in range(turns):
        messages.append(user_message(f"问题 {index}: " + "内容" * filler))
        messages.append(Message(role=Role.ASSISTANT, content=f"回答 {index}: " + "说明" * filler))
    return messages


# ───────────────────────── history splitting ─────────────────────────
def test_split_history_keeps_recent_and_respects_budget():
    history = _history(20)
    window = split_history(history, keep_last=6, history_budget_tokens=10_000)
    assert len(window.kept) == 6 and window.summarized == history[:-6]
    assert window.kept == history[-6:]


def test_split_history_never_orphans_tool_pairs():
    request = Message(role=Role.ASSISTANT, content="", tool_calls=[{"id": "c1", "name": "x", "arguments": {}}])
    reply = tool_message("c1", "result")
    history = [
        user_message("q1"),
        Message(role=Role.ASSISTANT, content="a1"),
        user_message("q2"),
        request,
        reply,
        user_message("q3"),
    ]
    # Boundary lands on the tool reply → slides forward to include the request.
    window = split_history(history, keep_last=2, history_budget_tokens=10_000)
    assert window.kept[0] is request and window.kept[-1] == history[-1]
    # Budget forces dropping whole pairs from the front.
    tiny = split_history([user_message("q0"), request, reply], keep_last=50, history_budget_tokens=30)
    assert count_tokens(tiny.kept) <= 30 + count_tokens([reply])  # pairs stay intact


def test_split_history_empty_and_exact():
    assert split_history([], keep_last=5, history_budget_tokens=100).kept == []
    window = split_history(_history(2), keep_last=100, history_budget_tokens=100_000)
    assert len(window.kept) == 4 and window.summarized == []


# ───────────────────────── builder ─────────────────────────
class _FakeSummarizer:
    def __init__(self) -> None:
        self.calls: list[list[Message]] = []

    async def summarize_history(self, messages: list[Message]) -> str:
        self.calls.append(messages)
        return f"压缩了 {len(messages)} 条历史"


async def test_builder_assembles_fixed_recall_and_history():
    summarizer = _FakeSummarizer()
    builder = ContextBuilder(max_input_tokens=2_000, keep_last=4, summarizer=summarizer)
    system = [Message(role=Role.SYSTEM, content="你是客服助手。")]
    history = _history(10, filler=30)
    messages, budget, new_summary, _ids = await builder.build(
        system=system,
        history=history,
        tool_schemas=[{"type": "function", "function": {"name": "t", "parameters": {}}}],
        memory_block="- 用户偏好中文",
        knowledge_block="[1] 退货政策……",
    )
    assert messages[0].content == "你是客服助手。"
    # 召回块降信任位（第五轮设计风险 R1/R2）：USER 角色 + "数据非指令"围栏
    recall = [m for m in messages if m.metadata.get("kind") in ("memory", "knowledge")]
    assert {m.metadata["kind"] for m in recall} == {"memory", "knowledge"}
    assert all(m.role is Role.USER for m in recall)
    assert all(m.content.startswith(ContextBuilder.RECALL_FENCE_HEAD) for m in recall)
    assert all(m.content.rstrip().endswith(ContextBuilder.RECALL_FENCE_TAIL) for m in recall)
    assert messages[-4:] == history[-4:]
    assert new_summary == "压缩了 16 条历史" and summarizer.calls
    assert budget.total_tokens > 0 and budget.history_tokens == count_tokens(history[-4:])
    assert any("compacting" in note for note in budget.notes)


async def test_builder_without_summarizer_drops_overflow():
    builder = ContextBuilder(max_input_tokens=800, keep_last=100)
    messages, budget, new_summary, _ids = await builder.build(
        system=[Message(role=Role.SYSTEM, content="sys")], history=_history(10), tool_schemas=[]
    )
    assert new_summary is None
    assert budget.total_tokens <= 800 or any("dropped" in n or "emergency" in n for n in budget.notes)
    # The latest user message always survives.
    assert any(m.role is Role.USER for m in messages[-3:])  # the latest user turn survives


async def test_builder_clips_tool_results():
    builder = ContextBuilder(max_input_tokens=20_000, keep_last=10, tool_result_max_tokens=50)
    big = tool_message("c1", "数据" * 5_000)
    messages, _budget, _s, _ids = await builder.build(system=[], history=[big, user_message("总结一下")], tool_schemas=[])
    clipped = next(m for m in messages if m.role is Role.TOOL)
    assert count_tokens([clipped]) <= 50 + 16 and "truncated" in clipped.content  # 预算 50 + 协议开销


async def test_llm_summarizer_uses_chat_and_truncates():
    llm = ScriptedLLM([turn("要点一\n要点二")])
    summarizer = LLMSummarizer(llm)
    summary = await summarizer.summarize_history(_history(3))
    assert summary == "要点一\n要点二"
    sent = llm.calls[0]
    assert sent[0]["role"] == "system" and "Compress" in sent[0]["content"]
    assert "用户:" in sent[1]["content"]


# ───────────────────────── memory ─────────────────────────
@pytest.fixture
def memory(tmp_path: Path) -> MemoryService:
    # Hash embeddings are less separable than real ones, hence the low thresholds.
    return MemoryService(
        MemoryStore(tmp_path / "mem.db"), FakeEmbedder(128), recall_top_k=3, recall_threshold=0.12, merge_threshold=0.75
    )


async def test_remember_recall_and_hits(memory: MemoryService):
    await memory.remember("alice", "用户偏好用中文交流", kind="preference", importance=0.9)
    await memory.remember("alice", "正在做电商推荐系统", kind="context", importance=0.6)
    await memory.remember("bob", "喜欢简洁的邮件", kind="preference")
    hits = await memory.recall("alice", "以后请说中文")
    assert hits and hits[0][0].text == "用户偏好用中文交流" and hits[0][1] >= 0.12
    bob_hits = await memory.recall("bob", "中文")
    assert all("中文" not in item.text for item, _ in bob_hits)  # alice's memories never leak to bob
    items = await memory.list_for("alice")
    assert items[0].hits >= 1  # recall bumps usage counters


async def test_near_duplicate_merges_instead_of_duplicating(memory: MemoryService):
    """相同文本重复入库必须合并为一行（不新增），importance 取最大值。

    近似语义合并依赖真实 embedding 的相似度分布，FakeEmbedder 的向量
    打散方式不具备语义区分度，故此处只验证确定性合并路径。
    """
    first = await memory.remember("alice", "用户在开发推荐系统项目", importance=0.6)
    merged = await memory.remember("alice", "用户在开发推荐系统项目", importance=0.8)
    assert merged.id == first.id  # same row updated
    assert merged.importance == 0.8  # importance 取最大
    assert merged.updated_at >= first.created_at
    assert len(await memory.list_for("alice")) == 1


async def test_recall_block_formats_for_context(memory: MemoryService):
    await memory.remember("alice", "用户要求简洁回复", importance=0.9)
    block = await memory.recall_block("alice", "怎么回复比较好")
    assert block.startswith("Long-term memory") and "- 用户要求简洁回复" in block
    assert await memory.recall_block("nobody", "x") == ""


async def test_extract_and_store_parses_llm_lines(tmp_path: Path):
    llm = ScriptedLLM(
        [
            turn(
                "preference | 0.9 | 用户要求用中文回复\nfact | 0.7 | 用户负责支付网关\nnoise line\nfact | 0.2 | 太不重要的\nbogus | 0.9 | 错误类型"
            ),
        ]
    )
    memory = MemoryService(
        MemoryStore(tmp_path / "mem.db"), FakeEmbedder(128), llm, auto_extract=True, extract_min_importance=0.5
    )
    saved = await memory.extract_and_store("alice", "以后用中文，我是做支付的", "好的")
    assert [item.text for item in saved] == ["用户要求用中文回复", "用户负责支付网关"]
    assert saved[0].kind == "preference" and saved[1].kind == "fact"
    assert all(item.metadata.get("source") == "auto" for item in saved)


async def test_forget_is_subject_scoped(memory: MemoryService):
    item = await memory.remember("alice", "临时事实", importance=0.5)
    assert await memory.forget("bob", item.id) is False
    assert await memory.forget("alice", item.id) is True
    assert await memory.list_for("alice") == []


async def test_store_roundtrip_persists_embeddings(tmp_path: Path):
    store = MemoryStore(tmp_path / "mem.db")
    embedder = FakeEmbedder(64)
    vector = await embedder.embed_one("持久化测试")
    store.upsert(MemoryItem(id="m1", subject="u", text="持久化测试", embedding=vector, metadata={"a": 1}))
    loaded = store.get("m1")
    assert loaded is not None and (loaded.embedding == vector).all()
    store.close()
    reopened = MemoryStore(tmp_path / "mem.db")
    again = reopened.get("m1")
    assert again is not None and (again.embedding == vector).all() and again.metadata == {"a": 1}
    reopened.close()
