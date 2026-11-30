from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4
from unittest.mock import AsyncMock

import httpx
import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from india_global_news_api.db.base import Base
from india_global_news_api.api.routes import studio as studio_routes
from india_global_news_api.core.config import Settings
from india_global_news_api.db.models import EditorialEditorProfile, NewsSource, NewsSourceSector, PollRun, Sector
from india_global_news_api.main import create_app
from india_global_news_api.rss.directory_registry import (
    authorize_directory_source_collection,
    source_directory_onboarding_report,
)
from india_global_news_api.rss import service as rss_service
from india_global_news_api.rss.source_directory import (
    DEFAULT_JSON_PATH,
    DEFAULT_WORKBOOK_PATH,
    EXPECTED_SELECTED_ASSIGNMENT_COUNT,
    EXPECTED_SECTOR_COUNT,
    SourceDirectoryError,
    SOURCE_DIRECTORY,
    build_source_directory_export,
    get_sector_rss_feed_assignments,
    load_source_directory,
    validate_workbook_json_parity,
)
from india_global_news_api.rss.service import DirectoryCollectionBlockedError, poll_registered_source
from india_global_news_api.taxonomy import PROVISIONAL_SECTORS


def _assignment_rows(payload):
    return {
        (
            sector["code"],
            sector["name"],
            sector["slug"],
            feed["rank"],
            feed["source"],
            feed["feed_url"],
            feed["status"],
        )
        for sector in payload["sectors"]
        for feed in sector["feeds"]
    }


@pytest.fixture
def isolated_json_dir():
    path = Path(".tmp") / f"source-directory-test-{uuid4().hex}"
    path.mkdir(parents=True)
    try:
        yield path
    finally:
        for child in path.iterdir():
            child.unlink()
        path.rmdir()


def test_workbook_and_runtime_json_have_all_sector_and_selected_feed_assignments() -> None:
    directory = load_source_directory()
    workbook_export = build_source_directory_export(DEFAULT_WORKBOOK_PATH)

    assert len(directory.sectors) == EXPECTED_SECTOR_COUNT == 60
    assert len(directory.assignments) == EXPECTED_SELECTED_ASSIGNMENT_COUNT == 853
    assert len({sector.code for sector in directory.sectors}) == 60
    assert len({sector.slug for sector in directory.sectors}) == 60
    assert _assignment_rows(workbook_export) == _assignment_rows(
        json.loads(DEFAULT_JSON_PATH.read_text(encoding="utf-8"))
    )
    assert all(feed.status in {"active", "slow"} for feed in directory.assignments)
    assert all(
        "google" not in feed.publisher.casefold()
        and "news.google.com" not in feed.feed_url
        for feed in directory.assignments
    )
    validate_workbook_json_parity()


def test_finance_and_technology_use_their_exact_selected_directory_feeds() -> None:
    finance = get_sector_rss_feed_assignments("finance-banking")
    technology = get_sector_rss_feed_assignments("technology")

    assert len(finance) == 15
    assert {item.workbook_sector_code for item in finance} == {"IGS-08"}
    assert len({item.feed_url for item in finance}) == 15
    assert len(technology) == 12
    assert {item.workbook_sector_code for item in technology} == {"IGS-56"}
    assert all(item.feed_url.startswith("https://") for item in (*finance, *technology))


def test_missing_malformed_and_workbook_mismatched_json_fail_safely(isolated_json_dir: Path) -> None:
    original = json.loads(DEFAULT_JSON_PATH.read_text(encoding="utf-8"))

    missing = dict(original)
    missing["sectors"] = original["sectors"][:-1]
    missing_path = isolated_json_dir / "missing.json"
    missing_path.write_text(json.dumps(missing), encoding="utf-8")
    with pytest.raises(SourceDirectoryError, match="Expected 60 sectors"):
        load_source_directory(missing_path)

    malformed = json.loads(json.dumps(original))
    malformed["sectors"][0]["feeds"][0]["feed_url"] = "javascript:alert(1)"
    malformed_path = isolated_json_dir / "malformed.json"
    malformed_path.write_text(json.dumps(malformed), encoding="utf-8")
    with pytest.raises(SourceDirectoryError, match=r"valid absolute HTTP\(S\) URL"):
        load_source_directory(malformed_path)

    parity_mismatch = json.loads(json.dumps(original))
    parity_mismatch["sectors"][0]["feeds"][0]["feed_url"] = "https://changed.invalid/feed.xml"
    mismatch_path = isolated_json_dir / "mismatch.json"
    mismatch_path.write_text(json.dumps(parity_mismatch), encoding="utf-8")
    with pytest.raises(SourceDirectoryError, match="parity failed"):
        validate_workbook_json_parity(json_path=mismatch_path)


@pytest.mark.asyncio
async def test_unregistered_and_restricted_assignments_are_reported_without_activation() -> None:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    finance = next(sector for sector in PROVISIONAL_SECTORS if sector.slug == "finance-banking")
    restricted = get_sector_rss_feed_assignments("finance-banking")[2]
    restricted_source_id = uuid4()
    async with factory() as session:
        session.add(
            Sector(
                slug=finance.slug,
                display_name=finance.display_name,
                definition=finance.definition,
                active=True,
                taxonomy_version="v1-provisional",
            )
        )
        session.add(
            NewsSource(
                id=restricted_source_id,
                code="directory-restricted-test",
                name=restricted.publisher,
                feed_url=restricted.feed_url,
                source_type="newsroom_rss",
                permission_status="pending_license_review",
                environment_scope="none",
                enabled=False,
                health_status="unknown",
            )
        )
        await session.commit()
        report = await source_directory_onboarding_report(session, app_env="local")
        restricted_row = next(
            row for row in report["assignments"] if row["feed_url"] == restricted.feed_url
        )
        missing_row = next(
            row
            for row in report["assignments"]
            if row["sector_code"] == "IGS-08" and row["rank"] == 1
        )
        decision = await authorize_directory_source_collection(
            session,
            source_id=restricted_source_id,
            sector_slug="finance-banking",
            app_env="local",
        )
        stored = await session.get(NewsSource, restricted_source_id)
        fetcher = AsyncMock()
        with pytest.raises(DirectoryCollectionBlockedError) as blocked_poll:
            await poll_registered_source(
                session,
                source_id=restricted_source_id,
                sector_slug="finance-banking",
                settings=Settings(_env_file=None, app_env="local"),
                fetcher=fetcher,
            )
        poll_run_count = await session.scalar(select(func.count(PollRun.id)))

    assert report["sector_count"] == 60
    assert report["selected_assignment_count"] == 853
    assert restricted_row["registration_status"] == "registered"
    assert restricted_row["collection_eligible"] is False
    assert {item["code"] for item in restricted_row["blockers"]} >= {
        "source_disabled",
        "source_permission_not_approved",
    }
    assert missing_row["registration_status"] == "missing"
    assert "source_not_registered" in {item["code"] for item in missing_row["blockers"]}
    assert decision.allowed is False
    assert "source_disabled" in decision.reasons
    assert stored is not None and stored.enabled is False
    assert stored.permission_status == "pending_license_review"
    assert "source_disabled" in blocked_poll.value.reasons
    fetcher.assert_not_awaited()
    assert poll_run_count == 0
    await engine.dispose()


@pytest.mark.asyncio
async def test_registered_eligible_feed_is_selected_only_for_its_reviewed_sector(monkeypatch) -> None:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    assignment = get_sector_rss_feed_assignments("finance-banking")[0]
    finance = next(sector for sector in PROVISIONAL_SECTORS if sector.slug == "finance-banking")
    source_id = uuid4()
    async with factory() as session:
        session.add(
            Sector(
                slug=finance.slug,
                display_name=finance.display_name,
                definition=finance.definition,
                active=True,
                taxonomy_version="v1-provisional",
            )
        )
        session.add(
            NewsSource(
                id=source_id,
                code="directory-eligible-test",
                name=assignment.publisher,
                feed_url=assignment.feed_url,
                source_type="official_press_release_feed",
                permission_status="development_testing_only",
                environment_scope="local",
                enabled=True,
                health_status="healthy",
            )
        )
        await session.flush()
        session.add(
            NewsSourceSector(
                source_id=source_id,
                sector_slug="finance-banking",
                mapping_status="reviewed",
                provenance="test-reviewed-directory-mapping",
                reviewed_by="isolated-test-editor",
            )
        )
        await session.commit()
        allowed = await authorize_directory_source_collection(
            session,
            source_id=source_id,
            sector_slug="finance-banking",
            app_env="local",
        )
        wrong_sector = await authorize_directory_source_collection(
            session,
            source_id=source_id,
            sector_slug="technology",
            app_env="local",
        )
        poll_core = AsyncMock(return_value="test-only poll result")
        monkeypatch.setattr(rss_service, "_poll_registered_source", poll_core)
        poll_result = await poll_registered_source(
            session,
            source_id=source_id,
            sector_slug="finance-banking",
            settings=Settings(_env_file=None, app_env="local"),
        )
        with pytest.raises(DirectoryCollectionBlockedError):
            await poll_registered_source(
                session,
                source_id=source_id,
                sector_slug="technology",
                settings=Settings(_env_file=None, app_env="local"),
            )

    assert allowed.allowed is True
    assert allowed.assignment is not None and allowed.assignment.feed_url == assignment.feed_url
    assert wrong_sector.allowed is False
    assert wrong_sector.reasons == ("not_assigned_to_requested_sector",)
    assert poll_result == "test-only poll result"
    poll_core.assert_awaited_once()
    await engine.dispose()


@pytest.mark.asyncio
async def test_studio_poll_route_fails_closed_before_calling_poller(monkeypatch) -> None:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    assignment = get_sector_rss_feed_assignments("finance-banking")[2]
    source_id = uuid4()
    now = datetime.now(timezone.utc)
    async with factory() as session:
        session.add(
            EditorialEditorProfile(
                identity="directory-poll-editor",
                role="editor",
                password_hash=None,
                adult_eligibility_status="self_declared_18_or_older",
                adult_declaration_at=now,
                created_at=now,
            )
        )
        session.add(
            NewsSource(
                id=source_id,
                code="directory-unapproved-poll-test",
                name=assignment.publisher,
                feed_url=assignment.feed_url,
                source_type="newsroom_rss",
                permission_status="pending_license_review",
                environment_scope="none",
                enabled=False,
                health_status="unknown",
            )
        )
        await session.commit()

    read_token = "directory-read-token-isolated-test-32bytes"
    write_token = "directory-write-token-isolated-test-32bytes"
    app = create_app(
        Settings(
            _env_file=None,
            editorial_read_token=read_token,
            editorial_write_token=write_token,
            editorial_editor_identity="directory-poll-editor",
        )
    )
    app.state.session_factory = factory
    poller = AsyncMock()
    monkeypatch.setattr(studio_routes, "poll_registered_source", poller)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        headers = {"X-Studio-Token": read_token, "X-Studio-Write-Token": write_token}
        report = await client.get("/api/v1/studio/source-directory", headers=headers)
        missing = await client.post(
            f"/api/v1/studio/sources/{uuid4()}/poll?sector_slug=finance-banking",
            headers=headers,
        )
        restricted = await client.post(
            f"/api/v1/studio/sources/{source_id}/poll?sector_slug=finance-banking",
            headers=headers,
        )

    assert report.status_code == 200
    assert report.json()["selected_assignment_count"] == 853
    assert report.json()["registered_assignment_count"] >= 1
    assert missing.status_code == 409
    assert "source_not_registered" in str(missing.json()["detail"])
    assert restricted.status_code == 409
    assert "source_disabled" in str(restricted.json()["detail"])
    assert "source_permission_not_approved" in str(restricted.json()["detail"])
    poller.assert_not_awaited()
    async with factory() as session:
        persisted = await session.get(NewsSource, source_id)
        assert persisted is not None
        assert persisted.enabled is False
        assert persisted.permission_status == "pending_license_review"
    await engine.dispose()
