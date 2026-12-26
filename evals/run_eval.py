"""Resumable evaluation of the agent in replay mode, with honest statistics.

    uv run python evals/run_eval.py --k 3          # resume or start
    uv run python evals/run_eval.py --k 3 --fresh  # ignore prior progress

- ONE pinned model for every call, and no fallback. Rate limits are waited out.
- Each run is checkpointed immediately, so an interruption loses at most the current run, and
  running the script again continues where it stopped.
- A run that still fails after the retries (no answer, or no valid report) is kept, reported as
  failed, and scored as wrong. It is never dropped or silently repeated.
- Only two things pause the evaluation without counting a run: the provider's per-DAY limit,
  and a fault in the test setup itself (for example Docker or the database).
- Every run starts with the same clean memory (guides only) in a separate database, and
  nothing can be saved to it (memory/evaluation.py).

The report leads with first-answer accuracy. Top-3 is always shown next to the score of a
random guess, because three of five services are right 60% of the time by chance.
"""

from __future__ import annotations

import argparse
import json
import statistics
from datetime import UTC, datetime
from pathlib import Path

import yaml
from pydantic import ValidationError
from scorers import score_report, wilson_interval

from incident_copilot.agent.run import diagnose
from incident_copilot.llm.router import DailyLimitError, LLMError, LLMRouter
from incident_copilot.memory.evaluation import EvaluationMemory
from incident_copilot.replay.store import SERVICES, FixtureStore, ToolFn, recorded_ids

RESULTS = Path("evals/results")
REPORTS = Path("evals/reports")
VERSION = "v2"  # v1 = evals/reports/v1.json (small + large model, with a fallback model)
PINNED_MODEL = "groq/openai/gpt-oss-120b"
PROGRESS = RESULTS / f"progress-{VERSION}.json"
FAILURES = RESULTS / "failures.jsonl"
RANDOM_TOP1 = 1 / len(SERVICES)
RANDOM_TOP3 = 3 / len(SERVICES)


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


def _one_run(store: FixtureStore, tool_fn: ToolFn, memory: EvaluationMemory) -> dict:
    """Run the agent once in replay. Raises only for a daily limit or a broken test setup."""
    store.calls = store.misses = 0
    memory.reset()
    router = LLMRouter(pinned_model=PINNED_MODEL)
    result: dict = {"recorded_at": store.investigated_at, "failed": False}
    try:
        out = diagnose(store.alert_input(), tool_fn=tool_fn, router=router)
        result |= score_report(out["report"], _expected(store.scenario_id))
        result |= {"report": out["report"], "seconds": out["stats"]["seconds"]}
    except DailyLimitError:
        raise
    except (LLMError, ValidationError) as exc:  # no usable answer: a failed run, scored as wrong
        _log_failure(store.scenario_id, exc)
        keys = ("top1", "top3", "service_top1", "service_top3", "action")
        result |= {"failed": True, "error": f"{type(exc).__name__}: {str(exc)[:300]}"}
        result |= dict.fromkeys(keys, False)
    memory.assert_unchanged()
    return result | {
        "miss_rate": round(store.miss_rate, 3),
        "tool_replies": store.calls,
        "tool_misses": store.misses,
        "tokens": router.tokens,
        "model": PINNED_MODEL,
        "calls_by_model": router.calls_by_model,
        "retries": router.retries,
    }


def _log_failure(scenario_id: str, exc: Exception) -> None:
    entry = {
        "ts": datetime.now(UTC).isoformat(timespec="seconds"),
        "scenario_id": scenario_id,
        "error": f"{type(exc).__name__}: {str(exc)[:300]}",
    }
    with FAILURES.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry) + "\n")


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
        "failed_runs": sum(r.get("failed", False) for r in runs),
        "top1": wilson_interval(sum(r["top1"] for r in runs), n),
        "top3": wilson_interval(sum(r["top3"] for r in runs), n),
        "service_top1": wilson_interval(sum(r.get("service_top1", False) for r in runs), n),
        "service_top3": wilson_interval(sum(r.get("service_top3", False) for r in runs), n),
        "action_rate": round(sum(r.get("action", False) for r in runs) / n, 3) if n else 0.0,
        "passk_scenarios": f"{passk}/{len(progress)}",
        "median_tokens": round(statistics.median(tokens)) if tokens else None,
        "median_seconds": round(statistics.median(secs), 1) if secs else None,
        "mean_fixture_miss_rate": round(statistics.mean(misses), 3) if misses else None,
        "tool_misses": sum(r.get("tool_misses", 0) for r in runs),
        "tool_replies": sum(r.get("tool_replies", 0) for r in runs),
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
        f"| Metric | Agent | Random guess |\n|---|---|---|\n"
        f"| **First answer: correct service** | {ci(agg['service_top1'])} | {RANDOM_TOP1:.0%} |\n"
        f"| **First answer: correct service + fault type** | {ci(agg['top1'])} | - |\n"
        f"| Top 3: correct service | {ci(agg['service_top3'])} | {RANDOM_TOP3:.0%} |\n"
        f"| Top 3: correct service + fault type | {ci(agg['top3'])} | - |\n"
        f"| Action correctness | {agg['action_rate']:.0%} | - |\n"
        f"| pass^k (service + type in top 3, every run) | {agg['passk_scenarios']} | - |\n"
        f"| Failed runs (scored as wrong) | {agg['failed_runs']}/{agg['runs']} | |\n"
        f"| Median tokens / incident | {agg['median_tokens']} | |\n"
        f"| Median time to diagnosis | {agg['median_seconds']}s | |\n"
        f"| Tool calls without recorded data | {agg['tool_misses']}/{agg['tool_replies']} | |\n\n"
        f"_Intervals are Wilson 95%. They treat every run as independent, but runs of the same"
        f" recording are not, so the real uncertainty is larger: there are only"
        f" {agg['scenarios']} different faults._\n"
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="Resumable replay eval")
    parser.add_argument("--k", type=int, default=1)
    parser.add_argument("--fresh", action="store_true", help="ignore prior progress")
    args = parser.parse_args()

    scenario_ids = recorded_ids()
    if not scenario_ids:
        raise SystemExit("no recordings found — make some with evals/record.py")

    RESULTS.mkdir(parents=True, exist_ok=True)
    progress = {} if args.fresh else _load_progress()
    paused = False
    memory = EvaluationMemory()
    memory.open()
    for sid in scenario_ids:
        store = FixtureStore(sid)
        store.load()
        # Runs made on an older recording of this fault do not count.
        runs = [r for r in progress.get(sid, []) if r.get("recorded_at") == store.investigated_at]
        progress[sid] = runs
        if len(runs) >= args.k:
            continue
        with store.serving() as tool_fn:
            while len(runs) < args.k:
                try:
                    result = _one_run(store, tool_fn, memory)
                except Exception as exc:  # noqa: BLE001 - pause + save; re-run resumes here
                    print(f"[pause] {sid}: {type(exc).__name__}: {str(exc)[:200]}", flush=True)
                    _log_failure(sid, exc)
                    paused = True
                    break
                runs.append(result)
                _save_progress(progress)  # checkpoint after EVERY run
                rep = result.get("report")
                answer = (
                    f"{rep['root_cause_service']}/{rep['root_cause_category']}"
                    if rep
                    else f"FAILED {result['error'][:120]}"
                )
                print(
                    f"[{'ok' if rep else 'failed'}] {sid} {len(runs)}/{args.k}: {answer} "
                    f"retries={result['retries']} "
                    f"service={result['service_top1']} service+type={result['top1']} "
                    f"misses={result['tool_misses']}/{result['tool_replies']}",
                    flush=True,
                )
        if paused:
            break
    memory.close()
    _save_progress(progress)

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
        REPORTS.mkdir(parents=True, exist_ok=True)
        saved = {"model": PINNED_MODEL, "aggregate": agg, "runs": progress}
        (REPORTS / f"{VERSION}.json").write_text(
            json.dumps(saved, indent=1, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n"
        )
        print(f"COMPLETE: {completed}/{planned} runs.")


if __name__ == "__main__":
    main()
