# Evaluation

How good is the agent at naming the root cause? We measure it against injected faults
with known ground truth, and report the numbers **honestly** — confidence intervals and
all — rather than a single flattering figure.

## Method

- **Scenarios** (`faults/scenarios/*.yaml`): each injects a known fault and records the
  true root-cause service + category.
- **Replay mode**: the agent runs against recorded tool outputs (fixtures), so evaluation
  is deterministic, fast, and cheap. `evals/run_eval.py` is **resumable** — it checkpoints
  after every run, so a free-tier budget stop never loses progress; re-running continues
  from the pause.
- **Scoring** (`evals/scorers.py`):
  - **Top-1** = the rank-1 hypothesis has the correct service **and** category.
  - **Top-3** = correct answer appears in the first three hypotheses.
  - **Action correctness** = the recommended action maps to an acceptable one.
- **Statistics**: accuracy is reported with a **Wilson 95% confidence interval**, plus
  **pass^k** (how many scenarios are correct on *every* repeat) — because a handful of
  scenarios is a small sample and a point estimate alone would be dishonest.

## Current result (preliminary — not yet trustworthy)

_5 scenarios, k=1, replay mode._

| Metric | Value |
|---|---|
| Top-1 accuracy (service + category) | 40% (12%-77%) |
| Top-3 accuracy | 60% (23%-88%) |
| Action correctness | 20% |
| pass^k | 3/5 |
| Median tokens / incident | ~15,100 |
| Median time to diagnosis | ~118s |
| **Mean fixture-miss rate** | **0.65 ⚠️** |

### Why this number is not yet publishable

The **65% fixture-miss rate** is the headline caveat. A fixture miss means the agent asked
for a tool result that wasn't recorded, so it got "no data" back. At 65%, the agent was
diagnosing **with most of its tool calls returning nothing** — so 40% / 60% is a *floor*,
not a fair measure of the agent's real ability. (The project's own rule of thumb is to
re-record when the miss rate exceeds ~10%.)

The high miss rate is a consequence of the free-tier budget: the clean recording sessions
that would capture the agent's actual tool calls kept hitting the daily LLM limit, leaving
us with *prime-only* fixtures (a standard set of calls, not the agent's specific ones).

## Honest limitations

- **Synthetic ground truth** — faults are injected, so the correct answer is known. Real
  RCA is harder (unknown faults, noisy signals). These numbers measure the controlled case.
- **Small sample** — 5 scenarios; the intervals are wide on purpose.
- **Free-tier budget** — a few runs per day; the harness is built to spread work across days.
- **Category drift** — the service is usually correct even when the category is off (e.g.
  the agent labels the injected error flag `config_error` vs. ground-truth `application_error`,
  which is defensible). Top-1 demands the exact category, so it penalizes this.

## Path to a trustworthy number

1. A clean recording session (budget permitting) so fixture-miss drops below ~10%.
2. Grow the suite toward the planned 30 scenarios (easy / medium / hard / red-herring).
3. Run `make eval K=3` for pass^k reliability; the resumable harness spreads it across days.
4. Optionally a **live eval** (agent against the real cluster, zero fixture miss) for a
   ground-truth check before releases.

_Reproduce: `make eval K=1` (resumes automatically). Latest machine-readable results in
`evals/results/`._
