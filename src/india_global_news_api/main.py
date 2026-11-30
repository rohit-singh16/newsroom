from __future__ import annotations

import logging
import time
from contextlib import asynccontextmanager
from pathlib import Path
from uuid import uuid4

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from india_global_news_api.api.routes.health import router as health_router
from india_global_news_api.api.routes.studio import api_router as studio_router
from india_global_news_api.api.routes.newsroom import router as newsroom_router
from india_global_news_api.core.metrics import RequestMetrics
from india_global_news_api.core.ratelimit import RateLimitMiddleware
from india_global_news_api.api.routes.reader import api as reader_api_router, router as reader_router
from india_global_news_api.core.config import Settings, get_settings
from india_global_news_api.core.logging import configure_logging
from india_global_news_api.news_sources import (
    GdeltDocDiscovery,
    OpenFDAEnforcementAdapter,
    OpenGovernmentDataIndiaAdapter,
    PubMedCentralOpenAccessAdapter,
)

logger = logging.getLogger("india_global_news_api.http")


def create_app(settings: Settings | None = None) -> FastAPI:
    """Create an app instance with validated config and lifecycle-managed DB resources."""

    active_settings = settings or get_settings()
    configure_logging(active_settings.log_level)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        database_url = active_settings.database_url.get_secret_value()
        engine = create_async_engine(
            database_url,
            pool_pre_ping=True,
            connect_args={"timeout": active_settings.database_connect_timeout_seconds},
        )
        app.state.engine = engine
        app.state.session_factory = async_sessionmaker(
            engine,
            expire_on_commit=False,
        )
        try:
            yield
        finally:
            await engine.dispose()

    app = FastAPI(title=active_settings.app_name, lifespan=lifespan)
    app.state.settings = active_settings
    app.state.metrics = RequestMetrics()
    app.state.ai_generation_locks = {}
    app.state.ai_generation_tasks = set()
    app.state.local_demo_publish_locks = {}
    app.state.reader_publish_locks = {}
    app.state.gdelt_discovery = GdeltDocDiscovery()
    app.state.openfda_discovery = OpenFDAEnforcementAdapter()
    app.state.pmc_discovery = PubMedCentralOpenAccessAdapter()
    app.state.ogd_discovery = OpenGovernmentDataIndiaAdapter(
        resource_id=None,
        api_key=None,
        licence=None,
        attribution=None,
    )
    app.include_router(health_router)
    rate_limit_backend = active_settings.rate_limit_backend
    if rate_limit_backend == "auto":
        rate_limit_backend = "memory" if active_settings.app_env in {"local", "test"} else "postgres"
    app.add_middleware(
        RateLimitMiddleware,
        auth_per_minute=active_settings.rate_limit_auth_per_minute,
        write_per_minute=active_settings.rate_limit_write_per_minute,
        backend=rate_limit_backend,
    )
    if active_settings.cors_allowed_origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=active_settings.cors_allowed_origins,
            allow_credentials=True,
            allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
            allow_headers=[
                "Content-Type",
                "X-CSRF-Token",
                "X-Studio-Token",
                "X-Studio-Write-Token",
                "X-Request-ID",
            ],
            expose_headers=["X-Request-ID", "X-Response-Time-Ms"],
        )
    app.include_router(studio_router)
    app.include_router(newsroom_router)
    app.include_router(reader_api_router)
    app.include_router(reader_router)
    web_dir = Path(__file__).resolve().parent / "web"
    app.mount("/studio/assets", StaticFiles(directory=web_dir / "assets"), name="studio-assets")
    app.mount("/reader/assets", StaticFiles(directory=web_dir / "assets"), name="reader-assets")

    @app.get("/studio", include_in_schema=False)
    async def studio_page():
        return FileResponse(
            web_dir / "studio.html",
            media_type="text/html",
            headers={
                "Cache-Control": "no-store",
                "X-Content-Type-Options": "nosniff",
                "Referrer-Policy": "no-referrer",
                "Content-Security-Policy": (
                    "default-src 'self'; script-src 'self'; style-src 'self'; "
                    "connect-src 'self'; img-src 'self' data:; object-src 'none'; "
                    "base-uri 'self'; frame-ancestors 'none'"
                ),
            },
        )

    @app.get("/", include_in_schema=False)
    @app.get("/signup", include_in_schema=False)
    @app.get("/login", include_in_schema=False)
    @app.get("/feed", include_in_schema=False)
    @app.get("/sectors", include_in_schema=False)
    @app.get("/sectors/{sector_slug}", include_in_schema=False)
    @app.get("/profile/preferences", include_in_schema=False)
    async def reader_page(request: Request):
        noindex = request.url.path in {"/signup", "/login", "/feed", "/profile/preferences"}
        content = (web_dir / "reader.html").read_text(encoding="utf-8")
        canonical = str(request.base_url).rstrip("/") + request.url.path
        content = content.replace("__CANONICAL_URL__", canonical.replace("&", "&amp;").replace('"', "&quot;"))
        return HTMLResponse(
            content,
            headers={
                "X-Content-Type-Options": "nosniff",
                "Referrer-Policy": "strict-origin-when-cross-origin",
                "X-Robots-Tag": "noindex, nofollow" if noindex else "index, follow",
                "Cache-Control": "no-store" if noindex else "no-cache",
                "Content-Security-Policy": (
                    "default-src 'self'; script-src 'self'; style-src 'self'; "
                    "connect-src 'self'; img-src 'self' data:; object-src 'none'; "
                    "base-uri 'self'; frame-ancestors 'none'"
                ),
            },
        )

    def _security_headers(request: Request) -> dict[str, str]:
        headers = {
            "X-Content-Type-Options": "nosniff",
            "X-Frame-Options": "DENY",
            "Referrer-Policy": "strict-origin-when-cross-origin",
            "Permissions-Policy": "camera=(), microphone=(), geolocation=()",
            "Cross-Origin-Opener-Policy": "same-origin",
        }
        if active_settings.app_env not in {"local", "test"} and request.url.scheme == "https":
            headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
        return headers

    @app.exception_handler(Exception)
    async def unhandled_error(request: Request, exc: Exception):
        request_id = getattr(request.state, "request_id", uuid4().hex)
        logger.error(
            "http_unhandled_error",
            extra={
                "request_id": request_id,
                "method": request.method,
                "path": request.url.path,
                "status_code": 500,
                "error_type": type(exc).__name__,
            },
        )
        return JSONResponse(
            {"detail": "Internal server error", "request_id": request_id},
            status_code=500,
            headers={**_security_headers(request), "X-Request-ID": request_id},
        )

    @app.middleware("http")
    async def log_request(request: Request, call_next):
        request_id = uuid4().hex
        request.state.request_id = request_id
        started_at = time.perf_counter()
        try:
            response = await call_next(request)
        except Exception as exc:
            duration_ms = round((time.perf_counter() - started_at) * 1000, 2)
            request.app.state.metrics.observe(500, duration_ms)
            logger.error(
                "http_request_failed",
                extra={
                    "request_id": request_id,
                    "method": request.method,
                    "path": request.url.path,
                    "status_code": 500,
                    "duration_ms": duration_ms,
                    "error_type": type(exc).__name__,
                },
            )
            raise

        duration_ms = round((time.perf_counter() - started_at) * 1000, 2)
        request.app.state.metrics.observe(response.status_code, duration_ms)
        response.headers["X-Request-ID"] = request_id
        response.headers["X-Response-Time-Ms"] = str(duration_ms)
        for name, value in _security_headers(request).items():
            response.headers.setdefault(name, value)
        if request.url.path.startswith("/api/v1/studio"):
            response.headers["Cache-Control"] = "no-store"
            response.headers["Vary"] = "Cookie, X-Studio-Token"
            refresh = getattr(request.state, "editor_session_cookie_refresh", None)
            if (
                refresh
                and response.status_code < 400
                and request.url.path != "/api/v1/studio/auth/logout"
            ):
                secure_cookie = request.url.scheme == "https"
                response.set_cookie(
                    "igen_editor_session",
                    refresh["token"],
                    httponly=True,
                    secure=secure_cookie,
                    samesite="lax",
                    max_age=refresh["max_age"],
                    path="/",
                )
                response.set_cookie(
                    "igen_editor_csrf",
                    refresh["csrf"],
                    httponly=False,
                    secure=secure_cookie,
                    samesite="lax",
                    max_age=refresh["max_age"],
                    path="/",
                )
        logger.info(
            "http_request_completed",
            extra={
                "request_id": request_id,
                "method": request.method,
                "path": request.url.path,
                "status_code": response.status_code,
                "duration_ms": duration_ms,
            },
        )
        return response

    return app


app = create_app()
