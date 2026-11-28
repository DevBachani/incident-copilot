# Incident Copilot — Architecture

An automated on-call engineer for Kubernetes. When a service breaks, it investigates
the way a human would — reads metrics, logs, traces and cluster events — writes a
root-cause report, and (after a human approves) performs the fix and verifies recovery.

> **What this is / isn't.** This is a *complete, working* demonstration of the whole
> incident lifecycle, built with production *practices* (queue, DB, approval, guardrails,
> CI). It is not commercial-scale (no HA / multi-region). That's a deliberate scope, not
> a missing feature.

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
      mcp["MCP tool server<br/>(read-only tools)"]
      exec["Executor<br/>(approved writes only)"]
      db[("Postgres<br/>incidents, runs,<br/>approvals, actions")]

      api --> q --> worker --> agent --> mcp
      worker --> db
      api --> exec
    end

    am -- "webhook" --> api
    agent -- "reads" --> prom & jaeger
    mcp -- "reads" --> prom & jaeger & shop
    exec -- "writes (kubectl)" --> shop
    human(["on-call human"]) -- "approve / reject (Slack or API)" --> api
```

---

## End-to-end flow (what runs on a real incident)

1. **Fault** is injected into a shop service (or happens for real).
2. **Alertmanager** sees the error rate rise and POSTs a webhook to the **API** (`/alerts`).
3. The **API** validates + deduplicates the alert, creates an **incident** row, and enqueues a job.
4. A **Celery worker** picks up the job and starts the **agent**.
5. The **agent** investigates: it calls `detect_anomalies` first (cheap statistics point it at the
   suspicious service), then verifies with `service_health`, `pod_logs`, `query_metrics`,
   `k8s_events` — looping until it can name the root cause (capped at 8 tool calls).
6. It writes a **validated report** (root-cause service + category + ranked hypotheses +
   recommended action + confidence). Incident → `awaiting_approval`, with a pending approval.
7. A **human approves** (Slack button, or `POST /incidents/{id}/approve`). The approver is checked
   against an allowlist.
8. The **executor** (separate component, narrow permissions) maps the recommendation to an
   allowlisted action and performs it (`kubectl rollout restart/undo/scale`).
9. It **verifies recovery** (error rate over a recent window drops). Incident → `resolved` /
   `failed` / `escalated`.
10. Everything is persisted in **Postgres**.

---

## Components

| Component | Code | Responsibility |
|---|---|---|
| Mini-shop | `shop/` | 5 instrumented FastAPI services + loadgen; injectable faults |
| Observability | `infra/observability/` | Prometheus + Alertmanager + Jaeger (Loki/Grafana deferred) |
| Fault injector | `faults/` | Turns faults on/off via `/admin/faults`; records ground truth |
| MCP tool server | `src/incident_copilot/mcp_server/` | 5 typed, token-capped, **read-only** tools |
| Anomaly detector | `…/mcp_server/anomaly/` | Robust z-score (median/MAD) + magnitude floors |
| LLM router | `…/llm/` | LiteLLM across Groq→Gemini→OpenRouter, backoff + budget |
| Agent | `…/agent/` | LangGraph state graph: triage → investigate loop → report |
| Record/replay | `…/replay/` | Capture tool outputs; replay with the cluster off |
| API | `…/api/` | Alert webhook, incident API, approval endpoint |
| Worker | `…/worker/` | Celery jobs: diagnose, execute_action |
| Guardrails | `…/guardrails/` | Action allowlist + resolution, approver allowlist |
| Executor | `…/executor/` | Performs approved actions, verifies recovery |
| Database | `…/db/` | SQLAlchemy models + session |
| Eval harness | `evals/` | Scenarios × k in replay → accuracy (Wilson CI), pass^k |

---

## Key design decisions (and why)

- **State graph, not a free-form loop.** Predictable, testable, and pausable for human approval.
- **Read/write separation.** The agent can only *read* (MCP tools); all writes go through the
  executor, only after an approval record exists. The brain and the hands are different processes
  with different permissions.
- **Tools via MCP.** Tools are typed, token-capped, and reusable — tested independently of the agent.
- **Statistics before the LLM.** A cheap anomaly scan points the agent at the suspicious service
  first, saving tool calls and tokens.
- **Record/replay.** Most development and all CI evals run against recorded tool outputs — fast,
  deterministic, free, and RAM-light (no cluster needed).
- **Provider-agnostic LLM layer.** Automatic fallback survives free-tier limits (proven live: Groq
  ran out mid-run and it finished on OpenRouter).
- **Human-in-the-loop.** No write action ever executes without an allowlisted approver's sign-off.
- **Honest evaluation.** Accuracy is reported with Wilson confidence intervals and pass^k, because
  a 5–30 scenario suite is a small sample.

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
