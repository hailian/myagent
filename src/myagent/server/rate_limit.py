"""Per-subject rate limiting: in-process token bucket or shared Redis fixed window.

进程内模式：Bucket = (capacity, refill_per_second)，token 惰性补充，无后台任务。
Redis 模式（``MYAGENT_RATE_LIMIT__REDIS_URL``）：自然分钟固定窗口计数，
SET NX EX 原子建窗 + INCR 原子计数，跨副本共享配额无需 Lua；窗口语义与
令牌桶略有差异（不平滑补充，但每分钟配额总量一致）。Redis 不可达时进入
30s 退避、期间以进程内令牌桶兜底——限流只是护栏不承担正确性，多副本共享
暂时失效好于整体不可用。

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


class RedisWindowStore:
    """Redis 固定窗口计数（多副本共享配额）。

    键含自然分钟窗口号，``SET NX EX``（原子建窗并设过期）+ ``INCR``（原子计数）
    组合无需 Lua 即跨副本一致；过期比窗口多留 1s，闲置窗口自然清理。
    不可用判定为三态：True=放行 / False=超限 / None=退避期（调用方进程内兜底）。
    """

    def __init__(
        self, url: str, *, prefix: str = "myagent:ratelimit:", window_seconds: int = 60, backoff_seconds: float = 30.0
    ) -> None:
        self.prefix = prefix
        self.window = window_seconds
        self.backoff_seconds = backoff_seconds
        self._client = self._build_client(url)
        self._retry_at = 0.0

    @staticmethod
    def _build_client(url: str) -> Any:
        import redis as redis_lib

        return redis_lib.Redis.from_url(url, decode_responses=False, socket_connect_timeout=2, socket_timeout=2)

    def hit(self, klass: str, subject: str, limit: int) -> bool | None:
        """Record one request and return the verdict (None = 退避期/故障，调用方兜底)。"""
        if time.monotonic() < self._retry_at:
            return None
        key = f"{self.prefix}{klass}:{subject}:{int(time.time()) // self.window}"
        try:
            self._client.set(key, 0, nx=True, ex=self.window + 1)
            return int(self._client.incr(key)) <= limit
        except Exception:  # noqa: BLE001 - Redis 不可达 → 退避后重试，期间进程内兜底
            self._retry_at = time.monotonic() + self.backoff_seconds
            return None


class RateLimiter:
    def __init__(self, settings: RateLimitSettings) -> None:
        self.settings = settings
        self._lock = threading.Lock()
        self._general: dict[str, _Bucket] = {}
        self._chat: dict[str, _Bucket] = {}
        redis_url = getattr(settings, "redis_url", None)  # 鸭子类型：测试用的临时 settings 可能没有该字段
        self._redis: RedisWindowStore | None = RedisWindowStore(redis_url) if redis_url else None

    def check_general(self, subject: str) -> None:
        """One generic API request. Raises RateLimitedError when the bucket is dry."""
        self._allow(
            "general",
            subject,
            self.settings.requests_per_minute,
            self._general,
            f"请求过于频繁（每分钟上限 {self.settings.requests_per_minute} 次），请稍后再试",
        )

    def check_chat(self, subject: str) -> None:
        """One chat (LLM) request — stricter budget than generic reads."""
        self._allow(
            "chat",
            subject,
            self.settings.chat_per_minute,
            self._chat,
            f"对话请求过于频繁（每分钟上限 {self.settings.chat_per_minute} 次），请稍后再试",
        )

    def _allow(self, klass: str, subject: str, limit: int, buckets: dict[str, _Bucket], message: str) -> None:
        if not self.settings.enabled:
            return
        if self._redis is not None:
            verdict = self._redis.hit(klass, subject, limit)
            if verdict is not None:
                if not verdict:
                    raise RateLimitedError(message)
                return
            # verdict is None：Redis 退避期 → 落到进程内令牌桶兜底
        with self._lock:
            bucket = buckets.setdefault(
                subject,
                _Bucket(capacity=float(limit), refill_per_second=limit / 60.0, tokens=float(limit)),
            )
            if not bucket.allow():
                raise RateLimitedError(message)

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
