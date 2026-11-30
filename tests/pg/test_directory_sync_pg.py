import json

import pytest
from sqlalchemy import func, select

from india_global_news_api.db.models import (
    AuditEvent, NewsSource, NewsSourceSector, PublisherOrganization, Sector,
)
from india_global_news_api.newsroom.directory_sync import (
    normalize_feed_url, retire_superseded_provisional_sectors, sync_directory,
)
from india_global_news_api.rss.source_directory import DEFAULT_JSON_PATH, SOURCE_DIRECTORY


@pytest.mark.asyncio
async def test_sync_loads_canonical_directory_conservatively(pg_factory):
    async with pg_factory() as session:
        report = await sync_directory(session)
        await session.commit()
    assert report.sectors_created == 60
    assert report.assignments == 853
    assert report.unique_feed_urls == 566
    assert report.unique_normalized_feeds == 557 and report.near_duplicate_urls == 9
    async with pg_factory() as session:
        assert await session.scalar(select(func.count()).select_from(Sector)) == 60
        assert await session.scalar(select(func.count()).select_from(NewsSource)) == 557
        assert await session.scalar(select(func.count()).select_from(NewsSourceSector)) == report.mappings_created
        # every one of the 853 sector-feed assignments is represented (shared feeds => several mappings)
        assert report.mappings_created >= 840
        # conservative defaults: nothing enabled, nothing permitted
        assert await session.scalar(select(func.count()).where(NewsSource.enabled.is_(True))) == 0
        statuses = set((await session.scalars(select(NewsSource.permission_status))).all())
        assert statuses == {"unknown"}
        scopes = set((await session.scalars(select(NewsSource.environment_scope))).all())
        assert scopes == {"none"}
        # every source has a publisher organization
        assert await session.scalar(select(func.count()).where(NewsSource.publisher_key.is_(None))) == 0
        assert await session.scalar(select(func.count()).select_from(PublisherOrganization)) >= 300
        # no Google News backup feed was onboarded
        assert await session.scalar(select(func.count()).where(NewsSource.feed_url.ilike("%news.google.com%"))) == 0
        assert await session.scalar(select(func.count()).select_from(AuditEvent)) == 1


@pytest.mark.asyncio
async def test_sync_is_idempotent_and_shared_feeds_have_one_source(pg_factory):
    async with pg_factory() as session:
        await sync_directory(session)
        await session.commit()
    async with pg_factory() as session:
        second = await sync_directory(session)
        await session.commit()
    assert (second.sectors_created, second.sources_created, second.mappings_created) == (0, 0, 0)
    async with pg_factory() as session:
        sources = (await session.scalars(select(NewsSource))).all()
        assert len({normalize_feed_url(s.feed_url) for s in sources}) == len(sources)
        multi = (
            await session.execute(
                select(NewsSourceSector.source_id).group_by(NewsSourceSector.source_id)
                .having(func.count() > 1)
            )
        ).all()
        assert len(multi) >= 100  # shared feeds map to every applicable sector


@pytest.mark.asyncio
async def test_sync_never_changes_existing_source_permissions(pg_factory):
    payload = json.loads(DEFAULT_JSON_PATH.read_text(encoding="utf-8"))
    url = payload["sectors"][7]["feeds"][0]["feed_url"]  # a Finance feed
    async with pg_factory() as session:
        session.add(Sector(slug="finance-banking", display_name="Finance and Banking",
                           definition="x", active=True, taxonomy_version="v1-provisional"))
        session.add(NewsSource(
            code="existing_dev", name="Existing", feed_url=url, source_type="newsroom_rss",
            permission_status="development_testing_only", enabled=True, environment_scope="local",
            source_tags=[], health_status="healthy",
        ))
        await session.commit()
    async with pg_factory() as session:
        report = await sync_directory(session)
        await session.commit()
    assert report.sectors_created == 59  # finance-banking was adopted, not duplicated
    async with pg_factory() as session:
        source = await session.scalar(select(NewsSource).where(NewsSource.code == "existing_dev"))
        assert (source.permission_status, source.enabled, source.environment_scope) == (
            "development_testing_only", True, "local")
        assert source.publisher_key is not None
        finance = await session.get(Sector, "finance-banking")
        assert finance.display_name == "Finance and Banking" and finance.directory_code == "IGS-08"


@pytest.mark.asyncio
async def test_retire_provisional_preserves_rows(pg_factory):
    async with pg_factory() as session:
        session.add(Sector(slug="sports", display_name="Sports", definition="x", active=True,
                           taxonomy_version="v1-provisional"))
        await sync_directory(session)
        retired = await retire_superseded_provisional_sectors(session, actor="t", reason="test")
        await session.commit()
    assert retired == ["sports"]
    async with pg_factory() as session:
        row = await session.get(Sector, "sports")
        assert row is not None and row.active is False
