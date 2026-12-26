"""The diagnosis job: load incident -> run agent -> save report -> await approval.

If the incident carries a scenario_id with recorded fixtures, the agent runs in
replay mode (no cluster) — so the full queue pipeline is demoable offline.
"""

from __future__ import annotations

import datetime as dt
import logging
from pathlib import Path
from typing import Any

from sqlalchemy import select

from ..agent.run import diagnose
from ..agent.tools_registry import run_tool
from ..db.models import Action, AgentRun, Approval, Evidence, Incident
from ..db.session import session_scope
from ..executor import executor
from ..guardrails.actions import resolve_action
from ..replay.store import FixtureStore
from .celery_app import celery_app

log = logging.getLogger(__name__)

_TERMINAL_OR_DONE = {"diagnosing", "awaiting_approval", "executing", "resolved", "needs_human"}


@celery_app.task(name="diagnose_incident")
def diagnose_incident(incident_id: int) -> dict[str, Any]:
    # Phase 1: claim the incident (idempotent — retries never double-run)
    with session_scope() as session:
        incident = session.get(Incident, incident_id)
        if incident is None:
            return {"error": "incident not found"}
        if incident.status in _TERMINAL_OR_DONE:
            return {"skipped": True, "status": incident.status}
        alert = {"service": incident.alert_service, "symptom": incident.symptom}
        scenario_id = incident.scenario_id
        incident.status = "diagnosing"

    # Phase 2: run the agent (outside the DB transaction). Replay if fixtures exist.
    tool_fn = run_tool
    if scenario_id and Path(f"evals/fixtures/{scenario_id}.json").exists():
        store = FixtureStore(scenario_id)
        store.load()
        tool_fn = store.replay
    out = diagnose(alert, tool_fn=tool_fn)
    report, stats = out["report"], out["stats"]

    # Phase 3: persist run + report + a pending approval for the recommended action
    with session_scope() as session:
        run = AgentRun(
            incident_id=incident_id,
            finished_at=dt.datetime.now(dt.UTC),
            model=stats["model"],
            tool_calls=stats["tool_calls"],
            tokens=stats["tokens"],
            seconds=stats["seconds"],
            report=report,
        )
        session.add(run)
        session.flush()
        for hyp in report.get("hypotheses", []):
            session.add(Evidence(run_id=run.id, tool="hypothesis", finding=hyp["description"]))
        session.add(
            Approval(
                incident_id=incident_id,
                action=report["recommended_action"][:64],
                action_params={"full": report["recommended_action"]},
                risk=report["action_risk"],
            )
        )
        session.get(Incident, incident_id).status = "awaiting_approval"  # type: ignore[union-attr]

    return {
        "incident_id": incident_id,
        "root_cause_service": report["root_cause_service"],
        "root_cause_category": report["root_cause_category"],
        "status": "awaiting_approval",
    }


@celery_app.task(name="execute_action")
def execute_action(incident_id: int, approval_id: int) -> dict[str, Any]:
    # Resolve the action from the latest report; only runs for an approved record.
    with session_scope() as session:
        approval = session.get(Approval, approval_id)
        if approval is None or approval.decision != "approved":
            return {"error": "no valid approval"}
        run = session.scalars(
            select(AgentRun).where(AgentRun.incident_id == incident_id).order_by(AgentRun.id.desc())
        ).first()
        spec = resolve_action((run.report if run else None) or {})
        action = Action(
            incident_id=incident_id, approval_id=approval_id, kind=spec["kind"], params=spec
        )
        session.add(action)
        session.flush()
        action_id = action.id
        incident = session.get(Incident, incident_id)
        assert incident is not None  # the approval row has a foreign key to it
        incident.status = "executing"
        alerted_service = incident.alert_service
        signals = executor.signals_for_alert(incident.symptom, incident.dedup_key)

    ok, msg = executor.execute(spec)
    if ok and spec["kind"] != "escalate":
        recovered, verify_msg = executor.verify_recovery(alerted_service, spec["service"], signals)
    else:
        recovered, verify_msg = (spec["kind"] == "escalate"), msg

    with session_scope() as session:
        act = session.get(Action, action_id)
        act.status = "done" if ok else "failed"  # type: ignore[union-attr]
        act.result = f"{msg} | {verify_msg}"  # type: ignore[union-attr]
        incident = session.get(Incident, incident_id)
        if spec["kind"] == "escalate":
            incident.status = "escalated"  # type: ignore[union-attr]
        else:
            # Not verified = still open, and listed for a person (GET /incidents?status=needs_human)
            incident.status = "resolved" if recovered else "needs_human"  # type: ignore[union-attr]
            if not recovered:
                log.warning("incident %s needs a human: %s | %s", incident_id, msg, verify_msg)

    if recovered and spec["kind"] != "escalate":
        _remember_resolved(incident_id)
    return {"action": spec["kind"], "executed": ok, "recovered": recovered, "detail": verify_msg}


def _remember_resolved(incident_id: int) -> None:
    """Store a resolved incident in memory (guarded — never fails the task)."""
    try:
        from ..memory.store import store_incident

        with session_scope() as session:
            run = session.scalars(
                select(AgentRun)
                .where(AgentRun.incident_id == incident_id)
                .order_by(AgentRun.id.desc())
            ).first()
            report = run.report if run else None
            incident = session.get(Incident, incident_id)
            if incident is None or incident.scenario_id:
                return  # a replayed test incident must never become a "past incident"
        if report:
            store_incident(
                incident_id,
                report.get("summary", ""),
                report["root_cause_service"],
                report["root_cause_category"],
            )
    except Exception:  # noqa: BLE001 - memory is best-effort
        pass
