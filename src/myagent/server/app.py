"""FastAPI application factory: lifespan, error handling, routes, static UI."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from .. import __version__
from ..config import Settings
from ..errors import AppError
from ..observability.tracing import OTelBridge
from .routers import all_routers
from .state import build_state, shutdown, startup

logger = logging.getLogger(__name__)


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings()
    from ..logging import setup_logging

    setup_logging(settings.log_level, settings.log_format)
    state = build_state(settings)
    # OTelBridge 复用 build_state 已创建的实例（全库核对二 低-32a：原实现二次 new，
    # 一份 BatchSpanProcessor 成孤儿、span 永不导出）
    if state.services.metrics is not None and settings.observability.otlp_endpoint and state.services.extra.get("otel") is None:
        state.services.extra["otel"] = OTelBridge(settings.observability.otlp_endpoint, settings.observability.service_name)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        await startup(state)
        logger.info(
            "%s started (env=%s, offline=%s, agents=%s, tools=%d)",
            settings.app_name,
            settings.environment,
            settings.offline,
            ",".join(state.services.agents.names()),
            len(state.services.registry.names()),
        )
        # 周期审计清理（todo 审计链：原仅启动一次性 + 手动触发）
        purge_task: asyncio.Task | None = None
        interval = settings.audit.purge_interval_hours
        if interval and state.store is not None:

            async def _periodic_purge() -> None:
                while True:
                    await asyncio.sleep(interval * 3600)
                    try:
                        report = await state.store.purge_expired(
                            retention_days=settings.audit.retention_days,
                            purge_events=settings.audit.purge_events,
                            event_retention_days=settings.audit.event_retention_days,
                        )
                        logger.info("periodic audit purge: %s", report)
                        if state.services.metrics is not None:
                            state.services.metrics.incr("audit_purges_total", {"trigger": "periodic"})
                    except Exception:  # noqa: BLE001 - 周期任务不因单次失败退出
                        logger.exception("periodic audit purge failed")

            purge_task = asyncio.create_task(_periodic_purge(), name="audit-purge")
        yield
        if purge_task is not None:
            purge_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await purge_task
        await shutdown(state)


    app = FastAPI(
        title=settings.app_name,
        version=__version__,  # 单一来源：src/myagent/__init__.py，避免与 pyproject 双处漂移
        description="LLM Agent platform: planning, tools, memory, RAG, MCP, multi-agent, evals.",
        lifespan=lifespan,
    )
    from .rate_limit import RateLimitASGIMiddleware, RateLimiter

    state.rate_limiter = RateLimiter(settings.rate_limit)
    app.state.platform = state
    # 注册顺序＝执行顺序的逆序（后注册先执行）。限流先注册 → ops 门卫居中 →
    # CORS 在最外层：预检 OPTIONS 不消耗限流预算，401/429 响应也都带 CORS 头
    #（审计 P2）。ops 门卫在限流外侧：/metrics 等先鉴权再谈预算。
    # 两者均为纯 ASGI 中间件：BaseHTTPMiddleware 会取消流式下游（SSE 被杀）。
    from .ops_gate import OpsAuthGateMiddleware

    app.add_middleware(RateLimitASGIMiddleware, limiter=state.rate_limiter, auth=state.auth, api_prefix=settings.api_prefix)
    app.add_middleware(
        OpsAuthGateMiddleware,
        auth=state.auth,
        # auth 关闭（零配置演示模式）时无从认证，保持放行；ops_public=true 显式豁免
        enabled=state.auth.enabled and not settings.ops_public,
    )
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins,
        # 通配 origins + 允许凭据是经典误配（全库核对一 中-23：实测任意 Origin 被反射
        # 且带 ACAC=true）。本平台凭据走请求头（X-API-Key/Bearer），不依赖 Cookie，
        # 通配模式下关掉凭据不影响合法客户端；显式 origin 列表才允许凭据。
        allow_credentials="*" not in settings.cors_origins,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    # ───────────────────────── error handling ─────────────────────────
    @app.exception_handler(AppError)
    async def app_error_handler(_request: Request, exc: AppError) -> JSONResponse:
        # 与限流中间件同口径（全库核对二 低-32a）：details 带 retry_after_seconds
        # 的 429（会话并发超限）同样补 Retry-After 响应头
        headers = None
        if isinstance(exc.details, dict) and "retry_after_seconds" in exc.details:
            headers = {"Retry-After": str(max(1, int(float(exc.details["retry_after_seconds"]) + 0.5)))}
        return JSONResponse(status_code=exc.status_code, content={"error": exc.to_dict()}, headers=headers)

    from starlette.exceptions import HTTPException as StarletteHTTPException

    _HTTP_CODES = {
        400: "bad_request",
        401: "unauthenticated",
        403: "permission_denied",
        404: "not_found",
        405: "method_not_allowed",
        413: "payload_too_large",
        429: "rate_limited",
    }

    @app.exception_handler(StarletteHTTPException)
    async def http_exception_handler(_request: Request, exc: StarletteHTTPException) -> JSONResponse:
        # 路由层剩余的 HTTPException 与未知路由/405 也统一为
        # {"error": {code, message, details, retryable}} 信封（审计 P2）
        return JSONResponse(
            status_code=exc.status_code,
            content={
                "error": {
                    "code": _HTTP_CODES.get(exc.status_code, "http_error"),
                    "message": str(exc.detail),
                    "details": None,
                    "retryable": False,
                }
            },
        )

    @app.exception_handler(RequestValidationError)
    async def validation_handler(_request: Request, exc: RequestValidationError) -> JSONResponse:
        # 422 明细截断（全库核对五 低-6）：pydantic errors() 的 input 原样回显——
        # 24001 字符的非法 content 被完整反射回响应体（第四轮只在 EvalDataset.load
        # 截了 200 字，请求校验这条路径没管）。超长字符串输入统一截到 200 字符。
        errors = []
        for error in exc.errors():
            cleaned = dict(error)
            value = cleaned.get("input")
            if isinstance(value, str) and len(value) > 200:
                cleaned["input"] = value[:200] + f"…[+{len(value) - 200} chars]"
            errors.append(cleaned)
        return JSONResponse(
            status_code=422,
            content={
                "error": {
                    "code": "invalid_input",
                    "message": "request validation failed",
                    "details": errors,
                    "retryable": False,
                }
            },
        )

    @app.exception_handler(Exception)
    async def unhandled_handler(request: Request, exc: Exception) -> JSONResponse:
        logger.exception("unhandled error on %s %s", request.method, request.url.path)
        return JSONResponse(
            status_code=500,
            content={
                "error": {"code": "internal_error", "message": "internal server error", "details": None, "retryable": False}
            },
        )

    # ───────────────────────── routes ─────────────────────────
    @app.get("/health", tags=["ops"])
    async def health():
        # 只暴露存活/运行形态，不暴露 agent 与工具清单——/health 必须公开（容器
        # 健康检查依赖），不该成为拓扑探测面（全库核对一 中-23；拓扑信息走需认证的
        # /api/v1/agents 与 /openapi.json）。
        return {
            "status": "ok",
            "app": settings.app_name,
            "environment": settings.environment,
            "offline": settings.offline,
            "version": __version__,  # 控制台页脚单一来源（全库核对七 低项：页脚曾硬编码 v0.2.0）
        }

    @app.get("/metrics", tags=["ops"])
    async def metrics():
        if state.services.metrics is None:
            # 信封统一四键（全库核对四 杂项）：缺 details/retryable 的双键信封不一致
            return JSONResponse(
                status_code=404,
                content={"error": {"code": "not_found", "message": "metrics disabled", "details": None, "retryable": False}},
            )
        from fastapi.responses import Response

        return Response(content=state.services.metrics.render(), media_type="text/plain; version=0.0.4")

    for router in all_routers:
        app.include_router(router, prefix=settings.api_prefix)

    # ───────────────────────── web console ─────────────────────────
    dist = Path(__file__).resolve().parents[3] / "web" / "dist"
    if (dist / "index.html").exists():
        app.mount("/assets", StaticFiles(directory=dist / "assets"), name="assets")

        _console_headers = {
            # 控制台无内联脚本（Vite 外链产物）；React 大量内联 style 属性 → style-src 需 unsafe-inline
            "Content-Security-Policy": (
                "default-src 'self'; img-src 'self' data:;"
                " style-src 'self' 'unsafe-inline'; script-src 'self'; connect-src 'self';"
                " frame-ancestors 'self'; form-action 'self'"
                # form-action 不回落到 default-src（CSP3），缺省 = 允许任意目标外域表单提交（全库核对四 杂项）
            ),
            "X-Content-Type-Options": "nosniff",
            "Referrer-Policy": "no-referrer",
        }

        @app.get("/", include_in_schema=False)
        async def index():
            return FileResponse(dist / "index.html", headers=_console_headers)

        @app.get("/app/{path:path}", include_in_schema=False)
        async def spa(path: str):  # noqa: ARG001 - SPA fallback
            return FileResponse(dist / "index.html", headers=_console_headers)

    return app


__all__ = ["create_app"]
