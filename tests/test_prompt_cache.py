"""前缀缓存主动标记（list.md 面试缺口 #13）：系统前缀加 cache_control 断点。

OpenAICompatLLM._request_kwargs 在 prompt_cache 开启时给最后一条系统消息
加 cache_control={"type": "ephemeral"}——系统提示/工具定义是每轮最稳定的
前缀段，命中 KV 缓存降本。不支持该字段的端点忽略它（无兼容风险）。
"""

from __future__ import annotations

from myagent.core.llm.base import ChatParams
from myagent.core.llm.openai_compat import OpenAICompatLLM
from myagent.core.types import Message, Role


def _llm(prompt_cache: bool = False) -> OpenAICompatLLM:
    return OpenAICompatLLM(
        model="test-model",
        api_key="test-key",
        base_url="http://127.0.0.1:1/v1",
        http_client=None,
        prompt_cache=prompt_cache,
    )


def _messages() -> list[Message]:
    return [
        Message(role=Role.SYSTEM, content="你是客服助手，系统提示很长很稳定。"),
        Message(role=Role.SYSTEM, content="第二条系统指令。"),
        Message(role=Role.USER, content="退货政策是什么？"),
    ]


def test_prompt_cache_marks_last_system_message():
    """开启时：最后一条系统消息带 cache_control（缓存到断点位置）。"""
    llm = _llm(prompt_cache=True)
    kwargs = llm._request_kwargs(_messages(), None, stream=False)
    system_msgs = [m for m in kwargs["messages"] if m.get("role") == "system"]
    assert system_msgs, "应有系统消息"
    assert system_msgs[-1].get("cache_control") == {"type": "ephemeral"}, "最后一条系统消息应带缓存断点"
    # 前面的系统消息不带（无断点 = 全部计入缓存前缀）
    assert "cache_control" not in system_msgs[0]


def test_prompt_cache_disabled_by_default():
    """默认关闭：请求体无 cache_control 字段（零配置行为不变）。"""
    llm = _llm(prompt_cache=False)
    kwargs = llm._request_kwargs(_messages(), None, stream=False)
    for msg in kwargs["messages"]:
        assert "cache_control" not in msg


def test_prompt_cache_via_call_params():
    """逐调用覆盖：ChatParams.prompt_cache=True 也能开启（模型级默认关）。"""
    llm = _llm(prompt_cache=False)
    kwargs = llm._request_kwargs(_messages(), ChatParams(prompt_cache=True), stream=False)
    system_msgs = [m for m in kwargs["messages"] if m.get("role") == "system"]
    assert system_msgs[-1].get("cache_control") == {"type": "ephemeral"}


def test_no_system_message_no_marker():
    """无系统消息时不加断点（防御：不断给 user 消息误标）。"""
    llm = _llm(prompt_cache=True)
    msgs = [Message(role=Role.USER, content="只有用户消息")]
    kwargs = llm._request_kwargs(msgs, None, stream=False)
    for msg in kwargs["messages"]:
        assert "cache_control" not in msg


def test_spec_level_wiring():
    """spec.params.prompt_cache 经 build_llm 链路透传到 LLM 实例。"""
    from myagent.config import ModelSpec
    from myagent.core.llm.router import _openai_llm_from_spec

    spec = ModelSpec(model="m", api_key="k", params={"prompt_cache": True})
    llm = _openai_llm_from_spec(spec)
    assert llm._prompt_cache is True

    spec_off = ModelSpec(model="m", api_key="k")
    llm_off = _openai_llm_from_spec(spec_off)
    assert llm_off._prompt_cache is False
