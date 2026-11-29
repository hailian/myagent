"""Per-subject token-bucket rate limiting (in-process).

Bucket = (capacity, refill_per_second). Tokens refill lazily on each check,
so no background task is needed. Multi-replica deployments should swap the
store for a Redis-based backend behind the same ``allow()`` interface.

Also enforces a per-session concurrent-run cap — implemented in the chat
route by counting the session's runs in non-terminal states (running /
waiting_approval), so the slot survives client disconnects and approval
pauses and is freed automatically when a run reaches a terminal state.
"""

from __future__ import annotations

import json
import threading
import time
from dataclasses import dataclass, field
from typing import Any

from ..config import RateLimitSettings
from ..errors import RateLimitedError


@dataclass
class _Bucket:
    capacity: float
    refill_per_second: float
    tokens: float
    last: float = field(default_factory=time.monotonic)

    def allow(self, cost: float = 1.0) -> bool:
        now = time.monotonic()
        self.tokens = min(self.capacity, self.tokens + (now - self.last) * self.refill_per_second)
        self.last = now
        if self.tokens >= cost:
            self.tokens -= cost
            return True
        return False


class RateLimiter:
    def __init__(self, settings: RateLimitSettings) -> None:
        self.settings = settings
        self._lock = threading.Lock()
        self._general: dict[str, _Bucket] = {}
        self._chat: dict[str, _Bucket] = {}

    def check_general(self, subject: str) -> None:
        """One generic API request. Raises RateLimitedError when the bucket is dry."""
        if not self.settings.enabled:
            return
        with self._lock:
            bucket = self._general.setdefault(
                subject,
                _Bucket(
                    capacity=float(self.settings.requests_per_minute),
                    refill_per_second=self.settings.requests_per_minute / 60.0,
                    tokens=float(self.settings.requests_per_minute),
                ),
            )
            if not bucket.allow():
                raise RateLimitedError(f"请求过于频繁（每分钟上限 {self.settings.requests_per_minute} 次），请稍后再试")

    def check_chat(self, subject: str) -> None:
        """One chat (LLM) request — stricter budget than generic reads."""
        if not self.settings.enabled:
            return
        with self._lock:
            bucket = self._chat.setdefault(
                subject,
                _Bucket(
                    capacity=float(self.settings.chat_per_minute),
                    refill_per_second=self.settings.chat_per_minute / 60.0,
                    tokens=float(self.settings.chat_per_minute),
                ),
            )
            if not bucket.allow():
                raise RateLimitedError(f"对话请求过于频繁（每分钟上限 {self.settings.chat_per_minute} 次），请稍后再试")

    def snapshot(self) -> dict[str, int]:
        """运维观测用：各类桶的 subject 数（会话并发上限已由 chat 路由按非终态 run 统计，不在此处）。"""
        with self._lock:
            return {"general_subjects": len(self._general), "chat_subjects": len(self._chat)}


__all__ = ["RateLimiter", "RateLimitedError"]


class RateLimitASGIMiddleware:
    """纯 ASGI 限流中间件。

    刻意不用 BaseHTTPMiddleware：其内部队列会在特定时机取消流式下游任务
    （SSE 生成器被 CancelledError 杀掉、slot 提前释放）。纯 ASGI 包装对流式
    响应完全直通。
    """

    def __init__(self, app: Any, *, limiter: RateLimiter, auth: Any, api_prefix: str) -> None:
        self.app = app
        self.limiter = limiter
        self.auth = auth
        self.api_prefix = api_prefix

    async def __call__(self, scope: dict, receive: Any, send: Any) -> None:
        if scope["type"] != "http" or not scope["path"].startswith(self.api_prefix):
            await self.app(scope, receive, send)
            return
        headers = {name.decode("latin-1").lower(): value.decode("latin-1") for name, value in scope.get("headers", [])}
        try:
            principal = self.auth.authenticate(headers)
        except Exception:
            # 未认证请求交给认证依赖统一回 401，不消耗预算
            await self.app(scope, receive, send)
            return
        try:
            self.limiter.check_general(principal.subject)
            if scope["path"].endswith("/chat"):
                self.limiter.check_chat(principal.subject)
        except RateLimitedError as exc:
            body = json.dumps({"error": exc.to_dict()}, ensure_ascii=False).encode("utf-8")
            await send(
                {
                    "type": "http.response.start",
                    "status": 429,
                    "headers": [
                        (b"content-type", b"application/json; charset=utf-8"),
                        (b"content-length", str(len(body)).encode()),
                    ],
                }
            )
            await send({"type": "http.response.body", "body": body})
            return
        await self.app(scope, receive, send)
