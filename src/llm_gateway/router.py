"""Route a request to its provider chain, falling back on retryable failures."""

from __future__ import annotations

from collections.abc import Mapping

from llm_gateway.circuit import CircuitBreaker
from llm_gateway.log import get_logger
from llm_gateway.metrics import Metrics
from llm_gateway.providers.base import Provider, ProviderError, ProviderResult
from llm_gateway.schemas import ChatRequest

log = get_logger(__name__)


class UnknownModelError(Exception):
    pass


class AllProvidersFailedError(Exception):
    def __init__(self, attempts: list[str]) -> None:
        super().__init__("all providers failed: " + "; ".join(attempts))
        self.attempts = attempts


class Router:
    def __init__(
        self,
        providers: Mapping[str, Provider],
        routes: Mapping[str, list[str]],
        breakers: Mapping[str, CircuitBreaker],
        metrics: Metrics,
    ) -> None:
        self._providers = providers
        self._routes = routes
        self._breakers = breakers
        self._metrics = metrics

    def models(self) -> list[str]:
        return sorted(self._routes)

    async def complete(self, req: ChatRequest) -> ProviderResult:
        chain = self._routes.get(req.model)
        if chain is None:
            raise UnknownModelError(req.model)

        attempts: list[str] = []
        for name in chain:
            breaker = self._breakers[name]
            if not breaker.allow():
                attempts.append(f"{name}: circuit open")
                self._metrics.provider_calls.labels(name, "skipped_open").inc()
                continue
            try:
                response = await self._providers[name].complete(req)
            except ProviderError as exc:
                if exc.retryable:
                    breaker.record_failure()
                else:
                    # The request itself is bad; the provider is healthy.
                    breaker.record_success()
                self._publish_state(name)
                self._metrics.provider_calls.labels(name, "error").inc()
                log.warning("provider_failed", provider=name, error=str(exc))
                if not exc.retryable:
                    raise
                attempts.append(str(exc))
                continue
            breaker.record_success()
            self._publish_state(name)
            self._metrics.provider_calls.labels(name, "ok").inc()
            return ProviderResult(response=response, provider=name)

        raise AllProvidersFailedError(attempts)

    def _publish_state(self, name: str) -> None:
        self._metrics.breaker_state.labels(name).set(int(self._breakers[name].state))
