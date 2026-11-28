"""Run tracing: a span tree per agent run, rendered for the UI and optionally
exported to OpenTelemetry.

Spans cover the interesting production questions — which model handled the
request, what tools ran, how long retrieval took, where the tokens went —
without shipping every prompt. Spans live on the run record (``trace_json``);
the OTel bridge mirrors them to a collector when configured.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any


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
    """Optional export of spans to an OpenTelemetry collector (OTLP/HTTP)."""

    def __init__(self, endpoint: str, service_name: str = "myagent") -> None:
        self.endpoint = endpoint
        self.service_name = service_name
        self._available = False
        try:
            from opentelemetry import trace
            from opentelemetry.sdk.resources import Resource
            from opentelemetry.sdk.trace import TracerProvider

            resource = Resource.create({"service.name": service_name})
            provider = TracerProvider(resource=resource)
            try:
                from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
                from opentelemetry.sdk.trace.export import BatchSpanProcessor

                provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter(endpoint=endpoint)))
            except ImportError:
                pass  # collector export optional; in-process tracing still works
            trace.set_tracer_provider(provider)
            self._tracer = trace.get_tracer("myagent")
            self._available = True
        except ImportError:
            self._tracer = None

    @property
    def available(self) -> bool:
        return self._available

    def export_span(self, payload: dict[str, Any]) -> None:
        """Mirror a finished recorder span into OTel (best-effort)."""
        if not self._available:
            return
        try:
            with self._tracer.start_as_current_span(payload["name"]) as span:  # type: ignore[union-attr]
                for key, value in payload.get("attributes", {}).items():
                    span.set_attribute(str(key)[:100], str(value)[:500])
                span.set_attribute("myagent.kind", payload.get("kind", "internal"))
                span.set_attribute("myagent.duration_ms", payload.get("duration_ms", 0))
                if payload.get("status") == "error":
                    span.record_exception(Exception(payload.get("attributes", {}).get("error", "error")))
        except Exception:  # noqa: BLE001 - observability must never break the run
            pass


__all__ = ["OTelBridge", "Span", "TraceRecorder"]
