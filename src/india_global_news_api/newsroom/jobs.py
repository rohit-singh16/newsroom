"""PostgreSQL-backed durable job queue (leases, retries with backoff, idempotent enqueue)."""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from india_global_news_api.db.models import JobRun

logger = logging.getLogger("india_global_news_api.jobs")
DEFAULT_LEASE_SECONDS = 600


def _now() -> datetime:
    return datetime.now(timezone.utc)


async def enqueue(
    session: AsyncSession,
    job_type: str,
    payload: dict[str, Any],
    *,
    dedupe_key: str | None = None,
    priority: int = 100,
    run_after: datetime | None = None,
    max_attempts: int = 5,
) -> tuple[JobRun, bool]:
    """Queue a job. Returns (job, created). An active job with the same dedupe key is reused."""
    if dedupe_key:
        existing = await session.scalar(
            select(JobRun).where(JobRun.dedupe_key == dedupe_key, JobRun.status.in_(("queued", "running")))
        )
        if existing is not None:
            return existing, False
    job = JobRun(
        job_type=job_type, dedupe_key=dedupe_key, payload=payload, priority=priority,
        run_after=run_after or _now(), max_attempts=max_attempts, status="queued", attempts=0,
    )
    try:
        async with session.begin_nested():
            session.add(job)
            await session.flush()
    except IntegrityError:
        existing = await session.scalar(
            select(JobRun).where(JobRun.dedupe_key == dedupe_key, JobRun.status.in_(("queued", "running")))
        )
        if existing is None:
            raise
        return existing, False
    return job, True


async def claim_next(
    factory: async_sessionmaker[AsyncSession],
    worker_id: str,
    *,
    job_types: tuple[str, ...] | None = None,
    lease_seconds: int = DEFAULT_LEASE_SECONDS,
) -> JobRun | None:
    """Atomically claim one due job; jobs whose lease expired (worker died) are recovered."""
    now = _now()
    async with factory() as session:
        due = or_(
            (JobRun.status == "queued") & (JobRun.run_after <= now),
            (JobRun.status == "running") & (JobRun.lease_expires_at < now),
        )
        query = select(JobRun).where(due).order_by(JobRun.priority, JobRun.run_after).limit(1)
        if job_types:
            query = query.where(JobRun.job_type.in_(job_types))
        job = await session.scalar(query.with_for_update(skip_locked=True))
        if job is None:
            return None
        recovered = job.status == "running"
        if job.attempts >= job.max_attempts:
            job.status = "dead"
            job.finished_at = now
            job.last_error = (job.last_error or "") + " | lease expired and attempts exhausted"
            await session.commit()
            return None
        job.status = "running"
        job.attempts += 1
        # A fresh per-claim token fences off a stale worker even if a worker ID is reused.
        job.locked_by = f"{worker_id[:80]}:{uuid4()}"
        job.started_at = now
        job.lease_expires_at = now + timedelta(seconds=lease_seconds)
        if recovered:
            logger.warning("recovered expired job %s (attempt %s)", job.id, job.attempts)
        await session.commit()
        await session.refresh(job)
        return job


async def renew_lease(
    factory: async_sessionmaker[AsyncSession], job_id: UUID, owner_token: str, *,
    lease_seconds: int = DEFAULT_LEASE_SECONDS,
) -> bool:
    """Extend an unexpired lease only while this exact claim still owns the running job."""
    now = _now()
    async with factory() as session:
        result = await session.execute(
            update(JobRun)
            .where(
                JobRun.id == job_id,
                JobRun.status == "running",
                JobRun.locked_by == owner_token,
                JobRun.lease_expires_at > now,
            )
            .values(lease_expires_at=now + timedelta(seconds=lease_seconds), updated_at=now)
        )
        await session.commit()
        return result.rowcount == 1


async def complete(
    factory: async_sessionmaker[AsyncSession], job_id: UUID, result: dict[str, Any] | None, *, owner_token: str,
) -> bool:
    now = _now()
    async with factory() as session:
        updated = await session.execute(
            update(JobRun)
            .where(JobRun.id == job_id, JobRun.status == "running", JobRun.locked_by == owner_token)
            .values(status="succeeded", finished_at=now, result=result or {}, lease_expires_at=None, updated_at=now)
        )
        await session.commit()
        return updated.rowcount == 1


async def fail(
    factory: async_sessionmaker[AsyncSession], job_id: UUID, error: str, *, owner_token: str,
    retryable: bool = True,
) -> str:
    """Retry with exponential backoff, or mark dead after max attempts. Returns new status."""
    now = _now()
    async with factory() as session:
        job = await session.scalar(
            select(JobRun).where(
                JobRun.id == job_id,
                JobRun.status == "running",
                JobRun.locked_by == owner_token,
            ).with_for_update()
        )
        if job is None:
            return "lost"
        job.last_error = error[:2000]
        job.lease_expires_at = None
        if retryable and job.attempts < job.max_attempts:
            job.status = "queued"
            job.run_after = now + timedelta(seconds=min(3600, 30 * 2 ** max(job.attempts - 1, 0)))
        else:
            job.status = "dead" if retryable else "failed"
            job.finished_at = now
        job.locked_by = None
        await session.commit()
        return job.status
