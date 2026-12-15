"""工具调用幂等（list.md 面试缺口 #7）：框架级重放窗口 + 业务级幂等键。"""

from __future__ import annotations

import asyncio

import pytest

from myagent.core.tools.base import ToolContext, ToolRegistry, tool
from myagent.security.permissions import Principal


@tool
def echo(text: str) -> str:
    """Echo the text back."""
    return f"echo:{text}"


@tool
def failing_call(text: str) -> str:
    """Fail on first invocation only."""
    if failing_call.seen:
        return f"ok-after-retry:{text}"
    failing_call.seen = True
    raise RuntimeError("transient failure")


failing_call.seen = False


@tool
def double_hit(text: str, idempotency_key: str | None = None) -> str:
    """A write-like tool that counts real executions (idempotent keyed)."""
    double_hit.count += 1
    return f"executed:{double_hit.count}:{text}:{idempotency_key}"


double_hit.count = 0


def _ctx(**kwargs) -> ToolContext:
    base = {"run_id": "r1", "session_id": "s1", "user_id": "alice", "principal": Principal.admin()}
    base.update(kwargs)
    return ToolContext(**base)


@pytest.fixture(autouse=True)
def _reset_counters():
    """工具对象跨测试共享模块级计数器——每个测试前归零，保证断言与执行次数严格对应。"""
    double_hit.count = 0
    failing_call.seen = False
    yield


async def _call(registry, name, args, ctx):
    from myagent.core.types import ToolCall

    return await registry.invoke(ToolCall(name=name, arguments=args), ctx=ctx)


def test_same_tool_same_args_replayed_within_window():
    """窗口内同工具同参数第二次调用直接回放——写操作不产生第二次副作用。"""
    registry = ToolRegistry(approval_policy="never")
    registry.register(double_hit)
    double_hit.count = 0
    first = asyncio.run(_call(registry, "double_hit", {"text": "hi", "idempotency_key": "k1"}, _ctx()))
    second = asyncio.run(_call(registry, "double_hit", {"text": "hi", "idempotency_key": "k1"}, _ctx()))
    assert first.output == "executed:1:hi:k1"
    # 回放首次结果，工具实际只执行一次
    assert second.output == "executed:1:hi:k1"
    assert double_hit.count == 1


def test_different_args_not_replayed():
    """不同参数不同指纹，正常执行。"""
    registry = ToolRegistry(approval_policy="never")
    registry.register(echo)
    first = asyncio.run(_call(registry, "echo", {"text": "hi"}, _ctx()))
    second = asyncio.run(_call(registry, "echo", {"text": "other"}, _ctx()))
    assert first.output == "echo:hi"
    assert second.output == "echo:other"


def test_failed_results_not_replayed():
    """失败不进入重放窗口——模型自纠错的重试是正常路径，瞬时故障不能被回放固化。"""
    registry = ToolRegistry(approval_policy="never")
    registry.register(failing_call)
    results = [asyncio.run(_call(registry, "failing_call", {"text": "x"}, _ctx())) for _ in range(3)]
    # 第一次失败，后两次成功执行（未回放）
    assert results[0].success is False
    assert results[1].success is True and "ok-after-retry" in results[1].output
    assert results[2].success is True and "ok-after-retry" in results[2].output


def test_idempotency_key_wins_over_argument_fingerprint():
    """业务幂等键优先于参数指纹：同键不同参数的写调用只执行一次。"""
    registry = ToolRegistry(approval_policy="never")
    registry.register(double_hit)
    first = asyncio.run(_call(registry, "double_hit", {"text": "a", "idempotency_key": "order-42"}, _ctx()))
    second = asyncio.run(_call(registry, "double_hit", {"text": "b", "idempotency_key": "order-42"}, _ctx()))
    assert first.output == "executed:1:a:order-42"
    assert second.output == "executed:1:a:order-42"  # 回放首次结果，count 未增
    assert double_hit.count == 1


def test_replay_isolated_across_sessions():
    """重放按会话隔离：别的会话同参数调用必须真正执行，不能串答案。"""
    registry = ToolRegistry(approval_policy="never")
    registry.register(echo)
    first = asyncio.run(_call(registry, "echo", {"text": "hi"}, _ctx(run_id="r1", session_id="s1")))
    other = asyncio.run(_call(registry, "echo", {"text": "hi"}, _ctx(run_id="r2", session_id="s2")))
    assert first.output == "echo:hi"
    assert other.output == "echo:hi"
    # 两次都真正执行：回放窗口命中时第二次不应执行；不同会话必须执行。
    # 用执行计数验证
    registry2 = ToolRegistry(approval_policy="never")
    registry2.register(double_hit)
    a = asyncio.run(_call(registry2, "double_hit", {"text": "x", "idempotency_key": "k"}, _ctx(run_id="ra", session_id="sa")))
    b = asyncio.run(_call(registry2, "double_hit", {"text": "x", "idempotency_key": "k"}, _ctx(run_id="rb", session_id="sb")))
    assert a.output == "executed:1:x:k"
    assert b.output == "executed:2:x:k"


def test_replay_window_expiry_executes_again():
    """窗口过期后重新执行。"""
    registry = ToolRegistry(approval_policy="never", idempotent_replay_window_s=0.05)
    registry.register(echo)
    first = asyncio.run(_call(registry, "echo", {"text": "hi"}, _ctx()))
    asyncio.run(asyncio.sleep(0.1))
    second = asyncio.run(_call(registry, "echo", {"text": "hi"}, _ctx()))
    assert first.output == second.output == "echo:hi"
    # 过期后应重新执行：用双执行计数工具验证
    double_hit.count = 0
    registry2 = ToolRegistry(approval_policy="never", idempotent_replay_window_s=0.05)
    registry2.register(double_hit)
    asyncio.run(_call(registry2, "double_hit", {"text": "x", "idempotency_key": "k"}, _ctx()))
    asyncio.run(asyncio.sleep(0.1))
    b = asyncio.run(_call(registry2, "double_hit", {"text": "x", "idempotency_key": "k"}, _ctx()))
    assert b.output == "executed:2:x:k"


def test_zero_window_disables_replay():
    """窗口 0 关闭重放——关闭开关后语义完全回到旧行为。"""
    registry = ToolRegistry(approval_policy="never", idempotent_replay_window_s=0)
    registry.register(double_hit)
    double_hit.count = 0
    asyncio.run(_call(registry, "double_hit", {"text": "x", "idempotency_key": "k"}, _ctx()))
    asyncio.run(_call(registry, "double_hit", {"text": "x", "idempotency_key": "k"}, _ctx()))
    assert double_hit.count == 2


def test_strict_manual_invocation_never_replays():
    """人工直调（strict）不走重放——人的重复点击必须真正执行。"""
    registry = ToolRegistry(approval_policy="never")
    registry.register(double_hit)
    double_hit.count = 0
    from myagent.core.types import ToolCall

    asyncio.run(
        registry.invoke(ToolCall(name="double_hit", arguments={"text": "x", "idempotency_key": "k"}), ctx=_ctx(), strict=True)
    )
    asyncio.run(
        registry.invoke(ToolCall(name="double_hit", arguments={"text": "x", "idempotency_key": "k"}), ctx=_ctx(), strict=True)
    )
    assert double_hit.count == 2


def test_config_wiring_default_on():
    """配置默认值：MYAGENT_TOOLS__IDEMPOTENT_REPLAY_WINDOW_S 默认 60。"""
    from myagent.config import Settings

    settings = Settings(_env_file=None)
    assert settings.tools.idempotent_replay_window_s == 60.0
    settings = Settings(_env_file=None, tools={"idempotent_replay_window_s": 0})
    assert settings.tools.idempotent_replay_window_s == 0
