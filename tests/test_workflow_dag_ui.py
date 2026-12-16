"""DAG 可视化编排（面试缺口 #12）：显式计划的校验、注入执行与 HTTP 端点。

用户画出的计划必须严格校验（弱模型计划才走 _parse_plan 的容错过滤），
注入后复用 #1 的 depends_on 波次调度而非重新规划。测试全程离线。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from myagent.config import Settings
from myagent.core.agents.loops import normalize_explicit_plan
from myagent.core.agents.spec import AgentSpec
from myagent.core.events import EventType
from myagent.core.llm.fake import turn
from myagent.core.runtime.runner import RunStatus
from myagent.errors import InvalidInputError

from .test_agent_kernel import make_kernel
from .test_api import _live_server, auth_headers, make_settings, parse_sse


@pytest.fixture
async def client(tmp_path: Path):
    """与 test_api 同款离线 ASGI 夹具（本模块自持一份，避免跨模块共享夹具名）。"""
    async with _live_server(make_settings(tmp_path)) as bundle:
        yield bundle


# ───────────────────────── 显式计划校验 ─────────────────────────
def test_normalize_explicit_plan_keeps_order_and_dependencies():
    plan = normalize_explicit_plan(
        [
            {"id": 2, "title": "分析", "detail": "依赖取数", "depends_on": [1, 1]},
            {"id": 1, "title": "取数", "detail": ""},
        ]
    )
    assert [s["id"] for s in plan] == [2, 1]  # 保持用户声明顺序
    assert plan[0]["depends_on"] == [1]  # 去重，保留合法引用
    assert plan[0]["detail"] == "依赖取数"


def test_normalize_explicit_plan_rejects_bad_graphs():
    cases = [
        ([{"id": 1, "title": "A"}, {"id": 1, "title": "B"}], "唯一"),
        ([{"id": 1, "title": "A", "depends_on": [99]}], "不存在的步骤"),
        ([{"id": 1, "title": "A", "depends_on": [1]}], "不能依赖自己"),
        (
            [
                {"id": 1, "title": "A", "depends_on": [2]},
                {"id": 2, "title": "B", "depends_on": [1]},
            ],
            "依赖环",
        ),
        ([{"id": 1, "title": ""}], "缺少标题"),
        ([{"id": 1, "title": "A", "depends_on": "1"}], "必须是数组"),
    ]
    for steps, message in cases:
        with pytest.raises(InvalidInputError, match=message):
            normalize_explicit_plan(steps)


def test_normalize_explicit_plan_caps_size():
    with pytest.raises(InvalidInputError, match="最多 12 个步骤"):
        normalize_explicit_plan([{"id": i, "title": f"步骤{i}"} for i in range(1, 14)])


# ───────────────────────── 注入执行（复用 #1 DAG 波次） ─────────────────────────
async def test_workflow_plan_skips_planner_and_runs_dag(settings: Settings):
    """显式计划不调用规划 LLM，仍按 depends_on 执行并综合。"""
    plan = normalize_explicit_plan(
        [
            {"id": 1, "title": "取数", "detail": "", "depends_on": []},
            {"id": 2, "title": "分析", "detail": "依赖 1", "depends_on": [1]},
        ]
    )
    runner, llm = make_kernel(
        [
            turn(content="取数完成：营收 100 万。"),  # step 1（无规划轮）
            turn(content="分析完成：同比增长 10%。"),  # step 2（依赖 1）
            turn(content="最终：营收 100 万，同比增长 10%。"),  # synthesize
        ],
        settings,
        specs=[AgentSpec(name="analyst", mode="plan_execute", max_steps=8)],
    )
    session = await runner.create_session("alice", "analyst")
    run = await runner.start_run(session.id, "分析问题", wait=True, plan=plan)
    assert run.status is RunStatus.COMPLETED, run.error
    assert len(llm.calls) == 3, "显式计划不应产生规划 LLM 调用（3 次 = 2 步 + 综合）"
    assert {p["id"]: p["status"] for p in run.plan} == {1: "done", 2: "done"}
    assert "100 万" in run.output


async def test_workflow_plan_cascade_skips_downstream(settings: Settings):
    """用户编排的 DAG 同样遵守失败级联：上游 failed → 下游 skipped。"""
    plan = normalize_explicit_plan(
        [
            {"id": 1, "title": "取数（会失败）", "depends_on": []},
            {"id": 2, "title": "依赖分析", "depends_on": [1]},
            {"id": 3, "title": "独立核对", "depends_on": []},
        ]
    )
    runner, _llm = make_kernel(
        [
            turn(error="数据源不可用"),  # step 1 失败
            turn(content="独立核对完成。"),  # step 3 无依赖照常
            turn(content="最终：独立核对完成；取数失败，分析跳过。"),  # synthesize
        ],
        settings,
        specs=[AgentSpec(name="analyst", mode="plan_execute", max_steps=8)],
    )
    session = await runner.create_session("alice", "analyst")
    run = await runner.start_run(session.id, "分析问题", wait=True, plan=plan)
    assert run.status is RunStatus.COMPLETED, run.error
    statuses = {p["id"]: p["status"] for p in run.plan}
    assert statuses[1] == "failed"
    assert statuses[2] == "skipped"
    assert statuses[3] == "done"


async def test_explicit_plan_without_deps_is_fresh_not_resume(settings: Settings):
    """无依赖的显式计划走顺序路径：步骤消息是全新现场，不是审批恢复话术。

    回归点：注入计划复用续跑快照入口，旧实现把"新预置计划"误判成恢复——
    首个步骤收到"之前的工具调用已获批准并执行完毕"（实际什么都没发生）。
    """
    plan = normalize_explicit_plan(
        [
            {"id": 1, "title": "取数", "depends_on": []},
            {"id": 2, "title": "分析", "depends_on": []},
        ]
    )
    runner, llm = make_kernel(
        [
            turn(content="取数完成。"),
            turn(content="分析完成。"),
            turn(content="最终：全部完成。"),
        ],
        settings,
        specs=[AgentSpec(name="analyst", mode="plan_execute", max_steps=8)],
    )
    session = await runner.create_session("alice", "analyst")
    run = await runner.start_run(session.id, "分析问题", wait=True, plan=plan)
    assert run.status is RunStatus.COMPLETED, run.error
    first_step = llm.calls[0][-1]["content"]
    assert "当前步骤 [1]" in first_step, first_step
    assert "已获批准并执行完毕" not in first_step, "全新预置计划不应带审批恢复话术"
    # 计划本身仍发 plan.created（source=explicit 与模型自规划区分）
    created = [e for e in run.events if e.type == EventType.PLAN_CREATED.value]
    assert len(created) == 1 and created[0].data.get("source") == "explicit"


async def test_explicit_plan_rejected_for_non_plan_execute_loop(settings: Settings):
    """显式计划投给 react 代理直接 ValueError（HTTP 层转 422），不是静默忽略。"""
    runner, _llm = make_kernel([turn(content="你好")], settings, specs=[AgentSpec(name="helper", mode="react")])
    session = await runner.create_session("alice", "helper")
    with pytest.raises(ValueError, match="plan_execute"):
        await runner.start_run(session.id, "随便说点什么", wait=True, plan=[{"id": 1, "title": "步骤", "depends_on": []}])


# ───────────────────────── HTTP 端点 ─────────────────────────
WORKFLOW_BOT = AgentSpec(
    name="workflow_bot", mode="plan_execute", system_prompt="简洁作答", tools=[], use_knowledge=False, use_memory=False, max_steps=6
)


async def test_workflows_run_endpoint_rejects_non_plan_agent(client):
    http, _state = client
    response = await http.post(
        "/api/v1/workflows/run",
        headers=auth_headers(),
        json={
            "goal": "算一下",
            "steps": [{"id": 1, "title": "算", "depends_on": []}],
            "agent": "general",  # react 模式：显式计划对它无意义
        },
    )
    assert response.status_code == 422
    assert "plan_execute" in response.json()["error"]["message"]


async def test_workflows_run_endpoint_rejects_bad_graph(client):
    http, state = client
    state.services.agents.register(WORKFLOW_BOT)
    response = await http.post(
        "/api/v1/workflows/run",
        headers=auth_headers(),
        json={
            "goal": "环计划",
            "agent": "workflow_bot",
            "steps": [
                {"id": 1, "title": "A", "depends_on": [2]},
                {"id": 2, "title": "B", "depends_on": [1]},
            ],
        },
    )
    assert response.status_code == 422
    assert "依赖环" in response.json()["error"]["message"]


async def test_workflows_run_endpoint_unknown_agent(client):
    http, _state = client
    response = await http.post(
        "/api/v1/workflows/run",
        headers=auth_headers(),
        json={"goal": "两步分析", "agent": "ghost", "steps": [{"id": 1, "title": "只有一步", "depends_on": []}]},
    )
    assert response.status_code == 422
    assert "unknown agent" in response.json()["error"]["message"]


async def test_workflows_run_endpoint_streams_and_persists(client):
    http, state = client
    state.services.agents.register(WORKFLOW_BOT)
    response = await http.post(
        "/api/v1/workflows/run",
        headers=auth_headers(),
        json={
            "goal": "两步分析",
            "agent": "workflow_bot",
            "steps": [
                {"id": 1, "title": "收集数据", "detail": "", "depends_on": []},
                {"id": 2, "title": "汇总结论", "detail": "", "depends_on": [1]},
            ],
        },
    )
    assert response.status_code == 200, response.text
    assert response.headers["content-type"].startswith("text/event-stream")
    events = parse_sse(response.text)
    types = [e["event"] for e in events]
    assert "plan.created" in types
    assert "step.started" in types
    assert types[-1] == "run.completed", types
    # run 落库且计划可见（运行页重放用）
    runs = await state.runner.list_runs()
    assert runs and runs[0].plan and {p["id"] for p in runs[0].plan} == {1, 2}
