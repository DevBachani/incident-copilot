"""The repair check: same signal as the alert, enough traffic, and no data is never success."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from incident_copilot.api import app as api
from incident_copilot.db.models import Action, AgentRun, Approval, Evidence, Incident
from incident_copilot.executor import executor
from incident_copilot.mcp_server import tools
from incident_copilot.mcp_server.schemas import RecentTraffic
from incident_copilot.memory import store
from incident_copilot.worker import tasks

GOOD = RecentTraffic(requests=60, error_rate=0.0, p95_latency_s=0.02)
ERRORS = RecentTraffic(requests=60, error_rate=0.3, p95_latency_s=0.02)
SLOW = RecentTraffic(requests=60, error_rate=0.0, p95_latency_s=1.4)
QUIET = RecentTraffic(requests=3, error_rate=0.0, p95_latency_s=0.02)
NO_DATA = RecentTraffic(requests=None, error_rate=None, p95_latency_s=None)
NO_LATENCY = RecentTraffic(requests=60, error_rate=0.0, p95_latency_s=None)

ERR, LAT = (executor.ERROR_RATE,), (executor.LATENCY,)


def _metrics(monkeypatch: pytest.MonkeyPatch, by_service: dict[str, RecentTraffic]) -> None:
    monkeypatch.setattr(executor, "recent_traffic", lambda service, window: by_service[service])


@pytest.mark.parametrize(
    ("alert", "expected"),
    [
        ("HighErrorRate:payment", ERR),
        ("High error rate on payment", ERR),
        ("HighLatencyP95:checkout", LAT),
        ("elevated latency", LAT),
        ("HomePageEmpty:frontend", (executor.EMPTY_HOME,)),
        ("Home page shows no products on frontend", (executor.EMPTY_HOME,)),
        ("anomaly detected", ERR + LAT),  # unclear: check both
    ],
)
def test_signal_comes_from_the_alert(alert: str, expected: tuple[str, ...]) -> None:
    assert executor.signals_for_alert(alert, None) == expected


@pytest.mark.parametrize(
    ("traffic", "signals", "verified", "reason"),
    [
        (GOOD, ERR, True, "ok"),
        (GOOD, LAT, True, "ok"),
        (ERRORS, ERR, False, "still failing"),
        (SLOW, LAT, False, "still failing"),
        (SLOW, ERR + LAT, False, "still failing"),
        (QUIET, ERR, False, "only 3 requests"),
        (NO_DATA, ERR, False, "no request data"),
        (NO_DATA, LAT, False, "no request data"),
        (NO_LATENCY, LAT, False, "no data"),
    ],
)
def test_one_service(
    monkeypatch: pytest.MonkeyPatch,
    traffic: RecentTraffic,
    signals: tuple[str, ...],
    verified: bool,
    reason: str,
) -> None:
    _metrics(monkeypatch, {"payment": traffic})
    ok, detail = executor.verify_recovery("payment", "payment", signals, wait_s=0)
    assert ok is verified
    assert reason in detail


@pytest.mark.parametrize(
    ("share", "repaired", "verified"),
    [(0.0, GOOD, True), (1.0, GOOD, False), (None, GOOD, False), (0.0, NO_DATA, False)],
)
def test_empty_home_pages_are_checked_on_the_frontend(
    monkeypatch: pytest.MonkeyPatch, share: float | None, repaired: RecentTraffic, verified: bool
) -> None:
    frontend = GOOD.model_copy(update={"empty_home_share": share})
    _metrics(monkeypatch, {"frontend": frontend, "catalog": repaired})
    signals = executor.signals_for_alert("HomePageEmpty:frontend")
    assert executor.verify_recovery("frontend", "catalog", signals, wait_s=0)[0] is verified


@pytest.mark.parametrize(
    ("alerted", "repaired", "verified"),
    [(GOOD, GOOD, True), (SLOW, GOOD, False), (GOOD, SLOW, False), (GOOD, NO_DATA, False)],
)
def test_alerted_and_repaired_services_must_both_pass(
    monkeypatch: pytest.MonkeyPatch,
    alerted: RecentTraffic,
    repaired: RecentTraffic,
    verified: bool,
) -> None:
    _metrics(monkeypatch, {"checkout": alerted, "payment": repaired})
    ok, detail = executor.verify_recovery("checkout", "payment", LAT, wait_s=0)
    assert ok is verified
    assert "checkout" in detail and "payment" in detail


def test_unreachable_metrics_are_not_success(monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(service: str, window: str) -> RecentTraffic:
        raise ConnectionError("prometheus down")

    monkeypatch.setattr(executor, "recent_traffic", broken)
    ok, detail = executor.verify_recovery("payment", "payment", ERR, wait_s=0)
    assert not ok
    assert "metrics unavailable" in detail


def test_recent_traffic_ignores_probes_and_reports_missing_data(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    queries: list[str] = []

    class EmptyPrometheus:
        def scalar(self, expr: str) -> None:
            queries.append(expr)

    monkeypatch.setattr(tools, "PrometheusClient", EmptyPrometheus)
    assert tools.recent_traffic("payment") == NO_DATA
    requests = [q for q in queries if "shop_http" in q]
    assert requests
    assert all("/healthz|/metrics|/admin.*" in q for q in requests)


# --- what happens to the incident ---


@pytest.fixture
def db(monkeypatch: pytest.MonkeyPatch) -> sessionmaker[Session]:
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    for model in (Incident, AgentRun, Evidence, Approval, Action):
        model.__table__.create(engine)  # type: ignore[attr-defined]
    factory = sessionmaker(bind=engine, expire_on_commit=False)

    @contextmanager
    def scope() -> Iterator[Session]:
        with factory.begin() as session:
            yield session

    monkeypatch.setattr(tasks, "session_scope", scope)
    monkeypatch.setattr(api, "session_scope", scope)
    monkeypatch.setattr(executor, "execute", lambda spec: (True, "restarted"))
    monkeypatch.setattr(executor.time, "sleep", lambda s: None)
    monkeypatch.setattr(tasks, "_remember_resolved", lambda incident_id: None)
    with factory.begin() as session:
        session.add(
            Incident(
                id=1,
                alert_service="checkout",
                symptom="High p95 latency on checkout",
                dedup_key="HighLatencyP95:checkout",
                status="awaiting_approval",
            )
        )
        session.flush()
        report: dict[str, Any] = {
            "recommended_action": "restart payment",
            "root_cause_service": "payment",
        }
        session.add(AgentRun(incident_id=1, report=report))
        session.add(Approval(id=1, incident_id=1, action="restart", decision="approved"))
    return factory


def test_verified_repair_resolves(
    db: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    _metrics(monkeypatch, {"checkout": GOOD, "payment": GOOD})
    tasks.execute_action(1, 1)
    with db() as session:
        assert session.get(Incident, 1).status == "resolved"  # type: ignore[union-attr]


@pytest.mark.parametrize("checkout", [SLOW, QUIET, NO_DATA])
def test_unverified_repair_stays_open_for_a_person(
    db: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch, checkout: RecentTraffic
) -> None:
    _metrics(monkeypatch, {"checkout": checkout, "payment": GOOD})
    remembered: list[int] = []
    monkeypatch.setattr(tasks, "_remember_resolved", remembered.append)
    tasks.execute_action(1, 1)
    assert remembered == []  # an unverified repair is not a lesson

    client = TestClient(api.app)
    waiting = client.get("/incidents", params={"status": "needs_human"}).json()
    assert [i["id"] for i in waiting] == [1]
    detail = client.get("/incidents/1").json()
    assert detail["needs_human"] is True
    assert "checkout latency" in detail["actions"][0]["result"]

    # Still open: the same alert joins this incident instead of starting a new one.
    alert = {"labels": {"alertname": "HighLatencyP95", "service": "checkout"}}
    again = client.post("/alerts", json={"alerts": [alert]}).json()
    assert again == {"incident_id": 1, "status": "needs_human", "deduplicated": True}


def test_failed_action_needs_a_person(
    db: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(executor, "execute", lambda spec: (False, "kubectl failed"))
    tasks.execute_action(1, 1)
    with db() as session:
        assert session.get(Incident, 1).status == "needs_human"  # type: ignore[union-attr]


def test_replayed_test_incidents_are_never_remembered(
    db: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.undo()  # use the real _remember_resolved ...
    saved: list[int] = []

    @contextmanager
    def scope() -> Iterator[Session]:
        with db.begin() as session:
            yield session

    monkeypatch.setattr(tasks, "session_scope", scope)
    monkeypatch.setattr(store, "store_incident", lambda i, *_: saved.append(i))
    with db.begin() as session:
        run = session.get(AgentRun, 1)
        assert run is not None
        run.report = {"root_cause_service": "payment", "root_cause_category": "unknown"}
        session.get(Incident, 1).scenario_id = "payment-errors-01"  # type: ignore[union-attr]
    tasks._remember_resolved(1)
    assert saved == []
    with db.begin() as session:
        session.get(Incident, 1).scenario_id = None  # type: ignore[union-attr]
    tasks._remember_resolved(1)  # ... and real incidents still are
    assert saved == [1]
