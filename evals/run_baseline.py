"""Score the statistics step (detect_anomalies) alone, without any LLM, on the recorded faults.

    uv run python evals/run_baseline.py

The ranking is exactly what the agent receives in triage: the recorded result of
`detect_anomalies` with no arguments. A service's rank is its first appearance in that list.
A service that is not flagged has no rank and counts as a miss.

Two references are printed next to it:
- the agent's saved scores (evals/results/progress.json), if present
- "alert echo": answer with the service named in the alert. If this scores 100%, the alert
  gives the service away and service accuracy says little about diagnosis.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import yaml
from scorers import wilson_interval

from incident_copilot.agent.run import alert_for_scenario
from incident_copilot.replay.store import FixtureStore

FIXTURES = Path("evals/fixtures")
PROGRESS = Path("evals/results/progress.json")


def rank_services(anomaly_report: dict[str, Any]) -> list[str]:
    """Services in order of first appearance (the tool already sorts by score, descending)."""
    return list(dict.fromkeys(a["service"] for a in anomaly_report["anomalies"]))


def score_ranking(ranking: list[str], expected_service: str) -> dict[str, bool]:
    return {
        "service_top1": ranking[:1] == [expected_service],
        "service_top3": expected_service in ranking[:3],
    }


def _expected_service(scenario_id: str) -> str:
    text = Path(f"faults/scenarios/{scenario_id}.yaml").read_text(encoding="utf-8")
    service: str = yaml.safe_load(text)["expected"]["root_cause_service"]
    return service


def _ci(hits: int, n: int) -> str:
    p, lo, hi = wilson_interval(hits, n)
    return f"{hits}/{n} = {p:.0%} ({lo:.0%}-{hi:.0%})"


def main() -> None:
    agent = json.loads(PROGRESS.read_text(encoding="utf-8")) if PROGRESS.exists() else {}
    totals = {"stats": [0, 0], "agent": [0, 0], "echo": [0, 0]}
    agent_runs = 0
    ids = sorted(p.stem for p in FIXTURES.glob("*.json"))

    print("| Fault | True service | Statistics ranking | Stats 1st/top-3 | Agent 1st/top-3 |")
    print("|---|---|---|---|---|")
    for sid in ids:
        expected = _expected_service(sid)
        store = FixtureStore(sid)
        store.load()
        ranking = rank_services(store.replay("detect_anomalies", {}))
        stats = score_ranking(ranking, expected)
        echo = score_ranking([alert_for_scenario(sid)["service"]], expected)
        runs = agent.get(sid, [])
        agent_runs += len(runs)
        for name, results in (("stats", [stats]), ("echo", [echo]), ("agent", runs)):
            totals[name][0] += sum(r["service_top1"] for r in results)
            totals[name][1] += sum(r["service_top3"] for r in results)

        def mark(results: list[dict[str, Any]]) -> str:
            if not results:
                return "no run"
            return " / ".join(
                f"{sum(r[key] for r in results)} of {len(results)}"
                for key in ("service_top1", "service_top3")
            )

        shown = ", ".join(ranking) or "(nothing flagged)"
        print(f"| {sid} | {expected} | {shown} | {mark([stats])} | {mark(runs)} |")

    print("\n| Method | Correct service first | Correct service in top 3 |\n|---|---|---|")
    for label, name, n in (
        ("Statistics step alone", "stats", len(ids)),
        ("Full agent (saved run)", "agent", agent_runs),
        ("Alert echo", "echo", len(ids)),
    ):
        print(f"| {label} | {_ci(totals[name][0], n)} | {_ci(totals[name][1], n)} |")


if __name__ == "__main__":
    main()
