"""The read-only investigation tools, as plain functions.

These are wrapped as MCP tools in server.py. Keeping them as functions makes them
unit-testable and callable directly during development.
"""

from __future__ import annotations

from typing import Literal, cast

from ..config import get_settings
from .anomaly.baseline import robust_zscore
from .backends import k8s
from .backends.jaeger import Span, recent_traces
from .backends.prometheus import PrometheusClient
from .schemas import (
    AnomalyItem,
    AnomalyReport,
    Health,
    K8sEvent,
    K8sEvents,
    MetricSummary,
    PodLog,
    RecentTraffic,
    ServiceHealth,
    TraceSearch,
)

_ERROR = 'shop_http_requests_total{{service="{s}",status=~"5.."}}'
_ALL = 'shop_http_requests_total{{service="{s}"}}'
_BUCKET = 'shop_http_request_duration_seconds_bucket{{service="{s}"}}'


def service_health(service: str, window: str = "5m") -> ServiceHealth:
    pc = PrometheusClient()
    rate = pc.scalar(f"sum(rate({_ALL.format(s=service)}[{window}]))") or 0.0
    err = pc.scalar(f"sum(rate({_ERROR.format(s=service)}[{window}]))") or 0.0
    error_rate = (err / rate) if rate > 0 else 0.0
    p95 = pc.scalar(
        f"histogram_quantile(0.95, sum by (le)(rate({_BUCKET.format(s=service)}[{window}])))"
    )

    if rate == 0.0:
        status: Health = "down"
        note = "no traffic observed in window"
    elif error_rate > 0.05 or (p95 is not None and p95 > 1.0):
        status = "degraded"
        note = (
            f"error_rate={error_rate:.0%}, p95={p95:.2f}s"
            if p95
            else f"error_rate={error_rate:.0%}"
        )
    else:
        status = "healthy"
        note = "within normal range"

    return ServiceHealth(
        service=service,
        request_rate=round(rate, 3),
        error_rate=round(error_rate, 4),
        p95_latency_s=round(p95, 3) if p95 is not None else None,
        status=status,
        note=note,
    )


def recent_traffic(service: str, window: str = "1m") -> RecentTraffic:
    """User requests only: health probes and metric scrapes must not pass for real traffic.

    None means "no data", which callers must not treat as healthy.
    """
    pc = PrometheusClient()
    user = f'service="{service}",path!~"/healthz|/metrics|/admin.*"'
    total = pc.scalar(f"sum(increase(shop_http_requests_total{{{user}}}[{window}]))")
    errors = pc.scalar(f'sum(increase(shop_http_requests_total{{{user},status=~"5.."}}[{window}]))')
    p95 = pc.scalar(
        "histogram_quantile(0.95, sum by (le)"
        f"(rate(shop_http_request_duration_seconds_bucket{{{user}}}[{window}])))"
    )
    # A service that never failed has no 5xx series, so "absent" is 0 only if there was traffic.
    error_rate = (errors or 0.0) / total if total else None
    pages = f'shop_home_pages_total{{service="{service}"}}'
    empty = f'shop_home_pages_total{{service="{service}",result="empty"}}'
    share = pc.scalar(f"sum(increase({empty}[{window}])) / sum(increase({pages}[{window}]))")
    return RecentTraffic(
        requests=total, error_rate=error_rate, p95_latency_s=p95, empty_home_share=share
    )


def query_metrics(promql: str, window_minutes: int = 15) -> MetricSummary:
    pc = PrometheusClient()
    series, truncated = pc.range_summaries(promql, minutes=window_minutes)
    return MetricSummary(
        query=promql, window_minutes=window_minutes, series=series, truncated=truncated
    )


_METRIC_EXPR = {
    "error_rate": "sum(rate({err}[2m])) / clamp_min(sum(rate({all}[2m])), 0.001)",
    "p95_latency_s": "histogram_quantile(0.95, sum by (le)(rate({bucket}[2m])))",
    "request_rate": "sum(rate({all}[2m]))",
}
# Absolute magnitude floors: ignore deviations in trivially small metrics
# (e.g. a 0.008s p95 blip) that are statistically large but operationally irrelevant.
_FLOORS = {"error_rate": 0.03, "p95_latency_s": 0.1, "request_rate": 0.5}


def detect_anomalies(window_minutes: int = 30, threshold: float = 3.0) -> AnomalyReport:
    """Rank services/metrics deviating from their own baseline (robust z-score + magnitude floor).

    Errors are treated as inherently suspicious above the floor. A longer window keeps
    pre-incident normal data in the baseline so sustained shifts still register.
    """
    pc = PrometheusClient()
    found: list[AnomalyItem] = []
    for service in pc.list_services():
        exprs = {
            "err": _ERROR.format(s=service),
            "all": _ALL.format(s=service),
            "bucket": _BUCKET.format(s=service),
        }
        for metric_name, template in _METRIC_EXPR.items():
            values = next(
                iter(pc.range_values(template.format(**exprs), minutes=window_minutes).values()),
                [],
            )
            if not values or values[-1] < _FLOORS[metric_name]:
                continue  # below the magnitude floor — not worth flagging
            score = robust_zscore(values)
            if metric_name == "error_rate":
                # Meaningful error rates are suspicious regardless of window shape.
                score = max(score, values[-1] / 0.05 * 3.0)
            if score >= threshold:
                found.append(
                    AnomalyItem(
                        service=service,
                        metric=metric_name,
                        score=round(score, 2),
                        detail=f"latest={values[-1]:.4g}",
                    )
                )
    found.sort(key=lambda a: a.score, reverse=True)
    return AnomalyReport(
        window_minutes=window_minutes,
        method="robust_zscore(median/MAD) + magnitude floor",
        anomalies=found,
    )


def pod_logs(service: str, previous: bool = False, tail_lines: int = 40) -> PodLog:
    """Recent stdout/stderr for a service's pod (set previous=True for a crashed container)."""
    ns = get_settings().shop_namespace
    tail_lines = min(tail_lines, 100)  # token cap
    # Requests to the shop's test controls would reveal the test, so they are never returned.
    # Read extra lines first, so that removing them still leaves a full tail.
    pod, raw = k8s.read_pod_logs(ns, service, previous=previous, tail_lines=tail_lines * 3)
    lines = [line for line in raw if "/admin/" not in line][-tail_lines:]
    truncated = len(lines) >= tail_lines
    return PodLog(service=service, pod=pod, previous=previous, lines=lines, truncated=truncated)


def search_traces(
    service: str,
    sort: Literal["slowest", "recent", "errors"] = "slowest",
    lookback_minutes: int = 5,
    limit: int = 3,
) -> TraceSearch:
    """Example requests that passed through a service, with the time spent in each service.

    `self` is a service's own time: its duration minus the time it waited for calls it made.
    """
    if sort not in ("slowest", "recent", "errors"):
        raise ValueError("sort must be slowest, recent or errors")
    found = recent_traces(service, lookback_minutes * 60)
    failed = [t for t in found if any(s.error for s in t)]

    def order(trace: list[Span]) -> tuple[int, int]:
        start = min(s.start_us for s in trace)
        return (start if sort == "recent" else max(s.duration_us for s in trace), start)

    chosen = sorted(failed if sort == "errors" else found, key=order, reverse=True)
    return TraceSearch(
        service=service,
        lookback_minutes=lookback_minutes,
        matched=len(found),
        failed=len(failed),
        traces=[_trace_lines(t) for t in chosen[: max(1, min(limit, 5))]],
    )


def _trace_lines(trace: list[Span]) -> list[str]:
    ids = {s.span for s in trace}
    children: dict[str, list[Span]] = {}
    for span in sorted(trace, key=lambda s: s.start_us):
        children.setdefault(span.parent if span.parent in ids else "", []).append(span)
    lines: list[str] = []

    def walk(span: Span, depth: int) -> None:
        calls = children.get(span.span, [])
        answered = span.kind == "client" and any(c.kind == "server" for c in calls)
        if not answered:  # a call that was answered is shown once, by the service that handled it
            waited, until = 0, span.start_us
            for c in calls:  # calls that overlap in time are not counted twice
                waited += max(0, min(c.end_us, span.end_us) - max(c.start_us, until))
                until = max(until, c.end_us)
            own = f" (self {(span.duration_us - waited) / 1000:.0f}ms)"
            lines.append(
                f"{'  ' * depth}{span.service} {'call ' * (span.kind == 'client')}{span.operation}"
                f" {span.duration_us / 1000:.0f}ms{own * (span.kind == 'server')}"
                f" {span.status or 'no response'}{' ERROR' * span.error}"
            )
        for c in calls:
            walk(c, depth + (not answered))

    for root in children.get("", []):
        walk(root, 0)
    return lines


def k8s_events(limit: int = 20) -> K8sEvents:
    """Recent Warning events (OOMKilled, BackOff, FailedScheduling, ...) in the shop namespace."""
    ns = get_settings().shop_namespace
    raw = k8s.list_warning_events(ns, limit=limit)
    events = [
        K8sEvent(
            type=str(e["type"]),
            reason=str(e["reason"]),
            object=str(e["object"]),
            message=str(e["message"]),
            count=cast(int, e["count"]),
            last_seen=cast("str | None", e["last_seen"]),
        )
        for e in raw
    ]
    return K8sEvents(namespace=ns, events=events, truncated=len(raw) >= limit)
