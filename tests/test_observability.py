from __future__ import annotations

from fastapi.testclient import TestClient

from india_global_news_api.core.config import Settings
from india_global_news_api.main import create_app


def test_security_headers_and_request_metrics_are_consistent() -> None:
    app = create_app(Settings(_env_file=None, app_env="test"))
    with TestClient(app) as client:
        response = client.get("/health/live")
        assert response.status_code == 200
        assert response.headers["X-Content-Type-Options"] == "nosniff"
        assert response.headers["X-Frame-Options"] == "DENY"
        assert response.headers["Permissions-Policy"]
        assert response.headers["X-Request-ID"]
        assert float(response.headers["X-Response-Time-Ms"]) >= 0

        metrics = client.get("/health/metrics")
    payload = metrics.json()
    assert payload["scope"] == "process"
    assert payload["requests_total"] >= 1
    assert payload["by_status"]["200"] >= 1
    assert payload["errors_total"] == 0
    assert payload["duration_ms_max"] >= payload["duration_ms_avg"]


def test_cors_allows_only_configured_origins() -> None:
    app = create_app(
        Settings(
            _env_file=None,
            app_env="test",
            cors_allowed_origins=["http://localhost:3000"],
        )
    )
    with TestClient(app) as client:
        allowed = client.get("/health/live", headers={"Origin": "http://localhost:3000"})
        denied = client.get("/health/live", headers={"Origin": "http://evil.example"})
    assert allowed.headers.get("access-control-allow-origin") == "http://localhost:3000"
    assert "access-control-allow-origin" not in denied.headers


def test_unhandled_errors_return_a_request_id_without_internal_detail() -> None:
    app = create_app(Settings(_env_file=None, app_env="test"))

    @app.get("/boom-test")
    async def boom():
        raise RuntimeError("postgresql://user:secret@db.local/news")

    with TestClient(app, raise_server_exceptions=False) as client:
        response = client.get("/boom-test")
        metrics = client.get("/health/metrics").json()
    assert response.status_code == 500
    assert response.json()["detail"] == "Internal server error"
    assert response.json()["request_id"]
    assert "secret" not in response.text
    assert metrics["errors_total"] >= 1
