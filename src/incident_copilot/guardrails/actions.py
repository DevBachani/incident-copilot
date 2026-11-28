"""Map a free-text recommended action to a safe, allowlisted remediation.

The agent can only *read*; writes go through the executor and only after approval.
An action that doesn't clearly map to the allowlist falls back to `escalate` (no-op).
"""

from __future__ import annotations

from typing import Any

from ..config import get_settings

# Only these may ever be executed.
ACTION_ALLOWLIST = frozenset({"disable_fault", "rollback", "restart", "scale", "escalate"})


def resolve_action(report: dict[str, Any]) -> dict[str, Any]:
    text = (report.get("recommended_action") or "").lower()
    service = report.get("root_cause_service", "unknown")
    risk = report.get("action_risk", "medium")

    if "rollback" in text or "roll back" in text or "revert" in text or "redeploy" in text:
        kind = "rollback"
    elif "scale" in text or "replica" in text or "capacity" in text:
        kind = "scale"
    elif any(w in text for w in ("disable", "injector", "fault", "flag", "chaos")):
        kind = "disable_fault"
    elif "restart" in text:
        kind = "restart"
    else:
        kind = "escalate"

    assert kind in ACTION_ALLOWLIST
    return {"kind": kind, "service": service, "risk": risk}


def is_allowed_approver(user: str) -> bool:
    allowed = {a.strip() for a in get_settings().approvers.split(",") if a.strip()}
    return user in allowed
