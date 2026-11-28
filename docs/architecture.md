# Architecture

```mermaid
flowchart LR
    C[Client<br/>OpenAI SDK / curl] -->|POST /v1/chat/completions<br/>Bearer key| GW

    subgraph GW[llm-gateway replica]
        A[Auth<br/>SHA-256 key lookup] --> RL[Rate limiter<br/>token bucket]
        RL --> CA{Cacheable?<br/>temperature = 0}
        CA -->|hit| RESP[Response]
        CA -->|miss / no| R[Router]
        R --> B1[Breaker: primary] --> P1[Provider: OpenAI-compatible]
        R -.fallback.-> B2[Breaker: secondary] --> P2[Provider: ...]
        P1 --> RESP
        P2 --> RESP
        RESP --> U[Usage record]
    end

    RL <-->|Lua script| REDIS[(Redis)]
    CA <-->|GET / SET + TTL| REDIS
    A --> PG[(Postgres)]
    U --> PG
    P1 -->|HTTPS| UP1[[Upstream LLM API]]
    P2 -->|HTTPS| UP2[[Another upstream]]
    PROM[Prometheus] -->|/metrics| GW
```

## Request path

1. **Auth:** the bearer key is hashed (SHA-256) and looked up in Postgres. Only
   hashes are stored. The plaintext is shown once by `llm-gateway create-key`.
2. **Rate limit:** an atomic Lua token bucket in Redis, per key, using Redis's
   clock ([ADR 0001](adr/0001-redis-token-bucket-in-lua.md)). Responses carry
   `X-RateLimit-Limit` / `-Remaining`. A 429 adds `Retry-After`.
3. **Cache:** only `temperature == 0` requests, keyed by a canonical hash
   ([ADR 0002](adr/0002-cache-only-deterministic-requests.md)).
4. **Route:** the model name maps to an ordered provider chain. Each provider
   sits behind a circuit breaker. Retryable failures (timeouts, connection
   errors, 429/5xx) fall through to the next provider. A 400 is returned as-is
   ([ADR 0003](adr/0003-in-process-circuit-breaker.md)).
5. **Account:** one usage row per request, written inline. A failed write never
   fails the request ([ADR 0004](adr/0004-synchronous-usage-writes.md)).

## Modules

| Module | Responsibility |
|---|---|
| `config.py` | Typed settings from `LLMGW_*` env vars, cross-validated (routes must reference known providers) |
| `ratelimit.py` | Lua token bucket |
| `cache.py` | Cacheability rule, canonical key, Redis storage |
| `circuit.py` | Breaker state machine with an injectable clock |
| `router.py` | Provider chain, fallback, breaker bookkeeping, metrics |
| `providers/` | `OpenAICompatProvider` (httpx) and a deterministic `FakeProvider` |
| `db.py` | SQLAlchemy 2 async models, key hashing, usage aggregation |
| `services.py` | Builds long-lived clients once (bounded Redis pool, DB engine, providers) |
| `api/` | FastAPI routes, auth dependency, OpenAI-style errors |
| `app.py` | App factory, lifespan (startup and graceful shutdown), request-ID middleware |

## Operations

- **Health:** `/healthz` (liveness, no dependency checks, so a Redis outage
  doesn't restart every pod) and `/readyz` (Redis + Postgres, 503 when either is
  down, so traffic shifts away instead).
- **Metrics:** requests by model/status, latency histogram (cached vs not),
  provider calls by result, cache hits/misses, rate-limited count, tokens,
  breaker state. No API keys or prompts in labels.
- **Logs:** one JSON object per line on stdout (app *and* uvicorn), with a
  `request_id` taken from `X-Request-ID` or generated.
- **Shutdown:** on SIGTERM uvicorn stops accepting connections and drains
  in-flight requests (20 s), then the lifespan closes the HTTP, Redis and DB
  pools. In Kubernetes a `preStop` sleep keeps the pod serving while it's
  removed from Service endpoints.
- **Migrations:** Alembic, run by a Helm `pre-install`/`pre-upgrade` hook Job,
  so schema changes land before new pods start. A failed migration aborts the
  release.
