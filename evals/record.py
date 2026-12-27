"""Record one fault: a healthy period, the fault, then a recovery period.

    uv run python evals/record.py payment-errors-01
    uv run python evals/record.py --all      # every fault that has no recording yet

- Only one recording job can run at a time (recording_lock). faults/inject.py respects it too.
- Every recording starts with new shop pods (all faults off, they live in memory), an empty
  Prometheus and an empty Jaeger, so nothing from an earlier fault can leak in.
- The fault state of ALL services is read every few seconds. If anything other than the
  intended fault is active at the start, during or at the end of the fault period, or a state
  could not be read, the recording is rejected and not saved as a fixture.
- Alerts are whatever Prometheus really fired. If none fired, the list is empty.
"""

from __future__ import annotations

import argparse
import ctypes
import gzip
import json
import subprocess
import sys
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from faults.inject import (  # noqa: E402
    ADMIN_TOKEN,
    NAMESPACE,
    OFF,
    SCENARIO_DIR,
    load_scenario,
    record_ground_truth,
)

from incident_copilot.agent.tools_registry import run_tool  # noqa: E402
from incident_copilot.config import get_settings  # noqa: E402
from incident_copilot.mcp_server.backends.jaeger import fetch_spans, frozen_traces  # noqa: E402
from incident_copilot.mcp_server.backends.prometheus import frozen_prometheus  # noqa: E402
from incident_copilot.replay.lock import recording_lock  # noqa: E402
from incident_copilot.replay.store import FIXTURES_DIR, SERVICES, pack_spans  # noqa: E402

REJECTED_DIR = Path("evals/results/rejected")
PROM = get_settings().prometheus_url
POLL_S = 5.0
MAX_GAP_S = 30.0  # a longer gap between checks means "throughout" was not confirmed

Sample = dict[str, Any]  # {"t": unix, "phase": str, "active": {"svc.fault": value} | None}


def say(msg: str) -> None:
    print(f"{datetime.now(UTC):%H:%M:%S} {msg}", flush=True)


def kubectl(*args: str) -> str:
    done = subprocess.run(["kubectl", *args], capture_output=True, text=True, timeout=240)
    if done.returncode:
        raise RuntimeError(f"kubectl {' '.join(args)}: {done.stderr.strip()[:300]}")
    return done.stdout


@contextmanager
def stay_awake() -> Iterator[None]:
    """Ask Windows not to sleep or turn off the screen while this process records.

    It ends with the process and changes no settings. It cannot stop sleep caused by closing
    the lid or an empty battery; the gap check rejects such a recording.
    """
    if sys.platform != "win32":
        yield
        return
    continuous, system, display = 0x80000000, 0x1, 0x2
    kernel = ctypes.windll.kernel32
    if not kernel.SetThreadExecutionState(continuous | system | display):
        say("WARNING: could not block sleep")
    try:
        yield
    finally:
        kernel.SetThreadExecutionState(continuous)


# --- the check ---


def check_samples(
    samples: list[Sample], intended: dict[str, Any], phases: dict[str, list[float]]
) -> dict[str, Any]:
    """Was exactly the intended fault active in the fault period, and nothing outside it?"""
    wanted = {"healthy": {}, "fault": intended, "recovery": {}}
    problems: list[str] = []
    summary: dict[str, Any] = {}
    for phase, expected in wanted.items():
        mine = [s for s in samples if s["phase"] == phase]
        good = [s for s in mine if s["active"] == expected]
        for s in mine:
            if s["active"] is None:
                problems.append(f"{phase}: fault state could not be read at {s['t']:.0f}")
            elif s["active"] != expected:
                problems.append(f"{phase}: active={s['active']}, expected={expected}")
        if not mine:
            problems.append(f"{phase}: no checks")
            continue
        # Include the edges of the period: a laptop that sleeps after the last check of a
        # period would otherwise go unnoticed.
        times = [phases[phase][0], *(s["t"] for s in mine), phases[phase][1]]
        gap = max(b - a for a, b in zip(times, times[1:], strict=False))
        if gap > MAX_GAP_S:
            problems.append(f"{phase}: {gap:.0f}s without a check")
        summary[phase] = {
            "checks": len(mine),
            "as_expected": len(good),
            "longest_gap_s": round(gap, 1),
            "active_at_start": mine[0]["active"],
            "active_at_end": mine[-1]["active"],
        }
    return {
        "accepted": not problems,
        "intended_fault": intended,
        "phases": summary,
        "problems": list(dict.fromkeys(problems))[:20],
    }


# --- talking to the cluster ---


class ShopControl:
    """One port-forward per service to its fault switch, reopened if it drops."""

    def __init__(self) -> None:
        self._forwards: dict[str, tuple[subprocess.Popen[str], str]] = {}

    def _open(self, service: str) -> str:
        proc = subprocess.Popen(
            ["kubectl", "port-forward", f"svc/{service}", "-n", NAMESPACE, ":8000"],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
        )
        assert proc.stdout is not None
        line = proc.stdout.readline()  # "Forwarding from 127.0.0.1:54321 -> 8000"
        if "127.0.0.1:" not in line:
            proc.kill()
            raise RuntimeError(f"port-forward to {service} failed")
        url = "http://127.0.0.1:" + line.split("127.0.0.1:")[1].split(" ")[0]
        self._forwards[service] = (proc, url)
        return url

    def _drop(self, service: str) -> None:
        if service in self._forwards:
            self._forwards.pop(service)[0].kill()

    def call(self, service: str, update: dict[str, Any] | None = None) -> dict[str, Any]:
        for attempt in range(3):
            try:
                url = self._forwards[service][1] if service in self._forwards else None
                url = f"{url or self._open(service)}/admin/faults"
                headers = {"x-admin-token": ADMIN_TOKEN}
                if update is None:
                    resp = httpx.get(url, headers=headers, timeout=4)
                else:
                    resp = httpx.post(url, headers=headers, json=update, timeout=4)
                resp.raise_for_status()
                state: dict[str, Any] = resp.json()
                return state
            except (httpx.HTTPError, RuntimeError):
                self._drop(service)
                if attempt == 2:
                    raise
        raise AssertionError("unreachable")

    def active(self) -> dict[str, Any] | None:
        """Every fault that is on, in every service. None if any service did not answer."""
        found: dict[str, Any] = {}
        try:  # all services at once, so one slow answer does not delay the whole check
            with ThreadPoolExecutor(len(SERVICES)) as pool:
                states = list(pool.map(self.call, SERVICES))
        except (httpx.HTTPError, RuntimeError):
            return None
        for service, state in zip(SERVICES, states, strict=True):
            found |= {f"{service}.{k}": v for k, v in state.items() if v != OFF[k]}
        return found

    def close(self) -> None:
        for service in list(self._forwards):
            self._drop(service)


def reset_cluster() -> None:
    """New shop pods, an empty Prometheus and Jaeger, and no old events."""
    kubectl("rollout", "restart", "deploy/jaeger", "-n", "observability")
    kubectl("rollout", "status", "deploy/jaeger", "-n", "observability", "--timeout=180s")
    kubectl("rollout", "restart", "deploy", "-n", NAMESPACE)
    kubectl("rollout", "restart", "deploy/prometheus", "-n", "observability")
    for name in (*SERVICES, "loadgen"):
        kubectl("rollout", "status", f"deploy/{name}", "-n", NAMESPACE, "--timeout=180s")
    kubectl("rollout", "status", "deploy/prometheus", "-n", "observability", "--timeout=180s")
    deadline = time.time() + 120
    while time.time() < deadline:
        try:
            targets = httpx.get(f"{PROM}/api/v1/targets?state=active", timeout=5).json()
            up = {
                t["labels"].get("service")
                for t in targets["data"]["activeTargets"]
                if t["health"] == "up"
            }
            if up >= set(SERVICES):
                break
        except (httpx.HTTPError, ValueError):
            pass
        time.sleep(2)
    else:
        raise RuntimeError("Prometheus does not see all five services")
    kubectl("delete", "events", "--all", "-n", NAMESPACE)


def fired_alerts(start: float, end: float) -> list[dict[str, Any]]:
    """Every alert that reached 'firing', from Prometheus' own ALERTS series, oldest first."""
    data = httpx.get(
        f"{PROM}/api/v1/query",
        params={"query": f'ALERTS{{alertstate="firing"}}[{int(end - start) + 60}s]', "time": end},
        timeout=30,
    ).json()["data"]["result"]
    rules = {
        r["name"]: r
        for g in httpx.get(f"{PROM}/api/v1/rules", timeout=10).json()["data"]["groups"]
        for r in g["rules"]
    }
    alerts = []
    for item in data:
        labels = item["metric"]
        name, service = labels["alertname"], labels.get("service", "")
        summary = rules[name]["annotations"]["summary"]
        first, last = float(item["values"][0][0]), float(item["values"][-1][0])
        alerts.append(
            {
                "alertname": name,
                "service": service,
                "symptom": summary.replace("{{ $labels.service }}", service),
                "severity": labels.get("severity", ""),
                "fired_at": datetime.fromtimestamp(first, UTC).isoformat(timespec="seconds"),
                "fired_at_unix": first,
                "last_firing_at_unix": last,
            }
        )
    return sorted(alerts, key=lambda a: (a["fired_at_unix"], a["service"]))


def capture(at: float) -> dict[str, Any]:
    """Logs and events now, plus live metric answers at `at` to prove the replay is faithful."""
    logs = {
        svc: {
            "current": run_tool("pod_logs", {"service": svc, "tail_lines": 100}),
            "previous": run_tool("pod_logs", {"service": svc, "tail_lines": 100, "previous": True}),
        }
        for svc in SERVICES
    }
    events = run_tool("k8s_events", {"limit": 100})
    with frozen_prometheus(PROM, at):
        live = {"detect_anomalies": run_tool("detect_anomalies", {})}
        live |= {s: run_tool("service_health", {"service": s}) for s in SERVICES}
    broken = [k for k, v in {"events": events, **live}.items() if "error" in v]
    broken += [s for s in SERVICES if "error" in logs[s]["current"]]
    if broken:
        raise RuntimeError(f"capture failed for {broken}")
    return {"logs": logs, "events": events, "live_answers": live}


def capture_traces(start: float, end: float, at: float) -> tuple[bytes, dict[str, Any]]:
    """Every user request from Jaeger, plus live answers at `at` to prove the replay is faithful.

    All user traffic enters through the frontend, so its traces contain every service.
    """
    spans = fetch_spans("frontend", start, end)
    first = min((s.start_us for s in spans), default=0) / 1e6
    seen = {s.service for s in spans}
    if not seen >= set(SERVICES) or first > start + MAX_GAP_S:
        raise RuntimeError(f"traces are incomplete: services={sorted(seen)}, first at {first:.0f}")
    with frozen_traces(at):
        live = {f"traces:{s}": run_tool("search_traces", {"service": s}) for s in SERVICES}
    if broken := [k for k, v in live.items() if "error" in v]:
        raise RuntimeError(f"trace capture failed for {broken}: {live[broken[0]]['error']}")
    return pack_spans(spans), live


# --- one recording ---


def record(scenario_id: str, healthy_s: float, fault_s: float, recovery_s: float) -> bool:
    sc = load_scenario(scenario_id)
    inj = sc["inject"]
    intended = {f"{inj['service']}.{inj['fault']}": inj["value"]}
    samples: list[Sample] = []
    phases: dict[str, list[float]] = {}
    control = ShopControl()

    def watch(phase: str, seconds: float) -> None:
        start = time.time()
        phases.setdefault(phase, [start, start])
        while True:
            samples.append({"t": round(time.time(), 1), "phase": phase, "active": control.active()})
            phases[phase][1] = time.time()
            if samples[-1]["active"] != (intended if phase == "fault" else {}):
                raise RejectedError
            if time.time() - start >= seconds:
                return
            time.sleep(POLL_S)

    captured: dict[str, Any] = {}
    at = 0.0
    traces = b""
    error = ""
    try:
        say(f"{scenario_id}: resetting shop and Prometheus")
        reset_cluster()
        say(f"{scenario_id}: healthy period")
        watch("healthy", healthy_s)
        control.call(inj["service"], {inj["fault"]: inj["value"]})
        record_ground_truth(sc, "inject")
        say(f"{scenario_id}: fault on {intended}")
        watch("fault", fault_s)
        at = round(time.time(), 3)
        captured = capture(at)
        watch("fault", 0)  # still the only active fault after the capture
        control.call(inj["service"], {inj["fault"]: OFF[inj["fault"]]})
        record_ground_truth(sc, "clear")
        say(f"{scenario_id}: fault off, recovery period")
        watch("recovery", recovery_s)
        time.sleep(10)  # services send their spans in batches
        start, end = phases["healthy"][0], phases["recovery"][1]
        traces, live = capture_traces(start, end, at)
        captured["live_answers"] |= live
    except RejectedError:
        pass
    except Exception as exc:  # noqa: BLE001 - any failure rejects the recording, then cleans up
        error = f"{type(exc).__name__}: {exc}"
    finally:
        try:
            control.call(inj["service"], {inj["fault"]: OFF[inj["fault"]]})
        except (httpx.HTTPError, RuntimeError):
            say(f"WARNING: could not confirm {intended} is off")
        control.close()

    check = check_samples(samples, intended, phases)
    if error:
        check["accepted"] = False
        check["problems"].insert(0, error)
    result: dict[str, Any] = {
        "scenario_id": scenario_id,
        "investigated_at": at,
        "phases": phases,
        "check": check,
        "samples": samples,
    }
    if check["accepted"]:
        start, end = phases["healthy"][0], phases["recovery"][1]
        result["alerts"] = fired_alerts(start, end)
        early = [a for a in result["alerts"] if a["fired_at_unix"] < phases["fault"][0]]
        if early:
            check["accepted"] = False
            check["problems"].append(f"alert fired in the healthy period: {early}")
        result |= captured
        series = httpx.get(
            f"{PROM}/api/v1/query",
            params={"query": f'{{__name__=~".+"}}[{int(end - start) + 120}s]', "time": end},
            timeout=60,
        ).json()["data"]["result"]

    folder = (FIXTURES_DIR if check["accepted"] else REJECTED_DIR) / scenario_id
    folder.mkdir(parents=True, exist_ok=True)
    if check["accepted"]:
        packed = gzip.compress(json.dumps(series, separators=(",", ":")).encode(), mtime=0)
        (folder / "metrics.json.gz").write_bytes(packed)
        (folder / "traces.json.gz").write_bytes(traces)
    (folder / "recording.json").write_text(
        json.dumps(result, indent=1) + "\n", encoding="utf-8", newline="\n"
    )
    verdict = "ACCEPTED" if check["accepted"] else f"REJECTED {check['problems'][:3]}"
    fired = [(a["alertname"], a["service"], a["fired_at"]) for a in result.get("alerts", [])]
    say(f"{scenario_id}: {verdict}; alerts fired: {fired}")
    return bool(check["accepted"])


class RejectedError(RuntimeError):
    pass


def main() -> None:
    parser = argparse.ArgumentParser(description="Record faults for replay evaluation")
    parser.add_argument("scenarios", nargs="*")
    parser.add_argument("--all", action="store_true")
    parser.add_argument("--healthy", type=float, default=480)
    parser.add_argument("--fault", type=float, default=300)
    parser.add_argument("--recovery", type=float, default=240)
    args = parser.parse_args()
    ids = sorted(p.stem for p in SCENARIO_DIR.glob("*.yaml")) if args.all else args.scenarios
    if not ids:
        parser.error("name a scenario, or use --all")

    if args.all:  # resume: keep recordings that are already accepted
        ids = [i for i in ids if not (FIXTURES_DIR / i / "recording.json").exists()]
    failed: list[str] = []
    with recording_lock(), stay_awake():
        for scenario_id in ids:
            # One retry, from a full reset. Rejected attempts are reported, never saved.
            if not any(
                record(scenario_id, args.healthy, args.fault, args.recovery) for _ in range(2)
            ):
                failed.append(scenario_id)
    say(
        f"DONE: {len(ids) - len(failed)}/{len(ids)} accepted"
        + (f"; failed: {failed}" * bool(failed))
    )
    if failed:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
