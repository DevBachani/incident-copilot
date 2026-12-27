"""The read-only trace tool, and its replay from a recording."""

from __future__ import annotations

from typing import Any

import httpx
import pytest

from incident_copilot.agent.tools_registry import run_tool
from incident_copilot.mcp_server.backends import jaeger
from incident_copilot.mcp_server.backends.jaeger import Span, frozen_traces, parse_traces
from incident_copilot.mcp_server.tools import search_traces
from incident_copilot.replay.store import pack_spans, unpack_spans

T0 = 1_000_000_000  # microseconds


def _buy(trace: str, at_ms: int, checkout_ms: int, status: int = 200) -> list[Span]:
    """frontend /buy -> checkout /checkout -> payment /pay (10 ms)."""
    start, total = T0 + at_ms * 1000, checkout_ms * 1000

    def span(n: int, svc: str, op: str, kind: str, off: int, dur: int, code: int) -> Span:
        parent = f"{trace}{n - 1}" if n else ""
        where = (start + off, dur, code, code >= 500)
        return Span(trace, f"{trace}{n}", parent, svc, op, kind, *where)

    return [
        span(0, "frontend", "POST /buy", "server", 0, total + 4000, 200),
        span(1, "frontend", "POST", "client", 1000, total + 2000, status),
        span(2, "checkout", "POST /checkout", "server", 2000, total, status),
        span(3, "checkout", "POST", "client", 3000, 12_000, 200),
        span(4, "payment", "POST /pay", "server", 4000, 10_000, 200),
    ]


SPANS = [*_buy("a", 0, 20), *_buy("b", 5000, 1520), *_buy("c", 9000, 30, status=500)]
NOW = T0 / 1e6 + 60


def test_the_slowest_request_shows_where_the_time_went() -> None:
    with frozen_traces(NOW, SPANS):
        found = search_traces("payment", limit=1)
    assert (found.matched, found.failed) == (3, 1)
    assert found.traces == [
        [
            "frontend POST /buy 1524ms (self 2ms) 200",
            "  checkout POST /checkout 1520ms (self 1508ms) 200",
            "    payment POST /pay 10ms (self 10ms) 200",
        ]
    ]


def test_errors_and_recent() -> None:
    with frozen_traces(NOW, SPANS):
        errors = search_traces("frontend", sort="errors").traces
        recent = search_traces("frontend", sort="recent", limit=1).traces
    assert len(errors) == 1
    assert errors[0][1].endswith("500 ERROR")
    assert recent == errors


def test_unfinished_and_old_requests_are_not_visible() -> None:
    at = T0 / 1e6
    with frozen_traces(at + 6, SPANS):  # b is still running, c has not started
        assert search_traces("frontend").matched == 1
    with frozen_traces(at + 304, SPANS):  # a is older than five minutes
        assert search_traces("frontend").matched == 2


def test_a_recording_gives_the_same_answer_as_live() -> None:
    again = unpack_spans(pack_spans(SPANS))
    for sort in ("slowest", "recent", "errors"):
        with frozen_traces(NOW, SPANS):
            live = run_tool("search_traces", {"service": "checkout", "sort": sort})
        with frozen_traces(NOW, again):
            assert run_tool("search_traces", {"service": "checkout", "sort": sort}) == live
    assert pack_spans(again) == pack_spans(SPANS)


def _raw(operation: str, kind: str, span: str, parent: str = "") -> dict[str, Any]:
    return {
        "traceID": operation,
        "spanID": span,
        "operationName": operation,
        "processID": "p1",
        "startTime": T0,
        "duration": 5,
        "references": [{"refType": "CHILD_OF", "spanID": parent}] if parent else [],
        "tags": [{"key": "span.kind", "value": kind}, {"key": "http.status_code", "value": 500}],
    }


def test_probes_and_test_controls_are_dropped() -> None:
    ops = ("GET /", "GET /healthz", "GET /metrics", "POST /admin/faults")
    processes = {"p1": {"serviceName": "frontend"}}
    data = [{"processes": processes, "spans": [_raw(op, "server", "s")]} for op in ops]
    spans = parse_traces(data)
    assert [s.operation for s in spans] == ["GET /"]
    assert spans[0].error


def test_the_live_client_only_reads(monkeypatch: pytest.MonkeyPatch) -> None:
    urls: list[str] = []

    def get(url: str, **kwargs: Any) -> httpx.Response:
        urls.append(url)
        return httpx.Response(200, json={"data": []}, request=httpx.Request("GET", url))

    monkeypatch.setattr(jaeger.httpx, "get", get)
    assert run_tool("search_traces", {"service": "cart"})["matched"] == 0
    assert urls
    assert all(u.endswith("/api/traces") for u in urls)
    assert "error" in run_tool("search_traces", {"service": "cart", "sort": "delete"})
