# Evaluation

> **Every score on this page is invalid.** The recordings were made while the wrong faults were
> active, the test alerts named the faulty service, and injected latency was hidden from the slow
> service's own metrics. See "Results" in the [README](../README.md). The page is kept until new
> results replace it.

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

## Current result (5 scenarios, k=1, replay)

| Metric | Value |
|---|---|
| **Service localization (rank-1)** | **40% (12%-77%)** |
| **Service localization (top-3)** | **80% (38%-96%)** |
| Top-1 (service + exact category) | 20% (4%-62%) |
| Top-3 (service + exact category) | 60% (23%-88%) |
| Action correctness | 40% |
| pass^k | 3/5 |
| Median tokens / incident | ~7,200 |
| Median time to diagnosis | ~98s |
| **Mean fixture-miss rate** | **0.23** |

Recorded on clean fixtures (one full live agent run per scenario). `payment-errors`
scored fully correct (top-1). The one clear miss is `payment-latency`: payment's added
latency surfaces as a slow *checkout* (checkout calls payment), and the agent blamed the
symptom service, not the origin — the genuinely hard "find the origin" case.

### What this says (read honestly)

- **The agent localizes the service better than it classifies the category.** It frequently
  names the right service while drifting on the category label — e.g. it calls an injected
  error flag `config_error` where ground truth says `application_error` (both defensible).
  Top-1 demands the exact category, so it penalizes this; the service-localization rows show
  the real signal.
- **Fixture-miss is down to 23%** (from 53% on an earlier thin-fixture run), after
  recording a full live agent run per scenario — close enough to trust the numbers, though
  a touch above the ~10% ideal (the agent sometimes asks for a PromQL query it didn't record).

## Getting here took real debugging (the free-tier reality)

Recording a clean fixture requires a full live agent run per scenario, and on the free LLM
tier those kept crashing. Per-call instrumentation (`LLM_DEBUG=1`) traced it — not "out of
budget", but a chain of concrete failures: the report step confusing Groq's 120B model into
calling a tool when none was offered (`BadRequestError`); the always-down Gemini provider
timing out 45s at a time; and the 20B model occasionally emitting malformed tool-call JSON.
Fixing each (clean tool-free report prompt + pacing; dropping Gemini; same-model retries for
model quirks) took a run from **54k tokens / 282s / flaky** to **~7k tokens / reliable, all on
Groq** — and let all 5 scenarios record cleanly with zero failures.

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
