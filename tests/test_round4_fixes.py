"""第四轮全库核对（list.md）回归测试。

每条对应 list.md 一个编号；复现口径与该轮审查脚本一致，全部离线。
"""

from __future__ import annotations

import socket
from typing import Any

import pytest

from myagent.tools import builtin

from .test_tools import _ctx  # noqa: F401  复用工具层同款构造；settings 夹具来自 conftest

# ───────────────────────── 高-1：SSRF 钉住解析必须来自通过校验的同一份解析 ─────────────────────────


async def test_ssrf_pin_uses_the_checked_resolution(settings, monkeypatch):
    """钉进 connect 的地址必须与通过私网校验的解析同源（TTL-0 rebinding 窗口）。

    修复前：check_host 校验解析#1（公网，通过），随后独立解析#2（rebinding 为
    私网）的首址被原样钉进 connect——两次解析、钉住未校验的那次。修复后一跳
    只解析一次，钉住地址 == 通过校验的同一份解析的首址。
    """
    resolutions = iter([["93.184.216.34"], ["127.0.0.1"]])
    resolve_calls: list[str] = []
    pinned: list[str] = []

    def fake_resolve(host: str) -> list[str]:
        resolve_calls.append(host)
        try:
            return next(resolutions)
        except StopIteration:
            return ["127.0.0.1"]

    class RecordingPinnedTransport(builtin._PinnedTransport):
        def __init__(self, ip: str) -> None:
            pinned.append(ip)
            super().__init__(ip)

    monkeypatch.setattr(builtin, "_resolve", fake_resolve)
    monkeypatch.setattr(builtin, "_PinnedTransport", RecordingPinnedTransport)
    await builtin.http_request.run({"url": "http://rebind.example/internal"}, _ctx(settings))
    # 修复关键断言：一跳恰好解析一次；钉住的正是通过校验的那份解析的首址。
    # （修复前 resolve_calls 会有 2 次、pinned 为 "127.0.0.1"——rebinding 命中。）
    assert resolve_calls == ["rebind.example"] and pinned == ["93.184.216.34"]


async def test_ssrf_pin_private_resolution_blocked_before_connect(settings, monkeypatch):
    """解析结果含私网地址时在连接前拦截（校验与钉住同源后的必然行为）。"""
    monkeypatch.setattr(builtin, "_resolve", lambda host: ["127.0.0.1"])
    result = await builtin.http_request.run({"url": "http://rebind.example/internal"}, _ctx(settings))
    assert result.success is False and "SSRF" in result.output


async def test_ssrf_pin_single_public_resolution_round_trip(settings, monkeypatch):
    """一致的公网解析照常钉住并完成请求（MockTransport 覆盖真实连接）。"""
    import httpx2 as httpx

    calls: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        return httpx.Response(200, json={"ok": True})

    transport = httpx.MockTransport(handler)
    original = httpx.AsyncClient
    monkeypatch.setattr(builtin, "_resolve", lambda host: ["93.184.216.34"])
    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **kw: original(transport=transport, **{k: v for k, v in kw.items() if k != "transport"})
    )
    result = await builtin.http_request.run({"url": "https://api.example.com/v1/x"}, _ctx(settings))
    assert result.success and result.data == {"status": 200, "content_type": "application/json"}
    assert calls == ["https://api.example.com/v1/x"]


async def test_ssrf_pin_allowed_host_still_uses_system_resolution(settings, monkeypatch):
    """允许清单内的主机不解析不钉住（管理员显式信任），直达本地服务。"""
    seen: dict[str, Any] = {}

    def fake_resolve(host: str) -> list[str]:
        seen["resolved"] = host
        return ["127.0.0.1"]

    monkeypatch.setattr(builtin, "_resolve", fake_resolve)
    settings.tools.http_allowed_hosts = ["internal.corp"]
    result = await builtin.http_request.run(
        {"url": "http://internal.corp:1/x"}, _ctx(settings)
    )
    # allowed 主机不触发解析（seen 为空）；连接失败是网络层的自然失败，不能是 SSRF 拦截
    assert "resolved" not in seen
    assert result.success is False and "SSRF" not in result.output


def test_check_host_allowed_hosts_still_skips_resolution(monkeypatch):
    """check_host 对允许清单内主机保持早退语义（不解析）。"""
    def fake_resolve(host: str) -> list[str]:
        raise AssertionError(f"allowed host '{host}' must not resolve")

    monkeypatch.setattr(builtin, "_resolve", fake_resolve)
    builtin.check_host("internal", ["internal"])  # 不抛即通过
    monkeypatch.setattr(builtin, "_resolve", lambda host: (_ for _ in ()).throw(socket.gaierror(8, "no such host")))
    with pytest.raises(ValueError, match="cannot resolve"):
        builtin.check_host("missing-host")
