"""Perform an approved remediation on the cluster and verify recovery.

Separate from the agent (which is read-only): writes happen here, only with a valid
approval, through a narrow set of kubectl verbs. A rollout restart also clears a
service's in-memory injected fault, so it doubles as the demo remediation.
"""

from __future__ import annotations

import subprocess
import time
from typing import Any

from ..config import get_settings
from ..mcp_server.tools import recent_traffic

_NS = get_settings().shop_namespace

ERROR_RATE, LATENCY, EMPTY_HOME = "error_rate", "latency", "empty_home_pages"
# A repair counts as verified only below these limits, with at least this much real traffic.
MAX_ERROR_RATE = 0.05
MAX_P95_LATENCY_S = 1.0  # same limit as the HighLatencyP95 alert
MAX_EMPTY_HOME = 0.05
MIN_REQUESTS = 20
_VERIFY_WINDOW = "1m"


def _kubectl(args: list[str]) -> tuple[bool, str]:
    try:
        proc = subprocess.run(
            ["kubectl", *args, "-n", _NS], capture_output=True, text=True, timeout=60
        )
    except Exception as exc:  # noqa: BLE001 - surface any failure as a result
        return False, f"{type(exc).__name__}: {exc}"[:200]
    ok = proc.returncode == 0
    return ok, (proc.stdout or proc.stderr).strip()[:300]


def execute(action: dict[str, Any]) -> tuple[bool, str]:
    kind, service = action["kind"], action["service"]
    if kind == "escalate":
        return True, "escalated to on-call; no automated action taken"
    if kind in ("disable_fault", "restart"):
        return _kubectl(["rollout", "restart", f"deploy/{service}"])
    if kind == "rollback":
        ok, msg = _kubectl(["rollout", "undo", f"deploy/{service}"])
        if not ok and "history" in msg.lower():
            # Nothing to roll back to — a restart is the next-best remediation.
            ok, restart_msg = _kubectl(["rollout", "restart", f"deploy/{service}"])
            return ok, f"rollback unavailable ({msg}); restarted instead: {restart_msg}"
        return ok, msg
    if kind == "scale":
        return _kubectl(["scale", f"deploy/{service}", "--replicas=2"])
    return False, f"unknown action: {kind}"


def signals_for_alert(*alert_texts: str | None) -> tuple[str, ...]:
    """Which signal(s) triggered the alert, from its name/symptom. Unclear -> check both."""
    text = " ".join(t or "" for t in alert_texts).lower()
    signals = []
    if "homepageempty" in text or "no products" in text:
        signals.append(EMPTY_HOME)
    if "error" in text:
        signals.append(ERROR_RATE)
    if "latency" in text or "slow" in text:
        signals.append(LATENCY)
    return tuple(signals) or (ERROR_RATE, LATENCY)


def _check(service: str, signal: str) -> tuple[bool, str]:
    """One service, one signal. True only when there is enough data AND it is within limits."""
    if signal == EMPTY_HOME and service != "frontend":
        signal = ERROR_RATE  # only the frontend serves home pages; the repaired service must be up
    try:
        traffic = recent_traffic(service, window=_VERIFY_WINDOW)
    except Exception as exc:  # noqa: BLE001 - an unreadable metric is missing data
        return (
            False,
            f"{service} {signal}: metrics unavailable, not verified ({type(exc).__name__})",
        )
    if traffic.requests is None:
        return False, f"{service} {signal}: not verified, no request data"
    if traffic.requests < MIN_REQUESTS:
        return False, (
            f"{service} {signal}: not verified, only {traffic.requests:.0f} requests "
            f"(need {MIN_REQUESTS})"
        )
    value, limit = {
        ERROR_RATE: (traffic.error_rate, MAX_ERROR_RATE),
        LATENCY: (traffic.p95_latency_s, MAX_P95_LATENCY_S),
        EMPTY_HOME: (traffic.empty_home_share, MAX_EMPTY_HOME),
    }[signal]
    if value is None:
        return False, f"{service} {signal}: not verified, no data"
    ok = value < limit
    verdict = "ok" if ok else "still failing"
    return ok, f"{service} {signal}: {verdict}, {value:.3f} (limit {limit})"


def verify_recovery(
    alerted_service: str, repaired_service: str, signals: tuple[str, ...], wait_s: int = 70
) -> tuple[bool, str]:
    """Recheck the alert's own signal on the service that alerted AND the one we repaired.

    Waits so that requests from before the repair leave the 1-minute window. Anything
    that cannot be measured (no traffic, too few requests, no metrics) is "not verified".
    """
    time.sleep(wait_s)  # worker-side wait
    services = dict.fromkeys((alerted_service, repaired_service))
    results = [_check(service, signal) for service in services for signal in signals]
    return all(ok for ok, _ in results), "; ".join(detail for _, detail in results)
