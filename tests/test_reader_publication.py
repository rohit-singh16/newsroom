from datetime import datetime, timezone
import hashlib
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from india_global_news_api.api.routes.studio import _editor_password_hash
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
    EditorialEditorProfile,
    NewsSource,
    NewsSourceSector,
    PollRun,
    PublishedArticle,
    RSSItem,
    Sector,
)
from india_global_news_api.main import create_app
from india_global_news_api.rss.source_directory import get_sector_rss_feed_assignments
from india_global_news_api.taxonomy import PROVISIONAL_SECTORS


@pytest.mark.asyncio
async def test_human_reader_publish_is_gated_audited_idempotent_and_reader_visible() -> None:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)

    now = datetime.now(timezone.utc)
    source_id, poll_id, item_id, run_id, draft_id, evidence_id, claim_id = (
        uuid4() for _ in range(7)
    )
    markdown = (
        "A technology company announced a software security update, according to its "
        "published statement. The retained report describes the update and its planned "
        "availability. The company did not provide independent validation of the claims. "
        "Readers should consult the original source for further details."
    )
    async with factory() as session:
        session.add_all(
            [
                NewsSource(
                    id=source_id,
                    code="approved-local-source",
                    name="Approved Local Publisher",
                    feed_url="https://publisher.example/feed.xml",
                    source_type="newsroom_rss",
                    permission_status="development_testing_only",
                    environment_scope="local",
                    enabled=True,
                    health_status="healthy",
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
                    item_url="https://publisher.example/news/software-update",
                    headline="Technology company announces a software security update",
                    summary=(
                        "A technology company said it plans to add a security feature to its "
                        "software platform. The retained source statement describes availability "
                        "and implementation details but does not include independent testing."
                    ),
                    published_at=now,
                    fetched_at=now,
                    raw_payload={},
                    dedupe_keys=[],
                    duplicate_reasons=[],
                    age_policy_status="within_maximum_age",
                    processing_eligible=True,
                ),
                AIWorkflowRun(
                    id=run_id,
                    source_id=source_id,
                    rss_item_id=item_id,
                    workflow_name="rss_source_grounded_article",
                    workflow_version="3.0.0",
                    status="needs_review",
                    provider="ollama",
                    model="qwen3:4b-instruct",
                    provider_endpoint="http://127.0.0.1:11434/api/chat",
                    source_snapshot={"rss_item_id": str(item_id)},
                    started_at=now,
                    completed_at=now,
                ),
                AIWorkflowStep(
                    id=uuid4(),
                    run_id=run_id,
                    step_name="taxonomy_classification",
                    status="succeeded",
                    provider="ollama",
                    model="qwen3:4b-instruct",
                    input_reference={},
                    result={"sector_slug": "technology"},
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
                        "primary_sector": "technology",
                        "headline": "Technology company announces a software security update",
                    },
                    started_at=now,
                    completed_at=now,
                ),
                AIWorkflowEvidence(
                    id=evidence_id,
                    run_id=run_id,
                    source_id=source_id,
                    rss_item_id=item_id,
                    field_name="headline",
                    value_sha256="a" * 64,
                ),
                AIDraftVersion(
                    id=draft_id,
                    run_id=run_id,
                    version=1,
                    status="needs_review",
                    title="Technology company announces a software security update",
                    markdown=markdown,
                    content_sha256="b" * 64,
                    created_at=now,
                ),
                AIDraftClaim(
                    id=claim_id,
                    draft_version_id=draft_id,
                    ordinal=1,
                    claim_text="The company announced a software security update.",
                    attribution_kind="company_statement",
                    evidence_status="model_supported",
                ),
                AIDraftClaimEvidence(
                    id=uuid4(),
                    claim_id=claim_id,
                    evidence_id=evidence_id,
                ),
                EditorialEditorProfile(
                    identity="authorized-local-editor",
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
            editorial_editor_identity="authorized-local-editor",
            editorial_session_secret="test-session-secret-with-at-least-32-bytes",
        )
    )
    app.state.session_factory = factory
    app.state.reader_publish_locks = {}
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        anonymous = await client.post(
            f"/api/v1/studio/articles/{draft_id}/publish-reader"
        )
        assert anonymous.status_code == 401

        login = await client.post(
            "/api/v1/studio/auth/login",
            json={"password": "test-editor-password"},
        )
        assert login.status_code == 200 and login.json()["declared"] is True
        csrf = login.json()["csrf_token"]
        missing_csrf = await client.post(
            f"/api/v1/studio/articles/{draft_id}/publish-reader"
        )
        assert missing_csrf.status_code == 403

        blocked = await client.post(
            f"/api/v1/studio/articles/{draft_id}/publish-reader",
            headers={"X-CSRF-Token": csrf},
        )
        assert blocked.status_code == 409
        assert "enabled and approved" in str(blocked.json()["detail"]).lower()

        async with factory() as session:
            source = await session.get(NewsSource, source_id)
            source.permission_status = "approved"
            await session.commit()

        missing_approval = await client.post(
            f"/api/v1/studio/articles/{draft_id}/publish-reader",
            headers={"X-CSRF-Token": csrf},
        )
        assert missing_approval.status_code == 409
        assert "explicit human approval" in str(missing_approval.json()["detail"]).lower()

        approved = await client.post(
            f"/api/v1/studio/articles/{draft_id}/review",
            headers={"X-CSRF-Token": csrf},
            json={"decision": "approve", "rationale": "Reviewed the current retained evidence and article."},
        )
        assert approved.status_code == 200
        assert len(approved.json()["content_sha256"]) == 64

        async with factory() as session:
            draft = await session.get(AIDraftVersion, draft_id)
            draft.markdown += " This direct isolated fixture edit must invalidate the stored approval hash."
            await session.commit()
        content_changed = await client.post(
            f"/api/v1/studio/articles/{draft_id}/publish-reader",
            headers={"X-CSRF-Token": csrf},
        )
        assert content_changed.status_code == 409
        assert "content hash" in str(content_changed.json()["detail"]).lower()

        reapproved = await client.post(
            f"/api/v1/studio/articles/{draft_id}/review",
            headers={"X-CSRF-Token": csrf},
            json={"decision": "approve", "rationale": "Reviewed the edited original draft."},
        )
        assert reapproved.status_code == 200

        revision = await client.put(
            f"/api/v1/studio/articles/{draft_id}",
            headers={"X-CSRF-Token": csrf},
            json={
                "title": "Technology company announces the security update",
                "markdown": markdown + " The editor added a verified clarification to the current article revision.",
                "change_note": "Test edit after approval",
            },
        )
        assert revision.status_code == 200
        stale_revision = await client.post(
            f"/api/v1/studio/articles/{draft_id}/publish-reader",
            headers={"X-CSRF-Token": csrf},
        )
        assert stale_revision.status_code == 409
        assert "stale draft revision" in str(stale_revision.json()["detail"]).lower()

        final_approval = await client.post(
            f"/api/v1/studio/articles/{draft_id}/review",
            headers={"X-CSRF-Token": csrf},
            json={"decision": "approve", "rationale": "Reviewed the current editorial revision."},
        )
        assert final_approval.status_code == 200
        published = await client.post(
            f"/api/v1/studio/articles/{draft_id}/publish-reader",
            headers={"X-CSRF-Token": csrf},
        )
        assert published.status_code == 200
        payload = published.json()
        assert payload["status"] == "published"
        assert payload["sector_slug"] == "technology"
        assert payload["publisher_identity"] == "authorized-local-editor"

        repeated = await client.post(
            f"/api/v1/studio/articles/{draft_id}/publish-reader",
            headers={"X-CSRF-Token": csrf},
        )
        assert repeated.status_code == 200
        assert repeated.json()["status"] == "already_published"
        assert repeated.json()["publication_id"] == payload["publication_id"]

        public_feed = await client.get(
            "/api/v1/public/articles",
            params={"sector": "technology"},
        )
        assert public_feed.status_code == 200
        assert public_feed.json()["total"] == 1
        public_article = await client.get(
            f"/api/v1/public/articles/{payload['url'].rsplit('/', 1)[-1]}"
        )
        assert public_article.status_code == 200
        assert public_article.json()["attribution"][0]["publisher"] == "Approved Local Publisher"
        assert public_article.json()["attribution"][0]["url"] == (
            "https://publisher.example/news/software-update"
        )

    async with factory() as session:
        article = await session.scalar(
            select(PublishedArticle).where(PublishedArticle.draft_version_id == draft_id)
        )
        assert article is not None
        assert article.destination == "reader_platform"
        assert article.is_local_demo is False
        assert article.publisher_identity == "authorized-local-editor"
    await engine.dispose()


@pytest.mark.asyncio
async def test_multi_source_reader_publish_requires_explicit_current_revision_approval() -> None:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    now = datetime.now(timezone.utc)
    assignments = get_sector_rss_feed_assignments("finance-banking")[:2]
    source_ids, poll_ids, item_ids = [uuid4() for _ in range(2)], [uuid4() for _ in range(2)], [uuid4() for _ in range(2)]
    run_id, draft_id, claim_id = uuid4(), uuid4(), uuid4()
    evidence_rows = []
    source_rows = []
    mapping_rows = []
    poll_rows = []
    item_rows = []
    for index, assignment in enumerate(assignments):
        source_rows.append(
            NewsSource(
                id=source_ids[index],
                code=f"finance-multisource-publisher-{index}",
                name=assignment.publisher,
                feed_url=assignment.feed_url,
                source_type="newsroom_rss",
                permission_status="approved",
                environment_scope="local",
                enabled=True,
                health_status="healthy",
            )
        )
        mapping_rows.append(
            NewsSourceSector(
                source_id=source_ids[index],
                sector_slug="finance-banking",
                mapping_status="reviewed",
                provenance="isolated-multi-source-publication-fixture",
                reviewed_by="multi-source-test-editor",
            )
        )
        poll_rows.append(
            PollRun(
                id=poll_ids[index],
                source_id=source_ids[index],
                feed_url=assignment.feed_url,
                status="succeeded",
                started_at=now,
                completed_at=now,
            )
        )
        headline = f"Banking regulator reports a finance policy update from {assignment.publisher}"
        summary = (
            f"{assignment.publisher} reports that the banking regulator outlined a finance policy update. "
            "The retained RSS summary describes the announced measure and does not establish its future market effects."
        )
        item_url = f"https://publisher-{index}.example/finance-policy-update"
        item_rows.append(
            RSSItem(
                id=item_ids[index],
                source_id=source_ids[index],
                poll_run_id=poll_ids[index],
                feed_url=assignment.feed_url,
                item_url=item_url,
                headline=headline,
                summary=summary,
                published_at=now,
                fetched_at=now,
                raw_payload={},
                dedupe_keys=[],
                duplicate_reasons=[],
                age_policy_status="within_maximum_age",
                processing_eligible=True,
            )
        )
        for field_name, value in (("headline", headline), ("summary", summary)):
            evidence_rows.append(
                AIWorkflowEvidence(
                    id=uuid4(),
                    run_id=run_id,
                    source_id=source_ids[index],
                    rss_item_id=item_ids[index],
                    field_name=field_name,
                    value_sha256=hashlib.sha256(value.encode("utf-8")).hexdigest(),
                    source_provider="retained_rss_observation",
                    publisher=assignment.publisher,
                    source_url=item_url,
                    source_published_at=now,
                    license="approved",
                    retrieval_method="persisted_rss_observation",
                )
            )

    finance = next(sector for sector in PROVISIONAL_SECTORS if sector.slug == "finance-banking")
    claim_evidence_id = evidence_rows[0].id
    markdown = (
        "# Banking policy update outlines finance sector measures\n\n"
        "A banking regulator outlined a finance policy update, according to two retained RSS observations. "
        "Both summaries describe the announced measure; neither establishes future market performance or "
        "independent publisher ownership. The policy details remain subject to the regulator's published "
        "materials. This test fixture is synthetic and is stored only in an isolated SQLite database."
    )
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
        session.add_all(source_rows + mapping_rows + poll_rows + item_rows)
        session.add(
            AIWorkflowRun(
                id=run_id,
                source_id=source_ids[0],
                rss_item_id=item_ids[0],
                workflow_name="confirmed_cluster_multisource_article",
                workflow_version="1.0.0",
                requested_sector_slug="finance-banking",
                status="needs_review",
                provider="ollama",
                model="qwen3:4b-instruct",
                provider_endpoint="http://127.0.0.1:11434/api/chat",
                source_snapshot={"publisher_independence": "unknown"},
                started_at=now,
                completed_at=now,
            )
        )
        session.add(
            AIWorkflowStep(
                id=uuid4(),
                run_id=run_id,
                step_name="article_manufacturing",
                status="succeeded",
                provider="ollama",
                model="qwen3:4b-instruct",
                input_reference={},
                result={
                    "primary_sector": "finance-banking",
                    "headline": "Banking policy update outlines finance sector measures",
                    "body_markdown": markdown,
                },
                started_at=now,
                completed_at=now,
            )
        )
        session.add_all(evidence_rows)
        session.add_all(
            [
                AIDraftVersion(
                    id=draft_id,
                    run_id=run_id,
                    version=1,
                    status="needs_review",
                    title="Banking policy update outlines finance sector measures",
                    markdown=markdown,
                    content_sha256=hashlib.sha256(markdown.encode("utf-8")).hexdigest(),
                    created_at=now,
                ),
                AIDraftClaim(
                    id=claim_id,
                    draft_version_id=draft_id,
                    ordinal=0,
                    claim_text="A banking regulator outlined a finance policy update.",
                    attribution_kind="retained_rss_reporting",
                    evidence_status="model_supported",
                ),
                AIDraftClaimEvidence(
                    id=uuid4(), claim_id=claim_id, evidence_id=claim_evidence_id
                ),
                AIEditorialFinding(
                    id=uuid4(),
                    draft_version_id=draft_id,
                    code="multi_source_human_review_required",
                    severity="blocking",
                    detail="A human editor must review this multi-source draft.",
                    created_at=now,
                ),
                EditorialEditorProfile(
                    identity="multi-source-test-editor",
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
            editorial_editor_identity="multi-source-test-editor",
            editorial_session_secret="test-session-secret-with-at-least-32-bytes",
        )
    )
    app.state.session_factory = factory
    app.state.reader_publish_locks = {}
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as editor:
        login = await editor.post(
            "/api/v1/studio/auth/login", json={"password": "test-editor-password"}
        )
        assert login.status_code == 200
        csrf = login.json()["csrf_token"]
        unapproved = await editor.post(
            f"/api/v1/studio/articles/{draft_id}/publish-reader",
            headers={"X-CSRF-Token": csrf},
        )
        assert unapproved.status_code == 409
        assert "explicit human approval" in str(unapproved.json()["detail"]).lower()
        detail_before = await editor.get(f"/api/v1/studio/articles/{draft_id}")
        assert detail_before.status_code == 200
        assert detail_before.json()["draft"]["reader_publication_ready"] is False

        approval = await editor.post(
            f"/api/v1/studio/articles/{draft_id}/review",
            headers={"X-CSRF-Token": csrf},
            json={"decision": "approve", "rationale": "Reviewed both retained source observations."},
        )
        assert approval.status_code == 200, approval.text
        detail_after = await editor.get(f"/api/v1/studio/articles/{draft_id}")
        assert detail_after.status_code == 200
        assert detail_after.json()["draft"]["approval_is_current"] is True
        assert detail_after.json()["draft"]["reader_publication_ready"] is True

        published = await editor.post(
            f"/api/v1/studio/articles/{draft_id}/publish-reader",
            headers={"X-CSRF-Token": csrf},
        )
        assert published.status_code == 200, published.text
        assert published.json()["status"] == "published"
        assert published.json()["sector_slug"] == "finance-banking"
    await engine.dispose()


@pytest.mark.asyncio
async def test_permissioned_provider_draft_publishes_to_sector_and_reader_preference_feed() -> None:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    now = datetime.now(timezone.utc)
    sector = "pharmaceuticals-healthcare"
    run_id, draft_id, evidence_id, claim_id = (uuid4() for _ in range(4))
    sources = [
        {
            "provider": "PubMed Central Open Access",
            "publisher": "Test Medical Journal",
            "title": "Synthetic test article about medicine",
            "url": "https://pmc.ncbi.nlm.nih.gov/articles/PMC12345/",
            "published_at": "2026-10-12T00:00:00+00:00",
            "license": "CC BY 4.0",
            "retrieval_method": "Fixture only; no provider request",
            "attribution": "Synthetic test attribution",
        }
    ]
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
                AIWorkflowRun(
                    id=run_id,
                    source_id=None,
                    rss_item_id=None,
                    workflow_name="on_demand_permissioned_source_article",
                    workflow_version="1.0.0",
                    requested_sector_slug=sector,
                    status="ready_for_review",
                    provider="ollama",
                    model="qwen3:4b-instruct",
                    provider_endpoint="http://127.0.0.1:11434/api/chat",
                    source_snapshot={
                        "origin": "generate_news_now",
                        "sector_slug": sector,
                        "sources": sources,
                        "source_count": 1,
                    },
                    started_at=now,
                    completed_at=now,
                ),
                AIWorkflowStep(
                    id=uuid4(),
                    run_id=run_id,
                    step_name="taxonomy_classification",
                    status="succeeded",
                    provider="ollama",
                    model="qwen3:4b-instruct",
                    input_reference={},
                    result={"status": "matched", "sector_slug": sector},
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
                        "primary_sector": sector,
                        "headline": "Synthetic healthcare study fixture",
                        "sources": sources,
                    },
                    started_at=now,
                    completed_at=now,
                ),
                AIWorkflowEvidence(
                    id=evidence_id,
                    run_id=run_id,
                    source_id=None,
                    rss_item_id=None,
                    field_name="summary",
                    value_sha256="a" * 64,
                    source_provider=sources[0]["provider"],
                    publisher=sources[0]["publisher"],
                    source_url=sources[0]["url"],
                    source_published_at=now,
                    license=sources[0]["license"],
                    retrieval_method=sources[0]["retrieval_method"],
                ),
                AIDraftVersion(
                    id=draft_id,
                    run_id=run_id,
                    version=1,
                    status="ready_for_review",
                    title="Synthetic healthcare study fixture",
                    markdown=(
                        "# Synthetic healthcare study fixture\n\n"
                        "This test-only article contains enough body text to validate source-gated "
                        "publication of permissioned provider drafts into the isolated reader database."
                    ),
                    content_sha256="b" * 64,
                    created_at=now,
                ),
                AIDraftClaim(
                    id=claim_id,
                    draft_version_id=draft_id,
                    ordinal=0,
                    claim_text="Synthetic test claim about the article evidence.",
                    attribution_kind="newsroom_reporting",
                    evidence_status="uncertain",
                ),
                AIDraftClaimEvidence(
                    id=uuid4(),
                    claim_id=claim_id,
                    evidence_id=evidence_id,
                ),
                EditorialEditorProfile(
                    identity="permissioned-source-editor",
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
            editorial_editor_identity="permissioned-source-editor",
            editorial_session_secret="test-session-secret-with-at-least-32-bytes",
            reader_session_secret="test-reader-secret-with-at-least-32-bytes",
        )
    )
    app.state.session_factory = factory
    app.state.reader_publish_locks = {}
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as editor:
        login = await editor.post(
            "/api/v1/studio/auth/login",
            json={"password": "test-editor-password"},
        )
        assert login.status_code == 200 and login.json()["declared"] is True
        approval = await editor.post(
            f"/api/v1/studio/articles/{draft_id}/review",
            headers={"X-CSRF-Token": login.json()["csrf_token"]},
            json={"decision": "approve", "rationale": "Reviewed the permitted provider evidence."},
        )
        assert approval.status_code == 200, approval.text
        published = await editor.post(
            f"/api/v1/studio/articles/{draft_id}/publish-reader",
            headers={"X-CSRF-Token": login.json()["csrf_token"]},
        )
        assert published.status_code == 200, published.text
        assert published.json()["status"] == "published"
        assert published.json()["sector_slug"] == sector

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as reader:
        signup = await reader.post(
            "/api/v1/reader/signup",
            json={
                "email": "provider-reader@example.test",
                "password": "Reader-long-test-password",
                "adult_declaration": True,
            },
        )
        assert signup.status_code == 201
        preference = await reader.put(
            "/api/v1/reader/preferences",
            json={"sector_slugs": [sector]},
            headers={"X-CSRF-Token": signup.json()["csrf_token"]},
        )
        assert preference.status_code == 200
        feed = await reader.get("/api/v1/reader/feed")
        public = await reader.get(
            "/api/v1/public/articles",
            params={"sector": sector},
        )
        assert [row["headline"] for row in feed.json()["articles"]] == [
            "Synthetic healthcare study fixture"
        ]
        assert public.json()["total"] == 1
        slug = public.json()["articles"][0]["slug"]
        detail = await reader.get(f"/api/v1/public/articles/{slug}")
        assert detail.json()["attribution"][0]["url"] == sources[0]["url"]

    await engine.dispose()
