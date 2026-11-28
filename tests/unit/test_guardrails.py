"""Unit tests for action resolution + approver allowlist (no cluster needed)."""

from incident_copilot.guardrails.actions import (
    ACTION_ALLOWLIST,
    is_allowed_approver,
    resolve_action,
)


def _report(action: str, service: str = "payment") -> dict:
    return {"recommended_action": action, "root_cause_service": service, "action_risk": "low"}


def test_resolve_rollback() -> None:
    assert resolve_action(_report("roll back the payment deploy"))["kind"] == "rollback"


def test_resolve_disable_fault() -> None:
    assert resolve_action(_report("disable the fault injector flag"))["kind"] == "disable_fault"


def test_resolve_restart() -> None:
    assert resolve_action(_report("restart the pod"))["kind"] == "restart"


def test_unknown_falls_back_to_escalate() -> None:
    assert resolve_action(_report("investigate further with the team"))["kind"] == "escalate"


def test_every_resolution_is_allowlisted() -> None:
    for text in ["rollback", "disable fault", "restart", "scale up", "do something weird"]:
        assert resolve_action(_report(text))["kind"] in ACTION_ALLOWLIST


def test_approver_allowlist() -> None:
    assert is_allowed_approver("demo-user")
    assert not is_allowed_approver("stranger")
