"""Rate limiting for authentication and Studio write endpoints.

The default local/test backend is an in-process sliding window. Staging and
production use a PostgreSQL fixed-window backend (``rate_limit_windows``) so
independent API workers share the same counters without adding Redis. If the
shared backend is unavailable, requests fall back to the per-process window and
a warning is logged; the database outage is reported elsewhere.
"""
from __future__ import annotations

import logging
import time
from collections import defaultdict, deque
from datetime import datetime, timezone
from typing import Any, Callable

from sqlalchemy import text
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

logger = logging.getLogger(__name__)

AUTH_PATHS = {"/api/v1/studio/auth/login", "/api/v1/reader/login", "/api/v1/reader/signup"}


def rate_limit_bucket(scope: Scope) -> str | None:
    if scope["method"] not in {"POST", "PUT", "PATCH", "DELETE"}:
        return None
    path = scope["path"]
    if path in AUTH_PATHS:
        return "auth"
    if path.startswith("/api/v1/studio/"):
        return "write"
    return None


class MemoryRateLimiter:
    """Sliding-window limiter preserved for local single-process use."""

    def __init__(self) -> None:
        self.hits: dict[tuple[str, str], deque[float]] = defaultdict(deque)

    def hit(self, bucket: str, client: str, limit: int) -> int | None:
        if limit <= 0:
            return None
        window = self.hits[(bucket, client)]
        now = time.monotonic()
        while window and now - window[0] > 60:
            window.popleft()
        if len(window) >= limit:
            return max(1, int(60 - (now - window[0])))
        window.append(now)
        return None


class PostgresRateLimiter:
    """Atomic fixed-window limiter shared by independent API processes."""

    _INSERT = text(
        """
        INSERT INTO rate_limit_windows (bucket, client_key, window_start, hits)
        VALUES (:bucket, :client, :window_start, 1)
        ON CONFLICT (bucket, client_key, window_start)
        DO UPDATE SET hits = rate_limit_windows.hits + 1
        RETURNING hits,
                  GREATEST(1, CEIL(EXTRACT(EPOCH FROM (
                      window_start + interval '60 seconds' - now()
                  ))))::int AS retry_after
        """
    )

    def __init__(self) -> None:
        self._calls = 0

    async def hit(
        self,
        session_factory: Callable[[], Any],
        bucket: str,
        client: str,
        limit: int,
        *,
        now: datetime | None = None,
    ) -> tuple[int | None, bool]:
        """Return (retry_after_or_None, shared_backend_answered)."""

        if limit <= 0:
            return None, True
        window_start = (now or datetime.now(timezone.utc)).replace(second=0, microsecond=0)
        try:
            async with session_factory() as session:
                row = (
                    await session.execute(
                        self._INSERT,
                        {
                            "bucket": bucket,
                            "client": client[:200],
                            "window_start": window_start,
                        },
                    )
                ).one()
                await session.commit()
            self._calls += 1
            if self._calls % 500 == 0:
                await self._cleanup(session_factory)
            retry = int(row.retry_after) if int(row.hits) > limit else None
            return retry, True
        except Exception as error:  # noqa: BLE001 - fail over, do not fail requests
            logger.warning(
                "shared_rate_limit_unavailable",
                extra={"component": "postgresql", "error_type": type(error).__name__},
            )
            return None, False

    async def _cleanup(self, session_factory: Callable[[], Any]) -> None:
        try:
            async with session_factory() as session:
                await session.execute(
                    text("DELETE FROM rate_limit_windows WHERE window_start < now() - interval '10 minutes'")
                )
                await session.commit()
        except Exception:  # noqa: BLE001 - opportunistic maintenance
            return


class RateLimitMiddleware:
    def __init__(
        self,
        app: ASGIApp,
        *,
        auth_per_minute: int,
        write_per_minute: int,
        backend: str = "memory",
    ) -> None:
        self.app = app
        self.limits = {"auth": auth_per_minute, "write": write_per_minute}
        self.backend = backend
        self.memory = MemoryRateLimiter()
        self.postgres = PostgresRateLimiter()

    async def _hit(self, scope: Scope, bucket: str, client: str, limit: int) -> int | None:
        if self.backend == "postgres":
            app = scope.get("app")
            session_factory = getattr(getattr(app, "state", None), "session_factory", None)
            if session_factory is not None:
                retry, shared_answered = await self.postgres.hit(
                    session_factory, bucket, client, limit
                )
                if shared_answered:
                    return retry
                # The shared backend failed; use the process-local window rather
                # than allowing unlimited attempts during the outage.
        return self.memory.hit(bucket, client, limit)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        bucket = rate_limit_bucket(scope)
        limit = self.limits.get(bucket or "", 0)
        if bucket and limit > 0:
            client = (scope.get("client") or ("unknown", 0))[0]
            retry = await self._hit(scope, bucket, client, limit)
            if retry is not None:
                response = JSONResponse(
                    {"detail": "Too many requests. Please slow down."},
                    status_code=429,
                    headers={"Retry-After": str(max(1, retry))},
                )
                await response(scope, receive, send)
                return
        await self.app(scope, receive, send)
