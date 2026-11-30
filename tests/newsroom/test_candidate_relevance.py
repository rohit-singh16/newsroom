from datetime import datetime, timezone
from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from india_global_news_api.db.base import Base
from india_global_news_api.db.models import NewsSource, NewsSourceSector, PollRun, RSSItem, Sector
from india_global_news_api.newsroom.candidates import _load_entries


@pytest.mark.asyncio
async def test_candidate_loading_uses_the_subject_level_technology_gate() -> None:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    tables = [
        Base.metadata.tables[name]
        for name in ("sectors", "news_source_sectors", "news_sources", "rss_poll_runs", "rss_items")
    ]
    async with engine.begin() as connection:
        await connection.run_sync(lambda sync: Base.metadata.create_all(sync, tables=tables))
    factory = async_sessionmaker(engine, expire_on_commit=False)
    source_id, poll_id = uuid4(), uuid4()
    now = datetime.now(timezone.utc)
    async with factory() as session:
        session.add_all(
            [
                Sector(
                    slug="technology",
                    display_name="Technology",
                    definition="Technology news.",
                    active=True,
                    taxonomy_version="v1",
                ),
                NewsSource(
                    id=source_id,
                    code="technology_candidate_test",
                    name="Technology candidate test source",
                    feed_url="https://fixture.invalid/feed.xml",
                    source_type="newsroom_rss",
                    permission_status="development_testing_only",
                    environment_scope="local",
                    enabled=True,
                    health_status="healthy",
                ),
                NewsSourceSector(
                    source_id=source_id,
                    sector_slug="technology",
                    mapping_status="reviewed",
                    provenance="test",
                    reviewed_by="test",
                    reviewed_at=now,
                ),
                PollRun(
                    id=poll_id,
                    source_id=source_id,
                    feed_url="https://fixture.invalid/feed.xml",
                    status="succeeded",
                    started_at=now,
                ),
                RSSItem(
                    source_id=source_id,
                    poll_run_id=poll_id,
                    feed_url="https://fixture.invalid/feed.xml",
                    item_url="https://fixture.invalid/technology",
                    headline="Infosys launches cybersecurity platform for enterprises",
                    summary=(
                        "The software services company said the cybersecurity platform helps "
                        "enterprise cloud customers detect threats."
                    ),
                    published_at=now,
                    fetched_at=now,
                    raw_payload={},
                    dedupe_keys=[],
                    duplicate_reasons=[],
                    age_policy_status="within_maximum_age",
                    processing_eligible=True,
                ),
                RSSItem(
                    source_id=source_id,
                    poll_run_id=poll_id,
                    feed_url="https://fixture.invalid/feed.xml",
                    item_url="https://fixture.invalid/jpmorgan",
                    headline="JPMorgan Chase software glitch delays transactions, may affect other banks",
                    summary=(
                        "A software glitch at JPMorgan Chase delayed transactions and affected "
                        "online banking customers at several US banks."
                    ),
                    published_at=now,
                    fetched_at=now,
                    raw_payload={},
                    dedupe_keys=[],
                    duplicate_reasons=[],
                    age_policy_status="within_maximum_age",
                    processing_eligible=True,
                ),
                RSSItem(
                    source_id=source_id,
                    poll_run_id=poll_id,
                    feed_url="https://fixture.invalid/feed.xml",
                    item_url="https://fixture.invalid/market",
                    headline="Sensex slumps 500 points, Nifty below 25,250 amid profit booking",
                    summary="Information technology stocks were among the losers as the indices fell.",
                    published_at=now,
                    fetched_at=now,
                    raw_payload={},
                    dedupe_keys=[],
                    duplicate_reasons=[],
                    age_policy_status="within_maximum_age",
                    processing_eligible=True,
                ),
            ]
        )
        await session.commit()

    async with factory() as session:
        entries = await _load_entries(session, "technology", 72)

    assert [entry.item.headline for entry in entries] == [
        "Infosys launches cybersecurity platform for enterprises"
    ]
    await engine.dispose()
