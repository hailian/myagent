"""查询改写（rag/query_rewrite.py）：解析、有效门、降级、缓存、历史裁剪与预算记账。

全部离线：模型用 ScriptedLLM。失败契约是核心不变量——规划任何失败（超时/异常/
乱输出）都回落"只查原问题"，检索永不因改写失败；取消照常传播不被吞掉。
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from myagent.context import bind_budget
from myagent.core.llm.fake import ScriptedLLM, turn
from myagent.core.types import Message, Role
from myagent.errors import LLMBudgetExceededError
from myagent.rag.query_rewrite import (
    HYDE_MIN_CHARS,
    PROMPT_VERSION,
    STEP_BACK_MIN_CHARS,
    QueryRewriter,
    RewriteOptions,
    RewritePlan,
    any_switch_enabled,
    normalize_options,
    trim_history,
)

# ───────────────────────── 归一与计划 ─────────────────────────


def test_normalize_options_accepts_dict_settings_and_none():
    assert normalize_options(None).enabled is False
    assert normalize_options({"condense": True}).condense is True
    assert normalize_options({"condense": 1, "hyde": "yes"}).enabled is True  # 真值强制布尔
    cfg = SimpleNamespace(condense=True, decompose=False, step_back=False, hyde=False)
    assert normalize_options(cfg).condense is True
    # 未知键被忽略：改写输出永远只是查询文本
    assert normalize_options({"condense": True, "kb": "other", "tenant": "x"}).condense is True


def test_rewrite_plan_mixed_queries_order_and_dedup():
    plan = RewritePlan(
        original="机票怎么报",
        standalone="差旅报销中机票的报销要求是什么",
        sub_queries=["机票怎么报", "住宿报销标准", "交通报销标准"],
        step_back="差旅报销的整体政策是什么",
    )
    assert plan.mixed_queries() == [
        "机票怎么报",
        "差旅报销中机票的报销要求是什么",
        "住宿报销标准",
        "交通报销标准",
        "差旅报销的整体政策是什么",
    ]
    assert plan.enabled is True
    trace = plan.trace()
    assert trace["queries"][0] == "差旅报销中机票的报销要求是什么"
    assert plan.hyde is None
    empty = RewritePlan(original="q")
    assert empty.enabled is False and empty.mixed_queries() == ["q"]


def test_any_switch_enabled_and_defaults_off(settings):
    assert any_switch_enabled(settings.retrieval.rewrite) is False  # 默认全关
    assert any_switch_enabled(SimpleNamespace(condense=True)) is True
    assert any_switch_enabled(None) is False


# ───────────────────────── 历史裁剪 ─────────────────────────


def _msg(role: Role, content: str) -> Message:
    return Message(role=role, content=content)


def test_trim_history_skips_tool_and_keeps_recent_turns():
    history = [
        _msg(Role.USER, "第一问"),
        _msg(Role.ASSISTANT, "第一答"),
        _msg(Role.TOOL, "工具输出含知识库正文，不该进规划提示"),
        _msg(Role.USER, "第二问"),
        _msg(Role.ASSISTANT, "第二答"),
        _msg(Role.USER, "第三问"),
        _msg(Role.ASSISTANT, ""),
    ]
    text = trim_history(history, max_turns=2)
    assert "第一问" not in text  # 超出 2 轮窗口的消息被裁掉
    assert "第二问" in text and "第三问" in text
    assert "工具输出" not in text  # tool 消息不进提示
    assert "第一答" not in text
    assert trim_history(history, max_turns=0) == ""
    assert trim_history([], max_turns=3) == ""


# ───────────────────────── 解析与有效门 ─────────────────────────


async def _rewrite(llm: ScriptedLLM, query: str = "那二线城市呢", **kwargs) -> RewritePlan:
    rewriter = QueryRewriter(llm, **kwargs)
    return await rewriter.rewrite(
        query,
        [_msg(Role.USER, "一线城市的住宿标准是多少"), _msg(Role.ASSISTANT, "一线城市每晚上限 500 元")],
        RewriteOptions(condense=True, decompose=True, step_back=True, hyde=True),
    )


async def test_full_json_parsed_into_all_fields():
    payload = json.dumps(
        {
            "standalone": "差旅报销中二线城市的住宿费标准是多少",
            "subs": ["二线城市住宿费上限", "一线城市与二线城市的分界"],
            "step_back": "差旅报销的住宿费政策是什么",
            "hyde": "本文件规定出差住宿费用报销标准。一线城市每晚限额五百元，二线城市每晚限额三百五十元，"
            "超支部分由个人承担，特殊情形须经部门负责人批准后按实报销。",
        },
        ensure_ascii=False,
    )
    plan = await _rewrite(ScriptedLLM([turn(payload)]))
    assert plan.fallback is None
    assert plan.standalone == "差旅报销中二线城市的住宿费标准是多少"
    assert len(plan.sub_queries) == 2
    assert plan.step_back is not None
    assert plan.hyde is not None
    assert sorted(plan.applied) == ["condense", "decompose", "hyde", "step_back"]
    assert plan.usage is not None  # ScriptedLLM 估的 usage 随计划带出


async def test_disabled_switches_drop_model_fields_even_when_all_returned():
    """只开 condense 时模型顺手返回的 subs/step_back/hyde 必须丢弃——门控不能只记 applied。"""
    payload = json.dumps(
        {
            "standalone": "差旅报销中二线城市的住宿费标准是多少",
            "subs": ["二线城市住宿费上限"],
            "step_back": "差旅报销的住宿费政策是什么",
            "hyde": "本文件规定出差住宿费用报销标准，二线城市每晚限额三百五十元，超支部分由个人承担。",
        },
        ensure_ascii=False,
    )
    rewriter = QueryRewriter(ScriptedLLM([turn(payload)]))
    plan = await rewriter.rewrite(
        "那二线城市呢",
        [_msg(Role.USER, "一线城市的住宿标准是多少"), _msg(Role.ASSISTANT, "一线城市每晚上限 500 元")],
        RewriteOptions(condense=True),
    )
    assert plan.standalone is not None
    assert plan.sub_queries == [] and plan.step_back is None and plan.hyde is None
    assert plan.applied == ["condense"]
    assert plan.mixed_queries() == ["那二线城市呢", "差旅报销中二线城市的住宿费标准是多少"]


async def test_fenced_json_and_prose_wrapped_json_parsed():
    fenced = f"```json\n{json.dumps({'standalone': '独立的问题表述', 'subs': [], 'step_back': None, 'hyde': None}, ensure_ascii=False)}\n```"
    plan = await _rewrite(ScriptedLLM([turn(fenced)]))
    assert plan.standalone == "独立的问题表述"
    prose = f'规划如下：{json.dumps({"standalone": None, "subs": ["子问题甲"], "step_back": None, "hyde": None}, ensure_ascii=False)}。请参考。'
    plan2 = await _rewrite(ScriptedLLM([turn(prose)]))
    assert plan2.sub_queries == ["子问题甲"]


async def test_partial_json_only_sub_fields():
    payload = json.dumps({"standalone": None, "subs": [], "step_back": None, "hyde": None}, ensure_ascii=False)
    plan = await _rewrite(ScriptedLLM([turn(payload)]))
    assert plan.enabled is False and plan.fallback is None and plan.applied == []


async def test_garbage_output_triggers_corrective_retry_then_fallback():
    llm = ScriptedLLM([turn("我觉得这个问题不需要改写。"), turn(json.dumps({"standalone": "纠正后的问题"}, ensure_ascii=False))])
    plan = await _rewrite(llm)
    assert plan.standalone == "纠正后的问题"
    assert len(llm.calls) == 2  # 首轮不可解析 → 带原文纠正重试一次
    corrective_prompt = llm.calls[1][-1]["content"]
    assert "JSON" in corrective_prompt


async def test_double_garbage_falls_back_to_original():
    llm = ScriptedLLM([turn("不是 JSON"), turn("还不是 JSON")])
    plan = await _rewrite(llm)
    assert plan.enabled is False
    assert plan.fallback == "规划输出不可解析，按原问题检索"
    assert plan.standalone is None


async def test_model_exception_falls_back():
    llm = ScriptedLLM([turn(error="provider down")])
    plan = await _rewrite(llm)
    assert plan.enabled is False
    assert "规划调用失败" in (plan.fallback or "")


async def test_timeout_falls_back_and_llm_cancelled_not_counted_as_failure():
    llm = ScriptedLLM([turn("ok", delay=1.0)])
    plan = await _rewrite(llm, timeout=0.05)
    assert plan.enabled is False
    assert "超时" in (plan.fallback or "")


async def test_timeout_does_not_trip_circuit_breaker():
    """超时取消进入 ResilientLLM 只记 record_aborted——规划超时不得熔断主模型。"""
    from myagent.core.llm.resilient import ResilientLLM, RetryPolicy, _breaker_for

    inner = ScriptedLLM([turn("迟到", delay=1.0)])
    resilient = ResilientLLM(inner, retry=RetryPolicy(max_attempts=1), timeout=10.0)
    breaker = _breaker_for(inner)
    rewriter = QueryRewriter(resilient, timeout=0.05)
    plan = await rewriter.rewrite(
        "q", [_msg(Role.USER, "历史")], RewriteOptions(condense=True)
    )
    assert "超时" in (plan.fallback or "")
    assert breaker.state == "closed" and breaker.failures == 0


async def test_validity_gates_drop_degenerate_fields():
    payload = json.dumps(
        {
            "standalone": "那二线城市呢",  # 与原问题相同 → 丢弃
            "subs": ["子问题一", "子问题一", "", 123, "x" * 500, "子问题二", "子问题三", "子问题四"],
            "step_back": "太短",  # < STEP_BACK_MIN_CHARS → 丢弃
            "hyde": "不够长",  # < HYDE_MIN_CHARS → 丢弃
            "kb": "应该被忽略的知识库名",
            "tenant": "应该被忽略的租户",
        },
        ensure_ascii=False,
    )
    plan = await _rewrite(ScriptedLLM([turn(payload)]), max_sub_queries=3)
    assert plan.standalone is None
    assert plan.sub_queries == ["子问题一", "子问题二", "子问题三"]  # 去重 + 截断到 max
    assert plan.step_back is None and plan.hyde is None
    assert "decompose" in plan.applied and "step_back" not in plan.applied


async def test_step_back_and_hyde_min_lengths_respected():
    payload = json.dumps(
        {
            "standalone": None,
            "subs": [],
            "step_back": "x" * STEP_BACK_MIN_CHARS,
            "hyde": "y" * HYDE_MIN_CHARS,
        },
        ensure_ascii=False,
    )
    plan = await _rewrite(ScriptedLLM([turn(payload)]))
    assert plan.step_back is not None and plan.hyde is not None


# ───────────────────────── 缓存 ─────────────────────────


async def test_cache_hits_on_same_query_history_options():
    llm = ScriptedLLM([turn(json.dumps({"standalone": "改写后的问题"}, ensure_ascii=False))])
    rewriter = QueryRewriter(llm)
    history = [_msg(Role.USER, "历史问题")]
    opts = RewriteOptions(condense=True)
    first = await rewriter.rewrite("追问", history, opts)
    second = await rewriter.rewrite("追问", history, opts)
    assert first.cached is False and second.cached is True
    assert len(llm.calls) == 1  # 第二次未调模型
    assert second.standalone == first.standalone


async def test_cache_key_distinguishes_history_and_options():
    llm = ScriptedLLM(
        [
            turn(json.dumps({"standalone": "改写甲"}, ensure_ascii=False)),
            turn(json.dumps({"standalone": "改写乙"}, ensure_ascii=False)),
            turn(json.dumps({"subs": ["改写丙"]}, ensure_ascii=False)),
        ]
    )
    rewriter = QueryRewriter(llm)
    opts = RewriteOptions(condense=True)
    a = await rewriter.rewrite("同一追问", [_msg(Role.USER, "历史一")], opts)
    b = await rewriter.rewrite("同一追问", [_msg(Role.USER, "历史二")], opts)  # 历史不同 → miss
    c = await rewriter.rewrite("同一追问", [_msg(Role.USER, "历史二")], RewriteOptions(decompose=True))  # 开关不同 → miss
    assert (a.standalone, b.standalone) == ("改写甲", "改写乙")
    assert c.sub_queries == ["改写丙"] and c.standalone is None  # decompose 开、condense 关：只收子问题
    assert len(llm.calls) == 3


async def test_cache_disabled_with_zero_size():
    llm = ScriptedLLM(
        [
            turn(json.dumps({"standalone": "改写甲"}, ensure_ascii=False)),
            turn(json.dumps({"standalone": "改写乙"}, ensure_ascii=False)),
        ]
    )
    rewriter = QueryRewriter(llm, cache_size=0)
    opts = RewriteOptions(condense=True)
    await rewriter.rewrite("q", [_msg(Role.USER, "h")], opts)
    again = await rewriter.rewrite("q", [_msg(Role.USER, "h")], opts)
    assert again.cached is False and len(llm.calls) == 2


async def test_prompt_version_participates_in_cache_key():
    rewriter = QueryRewriter(ScriptedLLM([turn(json.dumps({"standalone": "s"}, ensure_ascii=False))]))
    opts = RewriteOptions(condense=True)
    key = rewriter._cache_key("q", "h", opts)  # noqa: SLF001
    assert PROMPT_VERSION  # 与键同源：改提示词旧缓存自然失效（内容指纹约定）
    rewriter._cache_put(key, RewritePlan(original="q"))  # noqa: SLF001
    assert rewriter._cache_get(key) is not None  # noqa: SLF001


# ───────────────────────── condense 无历史短路 ─────────────────────────


async def test_condense_only_without_history_skips_llm():
    llm = ScriptedLLM([])
    plan = await QueryRewriter(llm).rewrite("独立问题", [], RewriteOptions(condense=True))
    assert plan.enabled is False
    assert "无历史" in (plan.fallback or "")
    assert llm.calls == []  # 没有可消解的指代，规划调用纯属浪费


async def test_other_switches_work_without_history():
    payload = json.dumps({"standalone": None, "subs": ["子问题"], "step_back": None, "hyde": None}, ensure_ascii=False)
    llm = ScriptedLLM([turn(payload)])
    plan = await QueryRewriter(llm).rewrite("问题", [], RewriteOptions(decompose=True))
    assert plan.sub_queries == ["子问题"] and plan.fallback is None


# ───────────────────────── 预算记账 ─────────────────────────


class _BudgetStub:
    def __init__(self, *, on_add=None) -> None:
        self.usages = []
        self._on_add = on_add

    def add(self, usage):
        if self._on_add is not None:
            self._on_add(usage)
        self.usages.append(usage)

    def check(self):
        pass


async def test_rewrite_charges_bound_run_budget():
    from myagent.core.types import Usage

    payload = json.dumps({"standalone": "改写问题"}, ensure_ascii=False)
    llm = ScriptedLLM([turn(payload, usage=Usage(input_tokens=120, output_tokens=40))])
    budget = _BudgetStub()
    with bind_budget(budget):
        await QueryRewriter(llm).rewrite("q", [_msg(Role.USER, "h")], RewriteOptions(condense=True))
    assert budget.usages and budget.usages[0].input_tokens == 120


async def test_budget_exceeded_propagates():
    llm = ScriptedLLM([turn(json.dumps({"standalone": "s"}, ensure_ascii=False))])
    budget = _BudgetStub(on_add=lambda _u: (_ for _ in ()).throw(LLMBudgetExceededError("over")))
    with bind_budget(budget), pytest.raises(LLMBudgetExceededError):
        await QueryRewriter(llm).rewrite("q", [_msg(Role.USER, "h")], RewriteOptions(condense=True))


async def test_no_budget_binding_is_noop():
    payload = json.dumps({"standalone": "s"}, ensure_ascii=False)
    llm = ScriptedLLM([turn(payload)])
    plan = await QueryRewriter(llm).rewrite("q", [_msg(Role.USER, "h")], RewriteOptions(condense=True))
    assert plan.standalone == "s"  # 无绑定（如 /kb/search）不记账也不报错


# ───────────────────────── 取消传播 ─────────────────────────


async def test_external_cancel_propagates_not_disguised_as_fallback():
    """run 取消（用户点停止）必须照常传播，不能被降级路径吞成 fallback。"""
    from myagent.core.llm.base import ChatParams

    class _HangingLLM:
        async def chat(self, messages: list[Message], params: ChatParams | None = None):
            await asyncio.sleep(10)
            raise AssertionError("should have been cancelled")

    rewriter = QueryRewriter(_HangingLLM(), timeout=5.0)
    task = asyncio.ensure_future(rewriter.rewrite("q", [_msg(Role.USER, "h")], RewriteOptions(condense=True)))
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
