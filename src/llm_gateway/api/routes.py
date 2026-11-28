from __future__ import annotations

import time

from fastapi import APIRouter, Response
from fastapi.responses import JSONResponse, PlainTextResponse
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest

from llm_gateway.api.deps import ApiKeyDep, ServicesDep
from llm_gateway.api.errors import GatewayError
from llm_gateway.cache import is_cacheable
from llm_gateway.db import ApiKey, UsageRecord
from llm_gateway.log import get_logger
from llm_gateway.providers.base import ProviderError
from llm_gateway.router import AllProvidersFailedError, UnknownModelError
from llm_gateway.schemas import ChatRequest, ChatResponse, UsageSummary
from llm_gateway.services import Services

log = get_logger(__name__)
router = APIRouter()


@router.get("/healthz", include_in_schema=False)
async def healthz() -> dict[str, str]:
    """Liveness: the process is up. Deliberately checks no dependencies."""
    return {"status": "ok"}


@router.get("/readyz", include_in_schema=False)
async def readyz(services: ServicesDep) -> JSONResponse:
    """Readiness: Redis and Postgres both answer."""
    checks: dict[str, str] = {}
    try:
        await services.redis.ping()
        checks["redis"] = "ok"
    except Exception as exc:
        checks["redis"] = f"error: {type(exc).__name__}"
    try:
        await services.db.ping()
        checks["postgres"] = "ok"
    except Exception as exc:
        checks["postgres"] = f"error: {type(exc).__name__}"
    ready = all(v == "ok" for v in checks.values())
    return JSONResponse({"ready": ready, "checks": checks}, status_code=200 if ready else 503)


@router.get("/metrics", include_in_schema=False)
async def metrics(services: ServicesDep) -> PlainTextResponse:
    return PlainTextResponse(
        generate_latest(services.metrics.registry), media_type=CONTENT_TYPE_LATEST
    )


@router.get("/v1/models")
async def list_models(services: ServicesDep, _: ApiKeyDep) -> dict[str, object]:
    return {
        "object": "list",
        "data": [{"id": m, "object": "model"} for m in services.router.models()],
    }


@router.get("/v1/usage", response_model=UsageSummary)
async def usage(services: ServicesDep, key: ApiKeyDep) -> UsageSummary:
    summary = await services.db.usage_summary(key)
    return UsageSummary(key_name=key.name, **summary)


@router.post("/v1/chat/completions", response_model=ChatResponse)
async def chat_completions(
    req: ChatRequest, response: Response, services: ServicesDep, key: ApiKeyDep
) -> ChatResponse:
    started = time.perf_counter()
    m = services.metrics
    if req.stream:
        raise GatewayError(
            400, "Streaming is not supported yet", "invalid_request_error", "stream_unsupported"
        )

    rpm = key.rate_limit_rpm or services.settings.default_rate_limit_rpm
    burst = key.burst or services.settings.default_burst
    rl = await services.limiter.hit(f"key:{key.id}", rpm=rpm, burst=burst)
    response.headers["X-RateLimit-Limit"] = str(rl.limit)
    response.headers["X-RateLimit-Remaining"] = str(rl.remaining)
    if not rl.allowed:
        m.rate_limited.inc()
        m.requests.labels(req.model, "429").inc()
        await _record(services, key, req, None, 429, False, None, started)
        raise GatewayError(
            429,
            "Rate limit exceeded",
            "rate_limit_error",
            "rate_limited",
            headers={
                "Retry-After": str(max(rl.retry_after_s, 1)),
                "X-RateLimit-Limit": str(rl.limit),
                "X-RateLimit-Remaining": "0",
            },
        )

    use_cache = services.settings.cache_enabled and is_cacheable(req)
    if use_cache:
        cached = await services.cache.get(req)
        if cached is not None:
            m.cache.labels("hit").inc()
            response.headers["X-Cache"] = "HIT"
            m.requests.labels(req.model, "200").inc()
            m.latency.labels(req.model, "true").observe(time.perf_counter() - started)
            await _record(services, key, req, None, 200, True, cached, started)
            return cached
        m.cache.labels("miss").inc()
        response.headers["X-Cache"] = "MISS"

    try:
        result = await services.router.complete(req)
    except UnknownModelError:
        m.requests.labels("unknown", "404").inc()
        raise GatewayError(
            404,
            f"Model {req.model!r} is not routed by this gateway",
            "invalid_request_error",
            "model_not_found",
        ) from None
    except ProviderError as exc:  # non-retryable: the upstream rejected the request itself
        m.requests.labels(req.model, "400").inc()
        await _record(services, key, req, None, 400, False, None, started)
        raise GatewayError(400, str(exc), "invalid_request_error", "upstream_rejected") from None
    except AllProvidersFailedError as exc:
        m.requests.labels(req.model, "502").inc()
        await _record(services, key, req, None, 502, False, None, started)
        raise GatewayError(502, str(exc), "upstream_error", "all_providers_failed") from None

    if use_cache:
        await services.cache.set(req, result.response)
    response.headers["X-Provider"] = result.provider
    m.requests.labels(req.model, "200").inc()
    m.latency.labels(req.model, "false").observe(time.perf_counter() - started)
    m.tokens.labels(req.model, "prompt").inc(result.response.usage.prompt_tokens)
    m.tokens.labels(req.model, "completion").inc(result.response.usage.completion_tokens)
    await _record(services, key, req, result.provider, 200, False, result.response, started)
    return result.response


async def _record(
    services: Services,
    key: ApiKey,
    req: ChatRequest,
    provider: str | None,
    status: int,
    cached: bool,
    resp: ChatResponse | None,
    started: float,
) -> None:
    usage = resp.usage if resp is not None and not cached else None
    record = UsageRecord(
        api_key_id=key.id,
        model=req.model,
        provider=provider,
        status_code=status,
        cached=cached,
        prompt_tokens=usage.prompt_tokens if usage else 0,
        completion_tokens=usage.completion_tokens if usage else 0,
        latency_ms=int((time.perf_counter() - started) * 1000),
    )
    try:
        await services.db.record_usage(record)
    except Exception:
        log.exception("usage_record_failed", key_id=key.id)
