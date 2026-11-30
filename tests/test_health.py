from __future__ import annotations

from collections.abc import AsyncIterator

from fastapi.testclient import TestClient

from india_global_news_api.core.config import Settings
from india_global_news_api.db.session import get_db_session
from india_global_news_api.main import create_app


class FakeSession:
    def __init__(self, error: Exception | None = None) -> None:
        self.error = error
        self.execute_calls = 0

    async def execute(self, _statement) -> int:
        self.execute_calls += 1
        if self.error is not None:
            raise self.error
        return 1


def make_test_app(fake_session: FakeSession):
    app = create_app(Settings(_env_file=None, app_env="test"))

    async def override_db_session() -> AsyncIterator[FakeSession]:
        yield fake_session

    app.dependency_overrides[get_db_session] = override_db_session
    return app


def test_liveness_does_not_contact_database() -> None:
    fake_session = FakeSession()
    with TestClient(make_test_app(fake_session)) as client:
        response = client.get("/health/live")

    assert response.status_code == 200
    assert response.json() == {"status": "alive"}
    assert fake_session.execute_calls == 0


def test_readiness_returns_ready_when_database_probe_succeeds() -> None:
    fake_session = FakeSession()
    with TestClient(make_test_app(fake_session)) as client:
        response = client.get("/health/ready")

    assert response.status_code == 200
    assert response.json() == {"status": "ready", "checks": {"postgresql": "ok"}}
    assert fake_session.execute_calls == 1
    assert response.headers.get("x-request-id")


def test_readiness_fails_closed_without_leaking_database_error() -> None:
    secret_error = "connection failed for postgresql://user:do-not-leak@db.local/news"
    fake_session = FakeSession(RuntimeError(secret_error))
    with TestClient(make_test_app(fake_session)) as client:
        response = client.get("/health/ready")

    assert response.status_code == 503
    assert response.json() == {
        "status": "not_ready",
        "checks": {"postgresql": "unavailable"},
    }
    assert "do-not-leak" not in response.text
    assert "db.local" not in response.text
