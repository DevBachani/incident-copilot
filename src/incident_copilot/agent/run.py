"""Run the diagnosis agent once — live, or on a recorded incident.

# live against the cluster
uv run python -m incident_copilot.agent.run --service payment --symptom "high error rate"
# replay a recording (cluster can be stopped; needs Docker). Make recordings with evals/record.py
uv run python -m incident_copilot.agent.run --scenario payment-errors-01
"""

from __future__ import annotations

import argparse
import json
import time
from typing import Any

from ..llm.router import LLMRouter
from ..replay.store import FixtureStore
from .graph import build_graph
from .tools_registry import run_tool


def diagnose(
    alert: dict[str, Any],
    tool_fn: Any = run_tool,
    router: LLMRouter | None = None,
    use_traces: bool = False,
) -> dict[str, Any]:
    router = router or LLMRouter()
    app = build_graph(router, tool_fn=tool_fn, use_traces=use_traces)
    start = time.time()
    final = app.invoke(
        {"alert": alert, "messages": [], "tool_calls": 0, "report": None},
        config={"recursion_limit": 40},
    )
    return {
        "report": final["report"],
        "stats": {
            "tool_calls": final["tool_calls"],
            "llm_calls": router.calls,
            "tokens": router.tokens,
            "model": router.last_model,
            "calls_by_model": router.calls_by_model,
            "retries": router.retries,
            "seconds": round(time.time() - start, 1),
        },
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Diagnose an incident")
    parser.add_argument("--scenario")
    parser.add_argument("--service", default="payment")
    parser.add_argument("--symptom", default="high error rate")
    parser.add_argument("--traces", action="store_true", help="offer the trace tool")
    args = parser.parse_args()

    if args.scenario:
        store = FixtureStore(args.scenario)
        store.load()
        with store.serving() as tool_fn:
            out = diagnose(store.alert_input(), tool_fn=tool_fn, use_traces=args.traces)
        out["fixture_miss_rate"] = round(store.miss_rate, 3)
    else:
        alert = {"service": args.service, "symptom": args.symptom}
        out = diagnose(alert, use_traces=args.traces)
    print(json.dumps(out, indent=2))


if __name__ == "__main__":
    main()
