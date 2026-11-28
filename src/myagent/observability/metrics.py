"""Lightweight in-process metrics: counters, gauges, histograms, /metrics text.

Label cardinality is the caller's responsibility (keep label sets bounded).
The text exposition is Prometheus-parseable so scraping needs no extra deps;
the OTel bridge (``observability.otlp_endpoint``) forwards the same data.
"""

from __future__ import annotations

import math
import re
import time
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any

_LABEL_RE = re.compile(r"[^a-zA-Z0-9_]")


def _key(name: str, labels: dict[str, str] | None) -> tuple[str, tuple[tuple[str, str], ...]]:
    return name, tuple(sorted((labels or {}).items()))


def _escape(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


@dataclass
class Histogram:
    buckets: tuple[float, ...]
    counts: list[int] = field(default_factory=list)
    sum_value: float = 0.0
    count: int = 0

    def __post_init__(self) -> None:
        if not self.counts:
            self.counts = [0] * (len(self.buckets) + 1)

    def observe(self, value: float) -> None:
        self.sum_value += value
        self.count += 1
        placed = False
        for index, bound in enumerate(self.buckets):
            if value <= bound:
                self.counts[index] += 1
                placed = True
                break
        if not placed:
            self.counts[-1] += 1


DEFAULT_BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 30.0, 60.0, 300.0)


class Metrics:
    def __init__(self, *, namespace: str = "myagent") -> None:
        self.namespace = namespace
        self._counters: dict[tuple[str, tuple], float] = defaultdict(float)
        self._gauges: dict[tuple[str, tuple], float] = {}
        self._histograms: dict[tuple[str, tuple], Histogram] = {}
        self.started_at = time.time()

    def incr(self, name: str, labels: dict[str, str] | None = None, value: float = 1.0) -> None:
        self._counters[_key(name, labels)] += value

    def set_gauge(self, name: str, value: float, labels: dict[str, str] | None = None) -> None:
        self._gauges[_key(name, labels)] = value

    def observe(self, name: str, labels: dict[str, str] | None, value: float) -> None:
        key = _key(name, labels)
        histogram = self._histograms.get(key)
        if histogram is None:
            histogram = Histogram(buckets=DEFAULT_BUCKETS)
            self._histograms[key] = histogram
        histogram.observe(value)

    # ───────────────────────── exposition ─────────────────────────
    def render(self) -> str:
        lines: list[str] = []
        for (name, labels), value in sorted(self._counters.items()):
            lines.append(f"{_metric(self.namespace, name)}{_labels(labels)} {value}")
        for (name, labels), value in sorted(self._gauges.items()):
            lines.append(f"{_metric(self.namespace, name)}{_labels(labels)} {value}")
        for (name, labels), histogram in sorted(self._histograms.items()):
            base = _metric(self.namespace, name)
            cumulative = 0
            for index, bound in enumerate(histogram.buckets):
                cumulative = sum(histogram.counts[: index + 1])
                lines.append(f"{base}_bucket{_labels(labels, {'le': _fmt(bound)})} {cumulative}")
            lines.append(f"{base}_bucket{_labels(labels, {'le': '+Inf'})} {histogram.count}")
            lines.append(f"{base}_sum{_labels(labels)} {histogram.sum_value}")
            lines.append(f"{base}_count{_labels(labels)} {histogram.count}")
        return "\n".join(lines) + "\n"

    def snapshot(self) -> dict[str, Any]:
        return {
            "uptime_seconds": round(time.time() - self.started_at, 1),
            "counters": {f"{name}|{dict(labels)}": v for (name, labels), v in self._counters.items()},
            "gauges": {f"{name}|{dict(labels)}": v for (name, labels), v in self._gauges.items()},
            "histograms": {
                f"{name}|{dict(labels)}": {
                    "count": h.count,
                    "sum": round(h.sum_value, 4),
                    "p50": _quantile(h),
                    "p95": _quantile(h, 0.95),
                }
                for (name, labels), h in self._histograms.items()
            },
        }


def _quantile(histogram: Histogram, q: float = 0.5) -> float:
    if histogram.count == 0:
        return 0.0
    target = histogram.count * q
    cumulative = 0
    for index, bound in enumerate(histogram.buckets):
        cumulative += histogram.counts[index]
        if cumulative >= target:
            return bound
    return math.inf


def _fmt(value: float) -> str:
    return str(int(value)) if value == int(value) else str(value)


def _metric(namespace: str, name: str) -> str:
    return f"{namespace}_{_LABEL_RE.sub('_', name)}"


def _labels(labels: tuple[tuple[str, str], ...], extra: dict[str, str] | None = None) -> str:
    merged = {**dict(labels), **(extra or {})}
    if not merged:
        return ""
    body = ",".join(f'{_LABEL_RE.sub("_", k)}="{_escape(str(v))}"' for k, v in sorted(merged.items()))
    return f"{{{body}}}"


class NullMetrics(Metrics):
    """Drop-in no-op for deployments with observability disabled."""

    def incr(self, name: str, labels: dict[str, str] | None = None, value: float = 1.0) -> None:
        pass

    def set_gauge(self, name: str, value: float, labels: dict[str, str] | None = None) -> None:
        pass

    def observe(self, name: str, labels: dict[str, str] | None, value: float) -> None:
        pass


__all__ = ["Metrics", "NullMetrics"]
