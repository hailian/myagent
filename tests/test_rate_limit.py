"""限流与配额：令牌桶、chat 独立预算、每会话并发 run 上限。"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from myagent.errors import RateLimitedError
from myagent.server.rate_limit import RateLimiter
from tests.test_api import _live_server, make_settings  # noqa: F401  (fixtures re-export)


def test_token_bucket_refills_and_blocks():
    limiter = RateLimiter(
        type("S", (), {"enabled": True, "requests_per_minute": 6, "chat_per_minute": 2, "max_runs_per_session": 1})()
    )
    from myagent.errors import RateLimitedError

    for _ in range(6):
        limiter.check_general("alice")
    with pytest.raises(RateLimitedError) as info:
        limiter.check_general("alice")
    assert "过于频繁" in str(info.value)
    limiter.check_general("bob")  # 各 subject 独立预算


def test_chat_budget_is_independent_from_general():
    limiter = RateLimiter(
        type("S", (), {"enabled": True, "requests_per_minute": 100, "chat_per_minute": 1, "max_runs_per_session": 1})()
    )
    limiter.check_chat("alice")
    with pytest.raises(RateLimitedError):
        limiter.check_chat("alice")
    limiter.check_general("alice")  # general 预算不受 chat 消耗影响


def test_rate_limiter_disabled_short_circuits():
    limiter = RateLimiter(
        type("S", (), {"enabled": False, "requests_per_minute": 0, "chat_per_minute": 0, "max_runs_per_session": 1})()
    )
    for _ in range(200):
        limiter.check_general("alice")
        limiter.check_chat("alice")  # disabled 时不限流


def test_snapshot_reports_bucket_subjects():
    """snapshot 如实反映各桶 subject 数（曾悬空引用已移除的 _active_runs，调用即 AttributeError）。"""
    limiter = RateLimiter(
        type("S", (), {"enabled": True, "requests_per_minute": 10, "chat_per_minute": 5, "max_runs_per_session": 1})()
    )
    assert limiter.snapshot() == {"general_subjects": 0, "chat_subjects": 0}
    limiter.check_general("alice")
    limiter.check_chat("alice")
    limiter.check_chat("bob")
    assert limiter.snapshot() == {"general_subjects": 1, "chat_subjects": 2}


async def test_api_returns_429_when_rate_exhausted(tmp_path: Path):
    settings = make_settings(tmp_path)
    settings.rate_limit.enabled = True
    settings.rate_limit.requests_per_minute = 3
    async with _live_server(settings) as (http, _state):
        codes = []
        for _ in range(5):
            response = await http.get("/api/v1/sessions", headers={"X-API-Key": "test-admin-key"})
            codes.append(response.status_code)
        assert codes[:3] == [200, 200, 200]
        assert 429 in codes


async def test_chat_concurrent_run_cap_per_session(tmp_path: Path):
    """同一会话第二个并发 run 触发 429（用 waiting_approval 的 run 占住 slot）。"""
    settings = make_settings(tmp_path)
    settings.rate_limit.enabled = True
    settings.rate_limit.max_runs_per_session = 1
    settings.rate_limit.chat_per_minute = 100
    settings.rate_limit.requests_per_minute = 100
    async with _live_server(settings) as (http, _state):
        session = (
            await http.post("/api/v1/sessions", headers={"X-API-Key": "test-editor-key"}, json={"agent": "customer_service"})
        ).json()["session"]
        # 流式发起退款（dangerous → approval 暂停，run 占住 slot）。必须流式读：
        # 非流式 POST 会死等 keepalive 流（流在等待人工决策期间按设计保持打开）。

        run_id = None
        async with http.stream(
            "POST",
            "/api/v1/chat",
            headers={"X-API-Key": "test-editor-key"},
            json={"content": "给订单 ORD20240002 退款", "session_id": session["id"]},
        ) as response:
            buffer = ""
            async for chunk in response.aiter_text():
                buffer += chunk
                while "\n\n" in buffer:
                    block, buffer = buffer.split("\n\n", 1)
                    for line in block.splitlines():
                        if line.startswith("id: "):
                            run_id = line[4:].split(":")[0]
                    if (
                        '"type": "approval.required"'
                        in block.replace("'type': 'approval.required'", '"type": "approval.required"')
                        or "approval.required" in block
                    ):
                        break
                if run_id and "approval.required" in buffer + block:
                    break
        assert run_id, "应先收到 approval.required 事件"
        # 同会话第二条并发 run：429（slot 被 waiting_approval 的 run 占住）
        second = await http.post(
            "/api/v1/chat",
            headers={"X-API-Key": "test-editor-key"},
            json={"content": "随便说点什么", "session_id": session["id"]},
        )
        assert second.status_code == 429
        # 释放：deny 掉占位 run（恢复的 run 走到终态后 slot 才真正空出）
        released = await http.post(
            f"/api/v1/runs/{run_id}/approval",
            headers={"X-API-Key": "test-editor-key"},
            json={"decision": "deny", "tool_call_id": None},
        )
        assert released.status_code == 200
        for _ in range(60):
            run = (await http.get(f"/api/v1/runs/{run_id}", headers={"X-API-Key": "test-editor-key"})).json()["run"]
            if run["status"] in ("completed", "failed", "cancelled"):
                break
            await asyncio.sleep(0.5)
        assert run["status"] == "completed", run.get("error")
        # slot 释放后可再次发起
        third = await http.post(
            "/api/v1/chat",
            headers={"X-API-Key": "test-editor-key"},
            json={"content": "现在可以继续了", "session_id": session["id"]},
        )
        assert third.status_code == 200
