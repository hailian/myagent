"""Shared test fixtures: fully offline settings rooted in a temp dir."""

from __future__ import annotations

import os
import socket
from pathlib import Path

import pytest

from myagent.config import Settings

_LOCAL_HOSTS = ("localhost", "127.0.0.1", "::1", "::ffff:127.0.0.1")


def _is_local(host: object) -> bool:
    if host is None:
        return True
    if isinstance(host, bytes):
        host = host.decode("latin-1")
    text = str(host).strip("[]").lower()
    return text in _LOCAL_HOSTS or text.startswith("127.")


def _install_net_guard() -> None:
    """黄金法则 1 的机制保障（todo：`MYAGENT_TEST_NET_BLOCK=1` 时阻断非本机连接）。

    覆盖 connect/connect_ex/getaddrinfo 三个入口：缓存缺失时 tiktoken/fastembed
    的下载尝试会在此大声失败（各自的离线回退逻辑接住），而不是静默联网。
    本机回环不受影响（uvicorn/MCP stdio 测试依赖它）。
    """
    orig_connect = socket.socket.connect
    orig_connect_ex = socket.socket.connect_ex
    orig_getaddrinfo = socket.getaddrinfo

    def connect(self, address, *args, **kwargs):  # noqa: ANN001, ANN202
        if isinstance(address, tuple) and not _is_local(address[0]):
            raise OSError(f"network disabled by MYAGENT_TEST_NET_BLOCK: {address!r}")
        return orig_connect(self, address, *args, **kwargs)

    def connect_ex(self, address, *args, **kwargs):  # noqa: ANN001, ANN202
        if isinstance(address, tuple) and not _is_local(address[0]):
            raise OSError(f"network disabled by MYAGENT_TEST_NET_BLOCK: {address!r}")
        return orig_connect_ex(self, address, *args, **kwargs)

    def getaddrinfo(host, *args, **kwargs):  # noqa: ANN001, ANN202
        if not _is_local(host):
            raise OSError(f"network disabled by MYAGENT_TEST_NET_BLOCK: {host!r}")
        return orig_getaddrinfo(host, *args, **kwargs)

    socket.socket.connect = connect  # type: ignore[method-assign]
    socket.socket.connect_ex = connect_ex  # type: ignore[method-assign]
    socket.getaddrinfo = getaddrinfo  # type: ignore[assignment]


if os.environ.get("MYAGENT_TEST_NET_BLOCK") == "1":
    _install_net_guard()


@pytest.fixture(autouse=True)
def _offline_vendor_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """离线纪律的环境变量兜底（全库核对五 中-9）：shell 导出 OPENAI_API_KEY /
    DASHSCOPE_API_KEY 等厂商 key 时，config._KEY_FALLBACKS 会在 Settings 校验期
    把它们捡起来——tests/test_platform、test_evals_adapter、test_api 等自行构造
    ``Settings(_env_file=None)`` 的用例会真的向厂商端点发请求（禁网下实测
    ``LLMError: Connection error.`` 失败；有网时烧真实额度）。settings 夹具原先
    只删 5 个变量（漏 DASHSCOPE_API_KEY）且盖不住自建 Settings 的用例；这里
    autouse 清空全部兜底变量，任何路径构造出的 Settings 都离线。"""
    from myagent.config import _KEY_FALLBACKS

    for var in _KEY_FALLBACKS:
        monkeypatch.delenv(var, raising=False)


@pytest.fixture
def settings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Settings:
    """Offline settings (demo model, hash embeddings) with a temp database."""
    for var in ("MYAGENT_LLM__API_KEY", "OPENAI_API_KEY", "DEEPSEEK_API_KEY", "ZHIPUAI_API_KEY", "GLM_API_KEY"):
        monkeypatch.delenv(var, raising=False)
    cfg = Settings(
        environment="test",
        data_dir=tmp_path / "data",
        database_url=f"sqlite+aiosqlite:///{tmp_path / 'test.db'}",
        _env_file=None,
    )
    cfg.ensure_dirs()
    return cfg
