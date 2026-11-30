from __future__ import annotations

from datetime import datetime, timezone
from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from india_global_news_api.ai.contracts import (
    ArticleClaim,
    ArticleManufacturingOutput,
    ArticleSection,
    DraftWriting,
    EvidenceAnalysis,
    EvidenceEditorialCheck,
    FlowOutput,
)
from india_global_news_api.ai.on_demand import OnDemandSourceGeneration
from india_global_news_api.ai.sector_agents import get_sector_agent_profile
from india_global_news_api.core.config import Settings
from india_global_news_api.db.base import Base
from india_global_news_api.db.models import (
    AIDraftClaim,
    AIDraftVersion,
    AIWorkflowEvidence,
    AIWorkflowRun,
    AIWorkflowStep,
)
from india_global_news_api.news_sources import DiscoveryArticle, PermittedSourceEvidence


_ARTICLE_TEXT = (
    "A licensed test article describes a pharmaceutical medicine and its reported clinical "
    "study findings. It discusses a drug treatment and healthcare context without offering "
    "medical advice or claiming a proven causal outcome. This fixture is synthetic test data."
)


class _StaticAdapter:
    def __init__(self, evidence=(), *, error: Exception | None = None) -> None:
        self.evidence = list(evidence)
        self.error = error

    async def search(self, _query: str, *, limit: int = 5):
        if self.error:
            raise self.error
        return self.evidence[:limit]


class _StaticGdelt:
    async def search(self, _query: str, *, limit: int = 25):
        return [
            DiscoveryArticle(
                title="Publisher metadata only",
                url="https://publisher.example/metadata-only",
                publisher="publisher.example",
                seen_at=None,
                language="English",
                country="India",
            )
        ][:limit]


class _StaticRunner:
    def __init__(self, article: ArticleManufacturingOutput) -> None:
        self.article = article
        self.preflight_calls = 0
        self.context = None

    async def preflight(self):
        self.preflight_calls += 1
        return {"provider": "test-double", "model": "no-model-call", "installed": True}

    async def run_flow(self, context, hooks, profile):
        self.context = context
        result = self.article.model_dump(mode="json")
        await hooks.started("article_manufacturing", {"context_id": str(context.context_id)})
        await hooks.succeeded("article_manufacturing", result)
        claims = [
            {
                "text": claim.text,
                "evidence_fields": claim.evidence_fields,
                "attribution_kind": claim.attribution_kind,
                "confidence": claim.confidence,
            }
            for claim in self.article.claims
        ]
        return FlowOutput(
            analysis=EvidenceAnalysis(
                useful_for_brief=True,
                rationale="Test-only structured model response.",
                claims=[],
            ),
            writing=DraftWriting(claims=[]),
            editorial_check=EvidenceEditorialCheck(
                overall_rationale="Test double; not an editorial decision."
            ),
            article=self.article,
        )


def _article(sector: str = "pharmaceuticals-healthcare") -> ArticleManufacturingOutput:
    return ArticleManufacturingOutput(
        headline="Test medicine study reports healthcare findings",
        headline_evidence_fields=["headline"],
        standfirst="A synthetic test article summarizes permitted pharmaceutical evidence.",
        standfirst_evidence_fields=["summary"],
        opening="This test-only article describes a medicine study using the supplied source evidence.",
        opening_evidence_fields=["summary"],
        sections=[
            ArticleSection(
                heading="What the source reports",
                text="The synthetic source describes a pharmaceutical medicine and healthcare study.",
                evidence_fields=["summary"],
            )
        ],
        key_developments=[],
        sector_impact="The synthetic example is relevant to medicines and healthcare reporting.",
        sector_impact_evidence_fields=["summary"],
        analysis="This test output makes no verified medical recommendation or claim of causation.",
        analysis_evidence_fields=["summary"],
        primary_sector=sector,
        secondary_sectors=[],
        sector_confidence=0.9,
        sector_rationale="The supplied text repeatedly describes pharmaceutical medicine evidence.",
        sector_rationale_evidence_fields=["summary"],
        country_tags=[],
        industry_tags=[],
        claims=[
            ArticleClaim(
                text="The synthetic article discusses pharmaceutical medicine evidence.",
                evidence_fields=["summary"],
                attribution_kind="newsroom_reporting",
                confidence=0.8,
            )
        ],
        missing_information=[],
        uncertainties=["This fixture is not a real news article."],
        risk_level="low",
        seo_title="Test medicine study reports healthcare findings",
        meta_description="Synthetic test output; no clinical advice or real-world news is represented.",
        seo_evidence_fields=["summary"],
    )


def _evidence() -> PermittedSourceEvidence:
    return PermittedSourceEvidence(
        provider="PubMed Central Open Access",
        publisher="Test Medical Journal",
        title="Pharmaceutical medicine study reports healthcare findings",
        url="https://pmc.ncbi.nlm.nih.gov/articles/PMC12345/",
        published_at="2026-10-12T00:00:00+00:00",
        license="CC BY 4.0",
        retrieval_method="Test-only PMC OAI-PMH response after licence validation",
        text=_ARTICLE_TEXT,
        attribution="Synthetic fixture attributed to a test journal.",
    )


async def _factory():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    return engine, async_sessionmaker(engine, expire_on_commit=False)


@pytest.mark.asyncio
async def test_on_demand_pharma_generation_persists_draft_and_provider_lineage() -> None:
    engine, factory = await _factory()
    run_id = uuid4()
    runner = _StaticRunner(_article())
    service = OnDemandSourceGeneration(
        factory,
        runner,
        Settings(_env_file=None),
        pmc=_StaticAdapter([_evidence()]),
        openfda=_StaticAdapter(),
        ogd=_StaticAdapter(),
        gdelt=_StaticGdelt(),
    )
    profile = get_sector_agent_profile("pharmaceuticals-healthcare")
    await service.create_run(run_id, "test pharmaceutical medicine", profile)

    result = await service.run(run_id, "test pharmaceutical medicine", profile)
    assert result.status == "needs_review"
    assert runner.preflight_calls == 1
    assert runner.context is not None
    async with factory() as session:
        run = await session.get(AIWorkflowRun, run_id)
        draft = await session.scalar(select(AIDraftVersion).where(AIDraftVersion.run_id == run_id))
        evidence = list(
            (await session.scalars(select(AIWorkflowEvidence).where(AIWorkflowEvidence.run_id == run_id))).all()
        )
        claim = await session.scalar(select(AIDraftClaim).where(AIDraftClaim.draft_version_id == draft.id))
        steps = list(
            (await session.scalars(select(AIWorkflowStep).where(AIWorkflowStep.run_id == run_id))).all()
        )
        source_search = next(step for step in steps if step.step_name == "source_search")
        diagnostics = source_search.result["provider_searches"]

        assert run is not None and run.rss_item_id is None and run.source_id is None
        assert run.source_snapshot["source_count"] == 1
        assert run.source_snapshot["sources"][0]["license"] == "CC BY 4.0"
        assert draft is not None and draft.status == "ready_for_review"
        assert draft.markdown is not None and "AI-GENERATED DRAFT" in draft.markdown
        assert "https://pmc.ncbi.nlm.nih.gov/articles/PMC12345/" in draft.markdown
        assert claim is not None and claim.evidence_status == "uncertain"
        assert len(evidence) == 2 and all(row.source_url == _evidence().url for row in evidence)
        assert all(row.value_sha256 and row.license == "CC BY 4.0" for row in evidence)
        assert all(not hasattr(row, "value") for row in evidence)
        assert {row["provider"] for row in diagnostics} == {
            "openFDA",
            "PubMed Central",
            "Open Government Data India",
            "GDELT",
        }
        assert all(
            {"query_performed", "query", "result_count", "accepted_evidence_count", "rejected_license_count", "failure"}
            <= row.keys()
            for row in diagnostics
        )
        assert next(row for row in diagnostics if row["provider"] == "PubMed Central")[
            "accepted_evidence_count"
        ] == 1
        assert {step.step_name for step in steps} >= {
            "source_search",
            "source_licence_validation",
            "taxonomy_classification",
            "provider_preflight",
            "flow_orchestration",
            "article_manufacturing",
        }
    await engine.dispose()


@pytest.mark.asyncio
async def test_on_demand_generation_fails_closed_for_sector_mismatch_and_no_evidence() -> None:
    engine, factory = await _factory()
    profile = get_sector_agent_profile("technology")
    runner = _StaticRunner(_article())
    service = OnDemandSourceGeneration(
        factory,
        runner,
        Settings(_env_file=None),
        pmc=_StaticAdapter([_evidence()]),
        openfda=_StaticAdapter(),
        ogd=_StaticAdapter(),
        gdelt=_StaticGdelt(),
    )
    mismatch_id = uuid4()
    await service.create_run(mismatch_id, "pharmaceutical medicine", profile)
    mismatch = await service.run(mismatch_id, "pharmaceutical medicine", profile)
    assert mismatch.status == "blocked"
    assert runner.preflight_calls == 0

    empty_id = uuid4()
    pharma = get_sector_agent_profile("pharmaceuticals-healthcare")
    empty_service = OnDemandSourceGeneration(
        factory,
        runner,
        Settings(_env_file=None),
        pmc=_StaticAdapter(error=TimeoutError("fixture timeout")),
        openfda=_StaticAdapter(),
        ogd=_StaticAdapter(),
        gdelt=_StaticGdelt(),
    )
    await empty_service.create_run(empty_id, "unavailable medicine", pharma)
    no_evidence = await empty_service.run(empty_id, "unavailable medicine", pharma)
    assert no_evidence.status == "insufficient_evidence"

    async with factory() as session:
        blocked_run = await session.get(AIWorkflowRun, mismatch_id)
        empty_run = await session.get(AIWorkflowRun, empty_id)
        drafts = list((await session.scalars(select(AIDraftVersion))).all())
        assert blocked_run is not None and blocked_run.error_code == "sector_evidence_mismatch"
        assert empty_run is not None and empty_run.error_code == "no_permitted_evidence"
        assert drafts == []
    await engine.dispose()
