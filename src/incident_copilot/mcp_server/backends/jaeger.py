"""Read-only Jaeger client. Live queries and recordings use the same small span format.

Only GET /api/traces is ever called. Health probes, metric scrapes and test controls are dropped.
"""

from __future__ import annotations

import re
import time
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, NamedTuple

import httpx

from ...config import get_settings

_NOT_USER_TRAFFIC = re.compile(r"/(healthz|metrics|admin)")
_CHUNK_S = 60.0  # one query per minute of traces keeps every answer small enough for Jaeger
_LIMIT = 1500


class Span(NamedTuple):
    trace: str
    span: str
    parent: str
    service: str
    operation: str
    kind: str  # "server" (handled a request) or "client" (called another service)
    start_us: int
    duration_us: int
    status: int  # HTTP status, 0 if there was no response
    error: bool

    @property
    def end_us(self) -> int:
        return self.start_us + self.duration_us


# (fixed "now", recorded spans) while replaying. Spans None = live Jaeger at a fixed time.
_frozen: ContextVar[tuple[float, list[Span] | None] | None] = ContextVar(
    "frozen_traces", default=None
)


@contextmanager
def frozen_traces(now: float, spans: list[Span] | None = None) -> Iterator[None]:
    """Make every trace search in this context see only what had finished at `now`."""
    token = _frozen.set((now, spans))
    try:
        yield
    finally:
        _frozen.reset(token)


def parse_traces(data: list[dict[str, Any]]) -> list[Span]:
    spans = []
    for trace in data:
        for raw in trace["spans"]:
            tags = {t["key"]: t["value"] for t in raw.get("tags", [])}
            kind = str(tags.get("span.kind", ""))
            if kind not in ("server", "client"):
                continue
            status = int(tags.get("http.status_code") or tags.get("http.response.status_code") or 0)
            parents = [r["spanID"] for r in raw.get("references", []) if r["refType"] == "CHILD_OF"]
            spans.append(
                Span(
                    trace=raw["traceID"],
                    span=raw["spanID"],
                    parent=parents[0] if parents else "",
                    service=trace["processes"][raw["processID"]]["serviceName"],
                    operation=raw["operationName"],
                    kind=kind,
                    start_us=int(raw["startTime"]),
                    duration_us=int(raw["duration"]),
                    status=status,
                    error=tags.get("error") in (True, "true") or status >= 500,
                )
            )
    dropped = {s.trace for s in spans if _NOT_USER_TRAFFIC.search(s.operation)}
    return [s for s in spans if s.trace not in dropped]


def fetch_spans(service: str, start: float, end: float) -> list[Span]:
    """All spans of every trace that touched `service` between two unix times, from live Jaeger."""
    found: dict[tuple[str, str], Span] = {}
    while start < end:
        stop = min(start + _CHUNK_S, end)
        params: dict[str, str | int] = {
            "service": service,
            "start": int(start * 1e6),
            "end": int(stop * 1e6),
            "limit": _LIMIT,
        }
        url = f"{get_settings().jaeger_url.rstrip('/')}/api/traces"
        resp = httpx.get(url, params=params, timeout=60)
        resp.raise_for_status()
        found |= {(s.trace, s.span): s for s in parse_traces(resp.json()["data"])}
        start = stop
    return list(found.values())


def recent_traces(service: str, lookback_s: float) -> list[list[Span]]:
    """Finished traces in the window that contain a request handled by `service`."""
    frozen = _frozen.get()
    now = frozen[0] if frozen else time.time()
    since = now - lookback_s
    recorded = frozen[1] if frozen else None
    spans = fetch_spans(service, since, now) if recorded is None else recorded
    traces: dict[str, list[Span]] = {}
    for span in spans:
        traces.setdefault(span.trace, []).append(span)
    return [
        t
        for t in traces.values()
        if min(s.start_us for s in t) >= since * 1e6
        and max(s.end_us for s in t) <= now * 1e6
        and any(s.service == service and s.kind == "server" for s in t)
    ]
