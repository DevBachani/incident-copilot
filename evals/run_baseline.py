"""Compare all evaluation versions with simple methods that use no AI model.

    uv run python evals/run_baseline.py        (needs Docker, no cluster, no LLM)
    uv run python evals/run_baseline.py --recordings evals/archive/recordings-v1-v2

Only evaluations measured on exactly these recordings are shown.

Three separate questions:
- Detection: did any Prometheus alert fire for the fault? This measures the alert rules,
  not the agent.
- Diagnosis: for the faults that DID fire an alert, is the answer right?
- Overall: every fault. A fault without an alert still counts.

Baselines, on the same recordings:
- First alert: answer with the service of the first alert that fired. PERMANENT baseline.
- First alert + "application_error": the same, and always the same fault type.
  No alert means no answer, which is a miss.
- Statistics step: the ranking of `detect_anomalies`, exactly as the agent receives it.
- Random guess: 1 in 5 for the first answer, 3 in 5 for the top three.
"""

from __future__ import annotations

import argparse
import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import yaml
from scorers import wilson_interval

from incident_copilot.replay.store import FIXTURES_DIR, FixtureStore, recorded_ids

REPORTS = Path("evals/reports")
CONSTANT_TYPE = "application_error"

Row = dict[str, bool]


def rank_services(anomaly_report: dict[str, Any]) -> list[str]:
    """Services in order of first appearance (the tool already sorts by score, descending)."""
    return list(dict.fromkeys(a["service"] for a in anomaly_report["anomalies"]))


def first_alert_answer(alerts: list[dict[str, Any]]) -> list[str]:
    return [alerts[0]["service"]] if alerts else []


def score_ranking(ranking: list[str], expected_service: str) -> dict[str, bool]:
    return {
        "service_top1": ranking[:1] == [expected_service],
        "service_top3": expected_service in ranking[:3],
    }


def score_first_alert_constant(alerts: list[dict[str, Any]], expected: dict[str, Any]) -> Row:
    """First alert's service, and always `application_error`."""
    row = score_ranking(first_alert_answer(alerts), expected["root_cause_service"])
    return row | {"top1": row["service_top1"] and expected["root_cause_category"] == CONSTANT_TYPE}


def _expected(scenario_id: str) -> dict[str, Any]:
    text = Path(f"faults/scenarios/{scenario_id}.yaml").read_text(encoding="utf-8")
    expected: dict[str, Any] = yaml.safe_load(text)["expected"]
    return expected


def _statistics(store: FixtureStore) -> list[str]:
    with store.serving() as call:
        return rank_services(call("detect_anomalies", {}))


def _ci(rows: list[Row], key: str) -> str:
    if not rows or key not in rows[0]:
        return "-"
    hits, n = sum(r[key] for r in rows), len(rows)
    p, lo, hi = wilson_interval(hits, n)
    return f"{hits}/{n} = {p:.0%} ({lo:.0%}-{hi:.0%})"


def _table(title: str, methods: dict[str, dict[str, list[Row]]], ids: list[str]) -> None:
    print(f"\n{title}\n")
    print("| Method | First: service | First: service + type | Top 3: service |")
    print("|---|---|---|---|")
    for name, by_fault in methods.items():
        rows = [row for sid in ids for row in by_fault.get(sid, [])]
        cells = " | ".join(_ci(rows, k) for k in ("service_top1", "top1", "service_top3"))
        print(f"| {name} | {cells} |")
    print("| Random guess | 20% | - | 60% |")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--recordings", type=Path, default=FIXTURES_DIR)
    folder = parser.parse_args().recordings
    stores = [FixtureStore(sid, folder) for sid in recorded_ids(folder)]
    for store in stores:
        store.load()
    with ThreadPoolExecutor(2) as pool:
        rankings = list(pool.map(_statistics, stores))
    ids = [s.scenario_id for s in stores]
    recorded_at = {s.scenario_id: s.investigated_at for s in stores}

    methods: dict[str, dict[str, list[Row]]] = {}
    answers: dict[str, dict[str, str]] = {}
    for path in sorted(REPORTS.glob("v*.json"), key=lambda p: p.stem):
        runs = json.loads(path.read_text(encoding="utf-8"))["runs"]
        if {r["recorded_at"] for rows in runs.values() for r in rows} != set(recorded_at.values()):
            print(f"{path.stem}: measured on other recordings, not shown\n")
            continue
        methods[f"**Agent {path.stem}**"] = runs
        answers[path.stem] = {
            sid: ", ".join(
                f"{r['report']['root_cause_service']}/{r['report']['root_cause_category']}"
                if r.get("report")
                else "FAILED"
                for r in rows
            )
            for sid, rows in runs.items()
        }

    alerts = {s.scenario_id: s.alerts() for s in stores}
    expected = {sid: _expected(sid) for sid in ids}
    methods['First alert + "application_error"'] = {
        sid: [score_first_alert_constant(alerts[sid], expected[sid])] for sid in ids
    }
    methods["First alert"] = {
        sid: [score_ranking(first_alert_answer(alerts[sid]), expected[sid]["root_cause_service"])]
        for sid in ids
    }
    methods["Statistics step alone"] = {
        sid: [score_ranking(ranking, expected[sid]["root_cause_service"])]
        for sid, ranking in zip(ids, rankings, strict=True)
    }

    header = " | ".join(f"Agent {v}" for v in answers)
    print(f"| Fault | True cause | Alerts in order | Statistics ranking | {header} |")
    print("|---|---|---|---|" + "---|" * len(answers))
    for sid, ranking in zip(ids, rankings, strict=True):
        truth = f"{expected[sid]['root_cause_service']}/{expected[sid]['root_cause_category']}"
        fired = ", ".join(a["service"] for a in alerts[sid]) or "none"
        agents = " | ".join(a.get(sid, "no run") for a in answers.values())
        flagged = ", ".join(ranking) or "nothing flagged"
        print(f"| {sid} | {truth} | {fired} | {flagged} | {agents} |")

    alerted = [sid for sid in ids if alerts[sid]]
    silent = [sid for sid in ids if not alerts[sid]]
    print("\nDETECTION (the alert rules, not the agent)\n")
    print(f"An alert fired for {len(alerted)} of {len(ids)} faults. None for: {', '.join(silent)}.")
    _table(f"DIAGNOSIS (only the {len(alerted)} faults with an alert)", methods, alerted)
    _table(f"OVERALL (all {len(ids)} faults)", methods, ids)


if __name__ == "__main__":
    main()
