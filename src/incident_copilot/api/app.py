"""The Incident Copilot API.

    uv run uvicorn incident_copilot.api.app:app --port 8000

POST /alerts accepts an Alertmanager webhook (or a simple {service,symptom,scenario_id}),
deduplicates, creates an incident, and enqueues the diagnosis job.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from typing import Any

from fastapi import Body, FastAPI, HTTPException
from sqlalchemy import select

from ..db.models import AgentRun, Approval, Incident
from ..db.session import init_db, session_scope
from ..worker.tasks import diagnose_incident

_OPEN_STATES = ["open", "diagnosing", "awaiting_approval"]


@asynccontextmanager
async def lifespan(_: FastAPI):  # type: ignore[no-untyped-def]
    init_db()
    yield


app = FastAPI(title="Incident Copilot API", lifespan=lifespan)


def _parse_alert(payload: dict[str, Any]) -> tuple[str, str, str | None, str]:
    """Return (service, symptom, scenario_id, dedup_key) from AM webhook or simple body."""
    if "alerts" in payload and payload["alerts"]:
        alert = payload["alerts"][0]
        labels = alert.get("labels", {})
        annotations = alert.get("annotations", {})
        service = labels.get("service", "unknown")
        alertname = labels.get("alertname", "Alert")
        symptom = annotations.get("summary") or alertname
        return service, symptom, labels.get("scenario_id"), f"{alertname}:{service}"
    service = payload.get("service", "unknown")
    symptom = payload.get("symptom", "anomaly detected")
    return service, symptom, payload.get("scenario_id"), f"manual:{service}"


@app.post("/alerts", status_code=202)
def receive_alert(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    service, symptom, scenario_id, dedup = _parse_alert(payload)
    with session_scope() as session:
        existing = session.scalars(
            select(Incident).where(Incident.dedup_key == dedup, Incident.status.in_(_OPEN_STATES))
        ).first()
        if existing is not None:
            return {"incident_id": existing.id, "status": existing.status, "deduplicated": True}
        incident = Incident(
            alert_service=service, symptom=symptom, scenario_id=scenario_id, dedup_key=dedup
        )
        session.add(incident)
        session.flush()
        incident_id = incident.id
    diagnose_incident.delay(incident_id)
    return {"incident_id": incident_id, "status": "queued"}


@app.get("/incidents")
def list_incidents(limit: int = 20) -> list[dict[str, Any]]:
    with session_scope() as session:
        rows = session.scalars(select(Incident).order_by(Incident.id.desc()).limit(limit)).all()
        return [
            {
                "id": r.id,
                "service": r.alert_service,
                "status": r.status,
                "created_at": str(r.created_at),
            }
            for r in rows
        ]


@app.get("/incidents/{incident_id}")
def get_incident(incident_id: int) -> dict[str, Any]:
    with session_scope() as session:
        incident = session.get(Incident, incident_id)
        if incident is None:
            raise HTTPException(404, "incident not found")
        run = session.scalars(
            select(AgentRun).where(AgentRun.incident_id == incident_id).order_by(AgentRun.id.desc())
        ).first()
        approvals = session.scalars(
            select(Approval).where(Approval.incident_id == incident_id)
        ).all()
        return {
            "id": incident.id,
            "service": incident.alert_service,
            "symptom": incident.symptom,
            "status": incident.status,
            "report": run.report if run else None,
            "approvals": [
                {"id": a.id, "action": a.action, "risk": a.risk, "decision": a.decision}
                for a in approvals
            ],
        }


@app.get("/healthz")
def healthz() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/readyz")
def readyz() -> dict[str, str]:
    with session_scope() as session:
        session.execute(select(1))
    return {"status": "ready"}
