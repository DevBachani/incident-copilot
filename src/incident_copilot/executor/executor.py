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
        return _kubectl(["rollout", "undo", f"deploy/{service}"])
    if kind == "scale":
        return _kubectl(["scale", f"deploy/{service}", "--replicas=2"])
    return False, f"unknown action: {kind}"


def verify_recovery(service: str, wait_s: int = 45) -> tuple[bool, str]:
    """After an action, wait, then confirm the service's error rate has dropped."""
    time.sleep(wait_s)  # worker-side wait for the rollout + metrics to settle
    health = service_health(service)
    recovered = health.status == "healthy" and health.error_rate < 0.05
    return recovered, f"{service}: status={health.status}, error_rate={health.error_rate:.2%}"
