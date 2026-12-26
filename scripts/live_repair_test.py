"""Test the repair check on the live cluster, through the real API, queue, worker and kubectl.

    uv run python scripts/live_repair_test.py      (needs the cluster, Postgres and Redis)

Three incidents:
1. works      payment returns errors, payment is restarted          -> expect resolved
2. fails      checkout is slow, but the WRONG service is restarted  -> expect needs_human
3. no traffic payment returns errors, the load generator is off     -> expect needs_human

The diagnosis and the alert are written directly into the database, because this tests the
repair check and not the agent. Everything after that is real: the approval request, the queue,
the worker, `kubectl rollout restart`, and the metrics that are checked. A temporary database is
used, so these incidents never reach the agent's memory.
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

import httpx
from sqlalchemy import create_engine, make_url, text

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT), str(ROOT / "evals")]

from incident_copilot.config import get_settings  # noqa: E402

DB_NAME = "incident_copilot_livetest"
API = "http://127.0.0.1:8001"  # not 8000, so real Alertmanager calls cannot add incidents
FAULT_WARMUP_S = 45

CASES = [
    # name, fault service, fault, value, alert name, symptom, service to restart, traffic, expected
    ("works", "payment", "error_rate", 0.3, "HighErrorRate", "High error rate on payment")
    + ("payment", True, "resolved"),
    ("fails", "checkout", "latency_ms", 1500, "HighLatencyP95", "High p95 latency on checkout")
    + ("payment", True, "needs_human"),
    ("no traffic", "payment", "error_rate", 0.3, "HighErrorRate", "High error rate on payment")
    + ("payment", False, "needs_human"),
]


def kubectl(*args: str) -> None:
    subprocess.run(["kubectl", *args], check=True, capture_output=True, text=True, timeout=200)


def loadgen(replicas: int) -> None:
    kubectl("scale", "deploy/loadgen", f"--replicas={replicas}", "-n", "shop")
    if replicas:
        kubectl("rollout", "status", "deploy/loadgen", "-n", "shop", "--timeout=120s")


def main() -> None:
    from record import ShopControl, stay_awake

    from incident_copilot.replay.lock import recording_lock

    working = make_url(get_settings().database_url).set(drivername="postgresql+psycopg")
    admin = create_engine(working, isolation_level="AUTOCOMMIT")
    with admin.connect() as conn:
        conn.execute(text(f"DROP DATABASE IF EXISTS {DB_NAME} WITH (FORCE)"))
        conn.execute(text(f"CREATE DATABASE {DB_NAME}"))

    url = working.set(database=DB_NAME, drivername="postgresql")
    redis = get_settings().redis_url.rsplit("/", 1)[0] + "/1"  # own queue
    env = os.environ | {
        "DATABASE_URL": url.render_as_string(hide_password=False),
        "REDIS_URL": redis,
    }
    logs = ROOT / "evals/results"
    api = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "incident_copilot.api.app:app", "--port", "8001"],
        env=env,
        stdout=(logs / "live-api.log").open("w"),
        stderr=subprocess.STDOUT,
    )
    worker = subprocess.Popen(
        [sys.executable, "-m", "celery", "-A", "incident_copilot.worker.celery_app:celery_app"]
        + ["worker", "--pool=solo", "--loglevel=INFO"],
        env=env,
        stdout=(logs / "live-worker.log").open("w"),
        stderr=subprocess.STDOUT,
    )
    shop = ShopControl()
    failed = False
    try:
        with recording_lock(), stay_awake():
            _wait_ready()
            engine = create_engine(working.set(database=DB_NAME))
            for incident_id, case in enumerate(CASES, start=1):
                failed |= not _run_case(incident_id, case, shop, engine)
    finally:
        loadgen(1)
        for proc in (worker, api):
            proc.terminate()
        shop.close()
    raise SystemExit(1 if failed else 0)


def _wait_ready() -> None:
    for _ in range(60):
        try:
            if httpx.get(f"{API}/readyz", timeout=3).status_code == 200:
                return
        except httpx.HTTPError:
            pass
        time.sleep(1)
    raise RuntimeError("API did not start; see evals/results/live-api.log")


def _run_case(incident_id: int, case: tuple, shop, engine) -> bool:  # type: ignore[no-untyped-def,type-arg]
    name, service, fault, value, alert, symptom, restart, traffic, expected = case
    print(f"\n== {name}: {service}.{fault}={value}, repair: restart {restart}", flush=True)
    active = shop.active()
    if active != {}:
        raise RuntimeError(f"shop is not clean before the case: {active}")
    if not traffic:
        loadgen(0)
    shop.call(service, {fault: value})
    time.sleep(FAULT_WARMUP_S)

    report = (
        f'{{"root_cause_service": "{restart}", "root_cause_category": "application_error", '
        f'"summary": "live test", "recommended_action": "restart {restart}", "action_risk": "low"}}'
    )
    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO incidents (id, created_at, alert_service, symptom, dedup_key, status) "
                "VALUES (:id, now(), :svc, :sym, :key, 'awaiting_approval')"
            ),
            {"id": incident_id, "svc": service, "sym": symptom, "key": f"{alert}:{service}"},
        )
        conn.execute(
            text(
                "INSERT INTO agent_runs (incident_id, started_at, tool_calls, tokens, seconds, "
                "report) VALUES (:id, now(), 0, 0, 0, CAST(:report AS json))"
            ),
            {"id": incident_id, "report": report},
        )
        conn.execute(
            text(
                "INSERT INTO approvals (incident_id, action, risk, created_at, decision) "
                "VALUES (:id, 'restart', 'low', now(), 'pending')"
            ),
            {"id": incident_id},
        )
    body = {"decision": "approved", "approver": "demo-user"}
    httpx.post(f"{API}/incidents/{incident_id}/approve", json=body, timeout=20).raise_for_status()
    deadline = time.time() + 240
    incident = {"status": "executing"}
    while incident["status"] in ("awaiting_approval", "executing") and time.time() < deadline:
        time.sleep(3)
        incident = httpx.get(f"{API}/incidents/{incident_id}", timeout=20).json()
    waiting = httpx.get(f"{API}/incidents", params={"status": "needs_human"}, timeout=20).json()
    ok = incident["status"] == expected
    print(f"   final status : {incident['status']} (expected {expected}) {'OK' if ok else 'WRONG'}")
    for action in incident.get("actions", []):
        print(f"   action       : {action['kind']} {action['status']}: {action['result']}")
    print(f"   waiting for a person: incidents {[i['id'] for i in waiting]}", flush=True)

    # Clean up: the wrong or unverified repair may have left the fault on.
    shop.call(service, {fault: 0})
    if not traffic:
        loadgen(1)
    return ok


if __name__ == "__main__":
    main()
