import asyncio
import json

import httpx
import pytest

from india_global_news_api.core.config import Settings
from india_global_news_api.newsroom import crew, providers
from india_global_news_api.newsroom.crew import AgentOutputError, AgentResult
from india_global_news_api.newsroom.generation import (
    CrewRunner,
    _diagnostic_agent_error,
    _error_code,
)
from india_global_news_api.newsroom.profiles import get_profile
from india_global_news_api.newsroom.qa import EvidenceItem
from india_global_news_api.newsroom.worker import RETRYABLE_AI_CODES

GEMINI_KEY = "gemini-secret-value"
GROQ_KEY = "groq-secret-value"


def _settings(**overrides) -> Settings:
    values = {
        "_env_file": None,
        "app_env": "local",
        "ai_provider": "gemini",
        "ai_model": "gemini-3.8-flash",
        "gemini_api_key": GEMINI_KEY,
        "ai_fallback_provider": "groq",
        "ai_fallback_model": "openai/gpt-oss-120b",
        "ai_groq_enabled": True,
        "groq_api_key": GROQ_KEY,
    }
    values.update(overrides)
    return Settings(**values)


def _evidence() -> list[EvidenceItem]:
    return [EvidenceItem(
        index=1,
        rss_item_id="rss-1",
        publisher="Example Finance",
        publisher_key="example.com",
        url="https://example.com/story/1",
        headline="Bank considers overseas borrowing",
        summary="The lender is weighing a borrowing of up to USD 175 million.",
        published_text="20 November 2026",
    )]


def _status_error(url: str, status: int, message: str = "provider failure") -> httpx.HTTPStatusError:
    request = httpx.Request("POST", url)
    response = httpx.Response(status, json={"error": {"message": message}}, request=request)
    return httpx.HTTPStatusError(f"HTTP {status}", request=request, response=response)


def test_gemini_primary_and_groq_fallback_are_accepted_and_keys_are_hidden():
    settings = _settings()

    assert settings.ai_provider == "gemini"
    assert settings.ai_model == "gemini-3.8-flash"
    assert settings.ai_fallback_provider == "groq"
    assert settings.ai_fallback_model == "openai/gpt-oss-120b"
    assert settings.ai_groq_enabled is True
    assert GEMINI_KEY not in repr(settings)
    assert GROQ_KEY not in repr(settings)


def test_provider_model_validation_rejects_cross_provider_models():
    with pytest.raises(ValueError, match="Qwen"):
        Settings(_env_file=None, ai_provider="ollama", ai_model="gemini-3.8-flash")
    with pytest.raises(ValueError, match="AI_PROVIDER=gemini"):
        Settings(_env_file=None, ai_provider="gemini", ai_model="qwen3:4b-instruct")


def test_groq_is_disabled_by_default():
    settings = Settings(
        _env_file=None,
        ai_provider="gemini",
        ai_model="gemini-3.8-flash",
        ai_fallback_provider="groq",
        ai_fallback_model="openai/gpt-oss-120b",
    )

    assert settings.ai_groq_enabled is False


def test_build_llm_routes_gemini_groq_and_ollama(monkeypatch):
    captured = {}

    class FakeLLM:
        def __init__(self, **kwargs):
            captured.clear()
            captured.update(kwargs)

    monkeypatch.setattr("crewai.LLM", FakeLLM)
    settings = _settings()

    providers.build_llm(settings, "gemini-3.8-flash", "gemini")
    assert captured["model"] == "gemini/gemini-3.8-flash"
    assert captured["api_key"] == GEMINI_KEY

    providers.build_llm(settings, "openai/gpt-oss-120b", "groq")
    assert captured["model"] == "openai/openai/gpt-oss-120b"
    assert captured["custom_openai"] is True
    assert captured["base_url"] == providers.GROQ_API_BASE
    assert captured["api_key"] == GROQ_KEY
    assert captured["max_retries"] == 0
    assert captured["reasoning_effort"] == "low"

    providers.build_llm(settings, "qwen3:4b-instruct", "ollama")
    assert captured["model"] == "openai/qwen3:4b-instruct"
    assert captured["base_url"] == "http://127.0.0.1:11434/v1"
    assert captured["api_key"] == "ollama"


def test_groq_build_fails_closed_when_disabled_or_unkeyed():
    disabled = _settings(ai_groq_enabled=False)
    with pytest.raises(providers.ProviderConfigurationError) as raised:
        providers.build_llm(disabled, "openai/gpt-oss-120b", "groq")
    assert raised.value.code == "provider_disabled"

    unkeyed = _settings(groq_api_key=None)
    with pytest.raises(providers.ProviderConfigurationError) as raised:
        providers.build_llm(unkeyed, "openai/gpt-oss-120b", "groq")
    assert raised.value.code == "provider_not_configured"


def test_runner_falls_back_once_with_the_same_evidence(monkeypatch):
    calls = []
    evidence = _evidence()

    def fake_build(settings, model, provider=None):
        return {"provider": provider}

    def fake_research(evidence_arg, profile, settings, model, llm=None):
        calls.append((llm["provider"], model, evidence_arg))
        if llm["provider"] == "gemini":
            raise _status_error(
                "https://generativelanguage.googleapis.com/v1beta/models/gemini-3.8-flash:generateContent",
                500,
                "temporary upstream failure",
            )
        return AgentResult(
            "research_analyst", model, "raw", {"event": "E", "facts": "[1] F"}, 1,
            provider=llm["provider"],
        )

    monkeypatch.setattr(crew, "build_llm", fake_build)
    monkeypatch.setattr(crew, "run_research", fake_research)
    runner = CrewRunner(_settings())

    result = runner.research(evidence, get_profile("finance-banking"), "gemini-3.8-flash")

    assert [call[0] for call in calls] == ["gemini", "groq"]
    assert calls[0][1] == "gemini-3.8-flash"
    assert calls[1][1] == "openai/gpt-oss-120b"
    assert calls[0][2] is evidence and calls[1][2] is evidence
    assert result.provider == "groq"
    assert result.fallback_used is True
    assert runner.active_provider == "groq"
    assert [event["status"] for event in runner.provider_events] == ["failed", "succeeded"]


def test_runner_does_not_fall_back_when_groq_is_disabled(monkeypatch):
    calls = []

    def fake_build(settings, model, provider=None):
        return {"provider": provider}

    def fake_research(evidence_arg, profile, settings, model, llm=None):
        calls.append(llm["provider"])
        raise _status_error(
            "https://generativelanguage.googleapis.com/v1beta/models/gemini-3.8-flash:generateContent",
            500,
        )

    monkeypatch.setattr(crew, "build_llm", fake_build)
    monkeypatch.setattr(crew, "run_research", fake_research)
    runner = CrewRunner(_settings(ai_groq_enabled=False))

    with pytest.raises(httpx.HTTPStatusError):
        runner.research(_evidence(), get_profile("finance-banking"), "gemini-3.8-flash")

    assert calls == ["gemini"]
    assert runner.fallback_provider is None


def test_runner_does_not_fall_back_on_invalid_agent_output(monkeypatch):
    calls = []

    def fake_build(settings, model, provider=None):
        return {"provider": provider}

    def fake_research(evidence_arg, profile, settings, model, llm=None):
        calls.append(llm["provider"])
        raise AgentOutputError("response remained invalid")

    monkeypatch.setattr(crew, "build_llm", fake_build)
    monkeypatch.setattr(crew, "run_research", fake_research)
    runner = CrewRunner(_settings())

    with pytest.raises(AgentOutputError):
        runner.research(_evidence(), get_profile("finance-banking"), "gemini-3.8-flash")

    assert calls == ["gemini"]


def test_provider_error_codes_are_stable_and_ollama_compatibility_is_kept():
    gemini = "https://generativelanguage.googleapis.com/v1beta/models/x:generateContent"
    groq = "https://api.groq.com/openai/v1/chat/completions"
    ollama = "http://ollama.local/api/chat"

    assert _error_code(_status_error(gemini, 401)) == "provider_auth_error"
    assert _error_code(_status_error(gemini, 404)) == "provider_model_not_found"
    assert _error_code(_status_error(gemini, 429)) == "provider_rate_limited"
    assert _error_code(_status_error(groq, 500)) == "provider_server_error"
    assert _error_code(_status_error(ollama, 500)) == "ollama_server_error"
    assert _error_code(httpx.ConnectError("connection refused")) == "provider_unavailable"
    assert _error_code(asyncio.TimeoutError()) == "agent_timeout"
    assert _error_code(AgentOutputError("bad format")) == "invalid_agent_output"


def test_diagnostics_redact_configured_keys_and_credential_patterns():
    settings = _settings()
    error = RuntimeError(
        f"Authorization: Bearer {GEMINI_KEY}; api_key={GROQ_KEY}; token=other-secret"
    )

    detail = _diagnostic_agent_error(error, settings)

    assert GEMINI_KEY not in detail
    assert GROQ_KEY not in detail
    assert "other-secret" not in detail
    assert "[redacted]" in detail


@pytest.mark.asyncio
async def test_preflight_fails_closed_without_a_key():
    settings = _settings(gemini_api_key=None)

    result = await providers.check_provider(
        settings, {"gemini-3.8-flash"}, provider="gemini"
    )

    assert result["ok"] is False
    assert result["error"] == "provider_not_configured"
    assert GEMINI_KEY not in json.dumps(result)


@pytest.mark.asyncio
async def test_preflight_reports_disabled_groq_without_a_network_call(monkeypatch):
    def fail_client(**kwargs):
        raise AssertionError("Groq must not be contacted while disabled")

    monkeypatch.setattr(providers.httpx, "AsyncClient", fail_client)
    result = await providers.check_provider(
        _settings(ai_groq_enabled=False), {"openai/gpt-oss-120b"}, provider="groq"
    )

    assert result["ok"] is False
    assert result["error"] == "provider_disabled"


@pytest.mark.asyncio
async def test_gemini_probe_checks_auth_and_structured_json(monkeypatch):
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.method == "GET":
            return httpx.Response(200, json={"name": "models/gemini-3.8-flash"})
        return httpx.Response(200, json={
            "candidates": [{"content": {"parts": [{"text": '{"ok": true}'}]}}]
        })

    real_client = httpx.AsyncClient

    def factory(**kwargs):
        return real_client(transport=httpx.MockTransport(handler), **kwargs)

    monkeypatch.setattr(providers.httpx, "AsyncClient", factory)
    result = await providers.check_provider(
        _settings(), {"gemini-3.8-flash"}, provider="gemini", probe=True
    )

    assert result["ok"] is True
    assert result["structured_json"] is True
    assert all(request.headers.get("x-goog-api-key") == GEMINI_KEY for request in seen)
    assert GEMINI_KEY not in json.dumps(result)


@pytest.mark.asyncio
async def test_groq_probe_checks_auth_and_structured_json(monkeypatch):
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.method == "GET":
            return httpx.Response(200, json={"data": [{"id": "openai/gpt-oss-120b"}]})
        return httpx.Response(200, json={
            "choices": [{"message": {"content": '{"ok": true}'}}]
        })

    real_client = httpx.AsyncClient

    def factory(**kwargs):
        return real_client(transport=httpx.MockTransport(handler), **kwargs)

    monkeypatch.setattr(providers.httpx, "AsyncClient", factory)
    result = await providers.check_provider(
        _settings(), {"openai/gpt-oss-120b"}, provider="groq", probe=True
    )

    assert result["ok"] is True
    assert result["structured_json"] is True
    assert all(request.headers.get("authorization") == f"Bearer {GROQ_KEY}" for request in seen)
    probe = json.loads(next(request for request in seen if request.method == "POST").content)
    assert probe["max_tokens"] >= 256
    assert probe["reasoning_effort"] == "low"
    assert probe["response_format"] == {"type": "json_object"}
    assert GROQ_KEY not in json.dumps(result)


def test_worker_retries_only_transient_provider_failures():
    assert {
        "provider_unavailable",
        "provider_server_error",
        "provider_rate_limited",
        "agent_timeout",
    } <= RETRYABLE_AI_CODES
    assert "provider_auth_error" not in RETRYABLE_AI_CODES
    assert "provider_not_configured" not in RETRYABLE_AI_CODES
    assert "provider_disabled" not in RETRYABLE_AI_CODES
    assert "provider_model_not_found" not in RETRYABLE_AI_CODES


def test_provider_configuration_never_contains_keys():
    report = providers.provider_configuration(_settings())

    serialized = json.dumps(report)
    assert report["primary"]["provider"] == "gemini"
    assert report["fallback"]["provider"] == "groq"
    assert report["fallback"]["enabled"] is True
    assert GEMINI_KEY not in serialized
    assert GROQ_KEY not in serialized


def test_benchmark_reports_provider_configuration_errors_without_leaking_keys():
    from india_global_news_api.newsroom.benchmark import benchmark_model

    gemini = benchmark_model(_settings(gemini_api_key=None), "gemini-3.8-flash", "gemini")
    assert gemini["error"] and "GEMINI_API_KEY is not set" in gemini["error"]

    groq = benchmark_model(_settings(ai_groq_enabled=False), "openai/gpt-oss-120b", "groq")
    assert groq["error"] and "disabled" in groq["error"]

    serialized = json.dumps([gemini, groq])
    assert GEMINI_KEY not in serialized
    assert GROQ_KEY not in serialized
