from datetime import datetime, timezone
from uuid import UUID, uuid4

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from india_global_news_api.core.config import Settings
from india_global_news_api.api.routes.reader import _md_html
from india_global_news_api.db.base import Base
from india_global_news_api.db.models import (
    PublishedArticle,
    ReaderAccount,
    ReaderSectorPreference,
    Sector,
    SectorAlias,
)
from india_global_news_api.main import create_app
from india_global_news_api.taxonomy import PROVISIONAL_SECTORS


def test_public_article_markdown_uses_safe_paragraph_heading_and_list_rendering() -> None:
    rendered = _md_html("## Context\n\n- First point\n- Second point\n\n<script>alert(1)</script>")
    assert "<h2>Context</h2>" in rendered
    assert "<ul><li>First point</li><li>Second point</li></ul>" in rendered
    assert "<script>" not in rendered
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in rendered


@pytest.mark.asyncio
async def test_adult_accounts_and_reader_feeds_are_isolated_and_public_only_reads_published_fixtures() -> None:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    names = (
        "sectors",
        "sector_aliases",
        "reader_accounts",
        "reader_sector_preferences",
        "published_articles",
        "article_corrections",
        "article_images",
    )
    async with engine.begin() as connection:
        await connection.run_sync(lambda sync: Base.metadata.create_all(sync, tables=[Base.metadata.tables[name] for name in names]))
    factory = async_sessionmaker(engine, expire_on_commit=False)
    now = datetime.now(timezone.utc)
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
        session.add_all([
            PublishedArticle(
                id=uuid4(), draft_version_id=uuid4(), slug="test-fixture-trade", headline="TEST FIXTURE — trade article",
                markdown="TEST FIXTURE ONLY. Not a production news article.", sector_slug="international-trade",
                attribution=[{"publisher": "Test Fixture", "url": "https://fixture.invalid/story"}],
                publisher_identity="Test fixture publisher", destination="test_fixture", receipt="TEST-ONLY-RECEIPT",
                canonical_url="https://fixture.invalid/test-fixture-trade", publication_status="published",
                published_at=now, updated_at=now,
            ),
            PublishedArticle(
                id=uuid4(), draft_version_id=uuid4(), slug="test-fixture-health", headline="TEST FIXTURE — healthcare article",
                markdown="TEST FIXTURE ONLY. Not a production news article.", sector_slug="healthcare",
                attribution=[{"publisher": "Test Fixture", "url": "https://fixture.invalid/story"}],
                publisher_identity="Test fixture publisher", destination="test_fixture", receipt="TEST-ONLY-RECEIPT",
                canonical_url="https://fixture.invalid/test-fixture-health", publication_status="published",
                published_at=now, updated_at=now,
            ),
            PublishedArticle(
                id=uuid4(), draft_version_id=uuid4(), slug="held-fixture", headline="Held draft fixture",
                markdown="Must never be visible.", sector_slug="healthcare", attribution=[],
                publisher_identity="Test fixture", destination="none", receipt="", canonical_url="",
                publication_status="held", published_at=now, updated_at=now,
            ),
        ])
        await session.commit()

    app = create_app(Settings(_env_file=None, reader_session_secret="test-session-secret-with-at-least-32-bytes"))
    app.state.session_factory = factory
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as reader_a, httpx.AsyncClient(transport=transport, base_url="http://testserver") as reader_b, httpx.AsyncClient(transport=transport, base_url="http://testserver") as reader_login:
        missing_declaration = await reader_a.post("/api/v1/reader/signup", json={"email": "a@example.test", "password": "A-long-test-password", "adult_declaration": False})
        assert missing_declaration.status_code == 422

        account_a = await reader_a.post("/api/v1/reader/signup", json={"email": "a@example.test", "password": "A-long-test-password", "adult_declaration": True})
        account_b = await reader_b.post("/api/v1/reader/signup", json={"email": "b@example.test", "password": "B-long-test-password", "adult_declaration": True})
        assert account_a.status_code == account_b.status_code == 201
        assert account_a.json()["adult_eligibility_status"] == "self_declared_18_or_older"
        assert account_a.json()["adult_declaration_at"]
        csrf_a, csrf_b = account_a.json()["csrf_token"], account_b.json()["csrf_token"]

        async with factory() as session:
            stored = await session.scalar(select(ReaderAccount).where(ReaderAccount.email == "a@example.test"))
            assert stored is not None and stored.password_hash.startswith("pbkdf2_sha256$")
            assert "A-long-test-password" not in stored.password_hash
        duplicate = await reader_a.post("/api/v1/reader/signup", json={"email": "A@example.test", "password": "A-long-test-password", "adult_declaration": True})
        assert duplicate.status_code == 409 and "already exists" in duplicate.json()["detail"]
        assert (await reader_a.get("/api/v1/reader/me")).status_code == 200
        assert (await reader_a.get("/api/v1/reader/preferences")).status_code == 200
        sector_options = await reader_a.get("/api/v1/reader/sectors")
        assert [sector["slug"] for sector in sector_options.json()["sectors"]] == [
            "agriculture",
            "artificial-intelligence",
            "automotive",
            "education",
            "finance-banking",
            "government-public-policy",
            "international-trade",
            "petroleum-energy",
            "pharmaceuticals-healthcare",
            "sports",
            "technology",
        ]
        wrong_password = await reader_login.post("/api/v1/reader/login", json={"email": "a@example.test", "password": "Incorrect-password"})
        assert wrong_password.status_code == 401 and "incorrect" in wrong_password.json()["detail"]
        login = await reader_login.post("/api/v1/reader/login", json={"email": " A@EXAMPLE.TEST ", "password": "A-long-test-password"})
        assert login.status_code == 200
        assert (await reader_login.get("/api/v1/reader/me")).json()["id"] == account_a.json()["id"]

        assert (await reader_a.put("/api/v1/reader/preferences", json={"sector_slugs": ["international-trade", "technology"]}, headers={"X-CSRF-Token": csrf_a})).status_code == 200
        async with factory() as session:
            session.add(
                ReaderSectorPreference(
                    account_id=UUID(account_b.json()["id"]),
                    sector_slug="healthcare",
                )
            )
            await session.commit()
        legacy_preferences = await reader_b.get("/api/v1/reader/preferences")
        assert legacy_preferences.json()["sector_slugs"] == ["healthcare"]
        assert legacy_preferences.json()["unresolved_sectors"] == [
            {"slug": "healthcare", "status": "unknown", "candidate_slugs": []}
        ]
        rejected_legacy_write = await reader_b.put(
            "/api/v1/reader/preferences",
            json={"sector_slugs": ["healthcare", "medicine"]},
            headers={"X-CSRF-Token": csrf_b},
        )
        assert rejected_legacy_write.status_code == 422
        feed_a = await reader_a.get("/api/v1/reader/feed")
        feed_b = await reader_b.get("/api/v1/reader/feed")
        assert [row["slug"] for row in feed_a.json()["articles"]] == ["test-fixture-trade"]
        assert [row["slug"] for row in feed_b.json()["articles"]] == ["test-fixture-health"]

        assert (await reader_a.put("/api/v1/reader/preferences", json={"sector_slugs": ["agriculture"]}, headers={"X-CSRF-Token": csrf_a})).status_code == 200
        changed_a = await reader_a.get("/api/v1/reader/feed")
        unchanged_b = await reader_b.get("/api/v1/reader/feed")
        assert changed_a.json()["articles"] == []
        assert [row["slug"] for row in unchanged_b.json()["articles"]] == ["test-fixture-health"]

        public = await reader_a.get("/api/v1/public/articles")
        assert {row["slug"] for row in public.json()["articles"]} == {"test-fixture-trade", "test-fixture-health"}
        assert "held-fixture" not in {row["slug"] for row in public.json()["articles"]}
        assert public.json()["total"] == 2
        assert public.json()["has_more"] is False
        trade_sector = await reader_a.get(
            "/api/v1/public/articles",
            params={"sector": "international-trade", "limit": 1},
        )
        assert trade_sector.json()["total"] == 1
        assert [row["slug"] for row in trade_sector.json()["articles"]] == ["test-fixture-trade"]
        second_page = await reader_a.get(
            "/api/v1/public/articles",
            params={"limit": 1, "offset": 0},
        )
        assert second_page.json()["total"] == 2
        assert second_page.json()["has_more"] is True
        assert len(second_page.json()["articles"]) == 1
        last_page = await reader_a.get(
            "/api/v1/public/articles",
            params={"limit": 1, "offset": 1},
        )
        assert last_page.json()["has_more"] is False
        assert last_page.json()["articles"][0]["slug"] != second_page.json()["articles"][0]["slug"]
        coverage = await reader_a.get("/api/v1/public/coverage")
        coverage_by_slug = {row["slug"]: row["published_count"] for row in coverage.json()["sectors"]}
        assert coverage.json()["basis"] == "persisted_published_articles"
        assert coverage_by_slug["international-trade"] == 1
        assert coverage_by_slug["technology"] == 0
        public_page = await reader_a.get("/articles/test-fixture-trade")
        assert public_page.status_code == 200
        assert '<link rel="canonical" href="https://fixture.invalid/test-fixture-trade">' in public_page.text
        assert 'name="robots" content="index,follow"' in public_page.text
        assert '"@type": "NewsArticle"' in public_page.text
        assert "Source attribution" in public_page.text
        assert "No separate summary is retained" in public_page.text
        assert "Test Fixture" in public_page.text
        public_detail = await reader_a.get("/api/v1/public/articles/test-fixture-trade")
        assert public_detail.status_code == 200
        assert public_detail.json()["attribution"][0]["url"] == "https://fixture.invalid/story"
        assert public_detail.json()["published_at"]
        sector_page = await reader_a.get("/sectors/technology")
        assert sector_page.status_code == 200
        assert "reader-sector-nav" in sector_page.text
        assert '<link rel="canonical"' in sector_page.text
        assert "/sectors/technology" in sector_page.text
        sitemap = await reader_a.get("/sitemap.xml")
        assert "test-fixture-trade" in sitemap.text and "held-fixture" not in sitemap.text
        assert (await reader_a.get("/reader/assets/reader.css")).status_code == 200
        assert (await reader_a.get("/reader/assets/reader.js")).status_code == 200
        assert (await reader_a.get("/api/v1/public/articles/held-fixture")).status_code == 404
        assert (await reader_a.get("/articles/held-fixture")).status_code == 404
        csrf_b = login.json()["csrf_token"]
        assert (await reader_login.post("/api/v1/reader/logout", headers={"X-CSRF-Token": csrf_b})).json() == {"signed_out": True}
        assert (await reader_login.get("/api/v1/reader/feed")).status_code == 401
    await engine.dispose()
