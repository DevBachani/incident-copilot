"""Resumable evaluation of the agent in replay mode, with honest statistics.

    uv run python evals/run_eval.py --k 3          # resume or start
    uv run python evals/run_eval.py --k 3 --fresh  # ignore prior progress

Robust by design:
- Each successful run is checkpointed to evals/results/progress.json immediately, so an
  interruption loses at most the in-flight run.
- A wrong answer is a scored miss (persisted). A hard failure (LLM budget / transient)
  is NOT persisted and NOT counted as a miss — the harness pauses and saves; re-running
  resumes from exactly where it stopped.
Reports top-1/top-3 accuracy with Wilson 95% CIs, pass^k, fixture-miss rate, token/latency
medians, and how many runs completed vs. planned.
"""

from __future__ import annotations

import argparse
import json
import statistics
from datetime import UTC, datetime
from pathlib import Path

import yaml
from scorers import score_report, wilson_interval

from incident_copilot.agent.run import alert_for_scenario, diagnose
from incident_copilot.replay.store import FixtureStore

FIXTURES = Path("evals/fixtures")
RESULTS = Path("evals/results")
PROGRESS = RESULTS / "progress.json"


def _expected(scenario_id: str) -> dict:
    sc = yaml.safe_load(Path(f"faults/scenarios/{scenario_id}.yaml").read_text())
    return sc["expected"]


def _load_progress() -> dict[str, list[dict]]:
    if PROGRESS.exists():
        try:
            return json.loads(PROGRESS.read_text())
        except Exception:  # noqa: BLE001 - corrupt checkpoint: start clean rather than crash
            return {}
    return {}


def _save_progress(progress: dict[str, list[dict]]) -> None:
    RESULTS.mkdir(parents=True, exist_ok=True)
    PROGRESS.write_text(json.dumps(progress, indent=2), encoding="utf-8")


def _one_run(scenario_id: str) -> dict:
    """Run the agent once in replay. Raises on a hard failure so the caller can pause."""
    store = FixtureStore(scenario_id)
    store.load()
    out = diagnose(alert_for_scenario(scenario_id), tool_fn=store.replay)  # may raise (budget)
    scored = score_report(out["report"], _expected(scenario_id))
    scored.update(
        miss_rate=round(store.miss_rate, 3),
        tokens=out["stats"]["tokens"],
        seconds=out["stats"]["seconds"],
        model=out["stats"]["model"],
    )
    return scored


def aggregate(progress: dict[str, list[dict]]) -> dict:
    runs = [r for rs in progress.values() for r in rs]
    n = len(runs)
    passk = sum(bool(rs) and all(r["top3"] for r in rs) for rs in progress.values())
    tokens = [r["tokens"] for r in runs if "tokens" in r]
    secs = [r["seconds"] for r in runs if "seconds" in r]
    misses = [r["miss_rate"] for r in runs if "miss_rate" in r]
    return {
        "runs": n,
        "scenarios": len(progress),
        "top1": wilson_interval(sum(r["top1"] for r in runs), n),
        "top3": wilson_interval(sum(r["top3"] for r in runs), n),
        "service_top1": wilson_interval(sum(r.get("service_top1", False) for r in runs), n),
        "service_top3": wilson_interval(sum(r.get("service_top3", False) for r in runs), n),
        "action_rate": round(sum(r.get("action", False) for r in runs) / n, 3) if n else 0.0,
        "passk_scenarios": f"{passk}/{len(progress)}",
        "median_tokens": round(statistics.median(tokens)) if tokens else None,
        "median_seconds": round(statistics.median(secs), 1) if secs else None,
        "mean_fixture_miss_rate": round(statistics.mean(misses), 3) if misses else None,
    }


def _markdown(agg: dict, k: int, completed: int, planned: int) -> str:
    def ci(t: list | tuple) -> str:
        return f"{t[0]:.0%} ({t[1]:.0%}-{t[2]:.0%})"

    status = (
        "complete"
        if completed >= planned
        else f"PARTIAL - {completed}/{planned} runs (resume to finish)"
    )
    return (
        f"# Eval results\n\n"
        f"_{agg['scenarios']} scenarios, k={k}, replay mode. Status: {status}._\n\n"
        f"| Metric | Value |\n|---|---|\n"
        f"| **Service localization** (rank-1) | {ci(agg['service_top1'])} |\n"
        f"| **Service localization** (top-3) | {ci(agg['service_top3'])} |\n"
        f"| Top-1 (service + exact category) | {ci(agg['top1'])} |\n"
        f"| Top-3 (service + exact category) | {ci(agg['top3'])} |\n"
        f"| Action correctness | {agg['action_rate']:.0%} |\n"
        f"| pass^k (correct every run) | {agg['passk_scenarios']} |\n"
        f"| Median tokens / incident | {agg['median_tokens']} |\n"
        f"| Median time to diagnosis | {agg['median_seconds']}s |\n"
        f"| Mean fixture-miss rate | {agg['mean_fixture_miss_rate']} |\n\n"
        f"_Small sample on a free-tier budget: intervals are wide by design. Top-1 requires the"
        f" exact category; the service is often right when the category drifts._\n"
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="Resumable replay eval")
    parser.add_argument("--k", type=int, default=1)
    parser.add_argument("--fresh", action="store_true", help="ignore prior progress")
    args = parser.parse_args()

    scenario_ids = sorted(p.stem for p in FIXTURES.glob("*.json"))
    if not scenario_ids:
        raise SystemExit("no fixtures found — record some first")

    progress = {} if args.fresh else _load_progress()
    paused = False
    for sid in scenario_ids:
        runs = progress.setdefault(sid, [])
        while len(runs) < args.k:
            try:
                result = _one_run(sid)
            except Exception as exc:  # noqa: BLE001 - pause + save; re-run resumes here
                print(f"[pause] {sid}: {type(exc).__name__}: {str(exc)[:90]}")
                _save_progress(progress)
                paused = True
                break
            runs.append(result)
            _save_progress(progress)  # checkpoint after EVERY run
            print(f"[ok] {sid} {len(runs)}/{args.k}: top1={result['top1']} top3={result['top3']}")
        if paused:
            break

    completed = sum(len(v) for v in progress.values())
    planned = len(scenario_ids) * args.k
    agg = aggregate(progress)
    md = _markdown(agg, args.k, completed, planned)

    RESULTS.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
    (RESULTS / f"eval-{stamp}.json").write_text(
        json.dumps({"aggregate": agg, "progress": progress}, indent=2), encoding="utf-8"
    )
    (RESULTS / "latest.md").write_text(md, encoding="utf-8")
    print("\n" + md)
    if paused:
        print(f"PAUSED at {completed}/{planned} runs — re-run `make eval K={args.k}` to resume.")
    elif completed >= planned:
        print(f"COMPLETE: {completed}/{planned} runs.")


if __name__ == "__main__":
    main()
