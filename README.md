# Incident Copilot

> An on-call assistant for Kubernetes, tested on a small demo shop. It takes an alert, reads
> metrics, logs and Kubernetes events, and writes a root-cause report. After a person approves,
> a separate component does the repair and checks the result.

[![CI](https://github.com/DevBachani/incident-copilot/actions/workflows/ci.yml/badge.svg)](https://github.com/DevBachani/incident-copilot/actions/workflows/ci.yml)
&nbsp;·&nbsp; Python 3.12 · LangGraph · FastAPI · Celery · Postgres/pgvector · k3d · Prometheus

**This is a learning project, not a production tool.** All faults are injected on purpose into a
five-service demo shop. The accuracy numbers come from **only five faults**.

---

## What works, and what does not

| Part | Status |
|---|---|
| Fault → Prometheus alert | Works on the local cluster |
| Alert → API | **The alert was sent by hand (curl)** in the one full live run. Alertmanager is configured to call the API, but that link was never tested |
| Agent investigation | Works, live and on recordings |
| Approval | **Sent by hand (curl)**, not by an independent person. The API does not verify who the approver is. Slack is not built |
| Repair and check | Worked once live (a restart), with an earlier, weaker check. The current check is covered by automated tests, not by a live run |
| MCP server | Exists, but **the agent does not use it**. The agent calls the same tool functions directly |
| Jaeger traces | The shop sends traces, but **the agent does not read them** |
| Helm chart for the copilot | Passes lint and template checks. **It was never installed on a cluster** |

## How it works

```mermaid
flowchart LR
    alert["alert<br/>(sent by hand so far)"] --> api["API"]
    api --> q["Redis queue"] --> worker["Celery worker"]
    worker --> agent["LangGraph agent<br/>(read-only tools)"]
    agent --> report["root-cause report"]
    report --> human{{"approval<br/>(API call)"}}
    human -->|approved| exec["executor<br/>does the repair"]
    exec --> verify{"repair check"}
    verify -->|verified| done["resolved"]
    verify -->|not verified| person["needs_human<br/>(stays open)"]
```

**The one full live run (2026-11-28):** payment returned errors for 30% of requests. The alert and
the approval were sent by hand. The agent reported `payment / config_error` (the true type is
`application_error`), the executor restarted payment, and the error rate fell below 5%.

**The repair check** measures the signal that triggered the alert (error rate or latency) on both
the service that alerted and the service that was repaired. It needs at least 20 user requests in
the last minute. No traffic or missing data counts as "not verified". An incident that is not
verified stays open and is listed at `GET /incidents?status=needs_human`.

## Results

**The agent does not beat simply repeating the first alert.** Measured on 2026-12-26: five recorded
faults, three agent runs each.

| Method | First answer: service | First answer: service + fault type | Top 3: service |
|---|---|---|---|
| **Agent** | **40%** (6 of 15) | **27%** (4 of 15) | 47% (7 of 15) |
| Repeat the first alert | 40% (2 of 5) | - | 40% (2 of 5) |
| Statistics step alone | 40% (2 of 5) | - | 60% (3 of 5) |
| Random guess | 20% | - | **60%** |

- **Only five faults.** The 95% interval for the agent's 40% is 20% to 64%, and the real uncertainty
  is larger, because three runs on one recording are not independent.
- **Two faults fired no alert** (cart CPU and bad catalog data). The agent answered "no incident" in
  all six of those runs. The alert thresholds were not changed to make them fire.
- **On the three faults that did fire alerts,** the agent named the right service in 6 of 9 runs.
  Repeating the first alert is right for 2 of those 3 faults.
- **Top 3 is weak evidence.** Three random guesses out of five services are right 60% of the time.

Per-fault answers and the method are in [`docs/eval-results.md`](docs/eval-results.md).

### Earlier scores are invalid

All scores published before 2026-12-26 (for example "80% top-3") are invalid. Do not use them.

- **Wrong faults in the recordings.** Two recording jobs overlapped on 2026-12-25 and switched off
  each other's faults. At the last log line of each of the five recordings, the intended fault was
  off. In four of them a different fault was on.
- **The alert gave the answer away.** Every test alert named the faulty service. Repeating that
  name scored 100%; the agent scored 40%.
- **Slow services looked fast.** The shop started its latency timer after the injected delay, so
  only the callers of a slow service looked slow.

The old recordings are kept in [`evals/archive/`](evals/archive/invalid-2026-12-25/README.md), marked invalid.

## What is in the repo

| Area | Where |
|---|---|
| Agent: LangGraph state graph, tool use, validated report | `src/incident_copilot/agent/` |
| Five read-only tools, also offered through an MCP server | `src/incident_copilot/mcp_server/` |
| Statistics step: robust z-score over service metrics | `src/incident_copilot/mcp_server/anomaly/` |
| Evaluation: recordings, replay, baselines, confidence intervals | `evals/`, `src/incident_copilot/replay/` |
| Memory: four repair guides and past incidents in pgvector | `src/incident_copilot/memory/`, `runbooks/` |
| Safety: action allowlist, approver list, repair check | `src/incident_copilot/guardrails/`, `executor/` |
| Service: FastAPI, Celery/Redis, Postgres | `src/incident_copilot/api/`, `worker/`, `db/` |
| Demo shop, faults and monitoring | `shop/`, `faults/`, `infra/` |
| Packaging: Docker, Helm chart, GitHub Actions | `Dockerfile`, `helm/`, `.github/` |

The LLM layer uses Groq and falls back to OpenRouter. More detail: [`docs/architecture.md`](docs/architecture.md).

## Quick start

```bash
# prerequisites: Docker, k3d, helm, uv
uv sync
cp .env.example .env                     # add free Groq and OpenRouter keys
docker compose -f docker-compose.dev.yml up -d
make seed-memory                         # load the repair guides

# evaluate on the saved recordings (no cluster needed)
make eval K=3                            # stops and resumes safely
make baseline                            # compare with methods that use no AI

# or use the live demo shop
make cluster-up
make inject S=payment-errors-01
make diagnose SVC=payment
make clear S=payment-errors-01
make record S=payment-errors-01          # about 21 minutes for one fault
```

Everything runs on free tools and free LLM tiers, on a laptop with 8 GB of RAM.

## Known limitations

- **Five injected faults.** Real incidents are messier, and five faults cannot show true accuracy.
- **No login on the API.** Anyone who can reach it can type an approver's name.
- **One set of permissions.** The Helm chart gives the agent and the executor the same Kubernetes
  rights. The read-only rule is enforced in code only.
- **Logs go to external LLM providers** without removing secrets or personal data first.
- **One small cluster.** No high availability, and the tools are written for the demo shop's metrics.

See [ROADMAP.md](ROADMAP.md) for the original plan. It describes intentions, not finished work.

## License

MIT
