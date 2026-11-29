# Changelog

The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and
the project uses [Semantic Versioning](https://semver.org/).

## [0.1.0] - 2026-11-28

### Added
- OpenAI-compatible `POST /v1/chat/completions` (non-streaming), `GET /v1/models`,
  `GET /v1/usage`.
- API keys stored as SHA-256 hashes, with per-key rate limit overrides.
- Redis token-bucket rate limiting (atomic Lua, Redis clock).
- Redis response cache for `temperature == 0` requests.
- Provider routing with ordered fallback and per-provider circuit breakers.
  OpenAI-compatible and fake providers.
- Postgres usage accounting with Alembic migrations.
- `/healthz`, `/readyz`, Prometheus `/metrics`, JSON logs with request IDs,
  graceful shutdown.
- Multi-stage non-root Docker image, docker-compose stack, Helm chart (migration
  hook, probes, HPA, PDB, optional Ingress), Makefile, CI (lint, type-check,
  tests on 3.12/3.13, compose smoke test, helm lint + kubeconform, kind
  deploy) and GHCR release workflow.
