# Incident Copilot

> An **autonomous on-call engineer for Kubernetes**. It receives an alert, investigates the
> live cluster on its own (metrics, logs, traces, K8s events) through a custom MCP tool server,
> ranks root-cause hypotheses with evidence, and — after a human approves — performs the fix
> and verifies recovery. Built entirely on free resources, on an 8 GB laptop.

[![CI](https://github.com/DevBachani/incident-copilot/actions/workflows/ci.yml/badge.svg)](https://github.com/DevBachani/incident-copilot/actions/workflows/ci.yml)
&nbsp;·&nbsp; Python 3.12 · LangGraph · MCP · FastAPI · Celery · Postgres/pgvector · k3d · Prometheus · Helm

> **Honest framing (read this).** This is a **rigorously evaluated engineering demonstration**,
> not a production incident tool. The commercial category is mature (Resolve AI, Cleric, Datadog
> Bits AI SRE, PagerDuty SRE Agent). The goal here is to prove agent engineering done *well* —
> with real, honest numbers — not to compete with those products. Ground truth is synthetic by
> design (faults are injected), so reported accuracy measures that controlled case.

---

## What it does

The full incident lifecycle runs end to end — **proven live**:

```mermaid
flowchart LR
    fault["injected fault"] --> alert["Prometheus alert"]
    alert -->|webhook| api["API"]
    api --> q["Redis queue"] --> worker["Celery worker"]
    worker --> agent["LangGraph agent<br/>(investigates via MCP tools)"]
    agent --> report["root-cause report"]
    report --> human{{"human approves<br/>(Slack / API)"}}
    human -->|approved| exec["executor<br/>performs fix"]
    exec --> verify["verify recovery"] --> done["resolved"]
```

Example (real run): a payment service is injected with a 30% error rate → Prometheus fires →
the agent investigates, reports `payment / application_error` with evidence → a human approves →
the executor restarts the deployment → error rate drops → **incident resolved**, autonomously.

## Results (honest)

Measured against injected faults with known ground truth, in deterministic **replay** mode,
reported with **Wilson 95% confidence intervals** — see [`docs/eval-results.md`](docs/eval-results.md):

| Metric (5 scenarios, k=1) | Value |
|---|---|
| **Service localization** (rank-1 / top-3) | **40% / 80%** |
| Top-3 (service + exact category) | 60% |
| pass^k · fixture-miss | 3/5 · 0.23 |

The breakdown is the point — the agent **localizes the service** well (80% top-3), while the
exact **category** drifts (an injected error flag is arguably `config_error` *or*
`application_error`), and the one clear miss is a hard "find the origin" dependency case.
Small sample on a free-tier budget, so intervals are wide by design. Honesty about this is
deliberate — see the full breakdown and the debugging story in `docs/eval-results.md`.

## What this demonstrates

| Area | Where |
|---|---|
| **Agentic AI** — LangGraph state graph, tool use, context engineering | `src/.../agent/` |
| **MCP** — a custom tool server (5 typed, token-capped, read-only tools) | `src/.../mcp_server/` |
| **LLM evaluation** — record/replay, resumable harness, Wilson CIs, pass^k | `evals/` |
| **RAG / vector search** — runbooks + past incidents in pgvector (local CPU embeddings) | `src/.../memory/` |
| **Classical ML** — robust-z-score anomaly detection over service metrics | `src/.../mcp_server/anomaly/` |
| **Guardrails & safety** — read/write separation, approver allowlist, human-in-the-loop | `src/.../guardrails/`, `executor/` |
| **Backend** — FastAPI, Celery/Redis queue, Postgres + Alembic-ready schema | `src/.../api/`, `worker/`, `db/` |
| **Observability** — OpenTelemetry, Prometheus, Jaeger, Alertmanager | `shop/`, `infra/` |
| **MLOps / DevOps** — Docker, Helm, k3d, GitHub Actions CI/CD, SBOM, supply-chain hygiene | `Dockerfile`, `helm/`, `.github/` |
| **Provider-agnostic LLM layer** — LiteLLM, Groq→Gemini→OpenRouter fallback + pacing | `src/.../llm/` |

## Architecture

The system under test (a 5-service "mini-shop" + observability) and the copilot (agent, tools,
API/queue/worker, executor, memory) — see [`docs/architecture.md`](docs/architecture.md) for the
full diagram, component table, and design decisions.

## Quick start

```bash
# 0. prerequisites: Docker, k3d, helm, uv
uv sync                                  # install deps
cp .env.example .env                     # paste free API keys (Groq / Gemini / OpenRouter)
uv run python scripts/verify_llm.py      # confirm providers + tool calling

# 1. data stores + cluster + mini-shop + observability
docker compose -f docker-compose.dev.yml up -d
make cluster-up

# 2. drive one incident end to end
make inject S=payment-errors-01          # inject a fault
make diagnose SVC=payment                # run the agent live
make eval K=1                            # evaluate against ground truth (resumable)
```

See [ROADMAP.md](ROADMAP.md) for the full build plan and what remains.

## Built for ₹0 on an 8 GB laptop

Every component is free/open-source: k3d (k3s in Docker), Prometheus/Jaeger/Grafana, Postgres,
Redis, local CPU embeddings (fastembed), and free LLM tiers (Groq, Gemini, OpenRouter) behind a
fallback layer. Development happens mostly in **replay mode** (cluster stopped) to fit the RAM
budget. Hitting — and engineering around — real free-tier rate limits is part of the story.

## Known limitations

- **Synthetic ground truth** — faults are injected; real RCA is harder (unknown faults, noise).
- **Small eval sample & thin fixtures** — numbers are a floor; a clean full-suite run is pending.
- **Not commercial-scale** — single cluster, no HA/multi-region. Production *practices*, not scale.

## License

MIT
