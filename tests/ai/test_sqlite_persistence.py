from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone
from uuid import UUID

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from india_global_news_api.ai.contracts import (
    ArticleClaim,
    ArticleManufacturingOutput,
    ArticleSection,
    ClaimCheck,
    DraftWriting,
    EvidenceAnalysis,
    EvidenceEditorialCheck,
    FlowOutput,
    ProposedClaim,
)
from india_global_news_api.ai.persistence import SQLAlchemyAIWorkflowRepository
from india_global_news_api.ai.workflow import AIWorkflowService
from india_global_news_api.core.config import Settings
from india_global_news_api.db.base import Base
from india_global_news_api.db.models import (
    AIDraftClaim,
    AIDraftVersion,
    AIWorkflowEvidence,
    AIWorkflowRun,
    AIWorkflowStep,
    NewsSource,
    PollRun,
    RSSItem,
)


class StaticArticleFlow:
    """Test double for inference; SQL persistence uses the real repository."""

    def __init__(self, article: ArticleManufacturingOutput) -> None:
        self.article = article

    async def preflight(self) -> dict:
        return {"provider": "test-double", "model": "no-model-call", "installed": True}

    async def run_flow(self, context, hooks, profile) -> FlowOutput:
        result = self.article.model_dump(mode="json")
        await hooks.started("article_manufacturing", {"rss_item_id": str(context.rss_item_id)})
        await hooks.succeeded("article_manufacturing", result)
        claims = [
            ProposedClaim(
                text=item.text,
                evidence_fields=item.evidence_fields,
                attribution_kind=item.attribution_kind,
            )
            for item in self.article.claims
        ]
        analysis = EvidenceAnalysis(
            useful_for_brief=True,
            rationale="SQLite persistence-path test only.",
            claims=claims,
        )
        writing = DraftWriting(claims=claims)
        check = EvidenceEditorialCheck(
            checks=[
                ClaimCheck(
                    claim_index=index,
                    status="uncertain",
                    rationale="Test double; no independent verification.",
                )
                for index, _ in enumerate(claims)
            ],
            overall_rationale="Test-only advisory check.",
        )
        return FlowOutput(analysis, writing, check, article=self.article)


class SQLiteTimezoneRestoringRepository(SQLAlchemyAIWorkflowRepository):
    """SQLite drops timezone metadata; PostgreSQL returns this timestamp as aware."""

    async def load_context(self, rss_item_id: UUID):
        context = await super().load_context(rss_item_id)
        if context.published_at is not None and context.published_at.tzinfo is None:
            return replace(
                context,
                published_at=context.published_at.replace(tzinfo=timezone.utc),
            )
        return context


@pytest.mark.asyncio
async def test_workflow_persists_article_claims_evidence_and_hold_in_isolated_sqlite() -> None:
    """A local in-memory schema verifies DB writes without touching PostgreSQL."""

    source_id = UUID("aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa")
    poll_id = UUID("bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb")
    item_id = UUID("cccccccc-cccc-4ccc-8ccc-cccccccccccc")
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    selected_tables = [
        Base.metadata.tables[name]
        for name in (
            "news_sources",
            "rss_poll_runs",
            "rss_items",
            "ai_workflow_runs",
            "ai_workflow_steps",
            "ai_workflow_evidence",
            "ai_draft_versions",
            "ai_draft_claims",
            "ai_draft_claim_evidence",
            "ai_editorial_findings",
        )
    ]
    async with engine.begin() as connection:
        await connection.run_sync(lambda sync: Base.metadata.create_all(sync, tables=selected_tables))
    session_factory = async_sessionmaker(engine, expire_on_commit=False)

    async with session_factory() as session:
        session.add_all(
            [
                NewsSource(
                    id=source_id,
                    code="isolated_technology_fixture",
                    name="Technology test fixture (not an external publisher)",
                    feed_url="https://fixture.invalid/rss.xml",
                    source_type="official_press_release_feed",
                    permission_status="development_testing_only",
                    environment_scope="local",
                    enabled=True,
                    source_tags=["test-only"],
                ),
                PollRun(
                    id=poll_id,
                    source_id=source_id,
                    feed_url="https://fixture.invalid/rss.xml",
                    status="succeeded",
                    started_at=datetime(2026, 11, 1, 10, tzinfo=timezone.utc),
                ),
                RSSItem(
                    id=item_id,
                    source_id=source_id,
                    poll_run_id=poll_id,
                    feed_url="https://fixture.invalid/rss.xml",
                    item_url="https://fixture.invalid/item/1",
                    headline="Technology company announces a software development",
                    summary=(
                        "The technology company said its software platform will add a new security feature. "
                        "This test fixture exists only to verify isolated local persistence."
                    ),
                    published_at=datetime(2026, 11, 1, 9, tzinfo=timezone.utc),
                    fetched_at=datetime(2026, 11, 1, 10, tzinfo=timezone.utc),
                    raw_payload={"fixture": True},
                    dedupe_keys=[],
                    duplicate_reasons=[],
                    age_policy_status="within_maximum_age",
                    processing_eligible=True,
                ),
            ]
        )
        await session.commit()

    article = ArticleManufacturingOutput(
        headline="Technology company announces a software security feature",
        headline_evidence_fields=["summary"],
        standfirst="The official test fixture says the software platform will add a security feature.",
        standfirst_evidence_fields=["summary"],
        opening="The technology company's stored RSS summary describes a software security feature.",
        opening_evidence_fields=["summary"],
        sections=[
            ArticleSection(
                heading="What the test source states",
                text="The fixture provides a single attributed statement about a software feature.",
                evidence_fields=["summary"],
            )
        ],
        key_developments=[],
        sector_impact="This technology item concerns a software platform and security feature.",
        sector_impact_evidence_fields=["summary"],
        analysis="This isolated persistence fixture does not establish independent corroboration.",
        analysis_evidence_fields=["summary"],
        primary_sector="technology",
        secondary_sectors=[],
        sector_confidence=0.8,
        sector_rationale="The fixture describes a software security feature.",
        sector_rationale_evidence_fields=["summary"],
        country_tags=["IN"],
        industry_tags=[],
        claims=[
            ArticleClaim(
                text="The software platform will add a security feature.",
                evidence_fields=["summary"],
                attribution_kind="official_statement",
                confidence=0.9,
            )
        ],
        missing_information=["No publication timestamp is included in the fixture."],
        uncertainties=["This is not a real publisher observation."],
        risk_level="low",
        seo_title="Technology company announces software security feature",
        meta_description="Test-only article output from an isolated SQLite workflow fixture.",
        seo_evidence_fields=["summary"],
    )
    service = AIWorkflowService(
        SQLiteTimezoneRestoringRepository(session_factory),
        StaticArticleFlow(article),
        Settings(_env_file=None),
    )
    result = await service.run(item_id)

    assert result.status == "needs_review"
    duplicate_request = await service.run(item_id)
    assert duplicate_request.status == "already_generated"
    assert duplicate_request.run_id == result.run_id
    async with session_factory() as session:
        run = await session.scalar(select(AIWorkflowRun).where(AIWorkflowRun.id == result.run_id))
        draft = await session.scalar(select(AIDraftVersion).where(AIDraftVersion.run_id == result.run_id))
        steps = list((await session.scalars(select(AIWorkflowStep).where(AIWorkflowStep.run_id == result.run_id))).all())
        claims = list((await session.scalars(select(AIDraftClaim).where(AIDraftClaim.draft_version_id == draft.id))).all())
        evidence = list((await session.scalars(select(AIWorkflowEvidence).where(AIWorkflowEvidence.run_id == result.run_id))).all())

    assert run is not None and run.status == "needs_review" and run.completed_at is not None
    assert draft is not None and draft.status == "needs_review"
    assert "PUBLICATION HOLD" in draft.markdown
    assert claims and claims[0].evidence_status == "uncertain"
    assert evidence and evidence[0].value_sha256
    assert {step.step_name for step in steps} >= {
        "provider_preflight",
        "flow_orchestration",
        "article_manufacturing",
        "source_attribution",
        "deterministic_qa",
        "editorial_preparation",
        "publishing_preparation",
    }
    assert all(step.status in {"succeeded", "skipped"} for step in steps)
    await engine.dispose()
