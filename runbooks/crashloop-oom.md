# Runbook: pod crashing / OOMKilled / CrashLoopBackOff

**Symptoms:** pod restarts climbing; availability drops; `k8s_events` show OOMKilled or BackOff.
**Checks:** `k8s_events` for the reason; `pod_logs` with previous=true to see the crashed
container's last output; `k8s_describe` for the memory limit vs usage.
**Likely causes:** memory limit too low, a memory leak, or a bad config/env causing startup crash.
**Safe fix:** if a bad deploy/config, roll back; if the limit is too low for real usage, raise it;
a restart only helps temporarily for a leak.
**Category:** resource_exhaustion / config_error
