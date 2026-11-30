from datetime import datetime, timezone
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from india_global_news_api.core.config import Settings
from india_global_news_api.ai.sector_agents import get_sector_agent_profile
from india_global_news_api.api.routes.studio import (
    GenerateNewsNowBody,
    _find_retained_story_match,
    generate_news_now,
)
from india_global_news_api.db.base import Base
from india_global_news_api.db.models import NewsSource, PollRun, RSSItem
from india_global_news_api.main import create_app
from india_global_news_api.news_sources import DiscoveryArticle


class _FixtureDiscovery:
    async def search(self, query: str, *, limit: int = 25) -> list[DiscoveryArticle]:
        assert query == "battery safety"
        assert limit == 25
        return [
            DiscoveryArticle(
                title="Publisher-reported battery story",
                url="https://publisher.example/battery",
                publisher="publisher.example",
                seen_at=datetime(2026, 11, 2, tzinfo=timezone.utc).isoformat(),
                language="English",
                country="India",
            )
        ]


@pytest.mark.asyncio
async def test_legacy_generate_now_is_retired_and_retained_rss_matching_stays_sector_scoped(monkeypatch) -> None:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    now = datetime.now(timezone.utc)
    source_id, poll_id = uuid4(), uuid4()
    fixtures = [
        ("technology", "software", "Software technology company reports a platform update"),
        ("sports", "cricket", "Cricket team reports a tournament match update"),
        ("education", "university", "University education program reports a curriculum update"),
        ("pharmaceuticals-healthcare", "medicine", "Medicine safety report describes a healthcare update"),
        ("automotive", "vehicle", "Automotive vehicle manufacturer reports an electric vehicle update"),
    ]
    async with factory() as session:
        session.add(
            NewsSource(
                id=source_id,
                code="local-rss-generation-test",
                name="Authorized local RSS test source",
                feed_url="https://publisher.example/feed.xml",
                source_type="newsroom_rss",
                permission_status="development_testing_only",
                environment_scope="local",
                enabled=True,
                health_status="healthy",
            )
        )
        session.add(
            PollRun(
                id=poll_id,
                source_id=source_id,
                feed_url="https://publisher.example/feed.xml",
                status="succeeded",
                started_at=now,
                completed_at=now,
            )
        )
        session.add_all(
            [
                RSSItem(
                    id=uuid4(),
                    source_id=source_id,
                    poll_run_id=poll_id,
                    feed_url="https://publisher.example/feed.xml",
                    item_url=f"https://publisher.example/{sector}",
                    headline=headline,
                    summary=(
                        f"The retained {keyword} RSS summary reports that {headline.lower()}. "
                        "This synthetic fixture provides enough stored source text for safe "
                        "eligibility and sector matching without fetching an article page."
                    ),
                    published_at=now,
                    fetched_at=now,
                    raw_payload={},
                    dedupe_keys=[],
                    duplicate_reasons=[],
                    age_policy_status="within_maximum_age",
                    processing_eligible=True,
                )
                for sector, keyword, headline in fixtures
            ]
        )
        session.add(
            RSSItem(
                id=uuid4(),
                source_id=source_id,
                poll_run_id=poll_id,
                feed_url="https://publisher.example/feed.xml",
                item_url="https://publisher.example/ineligible",
                headline="Software technology company reports a platform update",
                summary="An ineligible newer row that must not be used by generation.",
                published_at=now,
                fetched_at=now.replace(year=now.year + 1),
                raw_payload={},
                dedupe_keys=[],
                duplicate_reasons=[],
                age_policy_status="within_maximum_age",
                processing_eligible=False,
            )
        )
        await session.commit()

    def fixture_blockers(item, source, settings, previous_run):
        if not item.processing_eligible:
            return ["fixture observation is processing-ineligible"]
        if not source.enabled or source.permission_status != "development_testing_only":
            return ["fixture source is not locally authorized"]
        if previous_run is not None:
            return ["fixture observation already has a run"]
        return []

    monkeypatch.setattr(
        "india_global_news_api.api.routes.studio._generation_blockers",
        fixture_blockers,
    )
    request = SimpleNamespace(
        app=SimpleNamespace(
            state=SimpleNamespace(
                session_factory=factory,
                settings=Settings(_env_file=None, ai_min_evidence_characters=20),
            )
        )
    )
    with pytest.raises(HTTPException) as retired:
        await generate_news_now(
            request,
            GenerateNewsNowBody(sector_slug="technology", topic="software"),
        )
    assert retired.value.status_code == 410

    async with factory() as session:
        for sector, keyword, _headline in fixtures:
            match = await _find_retained_story_match(
                request,
                get_sector_agent_profile(sector),
                keyword,
            )
            assert match is not None, f"No eligible retained RSS match for {sector}"
            assert _story_sector_slug(match.headline, match.summary) == sector

        assert await _find_retained_story_match(
            request,
            get_sector_agent_profile("sports"),
            "software platform",
        ) is None

    await engine.dispose()


def _story_sector_slug(headline: str, summary: str) -> str | None:
    from india_global_news_api.ai.sector_agents import resolve_sector_agent_profile

    resolution = resolve_sector_agent_profile(
        {"headline": headline, "summary": summary}
    )
    return resolution.profile.sector_slug if resolution.profile else None


@pytest.mark.asyncio
async def test_gdelt_discovery_is_auth_gated_metadata_only_and_never_grants_generation() -> None:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    source_id, poll_id, item_id = uuid4(), uuid4(), uuid4()
    now = datetime.now(timezone.utc)
    async with factory() as session:
        session.add_all(
            [
                NewsSource(
                    id=source_id,
                    code="pending-publisher",
                    name="Pending publisher",
                    feed_url="https://publisher.example/feed.xml",
                    source_type="newsroom_rss",
                    permission_status="pending_license_review",
                    environment_scope="none",
                    enabled=False,
                    health_status="unknown",
                ),
                PollRun(
                    id=poll_id,
                    source_id=source_id,
                    feed_url="https://publisher.example/feed.xml",
                    status="succeeded",
                    started_at=now,
                    completed_at=now,
                ),
                RSSItem(
                    id=item_id,
                    source_id=source_id,
                    poll_run_id=poll_id,
                    feed_url="https://publisher.example/feed.xml",
                    item_url="https://publisher.example/battery",
                    headline="Electric vehicle maker announces a new battery platform",
                    summary=(
                        "The electric vehicle maker announced a new battery platform for its "
                        "automotive lineup, according to its retained source report."
                    ),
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
    app = create_app(Settings(_env_file=None, editorial_read_token="read-token-that-is-at-least-32-characters"))
    app.state.session_factory = factory
    app.state.gdelt_discovery = _FixtureDiscovery()
    transport = httpx.ASGITransport(app=app)

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        denied = await client.get(
            "/api/v1/studio/discovery/search",
            params={"query": "battery safety", "sector_slug": "automotive"},
        )
        assert denied.status_code == 401

        headers = {"X-Studio-Token": "read-token-that-is-at-least-32-characters"}
        invalid_sector = await client.get(
            "/api/v1/studio/discovery/search",
            headers=headers,
            params={"query": "battery safety", "sector_slug": "not-a-real-sector"},
        )
        assert invalid_sector.status_code == 422

        response = await client.get(
            "/api/v1/studio/discovery/search",
            headers=headers,
            params={"query": "battery safety", "sector_slug": "automotive"},
        )
        assert response.status_code == 200
        payload = response.json()
        assert payload["article_text_retrieved"] is False
        assert payload["results"][0]["observation_id"] == str(item_id)
        assert payload["results"][0]["generation_eligible"] is False
        assert any("source is disabled" in reason.lower() for reason in payload["results"][0]["generation_blockers"])

        rights = await client.get("/api/v1/studio/source-rights", headers=headers)
        assert rights.status_code == 200
        assert {record["provider"] for record in rights.json()} >= {
            "GDELT Project DOC API",
            "openFDA",
            "PubMed Central Open Access",
            "Open Government Data India",
        }

    await engine.dispose()
