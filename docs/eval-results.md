# Evaluation

How often does the agent name the true cause of a fault? Measured on 2026-12-26 and 2026-12-27 with
**five injected faults**, three agent runs per recording. Five faults are far too few to show true accuracy.

## Results

Both versions used the same five recordings. Brackets are Wilson 95% intervals. They treat all runs as
independent. They are not: there are only five different faults, so the real uncertainty is larger.

### Detection: did an alert fire?

This measures the alert rules, not the agent. An alert fired for **3 of 5** faults. None fired for
cart-cpu-01 and catalog-baddata-01.

### Diagnosis: the three faults with an alert

| Method | First answer: service | First answer: service + fault type | Top 3: service |
|---|---|---|---|
| **Agent v2** | 6/9 = 67% (35%-88%) | 3/9 = 33% (12%-65%) | 7/9 = 78% (45%-94%) |
| Agent v1 | 6/9 = 67% (35%-88%) | 4/9 = 44% (19%-73%) | 7/9 = 78% (45%-94%) |
| First alert + `application_error` | 2/3 = 67% (21%-94%) | 2/3 = 67% (21%-94%) | 2/3 = 67% (21%-94%) |
| First alert | 2/3 = 67% (21%-94%) | - | 2/3 = 67% (21%-94%) |
| Statistics step alone | 2/3 = 67% (21%-94%) | - | 3/3 = 100% (44%-100%) |
| Random guess | 20% | - | 60% |

### Overall: all five faults

| Method | First answer: service | First answer: service + fault type | Top 3: service |
|---|---|---|---|
| **Agent v2** | 6/15 = 40% (20%-64%) | 3/15 = 20% (7%-45%) | 7/15 = 47% (25%-70%) |
| Agent v1 | 6/15 = 40% (20%-64%) | 4/15 = 27% (11%-52%) | 7/15 = 47% (25%-70%) |
| First alert + `application_error` | 2/5 = 40% (12%-77%) | 2/5 = 40% (12%-77%) | 2/5 = 40% (12%-77%) |
| First alert | 2/5 = 40% (12%-77%) | - | 2/5 = 40% (12%-77%) |
| Statistics step alone | 2/5 = 40% (12%-77%) | - | 3/5 = 60% (23%-88%) |
| Random guess | 20% | - | 60% |

**Reading:** the agent finds the service as often as repeating the first alert. For service + fault
type it scores below the rule that always says `application_error`. That rule benefits from the test
set: four of the five faults have that type. The gap between v1 and v2 is one run, which shows nothing.

### Answers per fault

| Fault | True cause | Alerts, in order | Statistics ranking | Agent v1 | Agent v2 |
|---|---|---|---|---|---|
| cart-cpu-01 | cart / resource_exhaustion | none | nothing flagged | no incident, 3 times | no incident, twice; payment / application_error |
| catalog-baddata-01 | catalog / application_error | none | nothing flagged | no incident, 3 times | no incident, 3 times |
| checkout-latency-01 | checkout / application_error | checkout, frontend | checkout, frontend, catalog | checkout / config_error; checkout / dependency_failure; payment / dependency_failure | checkout / resource_exhaustion, twice; payment / dependency_failure |
| payment-errors-01 | payment / application_error | payment | checkout, frontend, payment, catalog | payment / application_error, 3 times | payment / application_error, 3 times |
| payment-latency-01 | payment / application_error | checkout, payment, frontend | payment, checkout, frontend, cart | database / dependency_failure; payment / application_error; unknown / dependency_failure | database / dependency_failure; checkout / resource_exhaustion; payment / dependency_failure |

### What changed from v1 to v2

| | v1 | v2 |
|---|---|---|
| Models | gpt-oss-20b to investigate, gpt-oss-120b for the report, OpenRouter Nemotron as fallback | gpt-oss-120b only, no fallback |
| Rate limits | switch to the fallback model | wait and retry; a run that still fails is reported and scored as wrong |
| Text when no alert fired | "No Prometheus alert fired. This is a routine check." | "No Prometheus alert has fired." |
| Failed runs | 0 | 0 |
| Recommended action acceptable | 27% | 20% |
| Median tokens per run | 7,347 | 7,518 |
| Tool calls without recorded data | 0 of 90 | 0 of 90 |

Three things changed together, so a difference cannot be traced to one of them. The last v2 run was
done a day after the others, because the daily limit of the free tier was reached.

All runs, with full reports: [`v1.json`](../evals/reports/v1.json), [`v2.json`](../evals/reports/v2.json).

## Before and after

| | Before (invalid) | After (v1) |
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
- **v1 only: mixed models.** 14 of 87 model calls, spread over 9 of the 15 runs, used the fallback model.
- **v1 only: leading text.** "This is a routine check" may have pushed the agent towards "no incident".
  With neutral text, it still said so in 5 of 6 runs without an alert.
- **The fault types have no definitions.** The project only lists their names. An injected delay is
  labelled `application_error`, but nothing in the metrics or logs separates it from a bad config, a bad
  deploy or exhausted resources. The labels and the scoring were not changed.

Reproduce: `make check-recordings`, `make eval K=3`, `make baseline`.
