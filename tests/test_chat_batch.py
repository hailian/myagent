"""chat 批量推理聚合（list.md 面试缺口 #14）：chat_batch 并发执行多请求。

BaseLLM.chat_batch 用 asyncio.gather 并发——多个独立调用（评测多用例、
supervisor fanout）共享连接池降低单位延迟。各请求独立成败（return_exceptions
=True），失败的以 LLMResponse.error 占位而非中断整批。
"""

from __future__ import annotations

import asyncio

from myagent.core.llm.base import BaseLLM, LLMChunk
from myagent.core.types import Message, Role


class _ScriptedLLM(BaseLLM):
    """脚本化假 LLM：每次 chat 消费一条脚本（content 或 error）。

    ERROR: 前缀的脚本让 chat() 抛异常（模拟端点故障）——批量路径的
    return_exceptions 由此被真正走到。
    """

    kind = "scripted"

    def __init__(self, script: list[str]) -> None:
        super().__init__(model="scripted", name="scripted")
        self.script = list(script)
        self.calls = 0

    def stream(self, messages, params=None):
        async def _gen():
            if self.calls < len(self.script):
                content = self.script[self.calls]
                self.calls += 1
                if content.startswith("ERROR:"):
                    from myagent.errors import LLMError

                    raise LLMError(content[6:])
                yield LLMChunk(delta_content=content)
            else:
                from myagent.errors import LLMError

                raise LLMError("script exhausted")

        return _gen()


def _msg(text: str) -> list[Message]:
    return [Message(role=Role.USER, content=text)]


async def test_chat_batch_concurrent():
    """批量推理：3 个请求并发执行，全部成功。"""
    llm = _ScriptedLLM(["A", "B", "C"])
    responses = await llm.chat_batch([(_msg("q1"), None), (_msg("q2"), None), (_msg("q3"), None)])
    assert len(responses) == 3
    assert responses[0].content == "A"
    assert responses[1].content == "B"
    assert responses[2].content == "C"
    assert llm.calls == 3


async def test_chat_batch_empty():
    """空列表返回空（不发请求）。"""
    llm = _ScriptedLLM(["x"])
    responses = await llm.chat_batch([])
    assert responses == []


async def test_chat_batch_partial_failure():
    """部分失败不中断整批：失败请求带 error（str），成功请求正常。"""
    llm = _ScriptedLLM(["ok1", "ERROR:bad", "ok2"])
    responses = await llm.chat_batch([(_msg("q1"), None), (_msg("q2"), None), (_msg("q3"), None)])
    assert responses[0].content == "ok1"
    assert responses[1].error is not None and "bad" in str(responses[1].error)
    assert responses[2].content == "ok2"


async def test_chat_batch_preserves_order():
    """结果顺序与请求顺序一致（gather 保序）。"""
    llm = _ScriptedLLM(["first", "second", "third"])
    responses = await llm.chat_batch([(_msg("a"), None), (_msg("b"), None), (_msg("c"), None)])
    assert [r.content for r in responses] == ["first", "second", "third"]


async def test_chat_batch_concurrency():
    """验证并发（非顺序）：记录最大并发数。"""
    concurrent = 0
    max_concurrent = 0

    class _TimedLLM(_ScriptedLLM):
        async def chat(self, messages, params=None):
            nonlocal concurrent, max_concurrent
            concurrent += 1
            max_concurrent = max(max_concurrent, concurrent)
            try:
                await asyncio.sleep(0.01)
                return await super().chat(messages, params)
            finally:
                concurrent -= 1

    llm = _TimedLLM(["a", "b", "c"])
    await llm.chat_batch([(_msg("x"), None)] * 3)
    assert max_concurrent > 1, f"应并发执行（max_concurrent={max_concurrent}）"
