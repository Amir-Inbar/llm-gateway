"""Typed configuration loaded from environment variables (12-factor)."""

from __future__ import annotations

from functools import lru_cache
from typing import Literal

from pydantic import BaseModel, Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class ProviderConfig(BaseModel):
    """One upstream provider.

    ``kind="openai"`` talks to any OpenAI-compatible ``/v1/chat/completions``
    endpoint (OpenAI, vLLM, Ollama, LiteLLM...). ``kind="fake"`` is a
    deterministic in-process provider for local development and tests.
    """

    name: str
    kind: Literal["openai", "fake"]
    base_url: str | None = None
    api_key: SecretStr | None = None
    timeout_s: float = Field(default=30.0, gt=0)
    # Optional model name override sent upstream (e.g. route "chat" -> "gpt-4o-mini").
    upstream_model: str | None = None

    @model_validator(mode="after")
    def _openai_needs_url(self) -> ProviderConfig:
        if self.kind == "openai" and not self.base_url:
            raise ValueError(f"provider {self.name!r}: kind 'openai' requires base_url")
        return self


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="LLMGW_", env_file=".env", extra="ignore")

    env: Literal["dev", "test", "prod"] = "dev"
    log_level: str = "INFO"
    log_json: bool = True

    database_url: str = "postgresql+asyncpg://gateway:gateway@localhost:5432/gateway"
    redis_url: str = "redis://localhost:6379/0"
    # Bounded pool: under a burst, callers wait up to redis_pool_timeout_s for a
    # free connection instead of failing (redis-py's default pool raises).
    redis_max_connections: int = Field(default=50, ge=1)
    redis_pool_timeout_s: float = Field(default=5.0, gt=0)

    # Providers and routes are JSON so they fit in a single env var / ConfigMap key.
    providers: list[ProviderConfig] = Field(
        default_factory=lambda: [ProviderConfig(name="fake", kind="fake")]
    )
    # model name requested by clients -> ordered list of provider names (first = primary)
    routes: dict[str, list[str]] = Field(default_factory=lambda: {"fake-model": ["fake"]})

    cache_enabled: bool = True
    cache_ttl_s: int = Field(default=3600, ge=1)

    # Default per-key limits; individual keys can override them in the database.
    default_rate_limit_rpm: int = Field(default=60, ge=1)
    default_burst: int = Field(default=10, ge=1)

    breaker_failure_threshold: int = Field(default=5, ge=1)
    breaker_reset_timeout_s: float = Field(default=30.0, gt=0)

    @field_validator("routes")
    @classmethod
    def _routes_not_empty(cls, v: dict[str, list[str]]) -> dict[str, list[str]]:
        for model, chain in v.items():
            if not chain:
                raise ValueError(f"route {model!r} has no providers")
        return v

    @model_validator(mode="after")
    def _routes_reference_known_providers(self) -> Settings:
        known = {p.name for p in self.providers}
        if len(known) != len(self.providers):
            raise ValueError("provider names must be unique")
        for model, chain in self.routes.items():
            missing = [p for p in chain if p not in known]
            if missing:
                raise ValueError(f"route {model!r} references unknown providers: {missing}")
        return self


@lru_cache
def get_settings() -> Settings:
    return Settings()
