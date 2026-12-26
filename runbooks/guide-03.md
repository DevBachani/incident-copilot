# Runbook: high latency / slow responses

**Symptoms:** p95 latency rising; callers time out; a slow service shows up as slow callers.
**Checks:** `query_metrics` for p95 per service; `get_traces`/`service_dependencies` to find
where time is spent; `service_health` to see if error rate is also up; `detect_anomalies`.
**Likely causes:** CPU saturation, slow code in the service itself, or a slow downstream dependency.
**Safe fix:** restart to clear a stuck process; scale up if it's genuine load/capacity.
Trace the latency to its ORIGIN service — the symptom often surfaces upstream.
