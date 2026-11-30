from datetime import datetime, timedelta, timezone
from email.utils import format_datetime

import pytest
from sqlalchemy import func, select

from india_global_news_api.db.models import (
    AuditEvent, JobRun, NewsSource, NewsSourceSector, PublisherOrganization, RSSItem, SourcePermissionEvent,
    StoryCandidate,
)
from india_global_news_api.newsroom import jobs
from india_global_news_api.newsroom.admin_ops import AdminOperationError, set_publisher_ownership, set_source_permission
from india_global_news_api.newsroom.directory_sync import sync_directory
from india_global_news_api.newsroom.settings_store import set_setting
from india_global_news_api.newsroom.worker import Worker, scheduler_tick
from india_global_news_api.rss.fetch import FetchResult
from tests.pg.helpers import MockOllama, ORGS


class FakeFetcher:
    """Serves one RSS item per feed from the shared Bajaj story (publisher-specific wording)."""

    def __init__(self, texts):
        self.texts, self.calls = texts, []

    async def fetch(self, feed_url, *, etag=None, last_modified=None):
        self.calls.append(feed_url)
        headline, summary = self.texts[feed_url]
        now = format_datetime(datetime.now(timezone.utc) - timedelta(minutes=20))
        xml = f"""<?xml version="1.0"?><rss version="2.0"><channel><title>t</title><item>
<title>{headline}</title><link>{feed_url}/story-1</link><guid>{feed_url}-1</guid>
<description>{summary}</description><pubDate>{now}</pubDate>
<media:thumbnail xmlns:media="http://search.yahoo.com/mrss/" url="https://img.example/{abs(hash(feed_url)) % 999}.jpg" width="640" height="360"/>
</item></channel></rss>""".encode()
        return FetchResult("body", 200, xml, "application/rss+xml", None, None, feed_url)


async def _prepare(factory, n_orgs=3):
    async with factory() as session:
        await sync_directory(session)
        # These tests exercise polling/queue durability, not the separate
        # auto-generation path, so keep candidate generation editor-driven.
        await set_setting(session, "auto_generate_eligible_stories", False, actor="test")
        await session.commit()
    async with factory() as session:
        finance = (await session.execute(
            select(NewsSource).join(NewsSourceSector, NewsSourceSector.source_id == NewsSource.id)
            .where(NewsSourceSector.sector_slug == "finance-banking", NewsSource.source_kind == "publisher")
            .order_by(NewsSource.code))).scalars().all()
        chosen, seen = [], set()
        for s in finance:
            if s.publisher_key not in seen:
                seen.add(s.publisher_key)
                chosen.append(s)
            if len(chosen) == n_orgs:
                break
        texts = {}
        for source, (_, _, headline, summary) in zip(chosen, ORGS):
            texts[source.feed_url] = (headline, summary)
            await set_source_permission(
                session, source.id, actor="admin@igen", reference="TEST-AUTH-2026-11 local development testing",
                permission_status="development_testing_only", environment_scope="local", enabled=True)
            await set_publisher_ownership(session, source.publisher_key, actor="admin@igen",
                                          reference="TEST ownership review 2026-11", ownership_status="verified",
                                          ownership_group=None, org_type="publisher")
        await session.commit()
        return texts


@pytest.mark.asyncio
async def test_permission_changes_need_reference_and_are_audited(pg_factory):
    async with pg_factory() as session:
        await sync_directory(session)
        await session.commit()
        source = (await session.scalars(select(NewsSource).limit(1))).one()
        with pytest.raises(AdminOperationError):
            await set_source_permission(session, source.id, actor="a", reference="x", enabled=True)
        with pytest.raises(AdminOperationError):  # enabling an unknown-permission source is refused
            await set_source_permission(session, source.id, actor="a", reference="TEST-REFERENCE-1", enabled=True)
        out = await set_source_permission(session, source.id, actor="a", reference="TEST-REFERENCE-1",
                                          permission_status="development_testing_only", environment_scope="local", enabled=True)
        await session.commit()
        assert out["changed"] and out["enabled"]
        events = (await session.scalars(select(SourcePermissionEvent))).all()
        assert len(events) == 1 and events[0].authorization_reference == "TEST-REFERENCE-1"
        assert events[0].change["before"]["permission_status"] == "unknown"
        assert await session.scalar(select(func.count()).where(AuditEvent.action == "source.permission_changed")) == 1


@pytest.mark.asyncio
async def test_scheduler_polls_worker_ingests_dedupes_and_builds_a_candidate(pg_factory):
    texts = await _prepare(pg_factory)
    settings = MockOllama().settings()
    fetcher = FakeFetcher(texts)
    worker = Worker(pg_factory, settings, worker_id="w1", fetcher_factory=lambda: fetcher)
    tick = await scheduler_tick(pg_factory, settings)
    assert tick["queued"] == 3  # only the three permitted sources; 554 others are never polled
    while await worker.run_once():
        pass
    assert sorted(fetcher.calls) == sorted(texts)  # exactly the permitted feeds were fetched
    async with pg_factory() as session:
        assert await session.scalar(select(func.count()).select_from(RSSItem)) == 3
        cand = (await session.scalars(select(StoryCandidate).where(StoryCandidate.sector_slug == "finance-banking"))).one()
        assert (cand.status, cand.independent_count) == ("eligible", 3)
        assert await session.scalar(select(func.count()).where(JobRun.status == "dead")) == 0
        assert await session.scalar(select(func.count()).where(JobRun.job_type == "generate_article")) == 0  # never auto
    # a second cycle after the interval: same items are duplicates, no duplicate observations or candidates
    async with pg_factory() as session:
        for s in (await session.scalars(select(NewsSource).where(NewsSource.enabled.is_(True)))).all():
            s.last_poll_at = datetime.now(timezone.utc) - timedelta(hours=2)
        await session.commit()
    assert (await scheduler_tick(pg_factory, settings))["queued"] == 3
    while await worker.run_once():
        pass
    async with pg_factory() as session:
        # re-seen items are recorded as duplicate observations, never as new unique stories
        assert await session.scalar(select(func.count()).select_from(RSSItem).where(RSSItem.duplicate_of_id.is_(None))) == 3
        assert await session.scalar(select(func.count()).select_from(RSSItem).where(RSSItem.duplicate_of_id.is_not(None))) == 3
        cands = (await session.scalars(select(StoryCandidate))).all()
        assert len(cands) == 1 and cands[0].item_count == 3


@pytest.mark.asyncio
async def test_worker_restart_does_not_lose_an_in_flight_job(pg_factory):
    texts = await _prepare(pg_factory)
    settings = MockOllama().settings()
    await scheduler_tick(pg_factory, settings)
    dying = await jobs.claim_next(pg_factory, "dying-worker", lease_seconds=1)  # claims then 'crashes'
    async with pg_factory() as session:
        row = await session.get(JobRun, dying.id)
        row.lease_expires_at = datetime.now(timezone.utc) - timedelta(seconds=30)
        await session.commit()
    fetcher = FakeFetcher(texts)
    survivor = Worker(pg_factory, settings, worker_id="survivor", fetcher_factory=lambda: fetcher)
    while await survivor.run_once():
        pass
    async with pg_factory() as session:
        done = await session.get(JobRun, dying.id)
        assert done.status == "succeeded" and done.attempts == 2
        assert done.locked_by.startswith("survivor:")
        assert await session.scalar(select(func.count()).select_from(RSSItem)) == 3


@pytest.mark.asyncio
async def test_unpermitted_sources_are_never_polled_even_if_enqueued(pg_factory):
    async with pg_factory() as session:
        await sync_directory(session)
        await session.commit()
        source, sector = (await session.execute(
            select(NewsSource, NewsSourceSector.sector_slug).join(NewsSourceSector, NewsSourceSector.source_id == NewsSource.id).limit(1))).first()
        await jobs.enqueue(session, "poll_source", {"source_id": str(source.id), "sector_slug": sector}, dedupe_key="x")
        await session.commit()
    fetcher = FakeFetcher({})
    worker = Worker(pg_factory, MockOllama().settings(), worker_id="w", fetcher_factory=lambda: fetcher)
    assert await worker.run_once()
    assert fetcher.calls == []  # blocked before any network access
    async with pg_factory() as session:
        job = (await session.scalars(select(JobRun))).one()
        assert job.status == "failed" and "blocked" in job.last_error
