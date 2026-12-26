# Evaluation

How often does the agent name the true cause of a fault? Measured on 2026-12-26 with **five
injected faults**, three agent runs per recording. Five faults are far too few to show true accuracy.

## Results

| Method | First answer: service | First answer: service + fault type | Top 3: service |
|---|---|---|---|
| **Agent** (15 runs) | **40%** (20%-64%) | **27%** (11%-52%) | 47% (25%-70%) |
| Repeat the first alert | 40% (12%-77%) | - | 40% (12%-77%) |
| Statistics step alone | 40% (12%-77%) | - | 60% (23%-88%) |
| Random guess | 20% | - | 60% |

Brackets are Wilson 95% intervals. They treat all 15 runs as independent. They are not: there are
only five different faults, so the real uncertainty is larger.

**Reading:** on this data the agent is no better than repeating the first alert at finding the
service. Its top-3 score is below a random guess. What it adds is a fault type, right in 4 of 15 runs.

| Fault | True cause | Alerts that fired, in order | Statistics ranking | Agent's three first answers |
|---|---|---|---|---|
| cart-cpu-01 | cart / resource_exhaustion | none | nothing flagged | no incident, 3 times |
| catalog-baddata-01 | catalog / application_error | none | nothing flagged | no incident, 3 times |
| checkout-latency-01 | checkout / application_error | checkout, frontend | checkout, frontend, catalog | checkout / config_error; checkout / dependency_failure; payment / dependency_failure |
| payment-errors-01 | payment / application_error | payment | checkout, frontend, payment, catalog | payment / application_error, 3 times |
| payment-latency-01 | payment / application_error | checkout, payment, frontend | payment, checkout, frontend, cart | database / dependency_failure; payment / application_error; unknown / dependency_failure |

Other measurements: recommended action acceptable in 27% of runs; correct service and type in the
top 3 in every run for 1 of 5 faults; median 7,347 tokens and 43.5 s per run; 0 of 90 tool calls
without recorded data. All runs, with full reports: [`evals/reports/2026-12-26.json`](../evals/reports/2026-12-26.json).

## Before and after

| | Before (invalid) | After |
|---|---|---|
| Agent, first answer: service | 40% (2 of 5) | 40% (6 of 15) |
| Agent, first answer: service + type | 20% (1 of 5) | 27% (4 of 15) |
| Agent, top 3: service | 80% (4 of 5) | 47% (7 of 15) |
| Statistics step, first / top 3 | 40% / 40% | 40% / 60% |
| Repeat the alert, first | 100% (alert was made up) | 40% (real alerts) |
| Tool calls without recorded data | 23% | 0% |

The two columns are not comparable. The old recordings contained the wrong faults, the alerts named
the answer, and each fault was run once. The change does not show that the agent got better or worse.

## Method

- **Recording** (`evals/record.py`): new shop pods and an empty Prometheus, 8 minutes healthy,
  5 minutes with the fault, 4 minutes of recovery. One job at a time.
- **Fault check:** the fault state of all five services is read every few seconds. A recording is
  rejected if anything but the intended fault is active, a state cannot be read, or more than 30
  seconds pass without a check. `evals/check_recordings.py` recomputes this from the raw samples.
- **Alerts:** only alerts that Prometheus really fired, with their times. The agent gets all that
  fired before its investigation starts. If there were none, it is told so.
- **Replay:** the raw metrics are loaded into a temporary Prometheus with the clock frozen, so any
  query gets the answer it would have got live. An invalid query returns an error, as it would live.
- **Memory:** a separate database with only the four repair guides, reset before every run.
- **Scoring:** `evals/scorers.py` and the true causes are the same as for the old results.

## Limitations

- **Five injected faults in a small demo shop.** Real incidents are messier.
- **The "no alert" wording may matter.** The agent is told "No Prometheus alert fired. This is a
  routine check." That may push it towards "no incident" for the two faults without alerts.
- **Mixed models.** 14 of 87 model calls, spread over 9 of the 15 runs, used the fallback model
  (OpenRouter Nemotron) because Groq hit a rate limit or returned unreadable output. All final reports
  came from Groq gpt-oss-120b.
- **Fault types overlap.** The tests count an injected delay as `application_error`, while a person
  could reasonably say `config_error`. The scoring was not relaxed for this.

Reproduce: `make check-recordings`, `make eval K=3`, `make baseline`.
