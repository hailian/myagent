"""Command-line interface: chat, serve, ingest, eval, mcp, demo.

``myagent serve`` runs the API + web console; ``myagent chat`` is a zero-setup
REPL against the same kernel (offline demo model without any API key).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

from .config import _LOOPBACK_HOSTS, Settings
from .errors import EmbeddingError, InvalidDocumentError, SandboxIsolationError
from .logging import setup_logging

ASCII_BANNER = r"""
   __  __    _    __  _____       _          _
  |  \/  |  / \  |  \/  \ \   / /_ _  __ _| |
  | |\/| | / _ \ | |\/| |\ \ / / _` |/ _` | |
  | |  | |/ ___ \| |  | | \ V / (_| | (_| | |
  |_|  |_/_/   \_\_|  |_|  \_/ \__,_|\__,_|_|
  LLM Agent platform — myagent CLI
"""


def _build_state(settings: Settings, *, with_db: bool = False):
    from .server.state import build_state

    return build_state(settings, with_db=with_db)


async def cmd_chat(args: argparse.Namespace, settings: Settings) -> int:
    """Interactive REPL streaming from the kernel directly (no HTTP hop)."""
    from .core.runtime.runner import RunStatus
    from .security.permissions import Principal

    state = _build_state(settings)
    runner = state.runner
    subject = args.subject or "cli-user"
    session = await runner.create_session(subject, args.agent, title=args.title or "CLI 会话")
    principal = Principal.from_roles(subject, ["editor"])
    print(ASCII_BANNER)
    print(f"agent: {session.agent} | 模型: {'离线演示模型' if settings.offline else settings.llm.model} | 会话: {session.id}")
    print("输入内容后回车发送；/new 新会话  /agent <名字> 切换  /tools 工具列表  /quit 退出\n")
    while True:
        try:
            content = input("你> ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            break
        if not content:
            continue
        if content == "/quit":
            break
        if content == "/new":
            session = await runner.create_session(subject, session.agent, title="CLI 会话")
            print(f"→ 新会话 {session.id}")
            continue
        if content.startswith("/agent "):
            session = await runner.create_session(subject, content.split(None, 1)[1])
            print(f"→ 切换到 {session.agent}，新会话 {session.id}")
            continue
        if content == "/tools":
            for name in runner.services.registry.names():
                print(f"  - {name}")
            continue
        run = await runner.start_run(session.id, content, principal=principal, agent=session.agent)
        while run.status is RunStatus.RUNNING or run.status is RunStatus.WAITING_APPROVAL:
            if run.pending_call is not None:
                answer = input(f"\n[审批] 允许执行 {run.pending_call.name} {run.pending_call.arguments}? (y/N) ").strip().lower()
                decision = "approve" if answer in ("y", "yes") else "deny"
                await runner.decide_approval(run.id, decision)
            run = await runner.get_run(run.id) or run
            await asyncio.sleep(0.1)
        print()
        if run.status is RunStatus.FAILED:
            print(f"[运行失败] {run.error}")
        elif run.output:
            print(run.output)
        if run.citations:
            cited = [c for c in run.citations if c.get("cited")]
            print("[引用]")
            for citation in cited or run.citations:
                print(f"  [{citation['index']}] {citation['title']} ({citation.get('source', '')})")
            uncited = len(run.citations) - len(cited)
            if cited and uncited > 0:
                print(f"  （另有 {uncited} 条检索命中未被正文引用）")
        usage = run.usage or {}
        print(
            f"[steps={usage.get('steps', 0)} tools={usage.get('tool_calls', 0)} "
            f"tokens={usage.get('input_tokens', 0)}→{usage.get('output_tokens', 0)} cost=${usage.get('cost', 0):.4f}]\n"
        )
    await state.services.aclose()
    return 0


async def cmd_serve(args: argparse.Namespace, settings: Settings) -> int:
    import uvicorn

    from .db import DatabaseStore, init_db, make_engine, make_session_factory
    from .server.app import create_app

    if settings.audit.enabled and settings.audit.purge_on_startup:
        engine = make_engine(settings.database_url)
        await init_db(engine)
        store = DatabaseStore(make_session_factory(engine), audit_enabled=True)
        report = await store.purge_expired(
            retention_days=settings.audit.retention_days,
            purge_events=settings.audit.purge_events,
            event_retention_days=settings.audit.event_retention_days,
        )
        if report["audit"] or report["run_events"]:
            print(f"[audit-purge] 清理：审计 {report['audit']} 条、运行事件 {report['run_events']} 条")
        await engine.dispose()

    app = create_app(settings)
    # 零配置开发模式：随机 dev key 打印到 stdout（用户从这里拿 key 进控制台，
    # 审计 P1-1——key 不再是源码/.env.example 里的固定值）
    if settings.environment != "production" and settings.auth.enabled:
        for name, spec in settings.auth.api_keys.items():
            if spec.key.startswith("dev-"):
                print(f"[dev] API key '{name}': {spec.key}")
                print("[dev] 该 key 重启后会变；生产部署请显式配置 MYAGENT_AUTH__API_KEYS")
    # --host 命令行覆盖后 Settings.host 仍是回环，配置期告警不触发——用生效地址复查
    # （全库核对一 高-4：Dockerfile 的 --host 0.0.0.0 路径此前静默）
    effective_host = args.host or settings.host
    if weak := settings.weak_admin_key_names(effective_host):
        print(
            f"[warn] 监听 {effective_host}（非回环）且使用开发/默认凭据（{', '.join(weak)}）——"
            "任何能访问该地址的人都可获得这些角色；对外部署请显式配置强随机 MYAGENT_AUTH__API_KEYS",
            file=sys.stderr,
        )
    # 配置期弱凭据告警按 Settings.host 判定，若 CLI 把生效地址覆盖回回环，告警
    # 文案（"监听 0.0.0.0"）与事实相反——补一行说明实际监听地址（全库核对二 低-30）
    if (
        args.host
        and args.host != settings.host
        and settings.host not in _LOOPBACK_HOSTS
        and effective_host in _LOOPBACK_HOSTS
    ):
        print(f"[info] 实际监听 {effective_host}（配置的 {settings.host} 被命令行覆盖）")
    config = uvicorn.Config(
        app, host=args.host or settings.host, port=args.port or settings.port, log_level=settings.log_level.lower()
    )
    server = uvicorn.Server(config)
    await server.serve()
    return 0


async def cmd_ingest(args: argparse.Namespace, settings: Settings) -> int:
    from .security.permissions import Principal

    state = _build_state(settings)
    principal = Principal.from_roles("cli", ["editor"], tenant=getattr(args, "tenant", None))
    knowledge = state.services.knowledge
    targets = [Path(p) for p in args.paths]
    total = 0
    rejected = 0
    try:
        for target in targets:
            if target.is_dir():
                files = [p for p in target.rglob("*") if p.suffix.lower() in (".md", ".txt", ".pdf", ".docx", ".html")]
            else:
                files = [target]
            for path in files:
                try:
                    document = await knowledge.ingest_file(path, kb=args.kb, principal=principal)
                except InvalidDocumentError as exc:
                    # 单个文件处理不了（类型不支持/损坏/无文本）：报出来并继续处理其余文件（全库核对七 中-10）
                    rejected += 1
                    print(f"✗ {path.name}: {exc.message}")
                    continue
                print(f"✓ {path.name}: {document.chunk_count} chunks → kb={args.kb}")
                total += 1
    except EmbeddingError as exc:
        # 离线新环境最常见故障：给可操作指引而不是裸 traceback（审计 P2）
        print(f"✗ 入库失败：{exc}")
        await state.services.aclose()
        return 1
    stats = await knowledge.stats(args.kb, principal=principal)
    print(f"知识库 {args.kb}: {stats['documents']} 篇文档 / {stats['chunks']} 个块")
    if rejected:
        print(f"{rejected} 个文件未能入库（见上）")
    await state.services.aclose()
    return 1 if rejected else 0


async def cmd_memory_reembed(args: argparse.Namespace, settings: Settings) -> int:
    """Re-embed memories whose vectors come from a different embedding model（切换模型后的迁移）."""
    state = _build_state(settings)
    memory = state.services.memory
    if memory is None:
        print("记忆服务已关闭（MYAGENT_MEMORY__ENABLED=false）")
        await state.services.aclose()
        return 1
    try:
        report = await memory.reembed_mismatched()
    except EmbeddingError as exc:
        print(f"✗ 重嵌入失败：{exc}")
        await state.services.aclose()
        return 1
    print(f"当前 embedding 维度: {report['current_dim']}")
    print(f"记忆总数 {report['total']}，维度不匹配 {report['mismatched']}，已重嵌入 {report['reembedded']}")
    await state.services.aclose()
    return 0


async def cmd_reembed(args: argparse.Namespace, settings: Settings) -> int:
    """Re-embed chunks whose vectors come from a different embedding model."""
    from .security.permissions import Principal

    state = _build_state(settings)
    knowledge = state.services.knowledge
    try:
        report = await knowledge.reembed_mismatched(
            kb=args.kb if args.kb != "all" else None,
            # 共享集合后端的重建物理上影响全部租户，是平台级操作——CLI 以 admin
            # 身份执行（服务层对非 admin 的共享集合重建路径直接拒绝）
            principal=Principal.from_roles("cli", ["admin"]),
        )
    except EmbeddingError as exc:
        print(f"✗ 重嵌入失败：{exc}")
        await state.services.aclose()
        return 1
    print(f"当前 embedding 维度: {report['current_dim']}")
    print(f"各维度块数: {report['dim_histogram']}")
    if report["mismatched"] == 0:
        print("没有维度不匹配的块，无需迁移。")
        await state.services.aclose()
        return 0
    print(f"已重嵌入 {report['re_embedded']}/{report['mismatched']} 个块（知识库: {', '.join(report['kbs'])}）")
    await state.services.aclose()
    return 0


async def cmd_audit_purge(args: argparse.Namespace, settings: Settings) -> int:
    """清理超过保留期的审计与运行事件记录（需要数据库，不支持离线模式）。"""
    from myagent.db import DatabaseStore, init_db, make_engine, make_session_factory

    engine = make_engine(settings.database_url)
    await init_db(engine)
    store = DatabaseStore(make_session_factory(engine), audit_enabled=settings.audit.enabled)
    # 未显式传参时回落到配置值（审计 P2：原实现直接插值 None，打印 ">None 天"）
    retention_days = args.days if args.days is not None else settings.audit.retention_days
    event_days = args.event_days if args.event_days is not None else settings.audit.event_retention_days
    report = await store.purge_expired(
        retention_days=retention_days,
        purge_events=not args.keep_events,
        event_retention_days=event_days,
    )
    print(f"已清理：审计 {report['audit']} 条（>{retention_days} 天）、运行事件 {report['run_events']} 条（>{event_days} 天）")
    await engine.dispose()
    return 0


async def cmd_eval(args: argparse.Namespace, settings: Settings) -> int:
    from .evals.dataset import EvalDataset
    from .evals.metrics import LLMJudge, failed_metric_names
    from .evals.runner import EvalRunner
    from .security.permissions import Principal
    from .utils import resolve_asset

    # with_db=True（全库核对七 低项）：CLI eval 原先走无库状态——EvalRunner 的
    # save_eval_results 分支（hasattr 检查）静默跳过，报告里有 eval_id 但 stdout 不打印，
    # eval-compare 对它永远"评测 ID 不存在"，README 列出的 CLI eval-compare 只对 API
    # 发起的评测成立。带库状态与 API 端点同口径落库，评测 ID 打印给对比用。
    state = _build_state(settings, with_db=True)
    if state.engine is not None:
        # 建表：服务端由 lifespan 的 startup 负责，CLI 没有这一环——fresh 数据库上
        # 首次 CLI eval 原样会以 "no such table: sessions" 失败
        from .db import init_db

        await init_db(state.engine)
    dataset = EvalDataset.load(resolve_asset(args.dataset))
    judge = LLMJudge(state.services.router.llm()) if args.judge and not settings.offline else None
    evaluator = EvalRunner(state.runner, judge=judge, principal=Principal.from_roles("cli", ["editor"]))
    report = await evaluator.run(dataset, agent=args.agent, tags=args.tags, use_judge=bool(judge))
    print(
        f"\n评测 {report['dataset']}（agent={report['agent']}）: "
        f"{report['passed']}/{report['cases']} 通过 ({report['pass_rate']:.0%})"
    )
    print(f"平均延迟 {report['avg_latency_ms']}ms | 总成本 ${report['total_cost_usd']:.4f}")
    # 论点级质量均值（faithfulness/各召回；只统计有分的用例，N/A 不参与）
    quality = report.get("quality") or {}
    if quality:
        summary = " | ".join(f"{key} {value['avg']}（{value['cases']}例）" for key, value in quality.items())
        print(f"质量: {summary}")
    for result in report["results"]:
        mark = "✓" if result["passed"] else "✗"
        failed = failed_metric_names(result["scores"])  # judge 条目无 pass 键，不计为失败项
        print(f"  {mark} {result['case_id']}" + (f"  失败项: {', '.join(failed)}" if failed else ""))
    print(f"评测 ID: {report['eval_id']}（趋势对比：myagent eval-compare <基线> <本次>）")
    if args.output:
        Path(args.output).write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"报告已写入 {args.output}")
    await state.services.aclose()
    return 0


async def cmd_eval_compare(args: argparse.Namespace, settings: Settings) -> int:
    """对比两次评测：通过率/延迟/成本 delta + 逐用例状态迁移。"""
    from myagent.db import DatabaseStore, init_db, make_engine, make_session_factory
    from myagent.evals.metrics import compare_reports

    engine = make_engine(settings.database_url)
    await init_db(engine)
    store = DatabaseStore(make_session_factory(engine))
    current_results = await store.get_eval_results(args.current)
    baseline_results = await store.get_eval_results(args.baseline)
    if not current_results or not baseline_results:
        print("评测 ID 不存在")
        await engine.dispose()
        return 1

    def fake_agg(results, eval_id):
        cases = len(results)
        passed = sum(1 for r in results if r["passed"])
        return {
            "eval_id": eval_id,
            "cases": cases,
            "passed": passed,
            "pass_rate": round(passed / cases, 3) if cases else 0.0,
            "avg_latency_ms": sum(r["latency_ms"] for r in results) / cases if cases else 0,
            "total_cost_usd": sum(r["cost_usd"] for r in results),
            "results": results,
        }

    comparison = compare_reports(fake_agg(current_results, args.current), fake_agg(baseline_results, args.baseline))
    verdict = {"improved": "↑ 改善", "regressed": "↓ 退化", "unchanged": "→ 持平"}[comparison["verdict"]]
    print(f"\n对比 {comparison['baseline_eval_id']} → {comparison['current_eval_id']} [{verdict}]")
    rate = comparison["pass_rate"]
    print(f"通过率: {rate['baseline']:.0%} → {rate['current']:.0%} (Δ{rate['delta']:+.1%})")
    latency = comparison["avg_latency_ms"]
    print(
        f"平均延迟: {latency['baseline']:.0f}ms → {latency['current']:.0f}ms (Δ{latency['delta']:+.0f}ms)"
    )
    print(f"成本: ${comparison['total_cost_usd']['baseline']:.4f} → ${comparison['total_cost_usd']['current']:.4f}")
    # 质量均值 delta（两侧都有的键才输出；负向为退化）
    for key, item in (comparison.get("quality") or {}).items():
        print(f"质量·{key}: {item['baseline']} → {item['current']} (Δ{item['delta']:+.3f})")
    for key, label in (("fixed", "修复"), ("regressed", "退化"), ("still_failing", "仍失败")):
        if comparison["transitions"][key]:
            print(f"  {label}: {', '.join(comparison['transitions'][key])}")
    await engine.dispose()
    return 0


async def cmd_mcp(args: argparse.Namespace, settings: Settings) -> int:
    if args.mcp_command == "serve":
        from .core.tools.mcp_server import serve_stdio
        from .server.state import build_tool_registry

        registry = build_tool_registry(settings)
        await serve_stdio(registry, name="myagent")
        return 0
    # probe: connect to a configured server and list its tools
    from .config import MCPServerConfig
    from .core.tools.base import ToolRegistry
    from .core.tools.mcp_client import MCPManager, MCPServerConnection

    # _build_state 不执行 server startup，services.mcp 恒为 None——原实现
    # 因此永远"找不到服务器"（审计 P2）。这里直接按配置装配连接。
    manager = MCPManager(ToolRegistry(approval_policy="never"))
    manager.configure(settings.mcp_servers)
    connection = manager.connections.get(args.name)
    if connection is None and args.command_url:
        connection = MCPServerConnection(MCPServerConfig(name="adhoc", transport="http", url=args.command_url))
    if connection is None:
        print(f"未找到 MCP 服务器 '{args.name}'；请在 MYAGENT_MCP_SERVERS 中配置或用 --url 直连")
        return 1
    try:
        tools = await connection.connect()
        print(f"✓ {connection.name} ({connection.config.transport}) — {len(tools)} 个工具:")
        for tool_obj in tools:
            print(f"  - {tool_obj.name} [{tool_obj.risk_level.value}] {tool_obj.description[:70]}")
    except Exception as exc:  # noqa: BLE001
        print(f"✗ 连接失败: {exc}")
        return 1
    finally:
        await connection.disconnect()
    return 0


async def cmd_demo(args: argparse.Namespace, settings: Settings) -> int:
    """One-shot offline demos over the SSE protocol — useful for screenshots."""
    # demo 承诺离线（README/Makefile"离线一键演示"）：仓库根 .env 恰好配了
    # 真实 key 时也强制走演示模型，避免"演示"悄悄烧真实额度（全库核对一 低-1）
    settings.llm.api_key = ""
    for spec in settings.models.values():
        spec.api_key = None
    from .core.runtime.runner import RunStatus
    from .security.permissions import Principal

    state = _build_state(settings)
    principal = Principal.from_roles("demo", ["editor"])
    demos = [
        ("customer_service", "查一下订单 ORD20240001 的物流"),
        ("customer_service", "退货政策是什么？多久能退？"),
        ("general", "帮我算一下 (1200*0.85+35)/4"),
        ("customer_service", "耳机用了三天有质量问题，帮我申请退款，订单 ORD20240001，1299 元"),
    ]
    for agent, question in demos:
        session = await state.runner.create_session("demo-user", agent)
        print(f"\n{'=' * 60}\n[{agent}] {question}")
        run = await state.runner.start_run(session.id, question, principal=principal, agent=agent)
        while run.status in (RunStatus.RUNNING, RunStatus.WAITING_APPROVAL):
            if run.pending_call is not None:
                print(f"  [需要审批] {run.pending_call.name} {run.pending_call.arguments} → 自动批准（演示）")
                await state.runner.decide_approval(run.id, "approve")
            run = await state.runner.get_run(run.id) or run
            await asyncio.sleep(0.05)
        print(f"[回答] {run.output or run.error}")
    await state.services.aclose()
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="myagent", description="LLM Agent platform CLI")
    parser.add_argument("--env", default=None, help="path to .env (default: search .env)")
    sub = parser.add_subparsers(dest="command")

    chat = sub.add_parser("chat", help="交互式对话（REPL）")
    chat.add_argument("--agent", default="general")
    chat.add_argument("--subject", default=None, help="memory subject (defaults to cli-user)")
    chat.add_argument("--title", default="")
    chat.set_defaults(func=cmd_chat)

    serve = sub.add_parser("serve", help="启动 HTTP API + Web 控制台")
    serve.add_argument("--host", default=None)
    serve.add_argument("--port", type=int, default=None)
    serve.set_defaults(func=cmd_serve)

    ingest = sub.add_parser("ingest", help="导入文档到知识库")
    ingest.add_argument("paths", nargs="+")
    ingest.add_argument("--kb", default="default")
    # 租户归属（多租户隔离）：数据落到哪个租户由导入者声明，检索侧只认身份
    ingest.add_argument("--tenant", default=None, help="目标租户（缺省为默认租户）")
    ingest.set_defaults(func=cmd_ingest)

    eval_cmd = sub.add_parser("eval", help="运行评测集")
    eval_cmd.add_argument("dataset", help="dataset JSON path")
    eval_cmd.add_argument("--agent", default=None)
    eval_cmd.add_argument("--tags", nargs="*", default=None)
    eval_cmd.add_argument("--judge", action="store_true", help="启用 LLM 评审（需要真实模型）")
    eval_cmd.add_argument("--output", default=None, help="report JSON output path")
    eval_cmd.set_defaults(func=cmd_eval)

    eval_compare = sub.add_parser("eval-compare", help="对比两次评测的趋势")
    eval_compare.add_argument("current", help="当前评测 ID")
    eval_compare.add_argument("baseline", help="基线评测 ID")
    eval_compare.set_defaults(func=cmd_eval_compare)

    purge = sub.add_parser("audit-purge", help="清理超过保留期的审计与运行事件记录")
    purge.add_argument("--days", type=int, default=None, help="审计保留天数（默认取配置 audit.retention_days）")
    purge.add_argument("--event-days", type=int, default=None, help="运行事件保留天数（默认取配置 audit.event_retention_days）")
    purge.add_argument("--keep-events", action="store_true", help="不清理运行事件")
    purge.set_defaults(func=cmd_audit_purge)

    reembed = sub.add_parser("kb-reembed", help="按当前 embedding 模型重嵌入维度不匹配的知识块")
    reembed.add_argument("--kb", default="all", help="仅处理指定知识库（默认全部）")
    reembed.set_defaults(func=cmd_reembed)
    memory_reembed = sub.add_parser("memory-reembed", help="按当前 embedding 模型重嵌入维度不匹配的记忆条目")
    memory_reembed.set_defaults(func=cmd_memory_reembed)

    mcp = sub.add_parser("mcp", help="MCP 集成")
    # 子命令组统一绑入口（cmd_mcp 按 mcp_command 分发）——原实现漏绑，
    # args.func 不存在，`mcp probe/serve` 一执行就 AttributeError（审计 P2）
    mcp.set_defaults(func=cmd_mcp)
    mcp_sub = mcp.add_subparsers(dest="mcp_command", required=True)
    mcp_serve = mcp_sub.add_parser("serve", help="把本平台工具暴露为 MCP server (stdio)")
    mcp_serve.set_defaults(mcp_command="serve")
    mcp_probe = mcp_sub.add_parser("probe", help="连接并枚举 MCP 服务器的工具")
    mcp_probe.add_argument("name", nargs="?", default=None)
    mcp_probe.add_argument("--url", dest="command_url", default=None, help="直接连接一个 Streamable HTTP URL")
    mcp_probe.set_defaults(mcp_command="probe")

    demo = sub.add_parser("demo", help="运行离线演示场景（不需要 API key）")
    demo.set_defaults(func=cmd_demo)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command is None:
        parser.print_help()
        return 0
    # args.env=None must not disable the default ".env" lookup (pydantic-settings
    # treats an explicit None as "no file"), so only override when the user asked.
    settings = Settings(_env_file=args.env) if args.env else Settings()
    setup_logging(settings.log_level, settings.log_format)
    func = args.func
    try:
        return asyncio.run(func(args, settings))
    except SandboxIsolationError as exc:
        # 启动期 fail-closed（全库核对七 高-1）：给可操作指引，不甩 traceback
        print(f"[fatal] {exc.message}", file=sys.stderr)
        return 2
    except PermissionError as exc:
        # 数据/沙箱目录不可写（全库核对七 中-8）：ensure_dirs 已把报错写成可操作指引
        print(f"[fatal] {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
