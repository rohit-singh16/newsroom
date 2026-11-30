from __future__ import annotations

from datetime import datetime, timezone
from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from india_global_news_api.db.base import Base
from india_global_news_api.db.models import (
    NewsSource,
    NewsSourceSector,
    PollRun,
    RSSItem,
    Sector,
    SectorAlias,
)
from india_global_news_api.taxonomy import (
    PROVISIONAL_SECTORS,
    get_sector_by_slug,
    identify_unresolved_sector_values,
    list_active_sectors,
    list_source_sectors,
    resolve_reviewed_alias,
    validate_sector_assignments,
)


@pytest.mark.asyncio
async def test_initial_catalogue_has_unique_canonical_slugs_and_active_definitions() -> None:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        await connection.run_sync(
            lambda sync: Base.metadata.create_all(sync, tables=[Base.metadata.tables["sectors"]])
        )
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as session:
        session.add_all(
            [
                Sector(
                    slug=definition.slug,
                    display_name=definition.display_name,
                    definition=definition.definition,
                    active=True,
                    taxonomy_version="v1-provisional",
                )
                for definition in PROVISIONAL_SECTORS
            ]
        )
        await session.commit()
        rows = await list_active_sectors(session)

    assert len(rows) == 11
    assert len({sector.slug for sector in rows}) == len(rows)
    assert {sector.slug for sector in rows} == {
        "finance-banking",
        "technology",
        "artificial-intelligence",
        "sports",
        "pharmaceuticals-healthcare",
        "education",
        "petroleum-energy",
        "agriculture",
        "automotive",
        "international-trade",
        "government-public-policy",
    }
    assert all(sector.display_name and sector.definition for sector in rows)
    await engine.dispose()


@pytest.mark.asyncio
async def test_alias_resolution_requires_review_and_reports_unknown_or_ambiguous_values() -> None:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        await connection.run_sync(
            lambda sync: Base.metadata.create_all(
                sync,
                tables=[
                    Base.metadata.tables["sectors"],
                    Base.metadata.tables["sector_aliases"],
                ],
            )
        )
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as session:
        finance = Sector(
            slug="finance-banking",
            display_name="Finance and Banking",
            definition="Financial services.",
            taxonomy_version="v1-provisional",
        )
        technology = Sector(
            slug="technology",
            display_name="Technology",
            definition="Technology.",
            taxonomy_version="v1-provisional",
        )
        session.add_all(
            [
                finance,
                technology,
                SectorAlias(
                    normalized_alias="banking",
                    sector_slug=finance.slug,
                    review_status="reviewed",
                    provenance="test_review",
                    reviewed_by="test_editor",
                    reviewed_at=datetime.now(timezone.utc),
                ),
                SectorAlias(
                    normalized_alias="finance",
                    sector_slug=finance.slug,
                    review_status="review_required",
                    provenance="legacy_value",
                ),
                SectorAlias(
                    normalized_alias="general",
                    sector_slug=finance.slug,
                    review_status="reviewed",
                    provenance="review_one",
                    reviewed_by="test_editor",
                    reviewed_at=datetime.now(timezone.utc),
                ),
                SectorAlias(
                    normalized_alias="general",
                    sector_slug=technology.slug,
                    review_status="review_required",
                    provenance="unresolved_conflict",
                ),
            ]
        )
        await session.commit()

        assert (await get_sector_by_slug(session, "finance-banking")).slug == "finance-banking"
        resolved = await resolve_reviewed_alias(session, "BANKING")
        needs_review = await resolve_reviewed_alias(session, "finance")
        ambiguous = await resolve_reviewed_alias(session, "general")
        unknown = await resolve_reviewed_alias(session, "healthcare")
        unresolved = await identify_unresolved_sector_values(
            session, ["finance", "general", "healthcare", "finance-banking"]
        )

    assert resolved.status == "resolved_alias"
    assert resolved.sector.slug == "finance-banking"
    assert needs_review.status == "review_required"
    assert ambiguous.status == "ambiguous"
    assert ambiguous.candidate_slugs == ("finance-banking", "technology")
    assert unknown.status == "unknown"
    assert set(unresolved) == {"finance", "general", "healthcare"}
    await engine.dispose()


@pytest.mark.asyncio
async def test_source_mappings_are_routing_hints_not_observation_classifications() -> None:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        await connection.run_sync(
            lambda sync: Base.metadata.create_all(
                sync,
                tables=[
                    Base.metadata.tables["sectors"],
                    Base.metadata.tables["news_sources"],
                    Base.metadata.tables["news_source_sectors"],
                    Base.metadata.tables["rss_poll_runs"],
                    Base.metadata.tables["rss_items"],
                ],
            )
        )
    factory = async_sessionmaker(engine, expire_on_commit=False)
    source_id, poll_id, item_id = uuid4(), uuid4(), uuid4()
    now = datetime.now(timezone.utc)
    async with factory() as session:
        session.add_all(
            [
                Sector(
                    slug="finance-banking",
                    display_name="Finance and Banking",
                    definition="Financial services.",
                    taxonomy_version="v1-provisional",
                ),
                Sector(
                    slug="government-public-policy",
                    display_name="Government and Public Policy",
                    definition="Public policy.",
                    taxonomy_version="v1-provisional",
                ),
                NewsSource(
                    id=source_id,
                    code="test_multi_sector_source",
                    name="Test source",
                    feed_url="https://fixture.invalid/feed.xml",
                    source_type="official_press_release_feed",
                    permission_status="development_testing_only",
                    environment_scope="local",
                    enabled=False,
                    sector="legacy-finance",
                ),
            ]
        )
        await session.flush()
        session.add_all(
            [
                NewsSourceSector(
                    source_id=source_id,
                    sector_slug="finance-banking",
                    mapping_status="reviewed",
                    provenance="test",
                ),
                NewsSourceSector(
                    source_id=source_id,
                    sector_slug="government-public-policy",
                    mapping_status="reviewed",
                    provenance="test",
                ),
                PollRun(
                    id=poll_id,
                    source_id=source_id,
                    feed_url="https://fixture.invalid/feed.xml",
                    status="succeeded",
                    started_at=now,
                ),
            ]
        )
        await session.flush()
        item = RSSItem(
            id=item_id,
            source_id=source_id,
            poll_run_id=poll_id,
            feed_url="https://fixture.invalid/feed.xml",
            headline="An item from a multi-sector source",
            fetched_at=now,
            raw_payload={},
            dedupe_keys=[],
            duplicate_reasons=[],
            age_policy_status="unknown",
            processing_eligible=False,
        )
        session.add(item)
        await session.commit()

        mappings = await list_source_sectors(session, source_id)
        source = await session.get(NewsSource, source_id)
        observation = await session.get(RSSItem, item_id)
        assert source.enabled is False
        assert source.permission_status == "development_testing_only"
        assert source.sector == "legacy-finance"
        assert not hasattr(observation, "sector_slug")
        assert len(mappings) == 2

    assert {mapping.slug for mapping in mappings} == {
        "finance-banking",
        "government-public-policy",
    }
    await engine.dispose()


@pytest.mark.asyncio
async def test_primary_and_secondary_sector_assignments_require_active_unique_canonical_slugs() -> None:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        await connection.run_sync(
            lambda sync: Base.metadata.create_all(sync, tables=[Base.metadata.tables["sectors"]])
        )
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as session:
        session.add_all(
            [
                Sector(
                    slug="finance-banking",
                    display_name="Finance and Banking",
                    definition="Financial services.",
                    taxonomy_version="v1-provisional",
                ),
                Sector(
                    slug="technology",
                    display_name="Technology",
                    definition="Technology.",
                    taxonomy_version="v1-provisional",
                ),
                Sector(
                    slug="inactive",
                    display_name="Inactive",
                    definition="Inactive sector.",
                    active=False,
                    taxonomy_version="v1-provisional",
                ),
            ]
        )
        await session.commit()
        assignment = await validate_sector_assignments(
            session, "finance-banking", ["technology"]
        )
        with pytest.raises(ValueError, match="primary sector"):
            await validate_sector_assignments(
                session, "finance-banking", ["finance-banking"]
            )
        with pytest.raises(ValueError, match="unique"):
            await validate_sector_assignments(
                session, "finance-banking", ["technology", "technology"]
            )
        with pytest.raises(ValueError, match="Unknown or inactive"):
            await validate_sector_assignments(session, "inactive", [])
        with pytest.raises(ValueError, match="Unknown or inactive"):
            await validate_sector_assignments(session, "unmapped-legacy-value", [])

    assert assignment.primary_sector_slug == "finance-banking"
    assert assignment.secondary_sector_slugs == ("technology",)
    await engine.dispose()
