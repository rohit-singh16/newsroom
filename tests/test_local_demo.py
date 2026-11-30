from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from uuid import UUID, uuid4

import httpx
import pytest
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from india_global_news_api.ai.local_demo import (
    RBI_DEMO_RSS_ITEM_ID,
    LocalRbiDemoWorkflow,
)
from india_global_news_api.core.config import Settings
from india_global_news_api.db.base import Base
from india_global_news_api.db.models import (
    AIDraftVersion,
    AIWorkflowEvidence,
    AIWorkflowRun,
    AIWorkflowStep,
    EditorialArticleRevision,
    EditorialEditorProfile,
    NewsSource,
    PollRun,
    PublishedArticle,
    PublishingAttempt,
    RSSItem,
    ReaderAccount,
    ReaderSectorPreference,
    Sector,
)
from india_global_news_api.main import create_app
from india_global_news_api.api.routes.studio import _editor_password_hash
from india_global_news_api.taxonomy import PROVISIONAL_SECTORS

DEMO_BODY = (
    "According to the Reserve Bank of India’s stored RSS summary, the policy rate remains unchanged. "
    "The announcement attributes the decision to the monetary policy committee. The retained summary "
    "does not provide additional figures or a reliable publication date. This local demonstration draft "
    "therefore stays close to the two retained RSS fields and does not add a forecast, explanation, or "
    "outside context. Readers should treat the wording as a summary of the official feed item, not as "
    "independent reporting. The available evidence supports only the stated policy decision and its "
    "attribution to the committee. It does not establish any broader market effect or explain conditions "
    "beyond what the feed summary says. India Global News generated this clearly labelled local demo "
    "from the stored headline and summary. The draft remains unapproved, its normal QA state remains on "
    "hold, and this item has not been independently verified."
)
DEMO_ARTICLE = {
    "headline": "RBI keeps policy rate unchanged in latest decision",
    "summary": (
        "The RBI said its policy rate is unchanged. The announcement attributes the decision to its "
        "monetary policy committee and states no other figures or dates in the stored summary."
    ),
    "body": DEMO_BODY,
}


class MockOllama:
    def __init__(self, *, gate: asyncio.Event | None = None, payload=None) -> None:
        self.started = asyncio.Event()
        self.gate = gate
        self.payload = DEMO_ARTICLE if payload is None else payload
        self.generation_calls = 0

    async def preflight(self) -> dict:
        return {"provider": "ollama_native_chat", "model": "qwen3:4b-instruct", "installed": True}

    async def generate_structured(self, *, system, user, schema):
        self.generation_calls += 1
        self.started.set()
        if self.gate is not None:
            await self.gate.wait()
        return schema.model_validate(self.payload)


def _settings(*, app_env: str = "local") -> Settings:
    values = {
        "_env_file": None,
        "app_env": app_env,
        "local_demo_enabled": app_env == "local",
        "editorial_editor_identity": "local-demo-editor",
        "editorial_session_secret": "local-editor-session-secret-for-tests-32-bytes",
        "reader_session_secret": "local-reader-session-secret-for-tests-32-bytes",
    }
    if app_env != "local":
        values["database_url"] = "postgresql+asyncpg://user:password@db.example/news"
        values["nats_url"] = "nats://nats.example:4222"
    return Settings(**values)


async def _make_database(*, include_existing_manual_revision: bool = False):
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    now = datetime.now(timezone.utc)
    source_id, poll_id = uuid4(), uuid4()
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
        session.add_all(
            [
                NewsSource(
                    id=source_id,
                    code="rbi_local_demo_test",
                    name="Reserve Bank of India",
                    feed_url="https://fixture.invalid/rbi/feed.xml",
                    source_type="official_press_release_feed",
                    permission_status="development_testing_only",
                    environment_scope="local",
                    enabled=True,
                    health_status="healthy",
                    article_extraction_permission_status="unknown",
                    article_text_retention_permission_status="unknown",
                ),
                PollRun(
                    id=poll_id,
                    source_id=source_id,
                    feed_url="https://fixture.invalid/rbi/feed.xml",
                    status="succeeded",
                    started_at=now,
                ),
                RSSItem(
                    id=RBI_DEMO_RSS_ITEM_ID,
                    source_id=source_id,
                    poll_run_id=poll_id,
                    feed_url="https://fixture.invalid/rbi/feed.xml",
                    item_url="https://fixture.invalid/rbi/press-release",
                    headline="RBI keeps policy rate unchanged in latest decision",
                    summary=(
                        "The Reserve Bank of India says its policy rate is unchanged. The announcement "
                        "attributes the decision to its monetary policy committee and states no other "
                        "figures or dates in the stored summary."
                    ),
                    published_at=None,
                    fetched_at=now,
                    raw_payload={"fixture": "test only"},
                    dedupe_keys=[],
                    duplicate_reasons=[],
                    age_policy_status="unknown",
                    processing_eligible=False,
                ),
            ]
        )
        if include_existing_manual_revision:
            old_run_id, old_draft_id = uuid4(), uuid4()
            session.add(
                AIWorkflowRun(
                    id=old_run_id,
                    source_id=source_id,
                    rss_item_id=RBI_DEMO_RSS_ITEM_ID,
                    workflow_name="rss_source_grounded_article",
                    workflow_version="2.0.0",
                    status="failed",
                    provider="ollama",
                    model="qwen3:4b-instruct",
                    provider_endpoint="http://127.0.0.1:11434",
                    source_snapshot={"fixture": "preserved prior attempt"},
                    started_at=now,
                    completed_at=now,
                    error_code="previous_failure",
                )
            )
            session.add(
                AIDraftVersion(
                    id=old_draft_id,
                    run_id=old_run_id,
                    version=1,
                    status="withheld",
                    title="Previously saved manual title",
                    markdown="Previously saved manual body that must remain as a separate historical revision.",
                    content_sha256="a" * 64,
                    created_at=now,
                )
            )
            session.add(
                EditorialArticleRevision(
                    draft_version_id=old_draft_id,
                    revision_number=1,
                    title="Preserved manually saved revision",
                    markdown="This manually saved historical revision remains unchanged and is not overwritten.",
                    article_json={"fixture": True},
                    editor_identity="local-demo-editor",
                    change_note="Existing manual revision before local demo generation",
                    created_at=now,
                )
            )
        session.add(
            EditorialEditorProfile(
                identity="local-demo-editor",
                role="editor",
                password_hash=_editor_password_hash("test-editor-password"),
                adult_eligibility_status="self_declared_18_or_older",
                adult_declaration_at=now,
                created_at=now,
            )
        )
        await session.commit()
    return engine, factory


@pytest.mark.asyncio
async def test_local_rbi_demo_generation_publish_and_reader_journey(monkeypatch) -> None:
    engine, factory = await _make_database(include_existing_manual_revision=True)
    gate = asyncio.Event()
    provider = MockOllama(gate=gate)
    monkeypatch.setattr(
        "india_global_news_api.ai.provider.NativeOllamaProvider",
        lambda settings: provider,
    )
    settings = _settings()
    app = create_app(settings)
    app.state.session_factory = factory

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
    ) as client:
        unauthenticated = await client.post(
            f"/api/v1/studio/observations/{RBI_DEMO_RSS_ITEM_ID}/local-demo/generate"
        )
        assert unauthenticated.status_code == 401

        login = await client.post(
            "/api/v1/studio/auth/login",
            json={"password": "test-editor-password"},
        )
        assert login.status_code == 200 and login.json()["declared"] is True
        csrf = login.json()["csrf_token"]
        write_headers = {"X-CSRF-Token": csrf}

        queue = await client.get("/api/v1/studio/queue?limit=1")
        designated = next(row for row in queue.json() if row["id"] == str(RBI_DEMO_RSS_ITEM_ID))
        assert designated["local_demo_target"] is True
        assert designated["local_demo_eligible"] is True
        assert designated["generation_eligible"] is False
        assert designated["published_at_unknown"] is True

        missing_csrf = await client.post(
            f"/api/v1/studio/observations/{RBI_DEMO_RSS_ITEM_ID}/local-demo/generate"
        )
        assert missing_csrf.status_code == 403
        started = await client.post(
            f"/api/v1/studio/observations/{RBI_DEMO_RSS_ITEM_ID}/local-demo/generate",
            headers=write_headers,
        )
        assert started.status_code == 202
        run_id = started.json()["run_id"]
        assert started.json()["model"] == "qwen3:4b-instruct"
        await asyncio.wait_for(provider.started.wait(), timeout=2)
        duplicate = await client.post(
            f"/api/v1/studio/observations/{RBI_DEMO_RSS_ITEM_ID}/local-demo/generate",
            headers=write_headers,
        )
        assert duplicate.status_code == 409
        assert provider.generation_calls == 1

        gate.set()
        await asyncio.gather(*list(app.state.ai_generation_tasks), return_exceptions=True)
        run_rows = await client.get("/api/v1/studio/ai-runs?limit=20")
        generated = next(row for row in run_rows.json() if row["run_id"] == run_id)
        assert generated["workflow"] == "local_rbi_demo_single_generation"
        assert generated["status"] == "needs_review"
        assert generated["model"] == "qwen3:4b-instruct"
        assert generated["draft"]["title"] == DEMO_ARTICLE["headline"]
        draft_id = generated["draft"]["id"]
        detail = await client.get(f"/api/v1/studio/articles/{draft_id}")
        assert detail.status_code == 200
        article_detail = detail.json()
        assert article_detail["article"]["summary"] == DEMO_ARTICLE["summary"]
        assert article_detail["draft"]["markdown"].startswith(DEMO_ARTICLE["summary"])
        assert article_detail["source"]["publication_date_label"] == "Date unavailable"
        assert article_detail["workflow"]["status"] == "needs_review"
        assert article_detail["workflow"]["model"] == "qwen3:4b-instruct"
        assert article_detail["draft"]["public_visibility"] is False
        assert (await client.get("/api/v1/public/articles")).json()["articles"] == []

        edited = await client.put(
            f"/api/v1/studio/articles/{draft_id}",
            headers=write_headers,
            json={
                "title": "Editor revised RBI local demonstration headline",
                "markdown": (
                    "The Reserve Bank of India announcement says the policy rate is unchanged. "
                    "This is the saved local demonstration article body, retained as an editor revision."
                ),
                "change_note": "Clarified demo headline and body",
            },
        )
        assert edited.status_code == 200 and edited.json()["revision_number"] == 2
        after_edit = await client.get(f"/api/v1/studio/articles/{draft_id}")
        assert [row["revision_number"] for row in after_edit.json()["revisions"]] == [1, 2]
        assert after_edit.json()["revisions"][0]["editor_identity"] == "AI: qwen3:4b-instruct"
        assert after_edit.json()["revisions"][1]["editor_identity"] == "local-demo-editor"

        local_publish = await client.post(
            f"/api/v1/studio/articles/{draft_id}/publish-local-demo",
            headers=write_headers,
        )
        assert local_publish.status_code == 200
        publication = local_publish.json()
        assert publication["status"] == "published"
        assert publication["receipt"].startswith("local-demo:")
        assert publication["source_published_at"] is None
        assert publication["source_publication_date_label"] == "Date unavailable"
        repeated_publish = await client.post(
            f"/api/v1/studio/articles/{draft_id}/publish-local-demo",
            headers=write_headers,
        )
        assert repeated_publish.status_code == 200
        assert repeated_publish.json()["status"] == "already_published"
        assert repeated_publish.json()["receipt"] == publication["receipt"]

        local_reader = await client.post(
            "/api/v1/reader/signup",
            json={
                "email": "finance-reader@example.test",
                "password": "test-reader-password",
                "adult_declaration": True,
            },
        )
        assert local_reader.status_code == 201
        reader_csrf = local_reader.json()["csrf_token"]
        preferences = await client.put(
            "/api/v1/reader/preferences",
            headers={"X-CSRF-Token": reader_csrf},
            json={"sector_slugs": ["finance-banking"]},
        )
        assert preferences.status_code == 200

        homepage_articles = await client.get("/api/v1/public/articles")
        finance_articles = await client.get(
            "/api/v1/public/articles?sector=finance-banking"
        )
        personalized_feed = await client.get("/api/v1/reader/feed")
        assert homepage_articles.json()["articles"][0]["is_local_demo"] is True
        assert finance_articles.json()["articles"][0]["slug"] == publication["url"].rsplit("/", 1)[-1]
        assert personalized_feed.json()["articles"][0]["slug"] == finance_articles.json()["articles"][0]["slug"]
        assert (await client.get("/")).status_code == 200
        assert (await client.get("/sectors?sector=finance-banking")).status_code == 200

        public_detail = await client.get(
            f"/api/v1/public/articles/{finance_articles.json()['articles'][0]['slug']}"
        )
        assert public_detail.status_code == 200
        assert public_detail.json()["headline"] == "Editor revised RBI local demonstration headline"
        assert public_detail.json()["source_publication_date_label"] == "Date unavailable"
        assert public_detail.json()["attribution"][0]["headline"] == (
            "RBI keeps policy rate unchanged in latest decision"
        )
        assert public_detail.json()["attribution"][0]["url"] == "https://fixture.invalid/rbi/press-release"
        article_page = await client.get(public_detail.json()["canonical_url"])
        assert article_page.status_code == 200
        assert "LOCAL DEMO ARTICLE" in article_page.text
        assert "Source date: Date unavailable" in article_page.text
        assert "RBI keeps policy rate unchanged in latest decision" in article_page.text

    async with factory() as session:
        demo_run = await session.get(AIWorkflowRun, UUID(run_id))
        assert demo_run is not None and demo_run.completed_at is not None
        steps = list(
            (
                await session.scalars(
                    select(AIWorkflowStep).where(AIWorkflowStep.run_id == UUID(run_id))
                )
            ).all()
        )
        assert {step.step_name for step in steps} >= {
            "provider_preflight",
            "article_manufacturing",
            "deterministic_qa",
        }
        evidence = list(
            (
                await session.scalars(
                    select(AIWorkflowEvidence).where(AIWorkflowEvidence.run_id == UUID(run_id))
                )
            ).all()
        )
        assert {row.field_name for row in evidence} == {"headline", "summary"}
        assert {row.rss_item_id for row in evidence} == {RBI_DEMO_RSS_ITEM_ID}
        source_item = await session.get(RSSItem, RBI_DEMO_RSS_ITEM_ID)
        source = await session.get(NewsSource, source_item.source_id)
        assert source_item.processing_eligible is False
        assert source_item.published_at is None
        assert source.article_extraction_permission_status == "unknown"
        assert source.article_text_retention_permission_status == "unknown"
        old_revision = await session.scalar(
            select(EditorialArticleRevision).where(
                EditorialArticleRevision.title == "Preserved manually saved revision"
            )
        )
        assert old_revision is not None
        published = await session.scalar(
            select(PublishedArticle).where(PublishedArticle.draft_version_id == UUID(draft_id))
        )
        assert published is not None
        assert published.is_local_demo is True
        assert published.source_published_at is None
        assert published.published_at is not None
        assert published.destination == "local_demo"
        assert published.receipt == publication["receipt"]
        attempts = list(
            (
                await session.scalars(
                    select(PublishingAttempt).where(
                        PublishingAttempt.draft_version_id == UUID(draft_id)
                    )
                )
            ).all()
        )
        assert len(attempts) == 1 and attempts[0].status == "published"
        accounts = list((await session.scalars(select(ReaderAccount))).all())
        assert len(accounts) == 1
        preferences = list((await session.scalars(select(ReaderSectorPreference))).all())
        assert [preference.sector_slug for preference in preferences] == ["finance-banking"]

    production_settings = _settings(app_env="production")
    production_app = create_app(production_settings)
    production_app.state.session_factory = factory
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=production_app),
        base_url="http://testserver",
        cookies=client.cookies,
    ) as production_client:
        assert (
            await production_client.post(
                f"/api/v1/studio/articles/{draft_id}/publish-local-demo"
            )
        ).status_code == 404
        assert (await production_client.get("/api/v1/public/articles")).json()["articles"] == []
        assert (
            await production_client.get(
                f"/api/v1/public/articles/{publication['url'].rsplit('/', 1)[-1]}"
            )
        ).status_code == 404
        assert (
            await production_client.get(
                f"/articles/{publication['url'].rsplit('/', 1)[-1]}"
            )
        ).status_code == 404
        assert (await production_client.get("/api/v1/reader/feed")).json()["articles"] == []

    await engine.dispose()


@pytest.mark.asyncio
async def test_local_demo_rejects_invalid_structured_output_and_persists_failure() -> None:
    engine, factory = await _make_database()
    settings = _settings()
    provider = MockOllama(payload={"headline": "too short", "summary": "bad", "body": "too short"})
    workflow = LocalRbiDemoWorkflow(factory, settings, provider)
    prepared = await workflow.prepare()

    with pytest.raises(ValidationError):
        await workflow.execute(prepared)

    async with factory() as session:
        run = await session.get(AIWorkflowRun, prepared.run_id)
        assert run is not None and run.status == "failed"
        assert run.error_code == "ValidationError"
        draft = await session.scalar(
            select(AIDraftVersion).where(AIDraftVersion.run_id == prepared.run_id)
        )
        assert draft is not None and draft.status == "withheld"
        step = await session.scalar(
            select(AIWorkflowStep).where(
                AIWorkflowStep.run_id == prepared.run_id,
                AIWorkflowStep.step_name == "article_manufacturing",
            )
        )
        assert step is not None and step.status == "failed"
        assert "headline" in (step.error_detail or "")

    await engine.dispose()
