# Runbook: service returning HTTP 500 errors

**Symptoms:** error rate (5xx) rising on a service; downstream callers may also error.
**Checks:** `service_health` for the service; `pod_logs` for stack traces or "injected
error" lines; `k8s_events` for CrashLoop/OOM; `detect_anomalies` to confirm the origin.
**Likely causes:** application bug, a bad deploy, or an injected fault flag.
**Safe fix:** if a recent deploy caused it, roll back; otherwise restart the deployment to
clear transient/in-memory state. Escalate if the cause is unclear.
**Category:** application_error
