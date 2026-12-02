"""Run tracing: a span tree per agent run, rendered for the UI and optionally
exported to OpenTelemetry.

Spans cover the interesting production questions — which model handled the
request, what tools ran, how long retrieval took, where the tokens went —
without shipping every prompt. Spans live on the run record (``trace_json``);
the OTel bridge mirrors them to a collector when configured.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from typing import Any

logger = logging.getLogger(__name__)


@dataclass
class Span:
    name: str
    kind: str = "internal"  # llm | tool | retrieval | step | agent | run
    started_at: float = field(default_factory=time.time)
    ended_at: float | None = None
    attributes: dict[str, Any] = field(default_factory=dict)
    children: list[Span] = field(default_factory=list)
    status: str = "ok"  # ok | error
    error: str | None = None

    def finish(self, *, status: str = "ok", error: str | None = None) -> None:
        self.ended_at = time.time()
        self.status = status
        self.error = error

    @property
    def duration_ms(self) -> float:
        end = self.ended_at if self.ended_at is not None else time.time()
        return round((end - self.started_at) * 1000, 1)

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "kind": self.kind,
            "started_at": self.started_at,
            "duration_ms": self.duration_ms,
            "status": self.status,
            "error": self.error,
            "attributes": self.attributes,
            "children": [child.to_dict() for child in self.children],
        }


class TraceRecorder:
    """Collects a span tree; context-manager-free so loops can nest manually."""

    def __init__(self, run_id: str = "") -> None:
        self.run_id = run_id
        self.roots: list[Span] = []
        self._stack: list[Span] = []
        self._otel_spans: list[dict[str, Any]] = []

    def start(self, name: str, *, kind: str = "internal", **attributes: Any) -> Span:
        span = Span(name=name, kind=kind, attributes=dict(attributes))
        if self._stack:
            self._stack[-1].children.append(span)
        else:
            self.roots.append(span)
        self._stack.append(span)
        return span

    def end(self, span: Span, *, status: str = "ok", error: str | None = None, **extra_attributes: Any) -> None:
        span.finish(status=status, error=error)
        span.attributes.update(extra_attributes)
        if span in self._stack:
            self._stack.remove(span)
        self._otel_spans.append(
            {
                "name": span.name,
                "kind": span.kind,
                "duration_ms": span.duration_ms,
                "status": span.status,
                "attributes": span.attributes,
                "run_id": self.run_id,
            }
        )

    @property
    def depth(self) -> int:
        return len(self._stack)

    def tree(self) -> list[dict[str, Any]]:
        return [root.to_dict() for root in self.roots]

    def summary(self) -> dict[str, Any]:
        """Flattened aggregates the UI shows next to the run."""
        spans: list[Span] = []

        def walk(node: Span) -> None:
            spans.append(node)
            for child in node.children:
                walk(child)

        for root in self.roots:
            walk(root)
        by_kind: dict[str, float] = {}
        counts: dict[str, int] = {}
        errors = 0
        for span in spans:
            by_kind[span.kind] = by_kind.get(span.kind, 0.0) + span.duration_ms
            counts[span.kind] = counts.get(span.kind, 0) + 1
            if span.status == "error":
                errors += 1
        return {
            "spans": len(spans),
            "errors": errors,
            "duration_ms_by_kind": {k: round(v, 1) for k, v in by_kind.items()},
            "counts_by_kind": counts,
        }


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


__all__ = ["OTelBridge", "Span", "TraceRecorder"]
