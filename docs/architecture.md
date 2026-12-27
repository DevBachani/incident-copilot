# Incident Copilot — Architecture

An on-call assistant for Kubernetes. When a service breaks, it reads metrics, logs and
cluster events, writes a root-cause report, and (after an approval) performs the fix and
checks the result.

> **What this is / isn't.** A demonstration on a small demo shop, not a production tool. The
> whole flow ran live once, with the alert and the approval sent by hand. The README lists
> what was never tested.

---

## The two halves

```mermaid
flowchart LR
    subgraph SUT["① System under test (the 'patient')"]
      shop["mini-shop: 5 FastAPI services<br/>frontend·catalog·cart·checkout·payment<br/>+ built-in fault knobs"]
      prom["Prometheus (metrics)"]
      jaeger["Jaeger (traces)"]
      am["Alertmanager"]
      shop --> prom & jaeger
      prom --> am
    end

    subgraph COP["② Incident Copilot (the 'doctor')"]
      api["API (FastAPI)<br/>POST /alerts, approvals"]
      q["Redis queue"]
      worker["Celery worker"]
      agent["Agent (LangGraph)"]
      tools["Tool functions<br/>(read-only)"]
      exec["Executor<br/>(approved writes only)"]
      db[("Postgres<br/>incidents, runs,<br/>approvals, actions")]

      api --> q --> worker --> agent --> tools
      worker --> db
      worker --> exec
    end

    am -. "webhook (never tested)" .-> api
    tools -- "reads" --> prom & shop
    exec -- "writes (kubectl)" --> shop
    human(["on-call human"]) -- "approve / reject (API)" --> api
```

---

## End-to-end flow

1. **Fault** is injected into a shop service (or happens for real).
2. An alert reaches the **API** (`POST /alerts`). Alertmanager is configured to send it, but this
   link was never tested; in the live run the alert was sent by hand.
3. The **API** validates + deduplicates the alert, creates an **incident** row, and enqueues a job.
4. A **Celery worker** picks up the job and starts the **agent**.
5. The **agent** investigates: it calls `detect_anomalies` first (cheap statistics point it at the
   suspicious service), then verifies with `service_health`, `pod_logs`, `query_metrics`,
   `k8s_events` — looping until it can name the root cause (stops after 5 tool calls).
6. It writes a **validated report** (root-cause service + category + ranked hypotheses +
   recommended action + confidence). Incident → `awaiting_approval`, with a pending approval.
7. Someone **approves** with `POST /incidents/{id}/approve`. The name is checked against a list, but
   the API does not verify who is calling.
8. The **executor** (separate module, same Kubernetes permissions) maps the recommendation to an
   allowlisted action and performs it (`kubectl rollout restart/undo/scale`).
9. It **checks the repair**: the signal that triggered the alert (error rate or latency), on the
   service that alerted and on the service that was repaired, with at least 20 user requests.
   Missing data is "not verified". Incident → `resolved`, `needs_human` (still open) or `escalated`.
10. Everything is persisted in **Postgres**.

---

## Components

| Component | Code | Responsibility |
|---|---|---|
| Mini-shop | `shop/` | 5 instrumented FastAPI services + loadgen; injectable faults |
| Observability | `infra/observability/` | Prometheus + Alertmanager + Jaeger (Loki/Grafana deferred) |
| Fault injector | `faults/` | Turns faults on/off via `/admin/faults`; records ground truth |
| Tools | `src/incident_copilot/mcp_server/` | 5 typed, size-limited, **read-only** tools. The agent calls them directly; the MCP server that also offers them is not used |
| Anomaly detector | `…/mcp_server/anomaly/` | Robust z-score (median/MAD) + magnitude floors |
| LLM router | `…/llm/` | LiteLLM: Groq, then OpenRouter, with waiting and retries |
| Agent | `…/agent/` | LangGraph state graph: triage → investigate loop → report |
| Record/replay | `…/replay/`, `evals/record.py` | Record one fault at a time with all raw metrics; replay without the cluster |
| API | `…/api/` | Alert webhook, incident API, approval endpoint |
| Worker | `…/worker/` | Celery jobs: diagnose, execute_action |
| Guardrails | `…/guardrails/` | Action allowlist + resolution, approver allowlist |
| Executor | `…/executor/` | Performs approved actions, verifies recovery |
| Database | `…/db/` | SQLAlchemy models + session |
| Eval harness | `evals/` | Recordings × k → first-answer accuracy, baselines, Wilson CI |

---

## Key design decisions (and why)

- **State graph, not a free-form loop.** Predictable, testable, and pausable for human approval.
- **Read/write separation.** The agent can only call read-only tools. Writes go through the
  executor, only after an approval record exists. This is enforced in code; both run in the same
  worker with the same Kubernetes permissions.
- **Statistics before the LLM.** A cheap anomaly scan points the agent at the suspicious service
  first, saving tool calls and tokens.
- **Record/replay.** Raw metric samples are replayed in a temporary Prometheus, so any query the
  agent writes gets its real answer. The clock is frozen at the start of the investigation.
- **Clean memory in evaluation.** Each run uses a separate database, reset first, with saving off.
- **LLM fallback.** Groq first, then OpenRouter, so a free-tier limit slows a run down. The evaluation
  turns the fallback off and waits, so every score comes from one model.
- **Approval first.** No repair runs without an approval record.
- **Baselines.** The agent is compared with repeating the first alert and with statistics alone.

---

## How to run it

```bash
# 1. data stores
docker compose -f docker-compose.dev.yml up -d

# 2. cluster + shop + observability (needs k3d, helm, Docker)
make cluster-up

# 3. the copilot services (two terminals)
uv run uvicorn incident_copilot.api.app:app --port 8000
uv run celery -A incident_copilot.worker.celery_app:celery_app worker --pool=solo

# 4. drive an incident end-to-end
make inject S=payment-errors-01
curl -X POST localhost:8000/alerts -d '{"service":"payment","symptom":"high error rate"}'
#   ...watch GET /incidents/{id} reach awaiting_approval, then:
curl -X POST localhost:8000/incidents/1/approve -d '{"decision":"approved","approver":"demo-user"}'
#   ...incident reaches "resolved" after the executor restarts the pod and verifies recovery.
```

See [ROADMAP.md](../ROADMAP.md) for the build plan and what remains.
