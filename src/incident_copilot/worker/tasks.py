"""The diagnosis job: load incident -> run agent -> save report -> await approval.

If the incident carries a scenario_id with recorded fixtures, the agent runs in
replay mode (no cluster) — so the full queue pipeline is demoable offline.
"""

from __future__ import annotations

import datetime as dt
from pathlib import Path
from typing import Any

from ..agent.run import diagnose
from ..agent.tools_registry import run_tool
from ..db.models import AgentRun, Approval, Evidence, Incident
from ..db.session import session_scope
from ..replay.store import FixtureStore
from .celery_app import celery_app

_TERMINAL_OR_DONE = {"diagnosing", "awaiting_approval", "executing", "resolved"}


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
