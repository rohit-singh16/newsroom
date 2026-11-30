import asyncio
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from india_global_news_api.db.models import JobRun
from india_global_news_api.newsroom import jobs


@pytest.mark.asyncio
async def test_enqueue_is_idempotent_for_active_jobs(pg_factory):
    async with pg_factory() as session:
        first, created1 = await jobs.enqueue(session, "poll_source", {"s": 1}, dedupe_key="poll:1")
        second, created2 = await jobs.enqueue(session, "poll_source", {"s": 1}, dedupe_key="poll:1")
        await session.commit()
    assert created1 and not created2 and first.id == second.id


@pytest.mark.asyncio
async def test_concurrent_workers_claim_distinct_jobs(pg_factory):
    async with pg_factory() as session:
        for i in range(6):
            await jobs.enqueue(session, "poll_source", {"i": i}, dedupe_key=f"poll:{i}")
        await session.commit()
    claimed = await asyncio.gather(*[jobs.claim_next(pg_factory, f"w{i}") for i in range(6)])
    ids = [job.id for job in claimed if job]
    assert len(ids) == 6 and len(set(ids)) == 6


@pytest.mark.asyncio
async def test_expired_lease_is_recovered_after_worker_death(pg_factory):
    async with pg_factory() as session:
        await jobs.enqueue(session, "poll_source", {}, dedupe_key="poll:x")
        await session.commit()
    job = await jobs.claim_next(pg_factory, "dying-worker", lease_seconds=1)
    assert job.attempts == 1
    assert await jobs.claim_next(pg_factory, "other") is None  # lease still valid
    async with pg_factory() as session:
        row = await session.get(JobRun, job.id)
        row.lease_expires_at = datetime.now(timezone.utc) - timedelta(seconds=5)
        await session.commit()
    recovered = await jobs.claim_next(pg_factory, "survivor")
    assert recovered.id == job.id and recovered.attempts == 2 and recovered.locked_by.startswith("survivor:")


@pytest.mark.asyncio
async def test_failure_retries_with_backoff_then_dies(pg_factory):
    async with pg_factory() as session:
        job, _ = await jobs.enqueue(session, "poll_source", {}, max_attempts=2)
        await session.commit()
    claimed = await jobs.claim_next(pg_factory, "w")
    assert await jobs.fail(pg_factory, claimed.id, "boom", owner_token=claimed.locked_by) == "queued"
    async with pg_factory() as session:
        row = await session.get(JobRun, job.id)
        assert row.run_after > datetime.now(timezone.utc) and row.last_error == "boom"
        row.run_after = datetime.now(timezone.utc) - timedelta(seconds=1)
        await session.commit()
    claimed = await jobs.claim_next(pg_factory, "w")
    assert claimed.attempts == 2
    assert await jobs.fail(pg_factory, claimed.id, "boom again", owner_token=claimed.locked_by) == "dead"
