"""Response cache for deterministic requests.

Only requests with ``temperature == 0`` are cached: for anything else the
caller asked for sampling, and returning a stored answer would silently change
the semantics of the API.
"""

from __future__ import annotations

import hashlib
import json

from redis.asyncio import Redis

from llm_gateway.schemas import ChatRequest, ChatResponse


def is_cacheable(req: ChatRequest) -> bool:
    return req.temperature == 0 and not req.stream


def cache_key(req: ChatRequest) -> str:
    """Stable key over every field that affects the answer.

    ``sort_keys`` plus fixed separators makes the JSON canonical, so the same
    request always hashes the same regardless of client field order.
    """
    payload = req.model_dump(include={"model", "messages", "temperature", "max_tokens", "top_p"})
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return "cache:chat:" + hashlib.sha256(canonical.encode()).hexdigest()


class ResponseCache:
    def __init__(self, redis: Redis, ttl_s: int) -> None:
        self._redis = redis
        self._ttl_s = ttl_s

    async def get(self, req: ChatRequest) -> ChatResponse | None:
        raw = await self._redis.get(cache_key(req))
        return ChatResponse.model_validate_json(raw) if raw else None

    async def set(self, req: ChatRequest, resp: ChatResponse) -> None:
        await self._redis.set(cache_key(req), resp.model_dump_json(), ex=self._ttl_s)
