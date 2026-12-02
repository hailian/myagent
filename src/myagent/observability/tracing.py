"""Run tracing: the OTel bridge exports finished spans to a collector.

Span 树（``TraceRecorder``/``Span``，第七轮死代码清理移除）生产从未接线——
``trace_json`` 不落库（README「已知边界」声明）；运行期可观测走 OTel 桥在
终态批量导出事件流。
"""

from __future__ import annotations

import logging
import time
from typing import Any

logger = logging.getLogger(__name__)


class OTelBridge:
    """Export run spans to OpenTelemetry (OTLP collector or injected exporter).

    ``export_finished_span`` 用回溯时间戳导出**已结束**的 span（运行终态时
    批量导出事件流），不需要在执行现场包裹 context manager。
    """

    def __init__(self, endpoint: str | None = None, service_name: str = "myagent", *, exporter: Any | None = None) -> None:
        self.endpoint = endpoint
        self.service_name = service_name
        self._available = False
        self._tracer: Any | None = None
        if exporter is None and not endpoint:
            return  # 未配置 OTLP 且未注入 exporter：保持不可用（零开销）
        try:
            from opentelemetry.sdk.resources import Resource
            from opentelemetry.sdk.trace import TracerProvider
            from opentelemetry.sdk.trace.export import SimpleSpanProcessor

            resource = Resource.create({"service.name": service_name})
            provider = TracerProvider(resource=resource)
            exporter_added = False
            if exporter is not None:  # 测试/自定义导出目的地
                provider.add_span_processor(SimpleSpanProcessor(exporter))
                exporter_added = True
            elif endpoint:
                try:
                    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
                    from opentelemetry.sdk.trace.export import BatchSpanProcessor

                    provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter(endpoint=endpoint)))
                    exporter_added = True
                except ImportError:
                    # 配置了 endpoint 但未装 exporter（全库核对六 低项）：原先照样
                    # available=True——tracer 无 processor，span 静默丢弃且无告警。
                    logger.warning(
                        "OTEL otlp_endpoint 已配置但 opentelemetry-exporter-otlp 未安装"
                        "（pip install 'myagent[otel]'）——span 不会导出，OTel 桥保持不可用"
                    )
            if not exporter_added:
                self._tracer = None
                self._available = False
                return
            self._tracer = provider.get_tracer("myagent")  # 不动全局 provider（测试可并行构造）
            self._available = True
        except ImportError:
            self._tracer = None

    @property
    def available(self) -> bool:
        return self._available

    def export_finished_span(
        self, name: str, *, start_ts: float, end_ts: float, status: str = "ok", attributes: dict[str, Any] | None = None
    ) -> None:
        """导出一个已结束的 span（秒级时间戳 → 纳秒），best-effort 不抛异常。"""
        if not self._available or self._tracer is None:
            return
        try:
            span = self._tracer.start_span(name, start_time=int(start_ts * 1e9))
            for key, value in (attributes or {}).items():
                span.set_attribute(str(key)[:100], str(value)[:500])
            span.set_attribute("myagent.status", status)
            span.end(end_time=int(end_ts * 1e9))
        except Exception:  # noqa: BLE001 - observability must never break the run
            pass

    def export_span(self, payload: dict[str, Any]) -> None:
        """兼容入口：即时导出一个当前时刻的 span。"""
        now = time.time()
        self.export_finished_span(
            payload.get("name", "span"),
            start_ts=now,
            end_ts=now + payload.get("duration_ms", 0) / 1000,
            status=payload.get("status", "ok"),
            attributes=payload.get("attributes"),
        )


__all__ = ["OTelBridge"]
