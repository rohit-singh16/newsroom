from __future__ import annotations

from functools import lru_cache
import re
from typing import Literal
from urllib.parse import urlsplit

from pydantic import Field, PositiveFloat, SecretStr, ValidationInfo, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

LOCAL_DATABASE_URL = (
    "postgresql+asyncpg://newsops:newsops_local_only@127.0.0.1:5432/india_global_news"
)

_AI_MODEL_PATTERNS = {
    "ollama": r"qwen[0-9A-Za-z._:-]{0,155}",
    "gemini": r"gemini-[0-9A-Za-z._-]{1,155}",
    "groq": r"[0-9A-Za-z][0-9A-Za-z._:/-]{0,199}",
}


def _validate_ai_model_for_provider(provider: str, model: str, field_name: str) -> None:
    pattern = _AI_MODEL_PATTERNS.get(provider)
    if pattern is None or re.fullmatch(pattern, model) is None:
        if provider == "ollama":
            raise ValueError(
                f"{field_name} must be a Qwen model tag without whitespace "
                "when AI_PROVIDER=ollama"
            )
        raise ValueError(
            f"{field_name} is not a valid model identifier for AI_PROVIDER={provider}"
        )


class Settings(BaseSettings):
    """Validated application settings loaded from environment or local `.env`."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
        validate_default=True,
    )

    app_name: str = "India Global News API"
    app_env: Literal["local", "test", "staging", "production"] = "local"
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = "INFO"
    api_v1_prefix: str = "/api/v1"
    source_directory_root: str | None = None
    database_url: SecretStr = Field(default=SecretStr(LOCAL_DATABASE_URL), repr=False)
    database_connect_timeout_seconds: PositiveFloat = 3.0
    nats_url: str = "nats://127.0.0.1:4222"
    rss_connect_timeout_seconds: PositiveFloat = 5.0
    rss_read_timeout_seconds: PositiveFloat = 15.0
    rss_max_response_bytes: int = Field(default=5_000_000, ge=1_024, le=20_000_000)
    rss_max_redirects: int = Field(default=3, ge=0, le=5)
    rss_user_agent: str = "IndiaGlobalNewsNewsOps/0.1 (RSS development poller)"
    rss_max_summary_characters: int = Field(default=500, ge=100, le=3_000)
    rss_dedupe_candidate_limit: int = Field(default=2_000, ge=100, le=10_000)
    rss_near_duplicate_candidate_limit: int = Field(default=100, ge=10, le=500)
    rss_near_duplicate_threshold: float = Field(default=0.96, ge=0.80, le=1.0)
    story_merge_window_days: int = Field(default=7, ge=1)
    article_connect_timeout_seconds: PositiveFloat = 5.0
    article_read_timeout_seconds: PositiveFloat = 15.0
    article_max_response_bytes: int = Field(default=5_000_000, ge=1_024, le=20_000_000)
    article_max_redirects: int = Field(default=3, ge=0, le=5)
    article_user_agent: str = "IndiaGlobalNewsNewsOps/0.1 (article extraction worker)"
    ai_provider: Literal["ollama", "gemini", "groq"] = "ollama"
    ai_ollama_base_url: str = "http://127.0.0.1:11434"
    ai_model: str = "qwen3:4b-instruct"
    # Gemini is the primary cloud provider in the deployment template; Ollama
    # remains the default for offline local runs and tests. Groq is the
    # secondary provider but stays disabled until an operator explicitly
    # confirms free credits or an approved spending limit.
    ai_fallback_provider: Literal["none", "groq", "gemini", "ollama"] = "groq"
    ai_fallback_model: str = "openai/gpt-oss-120b"
    ai_groq_enabled: bool = False
    gemini_api_key: SecretStr | None = Field(default=None, repr=False)
    groq_api_key: SecretStr | None = Field(default=None, repr=False)
    ai_preflight_timeout_seconds: PositiveFloat = Field(default=30.0, le=120.0)
    ai_runtime_startup_timeout_seconds: PositiveFloat = Field(default=120.0, le=180.0)
    ai_model_timeout_seconds: PositiveFloat = Field(default=600.0, le=600.0)
    ai_max_tokens: int = Field(default=768, ge=128, le=2_048)
    ai_article_max_tokens: int = Field(default=1_024, ge=768, le=1_536)
    # Newsroom agents: optional per-agent models (default to ai_model) and output budget.
    ai_model_research: str | None = None
    ai_model_writer: str | None = None
    ai_model_editor: str | None = None
    ai_agent_max_tokens: int = Field(default=1_500, ge=512, le=4_000)
    ai_max_evidence_characters: int = Field(default=12_000, ge=100, le=30_000)
    ai_min_evidence_characters: int = Field(default=80, ge=1, le=2_000)
    rate_limit_auth_per_minute: int = Field(default=30, ge=0, le=10_000)
    rate_limit_write_per_minute: int = Field(default=240, ge=0, le=100_000)
    rate_limit_backend: Literal["auto", "memory", "postgres"] = "auto"
    cors_allowed_origins: list[str] = Field(default_factory=list)
    local_demo_enabled: bool = False
    local_demo_ai_timeout_seconds: PositiveFloat = Field(default=240.0, le=300.0)
    local_demo_ai_max_tokens: int = Field(default=280, ge=220, le=280)
    editorial_read_token: SecretStr | None = Field(default=None, repr=False)
    editorial_write_token: SecretStr | None = Field(default=None, repr=False)
    editorial_editor_identity: str | None = None
    reader_session_secret: SecretStr | None = Field(default=None, repr=False)
    editorial_session_secret: SecretStr | None = Field(default=None, repr=False)
    editorial_session_max_hours: int = Field(default=8, ge=1, le=72)
    editorial_session_idle_minutes: int = Field(default=60, ge=5, le=720)

    @model_validator(mode="after")
    def reject_local_service_defaults_outside_local(self) -> Settings:
        if self.local_demo_enabled and self.app_env != "local":
            raise ValueError("local demo generation/publication can only be enabled when app_env is local")
        if self.app_env in {"staging", "production"}:
            if self.database_url.get_secret_value() == LOCAL_DATABASE_URL:
                raise ValueError("staging and production require an explicit database_url")
            if urlsplit(self.nats_url).hostname in {"localhost", "127.0.0.1", "::1"}:
                raise ValueError("staging and production require an explicit non-local nats_url")
        return self

    @field_validator("database_url")
    @classmethod
    def validate_database_url(cls, value: SecretStr) -> SecretStr:
        parsed = urlsplit(value.get_secret_value())
        if parsed.scheme != "postgresql+asyncpg":
            raise ValueError("database_url must use the postgresql+asyncpg driver")
        if not parsed.hostname or not parsed.path.strip("/"):
            raise ValueError("database_url must include a host and database name")
        return value

    @field_validator("api_v1_prefix")
    @classmethod
    def validate_api_v1_prefix(cls, value: str) -> str:
        if not value.startswith("/") or value.endswith("/"):
            raise ValueError("api_v1_prefix must start with '/' and have no trailing slash")
        return value

    @field_validator("nats_url")
    @classmethod
    def validate_nats_url(cls, value: str) -> str:
        parsed = urlsplit(value)
        if parsed.scheme not in {"nats", "tls"} or not parsed.hostname:
            raise ValueError("nats_url must be a valid nats:// or tls:// URL")
        return value

    @field_validator("rss_user_agent")
    @classmethod
    def validate_rss_user_agent(cls, value: str) -> str:
        if not value.strip() or "\r" in value or "\n" in value:
            raise ValueError("rss_user_agent must be non-empty and contain no line breaks")
        return value

    @field_validator("article_user_agent")
    @classmethod
    def validate_article_user_agent(cls, value: str) -> str:
        if not value.strip() or "\r" in value or "\n" in value:
            raise ValueError("article_user_agent must be non-empty and contain no line breaks")
        return value

    @field_validator("ai_ollama_base_url")
    @classmethod
    def validate_ai_ollama_base_url(cls, value: str, info: ValidationInfo) -> str:
        parsed = urlsplit(value)
        allowed_hosts = {"localhost", "127.0.0.1", "::1"}
        if info.data.get("app_env") == "local":
            # Docker Desktop exposes the host loopback interface under this name so
            # the local Compose API can reach an Ollama process running on the host.
            allowed_hosts.add("host.docker.internal")
        if (
            parsed.scheme != "http"
            or parsed.hostname not in allowed_hosts
            or parsed.username is not None
            or parsed.password is not None
            or parsed.query
            or parsed.fragment
            or parsed.path not in {"", "/", "/v1"}
        ):
            raise ValueError(
                "ai_ollama_base_url must be a loopback Ollama base URL without a path"
            )
        try:
            _ = parsed.port
        except ValueError as error:
            raise ValueError("ai_ollama_base_url must use a valid local port") from error
        # Accept the old configured OpenAI-compatible suffix and normalize it
        # in memory; the native Ollama endpoints live under the service root.
        if parsed.path == "/v1":
            return value[: -len("/v1")].rstrip("/")
        return value.rstrip("/")

    @model_validator(mode="after")
    def validate_ai_provider_models(self) -> Settings:
        _validate_ai_model_for_provider(self.ai_provider, self.ai_model, "ai_model")
        for field_name in ("ai_model_research", "ai_model_writer", "ai_model_editor"):
            value = getattr(self, field_name)
            if value is not None:
                _validate_ai_model_for_provider(self.ai_provider, value, field_name)
        if self.ai_fallback_provider != "none":
            _validate_ai_model_for_provider(
                self.ai_fallback_provider, self.ai_fallback_model, "ai_fallback_model"
            )
        return self

    @field_validator("cors_allowed_origins")
    @classmethod
    def validate_cors_allowed_origins(cls, value: list[str]) -> list[str]:
        cleaned: list[str] = []
        for origin in value:
            candidate = origin.strip().rstrip("/")
            parsed = urlsplit(candidate)
            if candidate == "*" or parsed.scheme not in {"http", "https"} or not parsed.netloc:
                raise ValueError("cors_allowed_origins must be explicit http(s) origins, never '*'")
            if parsed.path or parsed.query or parsed.fragment:
                raise ValueError("cors_allowed_origins entries must be origins without paths")
            if candidate not in cleaned:
                cleaned.append(candidate)
        return cleaned

    @field_validator("editorial_read_token", "editorial_write_token", "reader_session_secret", "editorial_session_secret")
    @classmethod
    def validate_local_auth_secret(cls, value: SecretStr | None) -> SecretStr | None:
        if value is not None and len(value.get_secret_value()) < 32:
            raise ValueError("local authentication secrets must contain at least 32 characters")
        return value


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return the process-wide validated settings instance."""

    return Settings()
