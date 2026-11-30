"""Provider routing and preflight for the newsroom agents.

Gemini is the primary cloud provider, Groq is an explicitly gated fallback, and
Ollama remains the offline/local provider. This module is the only place that
reads provider keys or knows provider endpoints. It never returns a key value.
"""
from __future__ import annotations

import asyncio
import json
import re
from typing import Any

import httpx

GEMINI_API_BASE = "https://generativelanguage.googleapis.com/v1beta"
GROQ_API_BASE = "https://api.groq.com/openai/v1"
GEMINI_API_KEY_ENV = "GEMINI_API_KEY"
GROQ_API_KEY_ENV = "GROQ_API_KEY"

FALLBACK_PROVIDER_CODES = {
    "provider_auth_error",
    "provider_model_not_found",
    "provider_rate_limited",
    "provider_server_error",
    "provider_unavailable",
    "provider_not_configured",
    "agent_timeout",
}
RETRYABLE_PROVIDER_CODES = {
    "provider_unavailable",
    "provider_server_error",
    "provider_rate_limited",
    "agent_timeout",
}


class ProviderConfigurationError(RuntimeError):
    """A provider is selected but cannot be used without an operator change."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def provider_key(settings, provider: str):
    if provider == "gemini":
        return settings.gemini_api_key
    if provider == "groq":
        return settings.groq_api_key
    return None


def provider_key_present(settings, provider: str) -> bool:
    secret = provider_key(settings, provider)
    return bool(secret and secret.get_secret_value().strip())


def provider_enabled(settings, provider: str) -> bool:
    if provider == "groq":
        return bool(settings.ai_groq_enabled)
    return provider in {"ollama", "gemini"}


def provider_endpoint(settings, provider: str, model: str | None = None) -> str:
    if provider == "ollama":
        return f"{settings.ai_ollama_base_url}/v1/chat/completions"
    if provider == "gemini":
        return f"{GEMINI_API_BASE}/models/{model or settings.ai_model}:generateContent"
    if provider == "groq":
        return f"{GROQ_API_BASE}/chat/completions"
    return "unknown"


def _required_key(settings, provider: str) -> str:
    secret = provider_key(settings, provider)
    if secret is None or not secret.get_secret_value().strip():
        env_name = GEMINI_API_KEY_ENV if provider == "gemini" else GROQ_API_KEY_ENV
        raise ProviderConfigurationError(
            "provider_not_configured", f"{env_name} is not set for provider {provider}"
        )
    return secret.get_secret_value().strip()


def build_llm(settings, model: str, provider: str | None = None):
    """Build the CrewAI LLM for one provider without ever logging its key."""
    from crewai import LLM

    provider = provider or settings.ai_provider
    common = {
        "temperature": 0.15,
        "max_tokens": settings.ai_agent_max_tokens,
    }
    if provider == "ollama":
        return LLM(
            model=f"openai/{model}",
            base_url=f"{settings.ai_ollama_base_url}/v1",
            api_key="ollama",
            timeout=float(settings.ai_model_timeout_seconds),
            **common,
        )
    if provider == "gemini":
        key = _required_key(settings, "gemini")
        return LLM(
            model=f"gemini/{model}",
            api_key=key,
            client_params={
                "http_options": {
                    "timeout": int(float(settings.ai_model_timeout_seconds) * 1000)
                }
            },
            **common,
        )
    if provider == "groq":
        if not settings.ai_groq_enabled:
            raise ProviderConfigurationError(
                "provider_disabled",
                "Groq fallback is disabled; set AI_GROQ_ENABLED=true only after "
                "confirming free credits or an approved spending limit",
            )
        key = _required_key(settings, "groq")
        # Groq exposes an official OpenAI-compatible endpoint. custom_openai
        # keeps the call on that endpoint instead of OpenAI's own API.
        return LLM(
            model=f"openai/{model}",
            custom_openai=True,
            base_url=GROQ_API_BASE,
            api_key=key,
            timeout=float(settings.ai_model_timeout_seconds),
            max_retries=0,
            reasoning_effort="low",
            **common,
        )
    raise ProviderConfigurationError(
        "provider_unknown", f"Unsupported AI provider {provider!r}"
    )


def _status_code(error: BaseException) -> int | None:
    current: BaseException | None = error
    seen: set[int] = set()
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        for attribute in ("status_code", "code"):
            value = getattr(current, attribute, None)
            if isinstance(value, int) and not isinstance(value, bool):
                return value
        response = getattr(current, "response", None)
        value = getattr(response, "status_code", None) if response is not None else None
        if isinstance(value, int):
            return value
        current = current.__cause__ or current.__context__
    return None


def classify_provider_error(error: BaseException) -> str:
    """Map provider/SDK exceptions to a stable, secret-free error code."""
    if isinstance(error, ProviderConfigurationError):
        return error.code
    status = _status_code(error)
    if status in {401, 403}:
        return "provider_auth_error"
    if status == 404:
        return "provider_model_not_found"
    if status == 429:
        return "provider_rate_limited"
    if status is not None and 500 <= status <= 599:
        return "provider_server_error"
    if isinstance(error, (asyncio.TimeoutError, TimeoutError)):
        return "agent_timeout"
    text = f"{type(error).__name__} {error}".lower()
    if "timeout" in text or "timed out" in text:
        return "agent_timeout"
    if any(key in text for key in ("connect", "connection", "refused", "unreachable", "apiconnection")):
        return "provider_unavailable"
    if "rate limit" in text or "quota" in text or "resource_exhausted" in text:
        return "provider_rate_limited"
    if any(key in text for key in ("api key", "unauthenticated", "permission denied", "unauthorized")):
        return "provider_auth_error"
    if "model not found" in text or ("does not exist" in text and "model" in text):
        return "provider_model_not_found"
    if any(f"{status} internal server error" in text or f"server error '{status}" in text for status in (500, 502, 503, 504)):
        return "provider_server_error"
    return "agent_error"


def error_mentions_ollama(error: BaseException) -> bool:
    current: BaseException | None = error
    seen: set[int] = set()
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        response = getattr(current, "response", None)
        url = getattr(current, "url", None) or getattr(response, "url", None)
        if url and "ollama" in str(url).lower():
            return True
        text = f"{type(current).__name__} {current}".lower()
        if "ollama" in text or "/api/chat" in text or "/api/tags" in text:
            return True
        current = current.__cause__ or current.__context__
    return False


def should_fallback(error: BaseException, code: str | None = None) -> bool:
    return (code or classify_provider_error(error)) in FALLBACK_PROVIDER_CODES


def redact_secrets(text: Any, settings=None) -> str:
    """Remove configured key values and common credential shapes from diagnostics."""
    value = str(text or "")
    if settings is not None:
        for provider in ("gemini", "groq"):
            secret = provider_key(settings, provider)
            if secret is None:
                continue
            raw = secret.get_secret_value().strip()
            if raw:
                value = value.replace(raw, "[redacted]")
    value = re.sub(
        r"(?i)(authorization|api[_ -]?key|x-goog-api-key|token)\s*[:=]\s*[^ ,;]+",
        r"\1=[redacted]",
        value,
    )
    value = re.sub(r"(?i)bearer\s+[A-Za-z0-9._\-]+", "Bearer [redacted]", value)
    return value


def _error_message(payload: Any) -> str:
    if not isinstance(payload, dict):
        return ""
    error = payload.get("error")
    if isinstance(error, dict):
        return str(error.get("message") or error.get("status") or "")
    if error:
        return str(error)
    return str(payload.get("message") or "")


def _code_for_status(status: int) -> str:
    if status in {401, 403}:
        return "provider_auth_error"
    if status == 404:
        return "provider_model_not_found"
    if status == 429:
        return "provider_rate_limited"
    if 500 <= status <= 599:
        return "provider_server_error"
    return "provider_request_error"


def _base_status(settings, provider: str, models: set[str], probe: bool) -> dict[str, Any]:
    return {
        "provider": provider,
        "models": sorted(models),
        "key_present": provider_key_present(settings, provider),
        "enabled": provider_enabled(settings, provider),
        "endpoint": provider_endpoint(
            settings, provider, next(iter(models)) if len(models) == 1 else None
        ),
        "probe": probe,
        "reachable": False,
        "ok": False,
        "error": None,
        "detail": None,
        "structured_json": None,
    }


def _failure(settings, base: dict[str, Any], code: str, detail: str, **extra: Any) -> dict[str, Any]:
    return {
        **base,
        "reachable": code not in {"provider_not_configured", "provider_disabled"},
        "ok": False,
        "error": code,
        "detail": redact_secrets(detail, settings)[:1000] or None,
        **extra,
    }


def _json_or_none(text: str) -> Any:
    try:
        return json.loads(text)
    except (TypeError, ValueError):
        return None


def _gemini_text(payload: Any) -> str:
    if not isinstance(payload, dict):
        return ""
    candidates = payload.get("candidates")
    if not isinstance(candidates, list):
        return ""
    parts: list[str] = []
    for candidate in candidates:
        content = candidate.get("content") if isinstance(candidate, dict) else None
        for part in (content or {}).get("parts", []) if isinstance(content, dict) else []:
            if isinstance(part, dict) and isinstance(part.get("text"), str):
                parts.append(part["text"])
    return "\n".join(parts).strip()


def _groq_text(payload: Any) -> str:
    if not isinstance(payload, dict):
        return ""
    choices = payload.get("choices")
    if not isinstance(choices, list) or not choices:
        return ""
    message = choices[0].get("message") if isinstance(choices[0], dict) else None
    return str(message.get("content") or "").strip() if isinstance(message, dict) else ""


def _structured_ok(text: str) -> bool:
    value = _json_or_none(text)
    return isinstance(value, dict) and value.get("ok") is True


async def _check_cloud(
    settings, provider: str, models: set[str], *, probe: bool
) -> dict[str, Any]:
    base = _base_status(settings, provider, models, probe)
    if provider == "groq" and not settings.ai_groq_enabled:
        return _failure(
            settings,
            base,
            "provider_disabled",
            "Groq fallback is disabled (AI_GROQ_ENABLED=false).",
        )
    if not base["key_present"]:
        env_name = GEMINI_API_KEY_ENV if provider == "gemini" else GROQ_API_KEY_ENV
        return _failure(
            settings, base, "provider_not_configured", f"{env_name} is not set."
        )

    key = _required_key(settings, provider)
    headers = (
        {"x-goog-api-key": key}
        if provider == "gemini"
        else {"Authorization": f"Bearer {key}"}
    )
    timeout = float(settings.ai_preflight_timeout_seconds)
    try:
        async with httpx.AsyncClient(timeout=timeout, trust_env=False) as client:
            if provider == "gemini":
                for model in sorted(models):
                    response = await client.get(
                        f"{GEMINI_API_BASE}/models/{model}", headers=headers
                    )
                    if response.status_code != 200:
                        return _failure(
                            settings,
                            base,
                            _code_for_status(response.status_code),
                            _error_message(_json_or_none(response.text))
                            or f"Gemini model check returned HTTP {response.status_code}.",
                            status_code=response.status_code,
                        )
                selected = sorted(models)[0]
                if not probe:
                    return {**base, "reachable": True, "ok": True}
                response = await client.post(
                    f"{GEMINI_API_BASE}/models/{selected}:generateContent",
                    headers={**headers, "Content-Type": "application/json"},
                    json={
                        "contents": [
                            {
                                "role": "user",
                                "parts": [
                                    {
                                        "text": 'Return exactly this JSON object and nothing else: {"ok": true}'
                                    }
                                ],
                            }
                        ],
                        "generationConfig": {
                            "responseMimeType": "application/json",
                            "temperature": 0,
                            "maxOutputTokens": 64,
                        },
                    },
                )
                if response.status_code != 200:
                    return _failure(
                        settings,
                        base,
                        _code_for_status(response.status_code),
                        _error_message(_json_or_none(response.text))
                        or f"Gemini probe returned HTTP {response.status_code}.",
                        status_code=response.status_code,
                    )
                text = _gemini_text(_json_or_none(response.text))
                return {
                    **base,
                    "reachable": True,
                    "ok": _structured_ok(text),
                    "error": None if _structured_ok(text) else "provider_invalid_json",
                    "detail": None if _structured_ok(text) else "Gemini probe did not return the required JSON.",
                    "structured_json": _structured_ok(text),
                }

            response = await client.get(f"{GROQ_API_BASE}/models", headers=headers)
            if response.status_code != 200:
                return _failure(
                    settings,
                    base,
                    _code_for_status(response.status_code),
                    _error_message(_json_or_none(response.text))
                    or f"Groq model check returned HTTP {response.status_code}.",
                    status_code=response.status_code,
                )
            payload = _json_or_none(response.text)
            listed = {
                item.get("id")
                for item in (payload or {}).get("data", [])
                if isinstance(item, dict)
            } if isinstance(payload, dict) else set()
            missing = sorted(model for model in models if listed and model not in listed)
            if missing:
                return _failure(
                    settings,
                    base,
                    "provider_model_not_found",
                    f"Groq does not list the configured model(s): {', '.join(missing)}.",
                )
            selected = sorted(models)[0]
            if not probe:
                return {**base, "reachable": True, "ok": True}
            response = await client.post(
                f"{GROQ_API_BASE}/chat/completions",
                headers={**headers, "Content-Type": "application/json"},
                json={
                    "model": selected,
                    "messages": [
                        {
                            "role": "user",
                            "content": 'Return exactly this JSON object and nothing else: {"ok": true}',
                        }
                    ],
                    "temperature": 0,
                    "max_tokens": 512,
                    "reasoning_effort": "low",
                    "response_format": {"type": "json_object"},
                },
            )
            if response.status_code != 200:
                return _failure(
                    settings,
                    base,
                    _code_for_status(response.status_code),
                    _error_message(_json_or_none(response.text))
                    or f"Groq probe returned HTTP {response.status_code}.",
                    status_code=response.status_code,
                )
            text = _groq_text(_json_or_none(response.text))
            return {
                **base,
                "reachable": True,
                "ok": _structured_ok(text),
                "error": None if _structured_ok(text) else "provider_invalid_json",
                "detail": None if _structured_ok(text) else "Groq probe did not return the required JSON.",
                "structured_json": _structured_ok(text),
            }
    except BaseException as error:  # noqa: BLE001 - converted to a safe status
        code = classify_provider_error(error)
        return _failure(
            settings,
            base,
            code,
            f"{type(error).__name__}: {error}",
        )


async def check_provider(
    settings,
    models: set[str] | None = None,
    provider: str | None = None,
    *,
    probe: bool = False,
) -> dict[str, Any]:
    """Check configuration, authentication, model availability, and optionally JSON.

    No key value is ever included in the returned mapping.
    """
    provider = provider or settings.ai_provider
    models = set(models or {settings.ai_model})
    if provider == "ollama":
        from india_global_news_api.newsroom.crew import check_ollama

        result = await check_ollama(settings, models)
        ok = bool(result.get("reachable")) and not result.get("missing")
        if ok:
            error = None
        elif not result.get("reachable"):
            error = "ollama_unavailable"
        else:
            error = "model_not_installed"
        return {
            **_base_status(settings, provider, models, probe),
            **result,
            "ok": ok,
            "error": error,
            "detail": None if ok else str(result),
        }
    if provider not in {"gemini", "groq"}:
        return _failure(
            settings,
            _base_status(settings, provider, models, probe),
            "provider_unknown",
            f"Unsupported AI provider {provider!r}.",
        )
    return await _check_cloud(settings, provider, models, probe=probe)


def provider_configuration(settings) -> dict[str, Any]:
    """Return a secret-free description of the configured provider chain."""
    fallback = settings.ai_fallback_provider
    fallback_needs_key = fallback in {"gemini", "groq"}
    fallback_enabled = (
        fallback != "none"
        and provider_enabled(settings, fallback)
        and (provider_key_present(settings, fallback) if fallback_needs_key else True)
    )
    return {
        "primary": {
            "provider": settings.ai_provider,
            "model": settings.ai_model,
            "key_present": provider_key_present(settings, settings.ai_provider),
            "enabled": provider_enabled(settings, settings.ai_provider),
            "endpoint": provider_endpoint(settings, settings.ai_provider, settings.ai_model),
        },
        "fallback": {
            "provider": settings.ai_fallback_provider,
            "model": settings.ai_fallback_model,
            "key_present": provider_key_present(settings, settings.ai_fallback_provider)
            if settings.ai_fallback_provider != "none"
            else False,
            "enabled": fallback_enabled,
            "endpoint": provider_endpoint(
                settings, settings.ai_fallback_provider, settings.ai_fallback_model
            )
            if settings.ai_fallback_provider != "none"
            else None,
        },
        "groq_enabled": bool(settings.ai_groq_enabled),
        "agent_models": {
            "research_analyst": settings.ai_model_research or settings.ai_model,
            "staff_writer": settings.ai_model_writer or settings.ai_model,
            "fact_checking_editor": settings.ai_model_editor or settings.ai_model,
        },
    }
