import pytest

# CrewAI loads the project .env into os.environ when imported. Tests that build
# Settings with _env_file=None must not inherit those values, so isolate the
# runtime keys that change application behavior.
_ISOLATED_ENV = (
    "DATABASE_URL",
    "AI_PROVIDER",
    "AI_MODEL",
    "AI_MODEL_RESEARCH",
    "AI_MODEL_WRITER",
    "AI_MODEL_EDITOR",
    "AI_FALLBACK_PROVIDER",
    "AI_FALLBACK_MODEL",
    "AI_GROQ_ENABLED",
    "GEMINI_API_KEY",
    "GROQ_API_KEY",
    "LOCAL_DEMO_ENABLED",
)


@pytest.fixture(autouse=True)
def _isolate_runtime_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in _ISOLATED_ENV:
        monkeypatch.delenv(name, raising=False)
