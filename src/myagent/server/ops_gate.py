"""Gate the ops/introspection endpoints behind authentication.

``/metrics``（模型清单、成本、缓存命中）、``/docs``、``/redoc``、
``/openapi.json``（API schema、agent/工具拓扑）属于内部信息，多租户部署下
不对匿名暴露（外审：此前仅 /agents 收口，这三个运维端点仍免认证）。默认
要求已认证（任意角色，Prometheus 抓取可配专用的最小权限 key）；部署在可信
网络边界内（网关/网络层已隔离）时可显式 ``MYAGENT_OPS_PUBLIC=true`` 豁免。
``/health`` 保持公开：容器健康检查与负载均衡探测依赖它，且不含敏感信息。
"""

from __future__ import annotations

import json
from typing import Any

GATED_PATHS = frozenset({"/metrics", "/docs", "/redoc", "/openapi.json"})


class OpsAuthGateMiddleware:
    """纯 ASGI 中间件（与限流同款：不用 BaseHTTPMiddleware，避免影响流式下游）。"""

    def __init__(self, app: Any, *, auth: Any, enabled: bool) -> None:
        self.app = app
        self.auth = auth
        self.enabled = enabled

    async def __call__(self, scope: dict, receive: Any, send: Any) -> None:
        if scope["type"] != "http" or not self.enabled or scope["path"] not in GATED_PATHS:
            await self.app(scope, receive, send)
            return
        headers = {name.decode("latin-1").lower(): value.decode("latin-1") for name, value in scope.get("headers", [])}
        try:
            self.auth.authenticate(headers)
        except Exception:
            # 未认证一律 401 统一信封（认证依赖对 API 路径也是同样语义）
            body = json.dumps(
                {
                    "error": {
                        "code": "unauthenticated",
                        "message": "ops endpoints require authentication（可信网络内可设 MYAGENT_OPS_PUBLIC=true 豁免）",
                        "details": None,
                        "retryable": False,
                    }
                },
                ensure_ascii=False,
            ).encode("utf-8")
            await send(
                {
                    "type": "http.response.start",
                    "status": 401,
                    "headers": [
                        (b"content-type", b"application/json; charset=utf-8"),
                        (b"content-length", str(len(body)).encode()),
                    ],
                }
            )
            await send({"type": "http.response.body", "body": body})
            return
        await self.app(scope, receive, send)


__all__ = ["OpsAuthGateMiddleware"]
