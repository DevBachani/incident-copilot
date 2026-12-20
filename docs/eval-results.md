# Evaluation

How good is the agent at naming the root cause? We measure it against injected faults
with known ground truth, and report the numbers **honestly** — confidence intervals,
service-vs-category breakdown, and fixture-quality caveats — not a single flattering figure.

## Method

- **Scenarios** (`faults/scenarios/*.yaml`): each injects a known fault and records the
  true root-cause service + category.
- **Replay mode**: the agent runs against recorded tool outputs (fixtures), so evaluation
  is deterministic, fast, and cheap. `evals/run_eval.py` is **resumable** — it checkpoints
  after every run, so a free-tier budget stop never loses progress; re-running resumes.
- **Scoring** (`evals/scorers.py`): we separate **localization** from **classification**:
  - **Service localization** = did it name the right service (rank-1, or within top-3)?
  - **Top-1 / Top-3** = right service **and** exact category.
  - **Action correctness** = recommended action maps to an acceptable one.
- **Statistics**: **Wilson 95% confidence intervals** + **pass^k** (correct on every repeat),
  because a handful of scenarios is a small sample and a point estimate alone is dishonest.

## Current result (5 scenarios, k=1, replay) — preliminary

| Metric | Value |
|---|---|
| **Service localization (rank-1)** | **40% (12%-77%)** |
| **Service localization (top-3)** | **60% (23%-88%)** |
| Top-1 (service + exact category) | 20% (4%-62%) |
| Top-3 (service + exact category) | 40% (12%-77%) |
| Action correctness | 20% |
| pass^k | 2/5 |
| Median tokens / incident | ~6,700 |
| Median time to diagnosis | ~21s |
| **Mean fixture-miss rate** | **0.53 ⚠️** |

### What this says (read honestly)

- **The agent localizes the service better than it classifies the category.** It frequently
  names the right service while drifting on the category label — e.g. it calls an injected
  error flag `config_error` where ground truth says `application_error` (both defensible).
  Top-1 demands the exact category, so it penalizes this; the service-localization rows show
  the real signal.
- **This is a floor, not a ceiling.** The **53% fixture-miss rate** means the agent was
  diagnosing with roughly half its tool calls returning "no data" on the thinner fixtures.
  Better fixtures would raise these numbers.

## Why the fixtures are thin (the free-tier reality)

Recording a clean fixture requires a full live agent run per scenario. On the free LLM tier,
the **harder scenarios** (latency, bad-data — which trigger longer investigations) repeatedly
exhausted the per-minute rate limits and crashed mid-run, leaving only *prime* fixtures (a
standard set of calls, not the agent's specific ones). The easy scenario (`payment-errors`)
recorded cleanly and scored best. This is the exact constraint the project is architected for
(replay, provider fallback, a resumable harness) — and it's an honest limitation, not a bug.

Engineering note: diagnosing this took real work. A per-call instrumentation (`LLM_DEBUG=1`)
revealed the record failures were **not** "out of budget" — the report step confused Groq's
120B model into calling a tool when none was offered (`BadRequestError`), cascading to a crash.
Fixing it (clean tool-free report prompt + pacing) cut a run from **54k tokens / 282s / flaky**
to **~6.7k tokens / ~21s / reliable**.

## Honest limitations

- **Synthetic ground truth** — faults are injected; real RCA is harder (unknown faults, noisy
  signals). These numbers measure the controlled case.
- **Small sample** — 5 scenarios; intervals are wide on purpose.
- **Free-tier budget** — a few runs per day; the harness spreads work across days.
- **Category ambiguity** — the taxonomy has defensible overlaps (config vs. application error),
  which the strict exact-match Top-1 penalizes.

## Path to a stronger number

1. Clean fixtures for all scenarios (so fixture-miss < 10%) — needs reliable recording of the
   harder scenarios (budget + possibly a live eval that bypasses fixtures entirely).
2. Grow toward the planned 30 scenarios (easy / medium / hard / red-herring).
3. `make eval K=3` for pass^k reliability; the resumable harness spreads it across days.

_Reproduce: `make eval K=1` (resumes automatically). Machine-readable results in `evals/results/`._
