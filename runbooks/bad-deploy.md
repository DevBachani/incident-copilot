# Runbook: errors right after a deploy (bad release)

**Symptoms:** errors or latency begin shortly after a rollout; `recent_changes` shows a new
image/config just before the incident.
**Checks:** `recent_changes` / rollout history; compare error onset time to the deploy time;
`pod_logs` for new exceptions.
**Likely causes:** a regression shipped in the latest version.
**Safe fix:** roll back to the previous known-good revision (`rollout undo`). This is the correct
fix when the timeline points at a recent deploy.
**Category:** bad_deploy
