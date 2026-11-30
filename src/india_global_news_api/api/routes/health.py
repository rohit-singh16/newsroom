from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from india_global_news_api.db.session import get_db_session

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/health", tags=["health"])


@router.get("/live", name="liveness")
async def liveness() -> dict[str, str]:
    """Report that the process can serve requests; do not contact dependencies."""

    return {"status": "alive"}


@router.get("/ready", name="readiness", response_model=None)
async def readiness(
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, object] | JSONResponse:
    """Check PostgreSQL connectivity required by the current backend foundation."""

    try:
        await session.execute(text("SELECT 1"))
    except Exception as exc:
        logger.warning(
            "database_readiness_failed",
            extra={"component": "postgresql", "error_type": type(exc).__name__},
        )
        return JSONResponse(
            status_code=503,
            content={"status": "not_ready", "checks": {"postgresql": "unavailable"}},
        )

    return {"status": "ready", "checks": {"postgresql": "ok"}}


@router.get("/metrics", name="metrics", response_model=None)
async def metrics(request: Request) -> dict[str, object]:
    """Aggregate per-process request counters; paths and clients are never exposed."""

    registry = getattr(request.app.state, "metrics", None)
    if registry is None:
        return {
            "uptime_seconds": 0,
            "requests_total": 0,
            "errors_total": 0,
            "by_status": {},
            "duration_ms_avg": 0,
            "duration_ms_max": 0,
            "scope": "process",
        }
    return registry.snapshot()
