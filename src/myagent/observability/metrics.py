"""Lightweight in-process metrics: counters, gauges, histograms, /metrics text.

Label cardinality is the caller's responsibility (keep label sets bounded).
The text exposition is Prometheus-parseable so scraping needs no extra deps;
the OTel bridge exports spans only (see ``observability/tracing.py``).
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

    # ─────────────────── 一等指标（面试缺口 #19） ───────────────────
    # 从事件级数据聚合出可直接告警的运营指标：工具调用失败率、RAG 引用命中率。
    # 计数走既有 incr（tool_calls_total / kb_citations_total），本模块提供
    # 比率聚合——避免消费方各自算口径。
    @staticmethod
    def _match(counters: dict[tuple[str, tuple], float], name: str, labels: dict[str, str] | None) -> float:
        """按部分标签求和：labels 为空时聚合该指标全部标签组合。"""
        total = 0.0
        wanted = labels or {}
        for (counter_name, counter_labels), value in counters.items():
            if counter_name != name:
                continue
            items = dict(counter_labels)
            if all(items.get(k) == v for k, v in wanted.items()):
                total += value
        return total

    def rate(
        self,
        numerator: str,
        denominator: str,
        labels: dict[str, str] | None = None,
        *,
        numerator_extra: dict[str, str] | None = None,
    ) -> float:
        """分子/分母计数器比率（0~1）；分母为 0 时返回 0（不告警空转）。

        labels 为空时聚合该指标全部标签组合；numerator_extra 只在分子上附加
        约束（如失败率：分母 = 全部调用，分子 = status=error 的调用）。
        """
        wanted = dict(labels or {})
        num = self._match(self._counters, numerator, {**wanted, **(numerator_extra or {})})
        den = self._match(self._counters, denominator, wanted)
        if den <= 0:
            return 0.0
        return num / den

    def tool_failure_rate(self, labels: dict[str, str] | None = None) -> float:
        """工具调用失败率 = error 计数 / 全部计数。

        labels 为空时聚合全部工具；带 tool 标签时单工具口径。
        """
        return self.rate(
            "tool_calls_total",
            "tool_calls_total",
            labels,
            numerator_extra={"status": "error"},
        )

    def citation_hit_rate(self, labels: dict[str, str] | None = None) -> float:
        """RAG 引用命中率 = cited 引用数 / 引用总数（正文 [n] 命中证据台账的比例）。

        检索类工具结果 metadata.citations 由 EvidencePool 登记，cited=True 表示
        正文实际引用——命中率低意味着答案脱离检索上下文（幻觉面）。
        """
        return self.rate(
            "kb_citations_total",
            "kb_citations_total",
            labels,
            numerator_extra={"cited": "true"},
        )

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
        # 一等比率指标（面试缺口 #19）：从计数器聚合出可直接告警的比率——此前
        # tool_failure_rate/citation_hit_rate 只有 Python 方法、render 不导出，
        # Prometheus 抓不到、告警规则永远不触发。分母为 0 时 rate 返回 0（空转不告警）。
        lines.append(f"{_metric(self.namespace, 'tool_failure_rate')} {self.tool_failure_rate()}")
        lines.append(f"{_metric(self.namespace, 'citation_hit_rate')} {self.citation_hit_rate()}")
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
            "rates": {
                "tool_failure_rate": self.tool_failure_rate(),
                "citation_hit_rate": self.citation_hit_rate(),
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
