"""Compare the agent with simple methods that use no AI model, on the same recordings.

    uv run python evals/run_baseline.py        (needs Docker, no cluster, no LLM)

- Statistics step: the ranking of `detect_anomalies`, exactly as the agent receives it.
  A service's rank is its first appearance. A service that is not flagged is a miss.
- Repeat first alert: answer with the service named in the first alert that fired. A PERMANENT
  baseline: if the agent does not beat it, the agent adds nothing to finding the service.
  No alert means no answer, which is a miss.
- Random guess: 1 in 5 for the first answer, 3 in 5 for the top three.
"""

from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import yaml
from scorers import wilson_interval

from incident_copilot.replay.store import FixtureStore, recorded_ids

PROGRESS = Path("evals/results/progress.json")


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


def _expected_service(scenario_id: str) -> str:
    text = Path(f"faults/scenarios/{scenario_id}.yaml").read_text(encoding="utf-8")
    service: str = yaml.safe_load(text)["expected"]["root_cause_service"]
    return service


def _statistics(store: FixtureStore) -> list[str]:
    with store.serving() as call:
        return rank_services(call("detect_anomalies", {}))


def _ci(hits: int, n: int) -> str:
    p, lo, hi = wilson_interval(hits, n)
    return f"{hits}/{n} = {p:.0%} ({lo:.0%}-{hi:.0%})"


def main() -> None:
    progress = json.loads(PROGRESS.read_text(encoding="utf-8")) if PROGRESS.exists() else {}
    stores = [FixtureStore(sid) for sid in recorded_ids()]
    for store in stores:
        store.load()
    with ThreadPoolExecutor(2) as pool:
        rankings = list(pool.map(_statistics, stores))

    stats, echo, agent = [], [], []
    print("| Fault | True service | First alert | Statistics ranking | Agent's first answers |")
    print("|---|---|---|---|---|")
    for store, ranking in zip(stores, rankings, strict=True):
        sid = store.scenario_id
        expected = _expected_service(sid)
        alerts = store.alerts()
        stats.append(score_ranking(ranking, expected))
        echo.append(score_ranking(first_alert_answer(alerts), expected))
        runs = [r for r in progress.get(sid, []) if r["recorded_at"] == store.investigated_at]
        agent += runs
        first = " + ".join(a["service"] for a in alerts if a["fired_at"] == alerts[0]["fired_at"])
        answers = ", ".join(
            f"{r['report']['root_cause_service']}/{r['report']['root_cause_category']}"
            for r in runs
        )
        print(
            f"| {sid} | {expected} | {first or 'none fired'} "
            f"| {', '.join(ranking) or 'nothing flagged'} | {answers or 'no run'} |"
        )

    print("\n| Method | First: service | First: service + type | Top 3: service |")
    print("|---|---|---|---|")
    for name, rows in (
        ("**Agent**", agent),
        ("Repeat first alert", echo),
        ("Statistics step alone", stats),
    ):
        n = len(rows)
        both = _ci(sum(r["top1"] for r in rows), n) if rows and "top1" in rows[0] else "not given"
        print(
            f"| {name} | {_ci(sum(r['service_top1'] for r in rows), n)} | {both} "
            f"| {_ci(sum(r['service_top3'] for r in rows), n)} |"
        )
    print("| Random guess | 20% | - | 60% |")


if __name__ == "__main__":
    main()
