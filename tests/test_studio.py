from datetime import datetime, timedelta, timezone
import hashlib
from html.parser import HTMLParser
import re
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from india_global_news_api.core.config import Settings
from india_global_news_api.db.base import Base
from india_global_news_api.db.models import (
    AIDraftClaim,
    AIDraftClaimEvidence,
    AIDraftVersion,
    AIEditorialFinding,
    AIWorkflowEvidence,
    AIWorkflowRun,
    AIWorkflowStep,
    ArticleQACheck,
    EditorialEditorProfile,
    NewsSource,
    NewsSourceSector,
    PollRun,
    PublishedArticle,
    RSSItem,
    Sector,
    SourceError,
    StoryCluster,
)
from india_global_news_api.main import create_app
from india_global_news_api.api.routes.studio import (
    _editor_password_hash,
    _latest_qa_checks,
    _multi_source_publication_records,
    _publication_gate,
)
from india_global_news_api.taxonomy import PROVISIONAL_SECTORS
from india_global_news_api.rss.source_directory import get_sector_rss_feed_assignments


class _PanelNestingAudit(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.sections: list[tuple[str, bool]] = []
        self.nested_panels: list[tuple[str, str]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag != "section":
            return
        attributes = dict(attrs)
        panel_id = attributes.get("id", "") or ""
        is_panel = "panel" in (attributes.get("class", "") or "").split()
        parent_panel = next((section_id for section_id, panel in reversed(self.sections) if panel), None)
        if is_panel and parent_panel:
            self.nested_panels.append((panel_id, parent_panel))
        self.sections.append((panel_id, is_panel))

    def handle_endtag(self, tag: str) -> None:
        if tag == "section" and self.sections:
            self.sections.pop()


def test_studio_static_page_is_noindex_and_read_only_api_requires_local_token() -> None:
    read_token = "local-studio-read-token-for-tests-32bytes"
    app = create_app(Settings(_env_file=None, editorial_read_token=read_token))
    with TestClient(app) as client:
        page = client.get("/studio")
        assert page.status_code == 200
        assert 'content="noindex,nofollow"' in page.text
        assert page.headers["cache-control"] == "no-store"
        assert client.get("/studio/assets/studio.css").status_code == 200

        missing = client.get("/api/v1/studio/dashboard")
        invalid = client.get("/api/v1/studio/dashboard", headers={"X-Studio-Token": "wrong"})
        assert missing.status_code == 401
        assert invalid.status_code == 401
        assert client.post(
            "/api/v1/studio/dashboard",
            headers={"X-Studio-Token": read_token},
        ).status_code == 405


def test_studio_sidebar_routes_match_real_panels_and_support_browser_history() -> None:
    app = create_app(Settings(_env_file=None))
    expected = [
        "overview",
        "newsroom",
        "nr-generate",
        "published-news",
        "nr-desk",
        "nr-drafts",
        "nr-agents",
        "nr-sources",
        "nr-ops",
    ]
    with TestClient(app) as client:
        page = client.get("/studio")
        studio_js = client.get("/studio/assets/studio.js?v=20261121-studio-nav-auth-1")
        newsroom_js = client.get("/studio/assets/newsroom.js?v=20261121-studio-nav-auth-1")

    assert page.status_code == studio_js.status_code == newsroom_js.status_code == 200
    nav_targets = re.findall(r'<button class="nav-item(?: active)?" data-panel="([^"]+)"', page.text)
    panel_targets = set(re.findall(r'<section id="([^"]+)" class="panel(?: [^"]*)?"', page.text))
    panel_audit = _PanelNestingAudit()
    panel_audit.feed(page.text)
    assert nav_targets == expected
    assert len(set(nav_targets)) == 9
    assert set(nav_targets) <= panel_targets
    assert panel_audit.nested_panels == []
    assert 'name="password"' in page.text and 'id="editor-adult-declaration"' in page.text
    assert "elements.namedItem(\"password\")" in studio_js.text
    assert "window.history.pushState" in studio_js.text
    assert "addEventListener(\"popstate\"" in studio_js.text
    assert "addEventListener(\"hashchange\"" in studio_js.text
    assert 'new BroadcastChannel("igen-editor-auth")' in studio_js.text
    assert 'broadcastEditorAuth("signed-out")' in studio_js.text
    assert 'localStorage.setItem(AUTH_STORAGE_KEY' in studio_js.text
    assert 'localStorage.setItem("igen-editor-csrf"' not in studio_js.text
    assert "igen:panel-change" in newsroom_js.text
    assert 'id="nr-generate"' in page.text and 'get("/sectors")' in newsroom_js.text


def test_studio_uses_current_finance_room_instead_of_retired_topic_generation() -> None:
    app = create_app(Settings(_env_file=None))
    with TestClient(app) as client:
        page = client.get("/studio")
        studio_js = client.get("/studio/assets/studio.js")
        newsroom_js = client.get("/studio/assets/newsroom.js")

    assert page.status_code == studio_js.status_code == newsroom_js.status_code == 200
    assert 'id="open-finance-room"' in page.text
    assert 'id="generate-now-form"' not in page.text
    assert '"/generate-now"' not in studio_js.text
    assert 'igen:open-sector-room' in studio_js.text
    assert 'igen:open-sector-room' in newsroom_js.text


def test_studio_data_requires_local_editor_or_legacy_token_authentication() -> None:
    no_token = create_app(Settings(_env_file=None))
    with TestClient(no_token) as client:
        assert client.get(
            "/api/v1/studio/dashboard",
            headers={"X-Studio-Token": "anything"},
        ).status_code == 401

    nonlocal_app = create_app(
        Settings(_env_file=None, app_env="test", editorial_read_token="local-studio-read-token-for-tests-32bytes")
    )
    with TestClient(nonlocal_app) as client:
        assert client.get(
            "/api/v1/studio/dashboard",
            headers={"X-Studio-Token": "local-studio-read-token-for-tests-32bytes"},
        ).status_code == 404


@pytest.mark.asyncio
async def test_studio_apis_read_actual_source_queue_and_ai_records_from_isolated_sqlite() -> None:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    table_names = (
        "sectors",
        "news_source_sectors",
        "news_sources",
        "rss_poll_runs",
        "rss_items",
        "story_candidates",
        "app_settings",
        "news_source_errors",
        "article_identity_observations",
        "story_cluster_memberships",
        "story_clusters",
        "ai_workflow_runs",
        "ai_workflow_steps",
        "ai_workflow_evidence",
        "ai_draft_versions",
        "ai_draft_claims",
        "ai_draft_claim_evidence",
        "ai_editorial_findings",
        "reader_accounts",
        "reader_sector_preferences",
        "editorial_article_revisions",
        "editorial_review_decisions",
        "publishing_attempts",
        "published_articles",
        "source_candidate_requests",
    )
    tables = [Base.metadata.tables[name] for name in table_names]
    async with engine.begin() as connection:
        await connection.run_sync(lambda sync: Base.metadata.create_all(sync, tables=tables))
    factory = async_sessionmaker(engine, expire_on_commit=False)

    source_id, poll_id, item_id, run_id = uuid4(), uuid4(), uuid4(), uuid4()
    draft_id, evidence_id, summary_evidence_id, claim_id, cluster_id = (
        uuid4(), uuid4(), uuid4(), uuid4(), uuid4()
    )
    now = datetime.now(timezone.utc)
    async with factory() as session:
        session.add_all(
            [
                Sector(
                      slug=definition.slug,
                      display_name=definition.display_name,
                      definition=definition.definition,
                      active=True,
                      taxonomy_version="v1",
                )
                for definition in PROVISIONAL_SECTORS
            ]
            + [
                NewsSource(
                    id=source_id,
                    code="studio_test_source",
                    name="Studio test source",
                    feed_url="https://fixture.invalid/feed.xml",
                    source_type="official_press_release_feed",
                    permission_status="development_testing_only",
                    environment_scope="local",
                    enabled=True,
                    health_status="healthy",
                ),
                NewsSourceSector(
                    source_id=source_id,
                    sector_slug="technology",
                    mapping_status="reviewed",
                    provenance="test fixture",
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
                    id=item_id,
                    source_id=source_id,
                    poll_run_id=poll_id,
                    feed_url="https://fixture.invalid/feed.xml",
                    item_url="https://fixture.invalid/item/1",
                    headline="Technology company announces a software security update",
                    summary=(
                        "The technology company said its software platform will add a new security feature. "
                        "A local fixture used to verify read-only studio record views."
                    ),
                    published_at=None,
                    fetched_at=now,
                    raw_payload={"fixture": True},
                    dedupe_keys=[],
                    duplicate_reasons=[],
                    age_policy_status="unknown",
                    processing_eligible=False,
                ),
                SourceError(
                    id=uuid4(),
                    source_id=source_id,
                    error_code="fixture_error",
                    message="Test-only source error.",
                    retryable=False,
                    details={"fixture": True},
                    occurred_at=now,
                ),
                StoryCluster(id=cluster_id, status="active"),
                AIWorkflowRun(
                    id=run_id,
                    source_id=source_id,
                    rss_item_id=item_id,
                    workflow_name="rss_source_grounded_article",
                    workflow_version="2.0.0",
                    status="needs_review",
                    provider="ollama",
                    model="qwen3:4b-instruct",
                    provider_endpoint="http://127.0.0.1:11434",
                    source_snapshot={"rss_item_id": str(item_id)},
                    started_at=now,
                    completed_at=now,
                ),
                AIDraftVersion(
                    id=draft_id,
                    run_id=run_id,
                    version=1,
                    status="needs_review",
                    title="Test-only unapproved draft",
                    markdown="DEVELOPMENT PREVIEW — HOLD",
                    content_sha256="a" * 64,
                    created_at=now,
                ),
                AIWorkflowEvidence(
                    id=evidence_id,
                    run_id=run_id,
                    source_id=source_id,
                    rss_item_id=item_id,
                    field_name="headline",
                    value_sha256="b" * 64,
                ),
                AIWorkflowEvidence(
                    id=summary_evidence_id,
                    run_id=run_id,
                    source_id=source_id,
                    rss_item_id=item_id,
                    field_name="summary",
                    value_sha256="c" * 64,
                ),
                AIDraftClaim(
                    id=claim_id,
                    draft_version_id=draft_id,
                    ordinal=0,
                    claim_text="A test claim linked to the stored RSS summary.",
                    attribution_kind="official_statement",
                    evidence_status="uncertain",
                    reviewer_note="Needs a human review.",
                ),
                AIDraftClaimEvidence(
                    id=uuid4(), claim_id=claim_id, evidence_id=summary_evidence_id
                ),
                AIWorkflowStep(
                    id=uuid4(),
                    run_id=run_id,
                    step_name="taxonomy_classification",
                    status="succeeded",
                    provider="ollama",
                    model="qwen3:4b-instruct",
                    input_reference={"source_mapping_used": False},
                    result={
                        "status": "matched",
                        "profile_id": "technology-specialist",
                        "sector_slug": "technology",
                        "matched_evidence_fields": ["headline", "summary"],
                        "taxonomy_version": "v1-provisional",
                    },
                    started_at=now,
                    completed_at=now,
                ),
                AIWorkflowStep(
                    id=uuid4(),
                    run_id=run_id,
                    step_name="article_manufacturing",
                    status="succeeded",
                    provider="ollama",
                    model="qwen3:4b-instruct",
                    input_reference={},
                    result={
                        "headline": "A test structured article headline",
                        "primary_sector": "banking-and-finance",
                        "secondary_sectors": [],
                        "seo_title": "A test structured article headline",
                    },
                    started_at=now,
                    completed_at=now,
                ),
                AIEditorialFinding(
                    id=uuid4(),
                    draft_version_id=draft_id,
                    code="publication_hold",
                    severity="blocking",
                    detail="Test-only hold finding.",
                    created_at=now,
                ),
            ]
        )
        await session.commit()
        duplicate_item_id = uuid4()
        session.add(RSSItem(
            id=duplicate_item_id,
            source_id=source_id,
            poll_run_id=poll_id,
            feed_url="https://fixture.invalid/feed.xml",
            item_url="https://fixture.invalid/item/1?utm_source=repeated-poll",
            guid="repeated-item-guid",
            headline="Technology company announces a software security update",
            summary="The same RSS item was retained again by a later poll.",
            published_at=None,
            fetched_at=now + timedelta(seconds=1),
            raw_payload={"fixture": True},
            dedupe_keys=["guid:repeated-item-guid"],
            duplicate_of_id=item_id,
            duplicate_reasons=["rss_guid"],
            age_policy_status="unknown",
            processing_eligible=False,
        ))
        await session.commit()

    read_token = "local-studio-read-token-for-tests-32bytes"
    app = create_app(Settings(_env_file=None, editorial_read_token=read_token))
    app.state.session_factory = factory
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        headers = {"X-Studio-Token": read_token}
        dashboard = await client.get("/api/v1/studio/dashboard", headers=headers)
        sources = await client.get("/api/v1/studio/sources", headers=headers)
        queue = await client.get("/api/v1/studio/queue", headers=headers)
        runs = await client.get("/api/v1/studio/ai-runs", headers=headers)
        newsroom = await client.get("/api/v1/studio/newsroom/dashboard", headers=headers)
        all_observations = await client.get(
            "/api/v1/studio/queue?include_duplicates=true", headers=headers
        )
        technology_room = await client.get(
            "/api/v1/studio/sector-rooms/technology", headers=headers
        )
        empty_room = await client.get(
            "/api/v1/studio/sector-rooms/automotive", headers=headers
        )
        detail = await client.get(
            f"/api/v1/studio/articles/{draft_id}", headers=headers
        )
        denied_detail = await client.get(f"/api/v1/studio/articles/{draft_id}")
        denied_room = await client.get("/api/v1/studio/sector-rooms/technology")
        denied_generation = await client.post(
            f"/api/v1/studio/observations/{item_id}/generate",
            json={"sector_slug": "technology"},
        )

    assert dashboard.status_code == sources.status_code == queue.status_code == runs.status_code == detail.status_code == newsroom.status_code == technology_room.status_code == empty_room.status_code == 200
    assert denied_detail.status_code == 401
    assert denied_room.status_code == denied_generation.status_code == 401
    assert dashboard.json()["sources"] == {"total": 1, "enabled": 1, "errors": 1}
    assert dashboard.json()["rss"] == {"observations": 2, "canonical_items": 1, "duplicates": 1}
    assert dashboard.json()["events"]["clusters"] == 1
    assert dashboard.json()["ai"]["qa_holds"] == 1
    assert sources.json()[0]["publisher"] == "Studio test source"
    assert len(queue.json()) == 1
    assert queue.json()[0]["duplicate"] is False
    assert queue.json()[0]["age_policy_status"] == "unknown"
    assert all_observations.status_code == 200
    assert len(all_observations.json()) == 2
    assert any(row["duplicate"] for row in all_observations.json())
    assert queue.json()[0]["ai_run_status"] == "needs_review"
    assert runs.json()[0]["model"] == "qwen3:4b-instruct"
    assert runs.json()[0]["evidence_count"] == 2
    assert runs.json()[0]["draft"]["status"] == "needs_review"
    newsroom_body = newsroom.json()
    assert newsroom_body["counts"] == {
        "incoming_observations": 2,
        "eligible_stories": 0,
        "ai_generated_drafts": 1,
        "needs_review_drafts": 1,
        "approved_articles": 0,
        "published_articles": 0,
    }
    technology_newsroom_room = next(
        room for room in newsroom_body["rooms"]
        if room["sector"]["slug"] == "technology"
    )
    assert technology_newsroom_room["sector"]["slug"] == "technology"
    assert technology_newsroom_room["counts"]["incoming_observations"] == 1
    assert newsroom_body["source_health"] == {"healthy": 1}
    room_body = technology_room.json()
    assert room_body["sector"]["slug"] == "technology"
    assert room_body["counts"]["incoming_observations"] == 1
    assert room_body["counts"]["eligible_stories"] == 0
    assert room_body["source_health"] == {"healthy": 1}
    assert room_body["runs"][0]["run_id"] == str(run_id)
    assert room_body["drafts"][0]["status"] == "needs_review"
    assert room_body["drafts"][0]["findings"][0]["code"] == "publication_hold"
    assert room_body["evidence"][0]["value_sha256"]
    assert empty_room.json()["observations"] == []
    assert empty_room.json()["runs"] == []
    assert empty_room.json()["drafts"] == []
    detail_body = detail.json()
    assert detail_body["draft"]["editorial_state"] == "UNAPPROVED"
    assert detail_body["draft"]["development_only"] is True
    assert detail_body["draft"]["public_visibility"] is False
    assert detail_body["article"]["headline"] == "A test structured article headline"
    assert detail_body["sector_recommendation"]["primary"] == "banking-and-finance"
    assert detail_body["source"]["age_policy_status"] == "unknown"
    assert detail_body["publication"]["readiness"] == "HOLD"
    assert detail_body["publication"]["public_visibility"] is False
    assert detail_body["evidence"][1]["field"] in {"headline", "summary"}
    assert detail_body["claims"][0]["evidence_fields"] == ["summary"]
    assert detail_body["workflow"]["model"] == "qwen3:4b-instruct"
    assert detail_body["workflow"]["steps"][0]["name"] == "article_manufacturing"
    assert detail_body["qa_findings"][0]["code"] == "publication_hold"
    await engine.dispose()


@pytest.mark.asyncio
async def test_legacy_single_observation_generation_is_retired() -> None:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    tables = [
        Base.metadata.tables[name]
        for name in (
             "sectors",
             "news_source_sectors",
             "news_sources",
             "rss_poll_runs",
             "rss_items",
             "ai_workflow_runs",
             "editorial_editor_profiles",
)
        
    ]
    async with engine.begin() as connection:
        await connection.run_sync(lambda sync: Base.metadata.create_all(sync, tables=tables))
    factory = async_sessionmaker(engine, expire_on_commit=False)
    source_id, poll_id, item_id, market_item_id = uuid4(), uuid4(), uuid4(), uuid4()
    now = datetime.now(timezone.utc)
    async with factory() as session:
        session.add_all(
            [   Sector(
                    slug="global-trade",
                    display_name="Global Trade",
                    definition="International trade and trade policy.",
                    active=True,
                     taxonomy_version="v1",
                ), 
                NewsSource(
                    id=source_id,
                    code="sector-routing-fixture",
                    name="Sector routing test fixture",
                    feed_url="https://fixture.invalid/feed.xml",
                    source_type="official_press_release_feed",
                    permission_status="development_testing_only",
                    environment_scope="local",
                    enabled=True,
                    health_status="unknown",
                ),
                PollRun(
                    id=poll_id,
                    source_id=source_id,
                    feed_url="https://fixture.invalid/feed.xml",
                    status="succeeded",
                    started_at=now,
                ),
                RSSItem(
                    id=item_id,
                    source_id=source_id,
                    poll_run_id=poll_id,
                    feed_url="https://fixture.invalid/feed.xml",
                    item_url="https://fixture.invalid/item",
                    headline="Technology company announces a software development update",
                    summary=(
                        "The technology company said its software platform will add a new security feature. "
                        "This sufficiently detailed fixture is only for the local routing test."
                    ),
                    published_at=now,
                    fetched_at=now,
                    raw_payload={"fixture": True},
                    dedupe_keys=[],
                    duplicate_reasons=[],
                    age_policy_status="within_maximum_age",
                    processing_eligible=True,
                ),
                RSSItem(
                    id=market_item_id,
                    source_id=source_id,
                    poll_run_id=poll_id,
                    feed_url="https://fixture.invalid/feed.xml",
                    item_url="https://fixture.invalid/market-item",
                    headline="Sensex slumps 500 points, Nifty below 25,250 amid profit booking",
                    summary=(
                        "Information technology stocks were among the losers as the benchmark "
                        "indices fell in the local routing fixture."
                    ),
                    published_at=now,
                    fetched_at=now,
                    raw_payload={"fixture": True},
                    dedupe_keys=[],
                    duplicate_reasons=[],
                    age_policy_status="within_maximum_age",
                    processing_eligible=True,
                ),
                EditorialEditorProfile(
                    id=uuid4(),
                    identity="sector-routing-test-editor",
                    role="editor",
                    adult_eligibility_status="self_declared_18_or_older",
                    adult_declaration_at=now,
                ),
            ]
        )
        await session.commit()

    read_token = "local-sector-read-token-for-tests-32bytes"
    write_token = "local-sector-write-token-for-tests-32bytes"
    app = create_app(
        Settings(
            _env_file=None,
            editorial_read_token=read_token,
            editorial_write_token=write_token,
            editorial_editor_identity="sector-routing-test-editor",
            ai_min_evidence_characters=20,
        )
    )
    app.state.session_factory = factory
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        headers = {
            "X-Studio-Token": read_token,
            "X-Studio-Write-Token": write_token,
        }
        unknown = await client.post(
            f"/api/v1/studio/observations/{item_id}/generate",
            headers=headers,
            json={"sector_slug": "invented-sector"},
        )
        mismatch = await client.post(
            f"/api/v1/studio/observations/{item_id}/generate",
            headers=headers,
            json={"sector_slug": "sports"},
        )
        unmapped = await client.post(
            f"/api/v1/studio/observations/{item_id}/generate",
            headers=headers,
            json={"sector_slug": "technology"},
        )
        irrelevant = await client.post(
            f"/api/v1/studio/observations/{market_item_id}/generate",
            headers=headers,
            json={"sector_slug": "technology"},
        )

    assert unknown.status_code == mismatch.status_code == unmapped.status_code == irrelevant.status_code == 410
    async with factory() as session:
        assert await session.scalar(select(AIWorkflowRun.id)) is None
    await engine.dispose()


@pytest.mark.asyncio
async def test_editor_revisions_reviews_source_intake_and_private_preview_are_authorized() -> None:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    source_id, poll_id, item_id, run_id, draft_id = (uuid4() for _ in range(5))
    now = datetime.now(timezone.utc)
    async with factory() as session:
        session.add_all([
            Sector(
               slug="global-trade",
               display_name="Global Trade",
               definition="International trade and trade policy.",
               active=True,
               taxonomy_version="v1",
            ),
            Sector(
                slug="technology",
                display_name="Technology",
                definition="Technology companies, platforms, infrastructure, and cybersecurity.",
                active=True,
                taxonomy_version="v1",
            ),
            NewsSource(
                id=source_id, code="held-development-source", name="Held development source",
                feed_url="https://fixture.invalid/feed.xml", source_type="official_feed",
                permission_status="development_testing_only", environment_scope="local",
                enabled=True, health_status="unknown",
            ),
            NewsSourceSector(
                source_id=source_id,
                sector_slug="technology",
                mapping_status="reviewed",
                provenance="Isolated Studio authorization fixture",
                reviewed_by="fixture-reviewer",
                reviewed_at=now,
            ),
            PollRun(id=poll_id, source_id=source_id, feed_url="https://fixture.invalid/feed.xml", status="succeeded", started_at=now),
            RSSItem(
                id=item_id, source_id=source_id, poll_run_id=poll_id, feed_url="https://fixture.invalid/feed.xml",
                item_url="https://fixture.invalid/item",
                headline="Technology company launches cybersecurity platform",
                summary="The technology company said the platform uses stored RSS evidence for this isolated test only.",
                published_at=None, fetched_at=now, raw_payload={}, dedupe_keys=[], duplicate_reasons=[],
                age_policy_status="unknown", processing_eligible=False,
            ),
            AIWorkflowRun(
                id=run_id, source_id=source_id, rss_item_id=item_id, workflow_name="rss_brief",
                workflow_version="1", status="failed", provider="ollama", model="qwen3:4b-instruct",
                provider_endpoint="http://127.0.0.1:11434", source_snapshot={}, started_at=now,
                completed_at=now, error_code="timeout",
            ),
            AIWorkflowStep(
                id=uuid4(), run_id=run_id, step_name="article_manufacturing", status="failed",
                provider="ollama", model="qwen3:4b-instruct", input_reference={}, result=None,
                error_code="timeout", started_at=now, completed_at=now,
            ),
            AIDraftVersion(
                id=draft_id, run_id=run_id, version=1, status="withheld", title="Held test draft",
                markdown="Original withheld body used only by the isolated editor authorization test.",
                content_sha256="a" * 64, created_at=now,
            ),
            PublishedArticle(
                id=uuid4(), draft_version_id=draft_id, slug="test-only-internal-publication",
                headline="TEST FIXTURE — not production news", markdown="TEST FIXTURE ONLY: article used to verify corrections and retractions.",
                sector_slug="test", attribution=[{"publisher": "Test fixture", "url": "https://fixture.invalid/item"}],
                publisher_identity="Test fixture editor", destination="isolated_test_only", receipt="TEST-ONLY-RECEIPT",
                canonical_url="https://fixture.invalid/test-only-internal-publication", publication_status="published",
                published_at=now, updated_at=now,
            ),
        ])
        await session.commit()
    app = create_app(Settings(
        _env_file=None,
        editorial_read_token="local-read-test-token-at-least-thirty-two-bytes",
        editorial_write_token="local-write-test-token-at-least-thirty-two-bytes",
        editorial_editor_identity="test-internal-editor",
    ))
    app.state.session_factory = factory
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        read_headers = {"X-Studio-Token": "local-read-test-token-at-least-thirty-two-bytes"}
        write_headers = {**read_headers, "X-Studio-Write-Token": "local-write-test-token-at-least-thirty-two-bytes"}
        denied = await client.put(f"/api/v1/studio/articles/{draft_id}", headers=read_headers, json={"title": "Changed test headline", "markdown": "A sufficiently long isolated test body that must remain private and withheld.", "change_note": "Test edit"})
        assert denied.status_code == 401
        underage_editor = await client.post("/api/v1/studio/editor/declaration", headers=write_headers, json={"adult_declaration": False})
        assert underage_editor.status_code == 422
        adult_editor = await client.post("/api/v1/studio/editor/declaration", headers=write_headers, json={"adult_declaration": True})
        assert adult_editor.status_code == 200
        assert adult_editor.json()["adult_eligibility_status"] == "self_declared_18_or_older"
        queue = await client.get("/api/v1/studio/queue", headers=read_headers)
        assert queue.status_code == 200 and queue.json()[0]["generation_eligible"] is False
        assert any("publication age policy is unknown" in reason.lower() for reason in queue.json()[0]["generation_blockers"])
        missing_sector = await client.post(f"/api/v1/studio/observations/{item_id}/generate", headers=write_headers)
        assert missing_sector.status_code == 422
        refused_generation = await client.post(
            f"/api/v1/studio/observations/{item_id}/generate",
            headers=write_headers,
            json={"sector_slug": "technology"},
        )
        assert refused_generation.status_code == 410
        assert "retired" in str(refused_generation.json()["detail"]).lower()
        first = await client.put(f"/api/v1/studio/articles/{draft_id}", headers=write_headers, json={"title": "Changed test headline", "markdown": "A sufficiently long isolated test body that must remain private and withheld.", "change_note": "First editorial revision"})
        second = await client.put(f"/api/v1/studio/articles/{draft_id}", headers=write_headers, json={"title": "Second test headline", "markdown": "A second sufficiently long isolated test body that remains private and withheld.", "change_note": "Second editorial revision"})
        assert first.status_code == second.status_code == 200
        assert first.json()["revision_number"] == 1 and second.json()["revision_number"] == 2
        detail = await client.get(f"/api/v1/studio/articles/{draft_id}", headers=read_headers)
        assert len(detail.json()["revisions"]) == 2
        assert detail.json()["draft"]["title"] == "Second test headline"
        assert detail.json()["draft"]["status"] == "withheld"

        approve = await client.post(f"/api/v1/studio/articles/{draft_id}/review", headers=write_headers, json={"decision": "approve", "rationale": "Approval attempt must fail closed."})
        assert approve.status_code == 409
        assert "source is not enabled and approved" in str(approve.json()).lower()
        hold = await client.post(f"/api/v1/studio/articles/{draft_id}/review", headers=write_headers, json={"decision": "hold", "rationale": "Keep held until rights and freshness are cleared."})
        assert hold.status_code == 200
        assert hold.json()["reviewer_identity"] == "test-internal-editor"
        handoff = await client.post(f"/api/v1/studio/articles/{draft_id}/publish", headers=write_headers)
        assert handoff.status_code == 200 and handoff.json()["status"] == "blocked"
        assert handoff.json()["receipt"] is None and handoff.json()["url"] is None

        preview = await client.get(f"/api/v1/studio/articles/{draft_id}/preview", headers=read_headers)
        assert preview.status_code == 200
        assert "noindex,nofollow,noarchive" in preview.text
        assert "NOT PUBLIC" in preview.text

        publication = await client.get("/api/v1/studio/publications", headers=read_headers)
        published_id = publication.json()[0]["id"]
        correction = await client.post(f"/api/v1/studio/publications/{published_id}/corrections", headers=write_headers, json={"kind": "correction", "disclosure": "TEST FIXTURE correction notice for internal route verification."})
        assert correction.status_code == 201
        retraction = await client.post(f"/api/v1/studio/publications/{published_id}/corrections", headers=write_headers, json={"kind": "retraction", "disclosure": "TEST FIXTURE retraction notice; no real article was published."})
        assert retraction.status_code == 201
        public_page = await client.get("/articles/test-only-internal-publication")
        assert public_page.status_code == 200
        assert 'name="robots" content="noindex,nofollow"' in public_page.text
        assert "This article has been retracted" in public_page.text
        assert "TEST FIXTURE ONLY: article used" not in public_page.text
        assert (await client.get("/api/v1/public/articles/test-only-internal-publication")).status_code == 404

        candidate = await client.post("/api/v1/studio/source-candidates", headers=write_headers, json={
            "publisher": "WTO candidate", "domain": "wto.org", "discovery_url": "https://www.wto.org/news",
            "feed_url": "https://www.wto.org/news/rss.xml", "category": "trade",
            "sector_slugs": ["global-trade"], "country": "CH", "language": "en",
        })
        assert candidate.status_code == 201
        assert candidate.json()["status"] == "PENDING_TECHNICAL_VALIDATION"
        assert candidate.json()["rights_status"] == "PENDING_LICENSE_REVIEW"
        assert candidate.json()["active"] is False
        assert candidate.json()["source_enabled"] is False
        assert candidate.json()["source_id"]

        async with factory() as session:
            registered = await session.scalar(
                select(NewsSource).where(
                    NewsSource.feed_url == "https://www.wto.org/news/rss.xml"
                )
            )

            assert registered is not None
            assert registered.enabled is False
            assert registered.permission_status == "unknown"
            assert registered.article_extraction_permission_status == "unknown"
            assert registered.article_text_retention_permission_status == "unknown"
            assert registered.environment_scope == "none"
            assert registered.source_type == "unclassified_rss"

            mapping = await session.get(
                NewsSourceSector,
                (registered.id, "global-trade"),
            )

            assert mapping is not None
            assert mapping.mapping_status == "review_required"
            assert mapping.reviewed_by is None
            assert mapping.reviewed_at is None


@pytest.mark.asyncio
async def test_source_sector_mappings_require_editor_session_and_csrf_without_changing_source_policy() -> None:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    table_names = (
        "sectors",
        "news_sources",
        "news_source_sectors",
        "news_source_errors",
        "editorial_editor_profiles",
    )
    async with engine.begin() as connection:
        await connection.run_sync(
            lambda sync: Base.metadata.create_all(
                sync, tables=[Base.metadata.tables[name] for name in table_names]
            )
        )
    factory = async_sessionmaker(engine, expire_on_commit=False)
    source_id = uuid4()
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
            + [
                NewsSource(
                    id=source_id,
                    code="mapping_test_source",
                    name="Mapping test source",
                    feed_url="https://fixture.invalid/mapping.xml",
                    source_type="official_press_release_feed",
                    permission_status="development_testing_only",
                    article_extraction_permission_status="unknown",
                    article_text_retention_permission_status="unknown",
                    enabled=False,
                    environment_scope="local",
                    sector="legacy-sector",
                ),
                EditorialEditorProfile(
                    identity="mapping-test-editor",
                    role="editor",
                    password_hash=_editor_password_hash("test-editor-password"),
                    adult_eligibility_status="self_declared_18_or_older",
                    adult_declaration_at=now,
                    created_at=now,
                ),
            ]
        )
        await session.commit()

    app = create_app(
        Settings(
            _env_file=None,
            editorial_editor_identity="mapping-test-editor",
            editorial_session_secret="test-editor-session-secret-that-is-long-enough",
        )
    )
    app.state.session_factory = factory
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        assert (await client.get("/api/v1/studio/sectors")).status_code == 401
        login = await client.post(
            "/api/v1/studio/auth/login",
            json={"password": "test-editor-password"},
        )
        assert login.status_code == 200 and login.json()["declared"] is True
        assert (await client.get("/api/v1/studio/sectors")).status_code == 200

        payload = {"sector_slugs": ["finance-banking", "government-public-policy"]}
        missing_csrf = await client.put(
            f"/api/v1/studio/sources/{source_id}/sectors",
            json=payload,
        )
        assert missing_csrf.status_code == 403
        invalid_slug = await client.put(
            f"/api/v1/studio/sources/{source_id}/sectors",
            json={"sector_slugs": ["legacy-sector"]},
            headers={"X-CSRF-Token": login.json()["csrf_token"]},
        )
        assert invalid_slug.status_code == 422
        saved = await client.put(
            f"/api/v1/studio/sources/{source_id}/sectors",
            json=payload,
            headers={"X-CSRF-Token": login.json()["csrf_token"]},
        )
        assert saved.status_code == 200
        assert {mapping["slug"] for mapping in saved.json()["sector_mappings"]} == set(
            payload["sector_slugs"]
        )

        sources = await client.get("/api/v1/studio/sources")
        mapped = sources.json()[0]
        assert {item["slug"] for item in mapped["sector_mappings"]} == set(
            payload["sector_slugs"]
        )
        assert all(item["status"] == "reviewed" for item in mapped["sector_mappings"])

    async with factory() as session:
        source = await session.get(NewsSource, source_id)
        mappings = list(
            (
                await session.scalars(
                    select(NewsSourceSector).where(
                        NewsSourceSector.source_id == source_id
                    )
                )
            ).all()
        )
        assert source.enabled is False
        assert source.permission_status == "development_testing_only"
        assert source.article_extraction_permission_status == "unknown"
        assert source.article_text_retention_permission_status == "unknown"
        assert source.environment_scope == "local"
        assert source.sector == "legacy-sector"
        assert {mapping.sector_slug for mapping in mappings} == {
            "finance-banking",
            "government-public-policy",
        }
        assert all(mapping.reviewed_by == "mapping-test-editor" for mapping in mappings)
    await engine.dispose()


@pytest.mark.asyncio
async def test_local_editor_password_session_requires_adult_declaration_and_supports_logout() -> None:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    password = "private-editor-password-for-test"
    async with factory() as session:
        session.add(EditorialEditorProfile(
            identity="local-test-editor", role="editor", password_hash=_editor_password_hash(password),
            adult_eligibility_status="not_declared", adult_declaration_at=None,
        ))
        await session.commit()
    app = create_app(Settings(
        _env_file=None,
        app_env="local",
        editorial_editor_identity="local-test-editor",
        editorial_session_secret="isolated-test-editor-session-secret-32-bytes",
    ))
    app.state.session_factory = factory
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client, httpx.AsyncClient(transport=transport, base_url="http://testserver") as invalid_client, httpx.AsyncClient(transport=transport, base_url="http://testserver") as tab_b:
        status = await client.get("/api/v1/studio/auth/status")
        assert status.json()["provisioned"] is True and status.json()["authenticated"] is False
        bad_login = await invalid_client.post("/api/v1/studio/auth/login", json={"identity": "local-test-editor", "password": "wrong-password"})
        assert bad_login.status_code == 401
        login = await client.post("/api/v1/studio/auth/login", json={"identity": "local-test-editor", "password": password})
        assert login.status_code == 200 and login.json()["declared"] is False
        assert "HttpOnly" in login.headers.get("set-cookie", "") and "SameSite=lax" in login.headers.get("set-cookie", "")
        assert "Max-Age=28800" in login.headers.get("set-cookie", "")
        assert (await client.get("/api/v1/studio/dashboard")).status_code == 403
        csrf = login.json()["csrf_token"]
        denied_declaration = await client.post("/api/v1/studio/editor/declaration", json={"adult_declaration": True})
        assert denied_declaration.status_code == 403
        declaration = await client.post("/api/v1/studio/editor/declaration", headers={"X-CSRF-Token": csrf}, json={"adult_declaration": True})
        assert declaration.status_code == 200 and declaration.json()["identity_verified"] is False
        dashboard = await client.get("/api/v1/studio/dashboard")
        assert dashboard.status_code == 200 and dashboard.json()["rss"]["observations"] == 0
        tab_b.cookies.update(client.cookies)
        tab_b_status = await tab_b.get("/api/v1/studio/auth/status")
        assert tab_b_status.status_code == 200 and tab_b_status.json()["authenticated"] is True
        assert (await tab_b.get("/api/v1/studio/dashboard")).status_code == 200
        section_reads = [
            "/api/v1/studio/newsroom/dashboard",
            "/api/v1/studio/sources",
            "/api/v1/studio/sectors",
            "/api/v1/studio/queue?limit=50",
            "/api/v1/studio/ai-runs?limit=50",
            "/api/v1/studio/source-candidates",
            "/api/v1/studio/source-rights",
            "/api/v1/studio/source-directory",
            "/api/v1/studio/publications?limit=50",
            "/api/v1/studio/newsroom/overview",
            "/api/v1/studio/newsroom/sectors",
            "/api/v1/studio/newsroom/drafts",
            "/api/v1/studio/newsroom/runs",
            "/api/v1/studio/newsroom/sources",
            "/api/v1/studio/newsroom/publishers",
            "/api/v1/studio/newsroom/health",
            "/api/v1/studio/newsroom/jobs?limit=40",
            "/api/v1/studio/newsroom/settings",
            "/api/v1/studio/newsroom/audit?limit=60",
            "/api/v1/studio/newsroom/users",
        ]
        section_results = [(path, (await client.get(path)).status_code) for path in section_reads]
        assert all(status == 200 for _path, status in section_results), section_results
        logout = await tab_b.post("/api/v1/studio/auth/logout", headers={"X-CSRF-Token": csrf})
        assert logout.status_code == 200 and logout.json()["signed_out"] is True
        assert (await client.get("/api/v1/studio/dashboard")).status_code == 401
    await engine.dispose()


@pytest.mark.asyncio
async def test_finance_multisource_studio_action_requires_authenticated_editor_and_csrf() -> None:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        await connection.run_sync(
            lambda sync: Base.metadata.create_all(
                sync, tables=[Base.metadata.tables["editorial_editor_profiles"]]
            )
        )
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as session:
        session.add(
            EditorialEditorProfile(
                identity="finance-multisource-editor",
                role="editor",
                password_hash=_editor_password_hash("finance-test-password"),
                adult_eligibility_status="self_declared_18_or_older",
                adult_declaration_at=datetime.now(timezone.utc),
            )
        )
        await session.commit()
    app = create_app(
        Settings(
            _env_file=None,
            editorial_editor_identity="finance-multisource-editor",
            editorial_session_secret="finance-multisource-editor-session-secret-32-bytes",
        )
    )
    app.state.session_factory = factory
    transport = httpx.ASGITransport(app=app)
    item_id = uuid4()
    route = f"/api/v1/studio/observations/{item_id}/finance-multi-source/generate"
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        unauthenticated = await client.post(route, json={"sector_slug": "finance-banking"})
        assert unauthenticated.status_code == 401
        login = await client.post(
            "/api/v1/studio/auth/login",
            json={"identity": "finance-multisource-editor", "password": "finance-test-password"},
        )
        assert login.status_code == 200
        missing_csrf = await client.post(route, json={"sector_slug": "finance-banking"})
        assert missing_csrf.status_code == 403
        invalid_sector = await client.post(
            route,
            headers={"X-CSRF-Token": login.json()["csrf_token"]},
            json={"sector_slug": "sports"},
        )
        assert invalid_sector.status_code == 422
        retired = await client.post(
            route,
            headers={"X-CSRF-Token": login.json()["csrf_token"]},
            json={"sector_slug": "finance-banking"},
        )
        assert retired.status_code == 410
    await engine.dispose()


@pytest.mark.asyncio
async def test_multisource_studio_article_detail_returns_server_retained_sources_and_claim_links() -> None:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    now = datetime.now(timezone.utc)
    source_ids, poll_ids, item_ids = [uuid4() for _ in range(2)], [uuid4() for _ in range(2)], [uuid4() for _ in range(2)]
    run_id, draft_id, claim_id = uuid4(), uuid4(), uuid4()
    evidence_ids = [uuid4() for _ in range(4)]
    finance_feed_urls = [
        assignment.feed_url
        for assignment in get_sector_rss_feed_assignments("finance-banking")
    ]
    publishers = ("Finance Publisher North", "Finance Publisher South")
    urls = ("https://north.example.test/story", "https://south.example.test/story")
    async with factory() as session:
        for index in range(2):
            session.add(
                NewsSource(
                    id=source_ids[index],
                    code=f"studio_multisource_{index}",
                    name=publishers[index],
                    feed_url=finance_feed_urls[index * 2],
                    source_type="newsroom_rss",
                    permission_status="approved",
                    environment_scope="local",
                    enabled=True,
                    health_status="healthy",
                )
            )
            session.add(
                NewsSourceSector(
                    source_id=source_ids[index],
                    sector_slug="finance-banking",
                    mapping_status="reviewed",
                    provenance="IGEN RSS Source Directory IGS-08 test fixture",
                )
            )
            session.add(
                PollRun(
                    id=poll_ids[index],
                    source_id=source_ids[index],
                    feed_url=finance_feed_urls[index * 2],
                    status="succeeded",
                    started_at=now,
                )
            )
            session.add(
                RSSItem(
                    id=item_ids[index],
                    source_id=source_ids[index],
                    poll_run_id=poll_ids[index],
                    feed_url=finance_feed_urls[index * 2],
                    item_url=urls[index],
                    guid=f"studio-multi-{index}",
                    headline=f"{publishers[index]} reports banking update",
                    summary=f"{publishers[index]} retained summary describes a banking policy update.",
                    published_at=now,
                    fetched_at=now,
                    raw_payload={},
                    dedupe_keys=[],
                    duplicate_reasons=[],
                    age_policy_status="within_maximum_age",
                    processing_eligible=True,
                )
            )
        session.add(
            AIWorkflowRun(
                id=run_id,
                source_id=source_ids[0],
                rss_item_id=item_ids[0],
                workflow_name="confirmed_cluster_multisource_article",
                workflow_version="1.0.0",
                requested_sector_slug="finance-banking",
                status="needs_review",
                provider="ollama_native_chat",
                model="qwen-test-local",
                provider_endpoint="http://127.0.0.1:11434",
                source_snapshot={"publisher_independence": "unknown"},
                started_at=now,
                completed_at=now,
            )
        )
        for item_index in range(2):
            for field_index, field_name in enumerate(("headline", "summary")):
                evidence_index = item_index * 2 + field_index
                session.add(
                    AIWorkflowEvidence(
                        id=evidence_ids[evidence_index],
                        run_id=run_id,
                        source_id=source_ids[item_index],
                        rss_item_id=item_ids[item_index],
                        field_name=field_name,
                        value_sha256=hashlib.sha256(
                            (
                                f"{publishers[item_index]} reports banking update"
                                if field_name == "headline"
                                else f"{publishers[item_index]} retained summary describes a banking policy update."
                            ).encode("utf-8")
                        ).hexdigest(),
                        publisher=publishers[item_index],
                        source_url=urls[item_index],
                        source_published_at=now,
                        retrieval_method="retained_rss_observation",
                    )
                )
        session.add(
            AIDraftVersion(
                id=draft_id,
                run_id=run_id,
                version=1,
                status="needs_review",
                title="Banking policy update under review",
                markdown=("UNAPPROVED · PUBLICATION HOLD. " + "Review the linked retained RSS evidence before approval. " * 8),
                content_sha256="c" * 64,
                created_at=now,
            )
        )
        session.add(
            AIWorkflowStep(
                id=uuid4(),
                run_id=run_id,
                step_name="article_manufacturing",
                status="succeeded",
                provider="ollama_native_chat",
                model="qwen-test-local",
                input_reference={},
                result={"primary_sector": "finance-banking"},
                started_at=now,
                completed_at=now,
            )
        )
        session.add_all(
            [
                AIEditorialFinding(
                    id=uuid4(),
                    draft_version_id=draft_id,
                    code="multi_source_human_review_required",
                    severity="blocking",
                    detail="Review the linked evidence before approving.",
                    created_at=now,
                ),
                AIEditorialFinding(
                    id=uuid4(),
                    draft_version_id=draft_id,
                    code="publisher_independence_unknown",
                    severity="warning",
                    detail="Publisher independence is unknown.",
                    created_at=now,
                ),
            ]
        )
        session.add(
            AIDraftClaim(
                id=claim_id,
                draft_version_id=draft_id,
                ordinal=0,
                claim_text="Both retained summaries report a banking policy update.",
                attribution_kind="inference",
                evidence_status="uncertain",
            )
        )
        session.add_all(
            [AIDraftClaimEvidence(id=uuid4(), claim_id=claim_id, evidence_id=evidence_ids[index]) for index in (1, 3)]
        )
        await session.commit()

    read_token = "finance-multisource-detail-read-token-32-bytes"
    app = create_app(Settings(_env_file=None, editorial_read_token=read_token))
    app.state.session_factory = factory
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        response = await client.get(
            f"/api/v1/studio/articles/{draft_id}",
            headers={"X-Studio-Token": read_token},
        )
    assert response.status_code == 200
    detail = response.json()
    assert detail["draft"]["status"] == "needs_review"
    assert detail["draft"]["editorial_state"] == "UNAPPROVED"
    assert detail["publication"]["readiness"] == "HOLD"
    assert detail["source"]["publisher_independence"] == "unknown"
    assert detail["source"]["observation_count"] == 2
    assert detail["source"]["publisher_count"] == 2
    assert {item["publisher"] for item in detail["source"]["sources"]} == set(publishers)
    assert {item["url"] for item in detail["source"]["sources"]} == set(urls)
    assert {item["rss_item_id"] for item in detail["evidence"]} == {str(value) for value in item_ids}
    assert set(detail["claims"][0]["evidence_ids"]) == {str(evidence_ids[index]) for index in (1, 3)}
    async with factory() as session:
        run = await session.get(AIWorkflowRun, run_id)
        draft = await session.get(AIDraftVersion, draft_id)
        settings = Settings(_env_file=None, app_env="local")
        reasons, attribution = await _multi_source_publication_records(session, run, settings)
        assert reasons == []
        assert {record["rss_item_id"] for record in attribution} == {str(value) for value in item_ids}
        assert {record["publisher"] for record in attribution} == set(publishers)
        assert await _publication_gate(session, draft, settings) == []
        source = await session.get(NewsSource, source_ids[0])
        source.permission_status = "development_testing_only"
        await session.commit()
    async with factory() as session:
        run = await session.get(AIWorkflowRun, run_id)
        settings = Settings(_env_file=None, app_env="local")
        reasons, _ = await _multi_source_publication_records(session, run, settings)
        assert any("explicitly approved" in reason for reason in reasons)
    await engine.dispose()

def test_latest_qa_checks_uses_newest_result_per_check_name():
    old = ArticleQACheck(
        draft_version_id=uuid4(), check_name="evidence_coverage", status="fail", blocking=True,
        metric={}, detail="old", created_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
    )
    new = ArticleQACheck(
        draft_version_id=old.draft_version_id, check_name="evidence_coverage", status="pass", blocking=False,
        metric={}, detail="new", created_at=datetime(2026, 1, 2, tzinfo=timezone.utc),
    )
    other = ArticleQACheck(
        draft_version_id=old.draft_version_id, check_name="copied_wording", status="pass", blocking=True,
        metric={}, detail="other", created_at=datetime(2026, 1, 1, 12, tzinfo=timezone.utc),
    )
    assert _latest_qa_checks([old, new, other]) == [new, other]
