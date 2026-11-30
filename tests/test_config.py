from __future__ import annotations

import pytest
from pydantic import SecretStr, ValidationError

from india_global_news_api.core.config import LOCAL_DATABASE_URL, Settings


def test_settings_use_safe_local_defaults() -> None:
    settings = Settings(_env_file=None)

    assert settings.app_env == "local"
    assert settings.database_url == SecretStr(LOCAL_DATABASE_URL)
    assert "newsops_local_only" not in repr(settings)


def test_settings_load_environment_variables(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(
        "DATABASE_URL",
        "postgresql+asyncpg://demo:local_only@127.0.0.1:5432/demo_db",
    )
    monkeypatch.setenv("APP_ENV", "test")
    monkeypatch.setenv("LOG_LEVEL", "DEBUG")

    settings = Settings(_env_file=None)

    assert settings.app_env == "test"
    assert settings.log_level == "DEBUG"
    assert settings.database_url.get_secret_value().endswith("/demo_db")


def test_settings_reject_non_async_postgresql_driver() -> None:
    with pytest.raises(ValidationError, match=r"postgresql\+asyncpg"):
        Settings(_env_file=None, database_url="postgresql://user:pass@localhost/news")


def test_settings_reject_invalid_nats_url() -> None:
    with pytest.raises(ValidationError, match="nats:// or tls://"):
        Settings(_env_file=None, nats_url="http://localhost:4222")


def test_settings_reject_invalid_api_prefix() -> None:
    with pytest.raises(ValidationError, match="api_v1_prefix"):
        Settings(_env_file=None, api_v1_prefix="api/v1/")


def test_non_local_environment_rejects_local_service_defaults() -> None:
    with pytest.raises(ValidationError, match="explicit database_url"):
        Settings(_env_file=None, app_env="production")

    with pytest.raises(ValidationError, match="only be enabled"):
        Settings(
            _env_file=None,
            app_env="production",
            database_url="postgresql+asyncpg://user:password@db.example/news",
            nats_url="nats://nats.example:4222",
            local_demo_enabled=True,
        )


def test_rss_fetch_settings_are_bounded() -> None:
    with pytest.raises(ValidationError):
        Settings(_env_file=None, rss_max_response_bytes=500)

    with pytest.raises(ValidationError):
        Settings(_env_file=None, rss_max_redirects=10)


def test_story_merge_window_defaults_to_seven_days_and_rejects_nonpositive_values() -> None:
    assert Settings(_env_file=None).story_merge_window_days == 7

    with pytest.raises(ValidationError, match="story_merge_window_days"):
        Settings(_env_file=None, story_merge_window_days=0)


def test_article_fetch_limits_are_bounded_and_user_agent_is_validated() -> None:
    with pytest.raises(ValidationError):
        Settings(_env_file=None, article_max_response_bytes=512)

    with pytest.raises(ValidationError):
        Settings(_env_file=None, article_max_redirects=6)

    with pytest.raises(ValidationError, match="article_user_agent"):
        Settings(_env_file=None, article_user_agent="agent\nInjected: header")


def test_ai_settings_are_local_qwen_only_and_bounded() -> None:
    settings = Settings(_env_file=None)
    assert settings.ai_provider == "ollama"
    assert settings.ai_ollama_base_url == "http://127.0.0.1:11434"
    assert settings.ai_model == "qwen3:4b-instruct"
    assert settings.ai_runtime_startup_timeout_seconds == 120.0
    assert settings.ai_model_timeout_seconds == 600.0
    assert settings.ai_max_tokens == 768
    assert settings.ai_article_max_tokens == 1_024

    with pytest.raises(ValidationError, match="ai_provider"):
        Settings(_env_file=None, ai_provider="openai")

    with pytest.raises(ValidationError, match="loopback Ollama"):
        Settings(_env_file=None, ai_ollama_base_url="https://api.example.com/v1")

    # Older local .env files used the OpenAI-compatible path. Settings normalize
    # it to the service root for the native /api/chat adapter.
    assert Settings(_env_file=None, ai_ollama_base_url="http://localhost:11434/v1").ai_ollama_base_url == "http://localhost:11434"
    assert Settings(
        _env_file=None, app_env="local", ai_ollama_base_url="http://host.docker.internal:11434"
    ).ai_ollama_base_url == "http://host.docker.internal:11434"

    with pytest.raises(ValidationError, match="loopback Ollama"):
        Settings(
            _env_file=None,
            app_env="staging",
            database_url="postgresql+asyncpg://user:password@db.example/news",
            nats_url="nats://nats.example:4222",
            ai_ollama_base_url="http://host.docker.internal:11434",
        )

    with pytest.raises(ValidationError, match="Qwen model tag"):
        Settings(_env_file=None, ai_model="llama3:8b")

    assert Settings(_env_file=None, ai_model_timeout_seconds=480).ai_model_timeout_seconds == 480.0

    with pytest.raises(ValidationError):
        Settings(_env_file=None, ai_model_timeout_seconds=601)

    with pytest.raises(ValidationError):
        Settings(_env_file=None, ai_runtime_startup_timeout_seconds=181)


def test_cors_origins_are_explicit_and_normalized() -> None:
    settings = Settings(
        _env_file=None,
        cors_allowed_origins=["http://localhost:3000/", "http://localhost:3000"],
    )
    assert settings.cors_allowed_origins == ["http://localhost:3000"]

    with pytest.raises(ValidationError, match="explicit http"):
        Settings(_env_file=None, cors_allowed_origins=["*"])

    with pytest.raises(ValidationError, match="without paths"):
        Settings(_env_file=None, cors_allowed_origins=["https://example.test/app"])
