"""Replay one recorded incident, frozen at the moment the investigation started.

A recording (evals/fixtures/<scenario>/) holds:
- recording.json   the phases, the fault-state checks, every alert that fired, logs and events
- metrics.json.gz  every raw metric sample from the recording's own Prometheus
- traces.json.gz   every user request's spans from Jaeger (recordings from 2026-12-27 on)

Metric tools are not looked up in a list of saved answers. The raw samples are loaded into a
temporary Prometheus and the real tool code runs against it, so ANY query the agent writes
gets the answer it would have got live. Samples from after the investigation started are
not loaded, so the agent cannot see the future.
"""

from __future__ import annotations

import gzip
import json
import subprocess
import tempfile
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import httpx

from ..agent.tools_registry import run_tool
from ..mcp_server.backends.jaeger import Span, frozen_traces
from ..mcp_server.backends.prometheus import frozen_prometheus

FIXTURES_DIR = Path("evals/fixtures")
SERVICES = ["frontend", "catalog", "cart", "checkout", "payment"]
_IMAGE = "prom/prometheus:v3.1.0"  # same version as the cluster
_METRIC_TOOLS = {"detect_anomalies", "service_health", "query_metrics"}

ToolFn = Callable[[str, str | dict[str, Any]], dict[str, Any]]


def recorded_ids(fixtures_dir: Path = FIXTURES_DIR) -> list[str]:
    return sorted(p.parent.name for p in fixtures_dir.glob("*/recording.json"))


def to_openmetrics(series: list[dict[str, Any]], until: float) -> str:
    """Raw Prometheus samples -> OpenMetrics text, dropping anything after `until`."""
    lines: list[str] = []
    for item in sorted(series, key=lambda s: s["metric"]["__name__"]):
        labels = ",".join(
            f"{k}={json.dumps(v, ensure_ascii=False)}"
            for k, v in sorted(item["metric"].items())
            if k != "__name__"
        )
        name = item["metric"]["__name__"]
        lines += [f"{name}{{{labels}}} {v} {ts:.3f}" for ts, v in item["values"] if ts <= until]
    return "\n".join([*lines, "# EOF\n"])


def pack_spans(spans: list[Span]) -> bytes:
    """Compact, repeatable file: ids become small numbers, times are relative to the first span."""
    spans = sorted(spans, key=lambda s: (s.start_us, s.trace, s.span))
    base = spans[0].start_us if spans else 0
    ids: dict[str, int] = {"": 0}
    rows = [
        [
            *(ids.setdefault(i, len(ids)) for i in (s.trace, s.span, s.parent)),
            *(s.service, s.operation, s.kind, s.start_us - base, s.duration_us, s.status, s.error),
        ]
        for s in spans
    ]
    text = json.dumps({"fields": Span._fields, "base_us": base, "spans": rows})
    return gzip.compress(text.encode(), mtime=0)


def unpack_spans(packed: bytes) -> list[Span]:
    data = json.loads(gzip.decompress(packed))
    return [
        Span(str(t), str(s), str(p or ""), svc, op, kind, data["base_us"] + start, dur, status, err)
        for t, s, p, svc, op, kind, start, dur, status, err in data["spans"]
    ]


class FixtureStore:
    def __init__(self, scenario_id: str, fixtures_dir: Path = FIXTURES_DIR) -> None:
        self.scenario_id = scenario_id
        self.dir = fixtures_dir / scenario_id
        self.data: dict[str, Any] = {}
        self.calls = 0
        self.misses = 0
        self._url = ""
        self._spans: list[Span] | None = None

    def exists(self) -> bool:
        return (self.dir / "recording.json").exists()

    def load(self) -> None:
        self.data = json.loads((self.dir / "recording.json").read_text(encoding="utf-8"))
        traces = self.dir / "traces.json.gz"
        self._spans = unpack_spans(traces.read_bytes()) if traces.exists() else None

    @property
    def investigated_at(self) -> float:
        at: float = self.data["investigated_at"]
        return at

    def alerts(self) -> list[dict[str, Any]]:
        """Every alert that had really fired when the investigation started, oldest first."""
        fired = [a for a in self.data["alerts"] if a["fired_at_unix"] <= self.investigated_at]
        keys = ("alertname", "service", "symptom", "severity", "fired_at")
        return [{k: a[k] for k in keys} for a in fired]

    def alert_input(self) -> dict[str, Any]:
        """What the agent is given. An empty list stays empty: no made-up alerts."""
        alerts = self.alerts()
        if alerts:
            return {"alerts": alerts}
        return {"alerts": [], "note": "No Prometheus alert has fired."}

    @contextmanager
    def serving(self) -> Iterator[ToolFn]:
        """Start the temporary Prometheus and yield the replay tool function."""
        raw = gzip.decompress((self.dir / "metrics.json.gz").read_bytes())
        text = to_openmetrics(json.loads(raw), until=self.investigated_at)
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "metrics.om").write_text(text, encoding="utf-8", newline="\n")
            Path(tmp, "empty.yml").write_text("scrape_configs: []\n", encoding="utf-8")
            script = (
                "promtool tsdb create-blocks-from openmetrics /in/metrics.om /prometheus "
                "&& exec prometheus --config.file=/in/empty.yml --storage.tsdb.path=/prometheus "
                "--storage.tsdb.retention.time=100y"
            )
            container = subprocess.run(
                ["docker", "run", "-d", "--rm", "--memory=300m", "-p", "127.0.0.1::9090"]
                + ["-v", f"{tmp}:/in:ro", "--entrypoint", "sh", _IMAGE, "-c", script],
                capture_output=True,
                text=True,
                check=True,
            ).stdout.strip()
            try:
                self._url = _wait_ready(container)
                yield self.replay
            finally:
                self._url = ""
                subprocess.run(["docker", "rm", "-f", "-v", container], capture_output=True)

    def replay(self, name: str, arguments: str | dict[str, Any]) -> dict[str, Any]:
        self.calls += 1
        try:
            args = json.loads(arguments) if isinstance(arguments, str) else dict(arguments)
        except ValueError:
            args = None
        if not isinstance(args, dict):
            return {"error": "arguments must be a JSON object"}
        if name in _METRIC_TOOLS:
            if not self._url:
                raise RuntimeError("metric replay needs `with store.serving()`")
            with frozen_prometheus(self._url, self.investigated_at):
                return run_tool(name, args)
        if name == "search_traces" and self._spans is not None:
            with frozen_traces(self.investigated_at, self._spans):
                return run_tool(name, args)
        if name == "pod_logs" and args.get("service") in SERVICES:
            return self._logs(**args)
        if name == "k8s_events":
            events, limit = self.data["events"], int(args.get("limit", 20))
            return {**events, "events": events["events"][:limit]}
        self.misses += 1
        return {"no_recorded_data": True, "tool": name}

    def _logs(
        self, service: str, previous: bool = False, tail_lines: int = 40, **_: Any
    ) -> dict[str, Any]:
        log = self.data["logs"][service]["previous" if previous else "current"]
        tail = min(int(tail_lines), 100)
        lines = log["lines"][-tail:] if tail > 0 else []
        return {**log, "lines": lines, "truncated": len(lines) >= tail}

    @property
    def miss_rate(self) -> float:
        return self.misses / self.calls if self.calls else 0.0


def _wait_ready(container: str, timeout_s: float = 60.0) -> str:
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        out = subprocess.run(
            ["docker", "port", container, "9090/tcp"], capture_output=True, text=True
        ).stdout.strip()
        if out:
            url = f"http://{out.splitlines()[0]}"
            try:
                if httpx.get(f"{url}/-/ready", timeout=2).status_code == 200:
                    return url
            except httpx.HTTPError:
                pass
        time.sleep(0.5)
    logs = subprocess.run(["docker", "logs", container], capture_output=True, text=True)
    raise RuntimeError(f"replay Prometheus did not start: {(logs.stdout + logs.stderr)[-500:]}")
