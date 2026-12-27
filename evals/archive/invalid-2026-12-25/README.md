# INVALID recordings: do not use for scores

Kept only as a record of what went wrong. Two recording jobs overlapped and switched off each
other's faults (see the 2026-12-25 entries in `faults/ground_truth.jsonl`).

| Recording | Fault actually active at its last log line |
|---|---|
| payment-errors-01 | checkout-latency-01 |
| checkout-latency-01 | catalog-baddata-01 |
| catalog-baddata-01 | payment-latency-01 |
| payment-latency-01 | cart-cpu-01 |
| cart-cpu-01 | none |

The test alerts also named the faulty service, and injected latency was missing from the slow
service's own metrics. `agent-scores.json` holds the agent scores measured on these recordings.
