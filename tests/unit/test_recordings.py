"""Recordings: one job at a time, only the intended fault, real alerts, no leaks."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pytest
from record import check_samples
from run_baseline import first_alert_answer, rank_services, score_ranking

from incident_copilot.mcp_server import tools
from incident_copilot.replay.lock import RecordingInProgressError, recording_lock
from incident_copilot.replay.store import FixtureStore, recorded_ids, to_openmetrics

FAULT = {"payment.latency_ms": 1200}
OTHER = {"cart.cpu_burn": True}
ROOT = Path(__file__).resolve().parents[2]


def _samples(fault_states: list[dict[str, Any] | None], step: float = 5.0) -> list[dict[str, Any]]:
    phases = [("healthy", {}), *[("fault", s) for s in fault_states], ("recovery", {})]
    return [{"t": i * step, "phase": p, "active": a} for i, (p, a) in enumerate(phases)]


def _check(states: list[dict[str, Any] | None], step: float = 5.0) -> bool:
    samples = _samples(states, step)
    phases = {
        p: [min(times), max(times)]
        for p in ("healthy", "fault", "recovery")
        if (times := [s["t"] for s in samples if s["phase"] == p])
    }
    return bool(check_samples(samples, FAULT, phases)["accepted"])


def test_only_the_intended_fault_is_accepted() -> None:
    assert _check([FAULT, FAULT, FAULT])


@pytest.mark.parametrize(
    "states",
    [
        [{}, FAULT, FAULT],  # not on at the start
        [FAULT, {}, FAULT],  # switched off in the middle
        [FAULT, FAULT, {}],  # off at the end
        [FAULT, FAULT | OTHER, FAULT],  # a second fault was on
        [OTHER, OTHER, OTHER],  # the wrong fault
        [FAULT, None, FAULT],  # state could not be read
        [],  # never checked
    ],
)
def test_anything_else_is_rejected(states: list[dict[str, Any] | None]) -> None:
    assert not _check(states)


def test_a_long_gap_between_checks_is_rejected() -> None:
    assert not _check([FAULT, FAULT], step=60)


@pytest.mark.parametrize("phase", ["healthy", "fault", "recovery"])
def test_sleep_after_the_last_check_of_a_period_is_rejected(phase: str) -> None:
    phases = {"healthy": [0.0, 0.0], "fault": [5.0, 10.0], "recovery": [15.0, 15.0]}
    samples = _samples([FAULT, FAULT])
    assert check_samples(samples, FAULT, phases)["accepted"]
    phases[phase][1] += 7200
    assert not check_samples(samples, FAULT, phases)["accepted"]


def test_only_one_recording_job_at_a_time() -> None:
    port = 47999
    with recording_lock(port), pytest.raises(RecordingInProgressError), recording_lock(port):
        pass
    with recording_lock(port):  # released afterwards
        pass


def test_agent_gets_every_alert_fired_so_far_and_no_invented_ones() -> None:
    def alert(service: str, at: float) -> dict[str, Any]:
        return {
            "alertname": "HighLatencyP95",
            "service": service,
            "symptom": "s",
            "severity": "warning",
            "fired_at": f"t{at}",
            "fired_at_unix": at,
        }

    store = FixtureStore("x")
    store.data = {
        "investigated_at": 100.0,
        "alerts": [alert("checkout", 50), alert("payment", 60), alert("cart", 150)],
    }
    assert [a["service"] for a in store.alert_input()["alerts"]] == ["checkout", "payment"]
    assert first_alert_answer(store.alerts()) == ["checkout"]
    store.data["alerts"] = []
    assert store.alert_input()["alerts"] == []
    assert first_alert_answer(store.alerts()) == []


def test_replay_never_loads_samples_from_the_future() -> None:
    series = [{"metric": {"__name__": "up", "a": 'x"y'}, "values": [[1, "1"], [2, "0"]]}]
    assert to_openmetrics(series, until=1.5) == 'up{a="x\\"y"} 1 1.000\n# EOF\n'


def test_baseline_ranking() -> None:
    report = {"anomalies": [{"service": s} for s in ("checkout", "checkout", "payment")]}
    assert rank_services(report) == ["checkout", "payment"]
    assert score_ranking(["checkout", "payment"], "payment") == {
        "service_top1": False,
        "service_top3": True,
    }
    assert score_ranking([], "payment") == {"service_top1": False, "service_top3": False}


def test_test_controls_are_hidden_from_logs(monkeypatch: pytest.MonkeyPatch) -> None:
    lines = [f"GET /pay {i}" for i in range(5)] + ['"POST /admin/faults HTTP/1.1" 200 OK'] * 3
    monkeypatch.setattr(tools.k8s, "read_pod_logs", lambda *a, **k: ("pod", lines))
    assert tools.pod_logs("payment", tail_lines=4).lines == lines[1:5]


REVEALING = re.compile(r"inject|fault|chaos|/admin", re.IGNORECASE)


def test_guides_do_not_mention_the_tests() -> None:
    guides = sorted((ROOT / "runbooks").glob("*.md"))
    assert len(guides) == 4
    for guide in guides:
        assert re.fullmatch(r"guide-\d+\.md", guide.name)
        assert not REVEALING.search(guide.read_text(encoding="utf-8"))


def test_shop_log_messages_do_not_mention_the_tests() -> None:
    for source in (ROOT / "shop").rglob("*.py"):
        for message in re.findall(r"log\.\w+\((.*)\)", source.read_text(encoding="utf-8")):
            assert not REVEALING.search(message), source


RECORDINGS = [
    (folder, sid)
    for folder in ("evals/fixtures", "evals/archive/recordings-v1-v2")
    for sid in recorded_ids(ROOT / folder)
]


@pytest.mark.parametrize(("folder", "scenario_id"), RECORDINGS)
def test_saved_recordings_are_valid_and_reveal_nothing(folder: str, scenario_id: str) -> None:
    store = FixtureStore(scenario_id, ROOT / folder)
    store.load()
    data = store.data
    check = check_samples(data["samples"], data["check"]["intended_fault"], data["phases"])
    assert check["accepted"], check["problems"]
    seen = json.dumps([store.data["logs"], store.data["events"], store.alert_input(), store._spans])
    assert not REVEALING.search(seen.replace("default", ""))
