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
from ..mcp_server.tools import service_health

_NS = get_settings().shop_namespace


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


def verify_recovery(service: str, wait_s: int = 70) -> tuple[bool, str]:
    """After an action, wait for the rollout + metrics to settle, then check a
    recent (1m) window so pre-fix errors have aged out."""
    time.sleep(wait_s)  # worker-side wait
    health = service_health(service, window="1m")
    recovered = health.error_rate < 0.05
    return recovered, f"{service}: status={health.status}, error_rate={health.error_rate:.2%}"
