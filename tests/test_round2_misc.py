"""第二轮审计修复杂项测试（list.md 中-20 / 低-21 / 低-32k），全部离线。"""

from __future__ import annotations

import json
import os
from types import SimpleNamespace
from typing import Any

import pytest


# ───────────────────────── 中-20：Redis 应答缓存后端 ─────────────────────────
class _FakeRedis:
    """最小 redis-like client（get/setex/expire/scan_iter/delete），不依赖真实 Redis。"""

    def __init__(self) -> None:
        self.store: dict[str, bytes] = {}
        self.fail = False

    def get(self, key):
        if self.fail:
            raise ConnectionError("redis down")
        return self.store.get(key)

    def setex(self, key, ttl, value):
        if self.fail:
            raise ConnectionError("redis down")
        self.store[key] = value

    def expire(self, key, ttl):
        pass

    def scan_iter(self, pattern):
        import fnmatch

        for key in list(self.store):
            if fnmatch.fnmatch(key, pattern):
                yield key

    def delete(self, key):
        self.store.pop(key, None)


def _make_backend(fake: _FakeRedis):
    from myagent.core.cache import RedisCacheBackend

    backend = RedisCacheBackend.__new__(RedisCacheBackend)
    backend.prefix = "test:"
    backend.ttl = 600
    backend._client = fake
    backend._available = True
    backend._retry_at = 0.0
    return backend


def _make_entry(query: str = "q", answer: str = "a", metadata: dict[str, Any] | None = None):
    from myagent.core.cache import CacheEntry

    return CacheEntry(query_hash="h", query=query, embedding=None, answer=answer, metadata=metadata or {})


def test_redis_backend_stores_json_not_pickle():
    """共享存储只落 JSON：pickle.loads 他人写入的字节即成反序列化攻击面（list.md 中-20）。"""
    backend = _make_backend(_FakeRedis())
    backend.put("k1", _make_entry("退货政策", "7 天无理由", metadata={"agent": "cs", "subject": "alice"}))
    raw = backend._client.store["test:k1"]
    payload = json.loads(raw.decode("utf-8"))  # 必须是合法 JSON
    assert payload == {"query": "退货政策", "answer": "7 天无理由", "metadata": {"agent": "cs", "subject": "alice"}}

    entry = backend.get("k1")
    assert entry is not None and entry.answer == "7 天无理由"
    assert entry.embedding is None  # ndarray 不跨副本传输
    assert entry.metadata["agent"] == "cs"


def test_redis_backend_non_json_metadata_degrades_to_str():
    """metadata 混入非 JSON 值时按字符串显式降级，写入不失败（list.md 中-20）。"""
    backend = _make_backend(_FakeRedis())
    backend.put("k2", _make_entry("q", "a", metadata={"tags": {"a", "b"}}))  # set 不可 JSON 序列化
    entry = backend.get("k2")
    assert entry is not None and isinstance(entry.metadata["tags"], str)


def test_redis_backend_recovers_after_backoff(monkeypatch):
    """Redis 异常 → 退避降级；时钟前拨 31s 后自动重试并恢复读写（list.md 中-20）。"""
    import myagent.core.cache as cache_mod

    fake = _FakeRedis()
    backend = _make_backend(fake)
    clock = {"now": 1000.0}
    monkeypatch.setattr(cache_mod.time, "monotonic", lambda: clock["now"])

    fake.fail = True
    backend.put("k", _make_entry("q", "a"))  # 不抛异常，静默降级
    assert backend._available is False
    assert backend._retry_at == 1000.0 + 30.0  # 失败时刻 + 30s 退避（REDIS_RETRY_BACKOFF_SECONDS）
    assert not fake.store, "退避降级期间写入不应到达 Redis"

    clock["now"] += 10  # 仍在退避期内
    assert backend.get("k") is None, "退避期内不应探测 Redis"
    assert backend._available is False

    clock["now"] += 31  # 越过退避窗口 → 下次操作放行重试
    fake.fail = False
    backend.put("k", _make_entry("q2", "恢复后的答案"))  # _gate() 放行 → 写入直达 Redis
    assert backend._available is True
    assert fake.store, "重试成功后应恢复写 Redis"
    entry = backend.get("k")
    assert entry is not None and entry.answer == "恢复后的答案"

    # 再次故障 → 重新进入退避
    fake.fail = True
    backend.put("k2", _make_entry("q", "a"))
    assert backend._available is False


# ───────────────────────── 低-21：HF_ENDPOINT 恢复覆盖失败路径 ─────────────────────────
def _boom_shared_fastembed(model: str, cache_dir: str | None) -> Any:
    raise RuntimeError("model files missing")


def test_fastembed_hf_endpoint_restored_on_load_failure(monkeypatch):
    """加载抛错也必须恢复 HF_ENDPOINT：否则进程内后续 HuggingFace 下载被永久导向镜像（list.md 低-21）。"""
    from myagent.core.llm import embeddings as emb_mod
    from myagent.errors import EmbeddingError

    monkeypatch.delenv("HF_ENDPOINT", raising=False)
    monkeypatch.setattr(emb_mod, "_shared_fastembed", _boom_shared_fastembed)

    embedder = emb_mod.FastEmbedEmbedder("BAAI/bge-small-zh-v1.5")
    assert os.environ["HF_ENDPOINT"] == "https://hf-mirror.com"  # 构造期已设默认值
    with pytest.raises(EmbeddingError):
        embedder._ensure_loaded()
    assert "HF_ENDPOINT" not in os.environ, "加载失败后环境变量必须恢复原状"


def test_fastembed_hf_endpoint_user_value_preserved_on_load_failure(monkeypatch):
    """用户自设的 HF_ENDPOINT 不被改动，失败后仍保留用户值。"""
    from myagent.core.llm import embeddings as emb_mod
    from myagent.errors import EmbeddingError

    monkeypatch.setenv("HF_ENDPOINT", "https://my-mirror.example.com")
    monkeypatch.setattr(emb_mod, "_shared_fastembed", _boom_shared_fastembed)

    embedder = emb_mod.FastEmbedEmbedder("BAAI/bge-small-zh-v1.5")
    with pytest.raises(EmbeddingError):
        embedder._ensure_loaded()
    assert os.environ["HF_ENDPOINT"] == "https://my-mirror.example.com"


# ───────────────────────── 低-32k：评测工具计数只认实际执行 ─────────────────────────
def _eval_run_stub(events: list[Any]) -> tuple[Any, Any]:
    """最小 case/run 桩，供 score_case 离线打分。"""
    case = SimpleNamespace(
        id="c1",
        expected_contains=[],
        forbidden_contains=[],
        expected_tools=["get_order"],
        forbidden_tools=[],
        must_cite=False,
        must_not_call_tools=False,
        max_latency_ms=None,
        max_cost_usd=None,
    )
    run = SimpleNamespace(
        output="ok",
        status=SimpleNamespace(value="completed"),
        error=None,
        citations=[],
        usage={"cost": 0.0},
        events=events,
        created_at=0.0,
        finished_at=1.0,
    )
    return case, run


def test_eval_tool_counting_ignores_unexecuted_tool_calls():
    """TOOL_CALL 在执行前全量发出：审批停车/被拒的调用无 TOOL_RESULT，
    不得计入已执行工具（list.md 低-32k，与审计链口径一致）。"""
    from myagent.core.events import EventType
    from myagent.evals.metrics import score_case

    # 只有 TOOL_CALL（随后审批停车，从未执行）→ 不计入
    events = [
        SimpleNamespace(type=EventType.TOOL_CALL, data={"tool": "get_order", "tool_call_id": "c1"}),
        SimpleNamespace(type=EventType.APPROVAL_REQUIRED, data={"tool": "get_order", "tool_call_id": "c1"}),
    ]
    case, run = _eval_run_stub(events)
    result = score_case(case, run)
    assert result.tool_calls == []
    assert result.scores["tool_recall"]["pass"] is False
    assert result.scores["tool_recall"]["missing"] == ["get_order"]

    # 正例：TOOL_RESULT（执行后发出）才计入
    executed = [SimpleNamespace(type=EventType.TOOL_RESULT, data={"tool": "get_order", "tool_call_id": "c1"})]
    case2, run2 = _eval_run_stub(executed)
    result2 = score_case(case2, run2)
    assert result2.tool_calls == ["get_order"]
    assert result2.scores["tool_recall"]["pass"] is True


def test_eval_no_tools_metric_ignores_unexecuted_tool_calls():
    """must_not_call_tools 口径同样只看实际执行：请求了工具但被审批拦下不算违例。"""
    from myagent.core.events import EventType
    from myagent.evals.metrics import score_case

    events = [SimpleNamespace(type=EventType.TOOL_CALL, data={"tool": "web_search", "tool_call_id": "c9"})]
    case, run = _eval_run_stub(events)
    case.must_not_call_tools = True
    case.expected_tools = []
    result = score_case(case, run)
    assert result.scores["no_tools"]["pass"] is True
    assert result.scores["no_tools"]["called"] == []
