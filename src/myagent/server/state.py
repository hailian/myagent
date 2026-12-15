"""Server assembly: AppServices wiring and the FastAPI application state."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

from ..config import Settings
from ..core.agents.spec import build_registry
from ..core.cache import SemanticCache
from ..core.guardrails import Guardrail
from ..core.llm.embeddings import build_embedder
from ..core.llm.router import ModelRouter
from ..core.runtime.runner import AgentRunner
from ..core.tools.base import ToolRegistry
from ..db import DatabaseStore, init_db, make_engine, make_session_factory
from ..observability.metrics import Metrics
from ..observability.tracing import OTelBridge
from ..rag.service import build_knowledge
from ..runtime.services import AppServices, build_memory
from ..security.auth import Authenticator
from ..tools import builtin, sandbox, sql
from ..utils import resolve_asset


def build_tool_registry(settings: Settings, metrics: Any | None = None) -> ToolRegistry:
    """All built-in tools + optional integrations configured by settings."""
    # metrics 接线：原实现恒 None，/metrics 的 tool_calls_total 永不产生（审计 P2）
    #
    # enabled/disabled 接线（全库核对七 中-4）：两个字段原先零消费方——运维配
    # MYAGENT_TOOLS__DISABLED=["python_execute","http_request"] 后 18 个工具照常注册、
    # 沙箱照常执行，"以为已关闭"是安全预期落空。disabled 是全局禁用名单（含 MCP 后续
    # 注册的工具）；enabled 是内置/业务工具的允许清单（None/[] = 全部）。
    enabled = set(settings.tools.enabled or [])
    disabled = set(settings.tools.disabled)
    # 并发沙箱上限（全库核对七 中-6）：专用线程池大小在组装期给定（池在首次提交时创建）
    sandbox.configure_sandbox_executor(getattr(settings.tools, "sandbox_max_workers", None))
    registry = ToolRegistry(
        approval_policy=settings.agent.approval_policy,
        metrics=metrics,
        disabled=disabled,
        # 工具调用幂等重放窗口（list.md 面试缺口 #7）：MYAGENT_TOOLS__IDEMPOTENT_REPLAY_WINDOW_S
        idempotent_replay_window_s=getattr(settings.tools, "idempotent_replay_window_s", 60.0),
    )
    web_search = builtin.web_search_tool(_search_backend(settings))
    tools: list[Any] = [
        builtin.calculator,
        builtin.current_time,
        builtin.http_request,
        web_search,
        builtin.read_file,
        builtin.write_file,
        builtin.list_dir,
        sandbox.python_execute,
        sql.sql_query,
        builtin.knowledge_search,
        builtin.memory_recall,
        builtin.memory_save,
    ]
    from myagent.tools.business import business_tools

    tools.extend(business_tools())
    known = {tool.name for tool in tools}
    # 拼错的名字静默无效同样是"以为已关闭"：对不上任何内置工具的名字告警
    for label, names in (("ENABLED", enabled), ("DISABLED", disabled)):
        unknown = sorted(names - known)
        if unknown:
            logging.getLogger(__name__).warning(
                "MYAGENT_TOOLS__%s references unknown tool name(s) %s — no built-in tool matches",
                label,
                unknown,
            )
    if enabled:
        tools = [tool for tool in tools if tool.name in enabled]
    registry.register_all(tools)
    return registry


def _search_backend(settings: Settings):
    if settings.tools.search_backend == "tavily" and settings.tools.tavily_api_key:
        return builtin.TavilySearchBackend(settings.tools.tavily_api_key, timeout=settings.tools.http_timeout)
    if settings.tools.search_backend == "static" or (
        settings.tools.search_backend == "auto"
        and settings.tools.static_search_file
        and settings.tools.static_search_file.exists()
    ):
        return builtin.StaticSearchBackend(path=settings.tools.static_search_file)
    return None


@dataclass
class AppState:
    settings: Settings
    services: AppServices
    store: DatabaseStore | None
    runner: AgentRunner
    engine: Any | None = None
    rate_limiter: Any | None = None  # set by create_app

    @property
    def auth(self) -> Authenticator:
        return self.services.authenticator


def build_state(settings: Settings, *, with_db: bool = True) -> AppState:
    """Compose every service once (the composition root)."""
    settings.ensure_dirs()
    metrics = Metrics() if settings.observability.metrics_enabled else None

    embedder = build_embedder(settings, metrics)
    router = ModelRouter(
        settings.resolve_model_specs(),
        settings.routing,
        metrics=metrics,
    )
    if settings.offline:
        _install_demo_models(router)

    knowledge_llm = router.llm() if not settings.offline else _demo_llm(router)
    knowledge = build_knowledge(
        settings, embedder, metrics=metrics, llm=knowledge_llm, rewriter=_rewrite_llm(settings, router)
    )
    memory_llm = router.llm() if not settings.offline else _demo_llm(router)
    # 记忆抽取按 MYAGENT_MEMORY__EXTRACT_TIER 选档（全库核对七 中-4：原 _small_llm 写死
    # small，配置改 large 毫无效果）
    extract_llm = _tier_llm(router, tier=settings.memory.extract_tier) if not settings.offline else _demo_llm(router)
    memory = build_memory(settings, embedder, memory_llm, extract_llm=extract_llm) if settings.memory.enabled else None
    registry = build_tool_registry(settings, metrics)
    # 沙箱隔离策略（全库核对七 高-1）：production 下 unshare 不可用（Docker 默认 seccomp 等）
    # 即拒绝启动，不再"两行 WARNING 后无隔离直跑"；非 production 启动期告警一次
    sandbox.check_sandbox_policy(settings, registered="python_execute" in registry.names())
    cache = None
    if settings.cache.enabled:
        cache = SemanticCache(
            embedder,
            ttl_seconds=settings.cache.ttl_seconds,
            max_entries=settings.cache.max_entries,
            semantic_enabled=settings.cache.semantic_enabled,
            semantic_threshold=settings.cache.semantic_threshold,
            metrics=metrics,
            redis_url=settings.cache.redis_url,
        )
    # 护栏按配置构造（全库核对五 低-5）：warn 模式与自定义注入/阻断规则原先不可达
    guardrail = (
        Guardrail(
            injection_action=settings.agent.guardrail_injection_action,
            injection_patterns=settings.agent.guardrail_injection_patterns,
            blocked_patterns=[(rule["name"], rule["pattern"]) for rule in settings.agent.guardrail_blocked_patterns],
        )
        if settings.agent.output_guardrails
        else None
    )

    services = AppServices(
        settings=settings,
        router=router,
        registry=registry,
        # prompts/agents.yaml：CWD 相对（仓库布局，可热加载）优先，包内副本兜底（wheel 安装）
        # max_steps：未在 agents.yaml / override 里单独指定的 agent 取 MYAGENT_AGENT__MAX_STEPS
        #（全库核对七 中-4：该配置原先零消费方，实际生效的恒是 AgentSpec 的默认 12）
        agents=build_registry(assets_path=resolve_asset("prompts/agents.yaml"), max_steps=settings.agent.max_steps),
        authenticator=Authenticator(settings.auth),
        embedder=embedder,
        memory=memory,
        knowledge=knowledge,
        cache=cache,
        guardrail=guardrail,
        metrics=metrics,
        tracer=None,
        mcp=None,
    )
    # Tools discover knowledge/memory services through the container.
    container_extra = {"knowledge": knowledge, "memory": memory, "embedder": embedder}
    for key, value in container_extra.items():
        setattr(services, key, value)
    services.extra["otel"] = (
        OTelBridge(settings.observability.otlp_endpoint, settings.observability.service_name)
        if settings.observability.otlp_endpoint
        else None
    )

    # LoopServices: the kernel-facing view over the container.
    from ..core.agents.loops import LoopServices
    from ..core.context_engineering import ContextBuilder, LLMSummarizer
    from ..core.grounding import GroundingChecker

    summarizer = LLMSummarizer(router.llm()) if settings.memory.summarize and not settings.offline else None
    builder = ContextBuilder(
        max_input_tokens=settings.context.max_input_tokens,
        keep_last=settings.context.keep_last,
        tool_result_max_tokens=settings.context.tool_result_max_tokens,
        summarizer=summarizer,
    )
    # 接地检查器（防幻觉）：action=off 时 None——引用解析照常，结论检查关闭
    grounding_settings = getattr(settings, "grounding", None)
    grounding_checker = (
        None
        if grounding_settings is None or grounding_settings.action == "off"
        else GroundingChecker(grounding_settings, metrics=metrics, llm=router.llm() if not settings.offline else None)
    )
    loop_services = LoopServices(
        router=router,
        registry=registry,
        context_builder=builder,
        memory=memory,
        knowledge=knowledge,
        settings=settings,
        container=services,
        metrics=metrics,
        guardrail=guardrail,
        grounding=grounding_checker,
    )
    runner = AgentRunner(
        loop_services,
        services.agents,
        approval_policy=settings.agent.approval_policy,
        max_seconds_per_run=settings.agent.max_seconds_per_run,
    )
    runner.memory = memory

    store: DatabaseStore | None = None
    engine = None
    if with_db:
        engine = make_engine(settings.database_url)
        store = DatabaseStore(make_session_factory(engine), audit_enabled=settings.audit.enabled)
        runner.store = store

    return AppState(settings=settings, services=services, store=store, runner=runner, engine=engine)


async def startup(state: AppState) -> None:
    """Initialize DB schema, connect MCP servers, load demo search corpus."""
    if state.services.metrics is not None:
        state.services.metrics.incr("app_started_total", {"app": state.settings.app_name})
    # 纵深（全库核对七 高-1）：production 把 API 进程设为 non-dumpable——沙箱降级直跑时
    # 同 uid 的模型代码读不到 /proc/<pid>/environ（LLM key 所在）
    if (
        state.settings.environment == "production"
        and getattr(state.settings.tools, "sandbox_protect_environ", True)
        and sandbox.protect_process_environ()
    ):
        logging.getLogger(__name__).info("API 进程已设为 non-dumpable：/proc/<pid>/environ 对同 uid 进程不可读")
    if state.store is not None and state.engine is not None:
        await init_db(state.engine)
        # 启动收口：崩溃遗留的 running run 已无宿主任务，标记 failed 释放
        # 会话并发 slot（审计 P1-10）。waiting_approval 是合法停车（可跨进程
        # 审批/取消），不收口——live-approval-259 复盘。全局收口在多副本下
        # 会误杀其他存活进程的 run，可用 MYAGENT_RECONCILE_RUNS_ON_STARTUP=false
        # 关闭（全库核对一 高-10）。
        if state.settings.reconcile_runs_on_startup and hasattr(state.store, "reconcile_orphan_runs"):
            reclaimed = await state.store.reconcile_orphan_runs()
            if reclaimed:
                logging.getLogger(__name__).warning("reconciled %d orphan run(s) left by a previous process", reclaimed)
                if state.services.metrics is not None:
                    state.services.metrics.incr("runs_reconciled_total", {}, reclaimed)
    from ..core.tools.mcp_client import MCPManager

    manager = MCPManager(state.services.registry)
    manager.configure(state.settings.mcp_servers)
    state.services.mcp = manager
    if manager.connections:
        registered = await manager.connect_all()
        if state.services.metrics is not None:
            for name, count in registered.items():
                state.services.metrics.incr("mcp_tools_registered", {"server": name}, count)


async def shutdown(state: AppState) -> None:
    await state.runner.aclose()
    closer = getattr(state.services, "aclose", None)
    if callable(closer):
        await closer()
    if state.engine is not None:
        # 释放连接池（全库核对二 低-32a）：否则 SQLite -wal/-shm 句柄与 PG 连接
        # 拖到进程退出才回收
        await state.engine.dispose()


def _install_demo_models(router: ModelRouter) -> None:
    """Offline mode: back every spec with the rule-based demo model."""
    from ..core.llm.fake import DemoLLM

    for name, spec in router.specs.items():
        # 模型名如实报 demo-rules——原实现沿用 spec.model（glm-4-flash），离线
        # 事件的 agent.started 谎报了真实模型名（全库核对一 低-3）
        router._llms[name] = DemoLLM(model="demo-rules", pricing=spec.pricing)  # noqa: SLF001
    # 懒创建工厂同样如实报 demo-rules（全库核对三 低-19）：原先 model=spec.model——
    # 预填覆盖不到的 spec（如热加载新增）经工厂创建时会复发"离线事件谎报
    # glm-4-flash"（第二轮中-17 同源，无测试钉住）。
    router._factory = lambda spec, fallbacks, **kwargs: DemoLLM(model="demo-rules", pricing=spec.pricing)  # noqa: SLF001


def _demo_llm(router: ModelRouter):
    from ..core.llm.fake import DemoLLM

    spec = next(iter(router.specs.values()))
    # 如实报 demo-rules（全库核对五 死代码清理附注：与 _install_demo_models 同口径，
    # 原先 model=spec.model 复发"离线 LLM 实例谎报 glm-4-flash"）
    return router._llms.get("demo") or router._llms.setdefault("demo", DemoLLM(model="demo-rules", pricing=spec.pricing))  # noqa: SLF001


def _tier_llm(router: ModelRouter, *, tier: str):
    """The router's model for a tier (cheap extraction/judging etc.)."""
    decision = router.select(tier=tier)
    return decision.llm


def _rewrite_llm(settings: Settings, router: ModelRouter):
    """查询改写器：任一开关开启且非离线时按 tier 装配，否则 None（search_with_rewrite 回落单查询）。

    离线演示不装——演示模型产不出合法规划 JSON，只会每次超时/降级空耗；
    在线但开关全关同样不装（零额外开销，检索路径与改写引入前一致）。
    """
    from ..rag.query_rewrite import QueryRewriter, any_switch_enabled

    rewrite_cfg = getattr(getattr(settings, "retrieval", None), "rewrite", None)
    if rewrite_cfg is None or settings.offline or not any_switch_enabled(rewrite_cfg):
        return None
    return QueryRewriter(
        _tier_llm(router, tier=getattr(rewrite_cfg, "tier", "small") or "small"),
        max_sub_queries=getattr(rewrite_cfg, "max_sub_queries", 3),
        max_history_turns=getattr(rewrite_cfg, "max_history_turns", 3),
        timeout=getattr(rewrite_cfg, "timeout", 8.0),
        cache_size=getattr(rewrite_cfg, "cache_size", 256),
    )


# 兼容旧名（测试/外部按原名引用）
_small_llm = _tier_llm


__all__ = ["AppState", "build_state", "build_tool_registry", "startup", "shutdown"]
