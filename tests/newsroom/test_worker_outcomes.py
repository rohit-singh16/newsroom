from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from india_global_news_api.core.config import Settings
from india_global_news_api.db.base import Base
from india_global_news_api.db.models import (
    JobRun, NewsSource, PollRun, RSSItem, Sector, StoryCandidate, StoryCandidateItem, StoryCluster,
)
from india_global_news_api.newsroom.generation import GenerationResult
from india_global_news_api.newsroom import worker as worker_module
from india_global_news_api.newsroom.settings_store import SPECS, all_settings
from india_global_news_api.newsroom.worker import Worker


async def _database():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    return engine, async_sessionmaker(engine, expire_on_commit=False)


async def _enqueue(factory, job_type: str, payload: dict, *, max_attempts: int = 3):
    async with factory() as session:
        job = JobRun(
            job_type=job_type,
            payload=payload,
            status="queued",
            attempts=0,
            max_attempts=max_attempts,
            run_after=datetime.now(timezone.utc) - timedelta(seconds=1),
        )
        session.add(job)
        await session.commit()
        return job.id


@pytest.mark.asyncio
@pytest.mark.parametrize(("retryable", "expected_status"), [(True, "queued"), (False, "failed")])
async def test_poll_failures_are_recorded_as_job_failures(monkeypatch, retryable, expected_status):
    engine, factory = await _database()
    source_id = uuid4()
    job_id = await _enqueue(
        factory, "poll_source", {"source_id": str(source_id), "sector_slug": "technology"}
    )

    async def failed_poll(*_args, **_kwargs):
        return type("PollResult", (), {
            "status": "failed", "error_code": "dns_resolution_timeout",
            "error_summary": "DNS lookup timed out", "retryable": retryable,
            "new_unique_item_count": 0,
        })()

    monkeypatch.setattr(worker_module, "poll_registered_source", failed_poll)
    worker = Worker(factory, Settings(_env_file=None))
    try:
        assert await worker.run_once(job_types=("poll_source",)) is True
        async with factory() as session:
            job = await session.get(JobRun, job_id)
            assert job.status == expected_status
            assert "dns_resolution_timeout" in job.last_error
            assert job.attempts == 1
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("transient_error_code", ["ollama_unavailable", "ollama_server_error"])
async def test_retryable_ai_job_uses_a_fresh_generation_revision(monkeypatch, transient_error_code):
    engine, factory = await _database()
    candidate_id = uuid4()
    job_id = await _enqueue(
        factory, "generate_article", {"candidate_id": str(candidate_id), "revision": 1}
    )
    revisions = []

    async def generate(_factory, _settings, _candidate_id, *, revision, **_kwargs):
        revisions.append(revision)
        if len(revisions) == 1:
            return GenerationResult(run_id=uuid4(), status="failed", error_code=transient_error_code)
        return GenerationResult(run_id=uuid4(), status="ready_for_review", qa_outcome="PASS")

    monkeypatch.setattr(worker_module, "generate_article", generate)
    worker = Worker(factory, Settings(_env_file=None))
    try:
        assert await worker.run_once(job_types=("generate_article",)) is True
        async with factory() as session:
            job = await session.get(JobRun, job_id)
            assert job.status == "queued" and job.attempts == 1
            job.run_after = datetime.now(timezone.utc) - timedelta(seconds=1)
            await session.commit()

        assert await worker.run_once(job_types=("generate_article",)) is True
        async with factory() as session:
            job = await session.scalar(select(JobRun).where(JobRun.id == job_id))
            assert job.status == "succeeded" and job.attempts == 2
        assert revisions == [1, 2]
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_auto_generation_queues_only_recent_accepted_production_candidates_once(monkeypatch):
    engine, factory = await _database()
    now = datetime.now(timezone.utc)
    sector_slug = "finance-banking"
    source_id, poll_id, item_id = uuid4(), uuid4(), uuid4()
    cluster_id, candidate_id = uuid4(), uuid4()
    async with factory() as session:
        session.add(Sector(slug=sector_slug, display_name="Finance and Banking", definition="Finance news", taxonomy_version="test"))
        session.add(NewsSource(
            id=source_id, code="auto-test-source", name="Test Publisher", feed_url="https://publisher.test/feed.xml",
            source_type="newsroom_rss", permission_status="approved", enabled=True, environment_scope="local",
        ))
        session.add(PollRun(
            id=poll_id, source_id=source_id, trigger="test", status="succeeded", started_at=now,
            feed_url="https://publisher.test/feed.xml",
        ))
        session.add(RSSItem(
            id=item_id, source_id=source_id, poll_run_id=poll_id, feed_url="https://publisher.test/feed.xml",
            item_url="https://publisher.test/story", headline="Central bank reports a policy update",
            summary="A sufficiently detailed summary of the current central bank policy update.", published_at=now, fetched_at=now,
            raw_payload={}, age_policy_status="within_maximum_age", processing_eligible=True,
        ))
        session.add(StoryCluster(id=cluster_id, status="active"))
        candidate = StoryCandidate(
            id=candidate_id, sector_slug=sector_slug, anchor_rss_item_id=item_id,
            headline="Central bank reports a policy update", status="accepted", item_count=1,
            independent_count=3, required_count=3, cluster_id=cluster_id, detail={},
            first_seen_at=now, last_seen_at=now,
        )
        session.add(candidate)
        session.add(StoryCandidateItem(candidate_id=candidate_id, rss_item_id=item_id))
        await session.commit()

    worker = Worker(factory, Settings(_env_file=None))
    monkeypatch.setattr(worker_module, "ai_use_blockers", lambda *_args: ())
    try:
        async with factory() as session:
            settings = await all_settings(session)
            assert SPECS["poll_interval_minutes"].default == 5
            queued = await worker._auto_queue_new_eligible(session, [await session.get(StoryCandidate, candidate_id)], settings)
            await session.commit()
        assert queued == 1
        async with factory() as session:
            job = await session.scalar(select(JobRun).where(JobRun.dedupe_key == f"generate:{candidate_id}:1"))
            assert job is not None and job.status == "queued"
            assert job.payload["actor"] == "newsroom-auto"
            assert (await session.get(StoryCandidate, candidate_id)).status == "accepted"
            again = await worker._auto_queue_new_eligible(session, [await session.get(StoryCandidate, candidate_id)], settings)
            assert again == 0
    finally:
        await engine.dispose()
