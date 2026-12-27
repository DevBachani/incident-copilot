"""Show the fault-state check for every recording, and prove that replay equals live.

    uv run python evals/check_recordings.py              # all recordings (needs Docker)
    uv run python evals/check_recordings.py --no-replay  # skip the live/replay comparison

The verdict is recomputed here from the raw samples; the stored verdict is not trusted.
Replay check: at recording time answers were taken from the live Prometheus and
Jaeger. The same calls are made against the replayed data, and every value must be identical.
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor

from record import check_samples

from incident_copilot.replay.store import SERVICES, FixtureStore, recorded_ids


def _replay_matches(store: FixtureStore) -> str:
    live = store.data["live_answers"]
    with store.serving() as call:
        again = {"detect_anomalies": call("detect_anomalies", {})}
        again |= {s: call("service_health", {"service": s}) for s in SERVICES}
        traced = [s for s in SERVICES if f"traces:{s}" in live]
        again |= {f"traces:{s}": call("search_traces", {"service": s}) for s in traced}
    wrong = [name for name in live if again[name] != live[name]]
    for name in wrong:
        print(f"  {store.scenario_id} {name}\n    live   {live[name]}\n    replay {again[name]}")
    return f"differs: {', '.join(wrong)}" if wrong else f"identical ({len(live)} calls)"


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--no-replay", action="store_true")
    args = parser.parse_args()

    stores = [FixtureStore(sid) for sid in recorded_ids()]
    for store in stores:
        store.load()
    if args.no_replay:
        replays = ["not run"] * len(stores)
    else:
        with ThreadPoolExecutor(2) as pool:  # two small Prometheus containers at a time
            replays = list(pool.map(_replay_matches, stores))

    bad = False
    print("| Fault | Healthy: no fault | At start | Throughout | At end | Recovery | Replay | OK |")
    print("|---|---|---|---|---|---|---|---|")
    for store, replay in zip(stores, replays, strict=True):
        intended = store.data["check"]["intended_fault"]
        check = check_samples(store.data["samples"], intended, store.data["phases"])
        ph = check["phases"]
        name = ", ".join(f"{k}={v}" for k, v in intended.items())

        def ratio(phase: str, ph: dict = ph) -> str:  # type: ignore[type-arg]
            return f"{ph[phase]['as_expected']}/{ph[phase]['checks']}"

        only = {
            edge: "only this fault" if ph["fault"][f"active_at_{edge}"] == intended else "WRONG"
            for edge in ("start", "end")
        }
        ok = check["accepted"] and not replay.startswith("differs")
        bad |= not ok
        print(
            f"| {store.scenario_id} ({name}) | {ratio('healthy')} | {only['start']} "
            f"| {ratio('fault')} | {only['end']} | {ratio('recovery')} | {replay} "
            f"| {'yes' if ok else 'NO ' + '; '.join(check['problems'])} |"
        )

    print("\n| Fault | True service | Alerts Prometheus fired (UTC) | Given to the agent |")
    print("|---|---|---|---|")
    for store in stores:
        given = len(store.alerts())
        fired = [f"{a['alertname']} on {a['service']} {a['fired_at'][11:19]}" for a in _all(store)]
        service = next(iter(store.data["check"]["intended_fault"])).split(".")[0]
        print(f"| {store.scenario_id} | {service} | {', '.join(fired) or 'NONE'} | {given} |")
    if bad:
        raise SystemExit(1)


def _all(store: FixtureStore) -> list[dict]:  # type: ignore[type-arg]
    return list(store.data["alerts"])


if __name__ == "__main__":
    main()
