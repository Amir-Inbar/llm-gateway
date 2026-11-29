# llm-gateway

[![CI](https://github.com/Amir-Inbar/llm-gateway/actions/workflows/ci.yml/badge.svg)](https://github.com/Amir-Inbar/llm-gateway/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-green)](LICENSE)
[![Python 3.12+](https://img.shields.io/badge/python-3.12%2B-blue)](pyproject.toml)

An OpenAI-compatible gateway that sits between your services and LLM providers.
It adds per-key rate limiting, response caching, provider fallback with circuit
breakers, usage accounting and Prometheus metrics, with no client code changes.

![Demo: cache miss then hit, rate limit, usage and metrics](docs/assets/demo.svg)

<sub>A real terminal recording against a local instance using the built-in fake provider ([`docs/assets/demo.cast`](docs/assets/demo.cast)).</sub>

## What it does

- **Drop-in API:** `POST /v1/chat/completions` in the OpenAI format, so existing
  SDKs work by changing `base_url`. Non-streaming for now.
- **Per-key rate limiting:** an atomic token bucket in Redis, shared by every
  replica, with `Retry-After` and `X-RateLimit-*` headers.
- **Caching:** identical `temperature: 0` requests are answered from Redis
  (`X-Cache: HIT`).
- **Fallback:** each model maps to an ordered chain of providers. Timeouts and
  5xx/429 responses fall through to the next one, and circuit breakers stop
  calling a provider that keeps failing.
- **Usage accounting:** every request is recorded in Postgres. `GET /v1/usage`
  returns totals per key.

## Why

Once several services call LLM APIs directly, every team re-implements retries,
quotas and key handling, and nobody can answer "who spent what". A gateway
centralizes those concerns. This project implements the core of one, with each
trade-off written down in an ADR.

## Architecture

```mermaid
flowchart LR
    C[Client] -->|Bearer key| A[Auth]
    A --> RL[Rate limiter] --> CA{Cache?}
    CA -->|hit| OUT[Response]
    CA -->|miss| R[Router + breakers]
    R --> P1[Primary provider]
    R -.fallback.-> P2[Secondary provider]
    P1 --> OUT
    P2 --> OUT
    OUT --> U[Usage record]
    RL <--> REDIS[(Redis)]
    CA <--> REDIS
    A --> PG[(Postgres)]
    U --> PG
```

Each replica is stateless. Rate-limit buckets and cached responses live in
Redis, and keys and usage live in Postgres. A request is authenticated (a
SHA-256 key lookup), charged one token from its key's bucket, served from cache
when it's deterministic, and otherwise routed through the model's provider
chain. Circuit-breaker state is per replica by design (ADR 0003). More detail
and the full module map are in [docs/architecture.md](docs/architecture.md).

## Tech stack

Python 3.12 · FastAPI · httpx · Redis (redis-py asyncio, Lua) · PostgreSQL ·
SQLAlchemy 2 (async) + asyncpg · Alembic · Pydantic Settings · structlog ·
prometheus-client · uv · Ruff · mypy (strict) · pytest · Docker · Helm ·
GitHub Actions

## Quick start

```bash
docker compose up --build -d --wait
KEY=$(docker compose exec -T gateway llm-gateway create-key me | awk -F': ' '/shown once/{print $2}')
curl -s localhost:8080/v1/chat/completions -H "Authorization: Bearer $KEY" \
  -H "Content-Type: application/json" \
  -d '{"model":"fake-model","temperature":0,"messages":[{"role":"user","content":"hi"}]}'
```

The default config routes `fake-model` to a built-in provider that echoes your
message, so this works without any API key. To use a real provider, see
[Configuration](#configuration).

With the OpenAI Python SDK:

```python
from openai import OpenAI

client = OpenAI(base_url="http://localhost:8080/v1", api_key="<gateway key>")
client.chat.completions.create(model="fake-model", messages=[{"role": "user", "content": "hi"}])
```

Checked with the official `openai` Python SDK (3.60): completions, `models.list()`,
and gateway errors surfacing as the SDK's typed exceptions (for example `NotFoundError`).

## Deploy to Kubernetes

```bash
make kind-up          # local cluster
make deploy-local     # build image, load into kind, start Postgres/Redis, helm install
kubectl port-forward svc/gw-llm-gateway 8080:80
```

The chart (`deploy/helm/llm-gateway`) includes:
- a Deployment with startup, liveness and readiness probes, a `preStop` drain
  and a hardened security context (non-root, read-only root filesystem, no
  capabilities)
- a Service, a ConfigMap, a Secret (or `existingSecret`), an HPA, a PDB and an
  optional Ingress
- a pre-install/pre-upgrade **migration Job**

CI runs exactly this flow on a kind cluster for every pull request.

## Configuration

All settings are environment variables (see [`.env.example`](.env.example)).

| Variable | Default | Description |
|---|---|---|
| `LLMGW_DATABASE_URL` | `postgresql+asyncpg://gateway:gateway@localhost:5432/gateway` | Postgres (asyncpg driver) |
| `LLMGW_REDIS_URL` | `redis://localhost:6379/0` | Redis for rate limits and cache |
| `LLMGW_PROVIDERS` | `[{"name":"fake","kind":"fake"}]` | JSON list. `kind` is `openai` (any OpenAI-compatible API: `base_url`, `api_key`, `timeout_s`, `upstream_model`) or `fake` |
| `LLMGW_ROUTES` | `{"fake-model":["fake"]}` | JSON map: model name → ordered provider names |
| `LLMGW_DEFAULT_RATE_LIMIT_RPM` | `60` | Refill rate per key. Keys can override it. |
| `LLMGW_DEFAULT_BURST` | `10` | Bucket size per key. Keys can override it. |
| `LLMGW_CACHE_ENABLED` / `LLMGW_CACHE_TTL_S` | `true` / `3600` | Response cache |
| `LLMGW_BREAKER_FAILURE_THRESHOLD` | `5` | Consecutive retryable failures before a provider is skipped |
| `LLMGW_BREAKER_RESET_TIMEOUT_S` | `30` | Time before a half-open probe |
| `LLMGW_REDIS_MAX_CONNECTIONS` / `LLMGW_REDIS_POOL_TIMEOUT_S` | `50` / `5` | Bounded Redis pool. Callers wait instead of erroring. |
| `LLMGW_LOG_LEVEL` / `LLMGW_LOG_JSON` | `INFO` / `true` | Logging |

Settings are validated at startup. For example, a route that references an
unknown provider stops the process with a clear error.

## Design decisions and trade-offs

| Decision | Alternatives considered | Why | ADR |
|---|---|---|---|
| Token bucket in Redis, one Lua script, Redis clock | In-process limiter, fixed window, sliding log | Correct across replicas and under concurrency, O(1) memory per key, explicit bursts | [0001](docs/adr/0001-redis-token-bucket-in-lua.md) |
| Cache only `temperature == 0`, canonical-hash key | Cache everything, semantic cache | Never changes sampling semantics, and never answers a different question | [0002](docs/adr/0002-cache-only-deterministic-requests.md) |
| In-process circuit breaker per replica | Shared breaker state in Redis | No extra hop and no new failure mode. Costs at most R × N slow calls. | [0003](docs/adr/0003-in-process-circuit-breaker.md) |
| Synchronous usage writes that never fail the request | Fire-and-forget, queue + consumer | Simple and durable enough. A queue is the upgrade path for billing-grade accounting. | [0004](docs/adr/0004-synchronous-usage-writes.md) |

Smaller choices: liveness doesn't check dependencies (a Redis blip shouldn't
restart every pod), but readiness does. API keys are stored only as hashes.
Metrics labels avoid keys and prompts to keep cardinality bounded. The Redis
pool blocks rather than raising, because redis-py's default pool raises
`MaxConnectionsError` under bursts. The concurrency test caught this.

## Testing

```bash
make test               # unit tests (no services)
make compose-up && make test-integration   # + real Redis and Postgres
```

- **Unit:** the breaker state machine (fake clock), cache-key canonicalization,
  config validation, router fallback, and the HTTP provider's error mapping
  (respx).
- **Integration (real Redis + Postgres):** rate-limit correctness, including
  200 concurrent hits on one bucket; the full HTTP flow; fallback opening the
  breaker; 502 when all providers fail; per-key limits; readiness failing when
  Redis is down; migrations; and the CLI.
- **CI:** the above on Python 3.12 and 3.13 with a 90% coverage gate, a Docker
  Compose smoke test, `helm lint` + kubeconform, and a kind deployment with a
  smoke test and a rolling upgrade.

Upstream behaviour is tested against stubbed HTTP responses. This repo doesn't
include tests against live provider APIs, and it hasn't been load-tested.

## Observability

- `GET /metrics`: `llmgw_requests_total{model,status}`,
  `llmgw_request_duration_seconds{model,cached}`,
  `llmgw_provider_calls_total{provider,result}`, `llmgw_cache_total{result}`,
  `llmgw_rate_limited_total`, `llmgw_tokens_total{model,kind}`,
  `llmgw_circuit_state{provider}`
- `GET /healthz` (liveness) and `GET /readyz` (Redis and Postgres)
- JSON logs on stdout with `request_id` (from `X-Request-ID` or generated)

## Roadmap

- Streaming responses (SSE pass-through)
- Token-based budgets per key (not just requests per minute)
- Optional fail-open rate limiting when Redis is unavailable
- Queue-based usage pipeline for billing-grade accounting
- Key management API (today: `llm-gateway create-key` CLI)
- OpenTelemetry tracing

## License

[MIT](LICENSE)
