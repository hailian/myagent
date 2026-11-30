"""CLI 离线测试（全库核对三 低-18）：cli.py 309 语句此前 0% 覆盖——README 三条
入门命令与七个子命令无任何测试，第二轮在其中修出过三个 bug。全部离线（演示模型
/本地 fastembed 缓存/临时 SQLite），不触网。"""

from __future__ import annotations

import pytest

from myagent.cli import build_parser, cmd_audit_purge, cmd_demo, cmd_eval, cmd_eval_compare, cmd_mcp, main
from myagent.config import Settings


def _settings(tmp_path) -> Settings:
    cfg = Settings(
        environment="test",
        data_dir=tmp_path / "data",
        database_url=f"sqlite+aiosqlite:///{tmp_path / 'cli.db'}",
        _env_file=None,
    )
    cfg.ensure_dirs()
    return cfg


def test_main_without_command_prints_help(capsys):
    assert main([]) == 0
    assert "myagent" in capsys.readouterr().out


def test_main_help_exits_zero(capsys):
    with pytest.raises(SystemExit) as excinfo:
        main(["--help"])
    assert excinfo.value.code == 0
    out = capsys.readouterr().out
    for sub in ("chat", "serve", "ingest", "eval", "eval-compare", "audit-purge", "kb-reembed", "mcp", "demo"):
        assert sub in out, f"README/AGENTS 声称的子命令缺失：{sub}"


async def test_audit_purge_defaults_to_configured_retention(tmp_path, capsys):
    """审计 P2 回归钉：不带 --days 时回落配置值，不再打印 ">None 天"。"""
    args = build_parser().parse_args(["audit-purge"])
    assert args.days is None
    rc = await cmd_audit_purge(args, _settings(tmp_path))
    assert rc == 0
    out = capsys.readouterr().out
    assert ">None" not in out
    assert "90 天" in out, out  # audit.retention_days 默认 90
    assert "14 天" in out, out  # event_retention_days 默认 14


async def test_eval_smoke_offline(tmp_path, capsys):
    args = build_parser().parse_args(["eval", "datasets/smoke.json", "--output", str(tmp_path / "report.json")])
    rc = await cmd_eval(args, _settings(tmp_path))
    assert rc == 0
    out = capsys.readouterr().out
    assert "通过" in out
    assert (tmp_path / "report.json").exists()


async def test_eval_compare_reports_trend(tmp_path, capsys):
    from myagent.db import DatabaseStore, init_db, make_engine, make_session_factory

    settings = _settings(tmp_path)
    engine = make_engine(settings.database_url)
    await init_db(engine)
    store = DatabaseStore(make_session_factory(engine))

    async def seed(eval_id: str, passed: bool) -> None:
        await store.save_eval_results(
            eval_id,
            dataset="smoke",
            agent="general",
            results=[
                {"case_id": "c1", "passed": passed, "scores": {}, "output": "o", "latency_ms": 5.0, "cost_usd": 0.0},
                {"case_id": "c2", "passed": True, "scores": {}, "output": "o", "latency_ms": 5.0, "cost_usd": 0.0},
            ],
        )

    await seed("baseline-1", False)  # c1 失败 → 1/2
    await seed("current-1", True)  # c1 通过 → 2/2
    await engine.dispose()

    args = build_parser().parse_args(["eval-compare", "current-1", "baseline-1"])
    rc = await cmd_eval_compare(args, settings)
    assert rc == 0
    out = capsys.readouterr().out
    assert "改善" in out and "修复" in out

    missing = build_parser().parse_args(["eval-compare", "nope", "baseline-1"])
    assert await cmd_eval_compare(missing, settings) == 1


async def test_mcp_probe_without_configuration(tmp_path, capsys):
    args = build_parser().parse_args(["mcp", "probe"])
    rc = await cmd_mcp(args, _settings(tmp_path))
    assert rc == 1
    assert "未找到 MCP 服务器" in capsys.readouterr().out


async def test_demo_runs_four_scenarios_offline(tmp_path, capsys):
    """demo 承诺离线：即使环境带真实 key 也强制演示模型（低-1 回归钉）。"""
    settings = _settings(tmp_path)
    settings.llm.api_key = "sk-some-real-key"  # 即使配了 key 也必须离线
    args = build_parser().parse_args(["demo"])
    rc = await cmd_demo(args, settings)
    assert rc == 0
    out = capsys.readouterr().out
    assert out.count("回答]") == 4, "四个场景都要给出回答"
    assert "ORD20240001" in out
    # 离线演示模型如实报 demo-rules（低-3），此处不触网：断言无真实模型痕迹
    assert "glm-4-flash" not in out


def test_offline_demo_factory_reports_demo_rules(tmp_path):
    """低-19：懒创建工厂的 DemoLLM 也必须如实报 demo-rules——预填实例修了
    （低-3/中-17），工厂仍用 spec.model，热加载新增 spec 即复发谎报。"""
    from myagent.core.llm.router import ModelRouter
    from myagent.server.state import _install_demo_models
    from tests.test_api import make_settings

    settings = make_settings(tmp_path)
    settings.llm.api_key = ""  # offline
    router = ModelRouter(settings.resolve_model_specs(), settings.routing)
    _install_demo_models(router)
    spec = next(iter(router.specs.values()))
    created = router._factory(spec, [], metrics=None)  # noqa: SLF001 - 钉住工厂行为
    assert created.model == "demo-rules", f"工厂创建的 DemoLLM 不得沿用真实模型名：{created.model}"
