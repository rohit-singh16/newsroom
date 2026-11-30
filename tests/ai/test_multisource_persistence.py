from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone
import hashlib
from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.exc import IntegrityError

from india_global_news_api.ai.contracts import (
    EvidenceAnalysis,
    EvidenceEditorialCheck,
    FlowOutput,
    MultiSourceArticleManufacturingOutput,
    RSSBriefContext,
)
from india_global_news_api.ai.persistence import (
    MultiSourceSelectionError,
    PersistedClaim,
    SQLAlchemyAIWorkflowRepository,
    SQLAlchemyMultiSourceEligibilityAuthorizer,
)
from india_global_news_api.ai.provider import AIProviderError, TrustedMultiSourceEligibilityAuthorizer
from india_global_news_api.ai.publisher_identity import (
    PublisherIndependenceRegistry,
    PublisherOrganization,
)
from india_global_news_api.ai.workflow import MultiSourceFinanceWorkflowService
from india_global_news_api.core.config import Settings
from india_global_news_api.db.base import Base
from india_global_news_api.db.models import (
    AIDraftClaim,
    AIDraftClaimEvidence,
    AIDraftVersion,
    AIEditorialFinding,
    AIWorkflowEvidence,
    AIWorkflowRun,
    NewsSource,
    NewsSourceSector,
    PollRun,
    RSSItem,
    StoryCluster,
    StoryClusterDecision,
    StoryClusterMembership,
    StoryClusterProposal,
    utc_now,
)
from india_global_news_api.rss.source_directory import get_sector_rss_feed_assignments


class SQLiteTimezoneRestoringMultiSourceRepository(SQLAlchemyAIWorkflowRepository):
    """SQLite strips offsets; fixture publication dates were stored in UTC."""

    @staticmethod
    def _build_rss_context(item: RSSItem, source: NewsSource) -> RSSBriefContext:
        context = SQLAlchemyAIWorkflowRepository._build_rss_context(item, source)
        if context.published_at is None or context.published_at.tzinfo is not None:
            return context
        published = context.published_at.replace(tzinfo=timezone.utc)
        evidence = tuple(replace(record, source_published_at=published) for record in context.evidence)
        return replace(context, published_at=published, evidence=evidence)


def _verified_finance_registry(*domains: str) -> PublisherIndependenceRegistry:
    return PublisherIndependenceRegistry(
        PublisherOrganization(
            key=domain,
            display_name=domain,
            domains=(domain,),
            verification_status="verified",
            verification_reference="Isolated test fixture: publisher ownership reviewed.",
        )
        for domain in domains
    )


@pytest_asyncio.fixture
async def multi_source_repository():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    repository = SQLiteTimezoneRestoringMultiSourceRepository(
        session_factory,
        publisher_registry=_verified_finance_registry(
            "rbi.org.in",
            "economictimes.indiatimes.com",
            "finextra.com",
        ),
    )
    settings = Settings(_env_file=None, app_env="local")
    ids = {
        "anchor": uuid4(),
        "member": uuid4(),
        "third": uuid4(),
        "ineligible": uuid4(),
        "pending": uuid4(),
        "rejected": uuid4(),
        "unrelated": uuid4(),
        "merged": uuid4(),
        "cluster": uuid4(),
        "unrelated_cluster": uuid4(),
        "merged_cluster": uuid4(),
    }
    now = datetime(2026, 11, 1, 10, tzinfo=timezone.utc)
    finance_feed_urls = [
        assignment.feed_url
        for assignment in get_sector_rss_feed_assignments("finance-banking")
    ]
    fixture_feed_urls = {
        "anchor": finance_feed_urls[0],
        "member": finance_feed_urls[2],
        "third": finance_feed_urls[11],
        "ineligible": finance_feed_urls[1],
        "pending": finance_feed_urls[3],
        "rejected": finance_feed_urls[4],
        "unrelated": finance_feed_urls[5],
        "merged": finance_feed_urls[6],
    }

    async with session_factory() as session:
        clusters = [
            StoryCluster(id=ids["cluster"], status="active", merged_into_id=None, created_at=now, updated_at=now),
            StoryCluster(id=ids["unrelated_cluster"], status="active", merged_into_id=None, created_at=now, updated_at=now),
            StoryCluster(id=ids["merged_cluster"], status="merged", merged_into_id=ids["cluster"], created_at=now, updated_at=now),
        ]
        session.add_all(clusters)
        await session.flush()

        observations = [
            ("anchor", "Anchor Publisher", "development_testing_only", "newsroom_rss", None),
            ("member", "Member Publisher", "approved", "official_press_release_feed", None),
            ("third", "Third Publisher", "approved", "newsroom_rss", None),
            ("ineligible", "Restricted Publisher", "pending_review", "newsroom_rss", ids["anchor"]),
            ("pending", "Pending Publisher", "approved", "newsroom_rss", None),
            ("rejected", "Rejected Publisher", "approved", "newsroom_rss", None),
            ("unrelated", "Unrelated Publisher", "approved", "newsroom_rss", None),
            ("merged", "Merged Publisher", "approved", "newsroom_rss", None),
        ]
        for key, publisher, permission, source_type, duplicate_of_id in observations:
            source_id, poll_id = uuid4(), uuid4()
            session.add(
                NewsSource(
                    id=source_id,
                    code=f"fixture_{key}_{source_id.hex[:8]}",
                    name=publisher,
                    feed_url=fixture_feed_urls[key],
                    source_type=source_type,
                    permission_status=permission,
                    environment_scope="local",
                    enabled=True,
                    source_tags=["isolated-test"],
                )
            )
            session.add(
                NewsSourceSector(
                    source_id=source_id,
                    sector_slug="finance-banking",
                    mapping_status="reviewed",
                    provenance="IGEN RSS Source Directory IGS-08 test fixture",
                )
            )
            session.add(
                PollRun(
                    id=poll_id,
                    source_id=source_id,
                    feed_url=fixture_feed_urls[key],
                    status="succeeded",
                    started_at=now,
                )
            )
            item_id = ids[key]
            session.add(
                RSSItem(
                    id=item_id,
                    source_id=source_id,
                    poll_run_id=poll_id,
                    feed_url=fixture_feed_urls[key],
                    item_url=(None if key == "ineligible" else f"https://{key}.fixture.invalid/story/{item_id}"),
                    guid=f"fixture-{item_id}",
                    headline=(None if key == "ineligible" else f"{publisher} reports a banking policy development"),
                    summary=(
                        f"{publisher} reports that a banking policy development was announced. "
                        "The retained fixture keeps this observation and its summary separate."
                    ),
                    published_at=now,
                    fetched_at=now,
                    raw_payload={"fixture": True},
                    dedupe_keys=[],
                    duplicate_reasons=[],
                    duplicate_of_id=duplicate_of_id,
                    age_policy_status="within_maximum_age",
                    processing_eligible=True,
                )
            )
            ids[f"{key}_source"] = source_id
        await session.flush()

        def add_accepted(item_key: str, cluster_key: str) -> None:
            proposal_id, decision_id = uuid4(), uuid4()
            cluster_id = ids[cluster_key]
            item_id = ids[item_key]
            session.add(
                StoryClusterProposal(
                    id=proposal_id,
                    rss_item_id=item_id,
                    target_cluster_id=cluster_id,
                    proposed_cluster_id=cluster_id,
                    status="accepted",
                    reason="isolated accepted fixture",
                    actor_reference="test-fixture",
                    idempotency_key=f"proposal-{proposal_id}",
                    request_fingerprint="a" * 64,
                    created_at=now,
                    decided_at=now,
                )
            )
            session.add(
                StoryClusterDecision(
                    id=decision_id,
                    proposal_id=proposal_id,
                    operation="membership_accepted",
                    reason="isolated accepted fixture",
                    actor_reference="test-fixture",
                    idempotency_key=f"decision-{decision_id}",
                    request_fingerprint="b" * 64,
                    rss_item_id=item_id,
                    source_cluster_id=cluster_id,
                    target_cluster_id=cluster_id,
                    created_at=now,
                )
            )
            session.add(
                StoryClusterMembership(
                    id=uuid4(),
                    cluster_id=cluster_id,
                    rss_item_id=item_id,
                    status="active",
                    created_by_decision_id=decision_id,
                    joined_at=now,
                )
            )

        add_accepted("anchor", "cluster")
        add_accepted("member", "cluster")
        add_accepted("third", "cluster")
        add_accepted("ineligible", "cluster")
        add_accepted("unrelated", "unrelated_cluster")

        for key, status, operation in (("pending", "proposed", "membership_proposed"), ("rejected", "rejected", "relationship_rejected")):
            proposal_id, decision_id = uuid4(), uuid4()
            session.add(
                StoryClusterProposal(
                    id=proposal_id,
                    rss_item_id=ids[key],
                    target_cluster_id=ids["cluster"],
                    proposed_cluster_id=ids["cluster"],
                    status=status,
                    reason=f"{status} relationship fixture",
                    actor_reference="test-fixture",
                    idempotency_key=f"proposal-{proposal_id}",
                    request_fingerprint="c" * 64,
                    created_at=now,
                    decided_at=now if status == "rejected" else None,
                )
            )
            session.add(
                StoryClusterDecision(
                    id=decision_id,
                    proposal_id=proposal_id,
                    operation=operation,
                    reason=f"{status} relationship fixture",
                    actor_reference="test-fixture",
                    idempotency_key=f"decision-{decision_id}",
                    request_fingerprint="d" * 64,
                    rss_item_id=ids[key],
                    source_cluster_id=ids["cluster"],
                    created_at=now,
                )
            )
        merged_decision_id = uuid4()
        session.add(
            StoryClusterDecision(
                id=merged_decision_id,
                operation="clusters_merged",
                reason="merged fixture",
                actor_reference="test-fixture",
                idempotency_key=f"decision-{merged_decision_id}",
                request_fingerprint="e" * 64,
                source_cluster_id=ids["merged_cluster"],
                target_cluster_id=ids["cluster"],
                created_at=now,
            )
        )
        session.add(
            StoryClusterMembership(
                id=uuid4(),
                cluster_id=ids["merged_cluster"],
                rss_item_id=ids["merged"],
                status="merged",
                created_by_decision_id=merged_decision_id,
                ended_by_decision_id=merged_decision_id,
                joined_at=now,
                ended_at=now,
            )
        )
        await session.commit()

    try:
        yield repository, session_factory, settings, ids
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_confirmed_cluster_context_excludes_unaccepted_unrelated_and_merged_items(multi_source_repository) -> None:
    repository, _, settings, ids = multi_source_repository

    context = await repository.load_multi_source_context(ids["anchor"], settings)

    assert context.anchor_rss_item_id == ids["anchor"]
    assert context.story_cluster_id == ids["cluster"]
    assert {item.rss_item_id for item in context.observations} == {
        ids["anchor"],
        ids["member"],
        ids["third"],
    }
    assert ids["pending"] not in {item.rss_item_id for item in context.observations}
    assert ids["rejected"] not in {item.rss_item_id for item in context.observations}
    assert ids["unrelated"] not in {item.rss_item_id for item in context.observations}
    assert ids["merged"] not in {item.rss_item_id for item in context.observations}
    assert len({item.rss_item_id for item in context.observations}) == len(context.observations)
    assert len(context.membership_references) == len(context.observations) == 3
    assert context.excluded_observations[0].rss_item_id == ids["ineligible"]
    assert "source_permission_not_approved" in context.excluded_observations[0].reasons
    assert "duplicate_observation" in context.excluded_observations[0].reasons
    assert "required_headline_missing" in context.excluded_observations[0].reasons
    assert "rss_item_url_missing" in context.excluded_observations[0].reasons
    assert all(item.permission_status in {"approved", "development_testing_only"} for item in context.observations)

    with pytest.raises(MultiSourceSelectionError, match="no active, confirmed membership"):
        await repository.load_multi_source_context(ids["merged"], settings)


@pytest.mark.asyncio
async def test_finance_context_fails_closed_without_three_verified_publisher_organizations(
    multi_source_repository,
) -> None:
    _, session_factory, settings, ids = multi_source_repository

    unverified_repository = SQLiteTimezoneRestoringMultiSourceRepository(
        session_factory
    )
    with pytest.raises(
        MultiSourceSelectionError,
        match="publisher_organization_not_verified",
    ):
        await unverified_repository.load_multi_source_context(ids["anchor"], settings)

    two_verified_repository = SQLiteTimezoneRestoringMultiSourceRepository(
        session_factory,
        publisher_registry=_verified_finance_registry(
            "rbi.org.in",
            "economictimes.indiatimes.com",
        ),
    )
    with pytest.raises(
        MultiSourceSelectionError,
        match="verified_publisher_organizations_below_minimum:2<3",
    ):
        await two_verified_repository.load_multi_source_context(ids["anchor"], settings)


@pytest.mark.asyncio
async def test_finance_context_requires_workbook_feed_assignment_and_reviewed_source_mapping(multi_source_repository) -> None:
    repository, session_factory, settings, ids = multi_source_repository
    async with session_factory() as session:
        member_source = await session.get(NewsSource, ids["member_source"])
        member_source.feed_url = "https://unassigned.example.test/rss.xml"
        member_item = await session.get(RSSItem, ids["member"])
        member_item.feed_url = member_source.feed_url
        await session.commit()

    with pytest.raises(MultiSourceSelectionError, match="rss_feed_not_assigned_to_sector"):
        await repository.load_multi_source_context(ids["anchor"], settings)

    finance_feed_urls = [
        assignment.feed_url
        for assignment in get_sector_rss_feed_assignments("finance-banking")
    ]
    async with session_factory() as session:
        member_source = await session.get(NewsSource, ids["member_source"])
        member_source.feed_url = finance_feed_urls[2]
        member_item = await session.get(RSSItem, ids["member"])
        member_item.feed_url = member_source.feed_url
        mapping = await session.get(
            NewsSourceSector,
            {"source_id": ids["member_source"], "sector_slug": "finance-banking"},
        )
        mapping.mapping_status = "review_required"
        await session.commit()

    with pytest.raises(MultiSourceSelectionError, match="source_sector_mapping_not_reviewed"):
        await repository.load_multi_source_context(ids["anchor"], settings)


@pytest.mark.asyncio
async def test_multisource_manifest_is_deterministic_authorization_rejects_staleness_and_claim_links_persist(multi_source_repository) -> None:
    repository, session_factory, settings, ids = multi_source_repository
    context = await repository.load_multi_source_context(ids["anchor"], settings)
    repeated = await repository.load_multi_source_context(ids["anchor"], settings)
    assert repeated.context_id == context.context_id
    assert repeated.selection_manifest() == context.selection_manifest()
    assert repeated.selection_manifest_sha256() == context.selection_manifest_sha256()

    authorizer = SQLAlchemyMultiSourceEligibilityAuthorizer(repository, settings)
    grant = await authorizer.authorize(context)
    assert grant.manifest_sha256 == context.selection_manifest_sha256()
    assert set(grant.authorized_observation_keys) == {
        (item.source_id, item.rss_item_id) for item in context.observations
    }

    run_id = await repository.start_multi_source_run(context, settings)
    assert await repository.start_multi_source_run(repeated, settings) == run_id
    async with session_factory() as session:
        run = await session.get(AIWorkflowRun, run_id)
        evidence = list((await session.scalars(select(AIWorkflowEvidence).where(AIWorkflowEvidence.run_id == run_id))).all())
    assert run is not None
    assert run.source_snapshot["selection_manifest_sha256"] == context.selection_manifest_sha256()
    independence = run.source_snapshot["publisher_independence"]
    assert independence["status"] == "verified"
    assert independence["verified_organization_count"] == 3
    assert len(evidence) == 6
    assert {(item.source_id, item.rss_item_id) for item in evidence} == {
        (observation.source_id, observation.rss_item_id) for observation in context.observations
    }
    assert {item.publisher for item in evidence} == {item.source_name for item in context.observations}
    assert all(item.source_url and item.source_published_at and item.value_sha256 for item in evidence)
    assert {item.field_name for item in evidence} == {"headline", "summary"}
    for row in evidence:
        observation = next(item for item in context.observations if item.rss_item_id == row.rss_item_id)
        value = getattr(observation, row.field_name)
        assert row.value_sha256 == hashlib.sha256(value.encode("utf-8")).hexdigest()
        assert row.publisher == observation.source_name
        assert row.source_url == observation.item_url
        persisted_published = row.source_published_at
        if persisted_published.tzinfo is None:
            persisted_published = persisted_published.replace(tzinfo=timezone.utc)
        assert persisted_published == observation.published_at

    claim = PersistedClaim(
        text="The retained sources report a finance policy development.",
        attribution_kind="inference",
        evidence_status="uncertain",
        evidence_ids=(evidence[0].id,),
    )
    with pytest.raises(MultiSourceSelectionError, match="outside this workflow run"):
        await repository.finish_multi_source_run(
            run_id,
            title="Test draft",
            markdown="PUBLICATION HOLD",
            claims=[replace(claim, evidence_ids=(uuid4(),))],
            findings=[],
        )
    with pytest.raises(MultiSourceSelectionError, match="unique evidence records from this run"):
        await repository.finish_run(
            run_id,
            status="needs_review",
            draft_status="needs_review",
            title="Test draft",
            markdown="PUBLICATION HOLD",
            claims=[replace(claim, evidence_ids=(uuid4(),))],
            findings=[],
        )
    await repository.finish_multi_source_run(
        run_id,
        title="Test draft",
        markdown="PUBLICATION HOLD",
        claims=[claim],
        findings=[],
    )
    with pytest.raises(MultiSourceSelectionError, match="duplicate completion is refused"):
        await repository.finish_multi_source_run(
            run_id,
            title="Test draft",
            markdown="PUBLICATION HOLD",
            claims=[claim],
            findings=[],
        )
    async with session_factory() as session:
        run = await session.get(AIWorkflowRun, run_id)
        draft = await session.scalar(select(AIDraftVersion).where(AIDraftVersion.run_id == run_id))
        persisted_claim = await session.scalar(select(AIDraftClaim).where(AIDraftClaim.draft_version_id == draft.id))
        link = await session.scalar(select(AIDraftClaimEvidence).where(AIDraftClaimEvidence.claim_id == persisted_claim.id))
    assert run is not None and run.status == "needs_review"
    assert draft is not None and draft.status == "needs_review"
    assert link is not None and link.evidence_id == evidence[0].id

    async with session_factory() as session:
        item = await session.get(RSSItem, ids["member"])
        item.summary = "The retained evidence changed after the authorized selection."
        await session.commit()
    with pytest.raises(MultiSourceSelectionError, match="stale or changed"):
        await authorizer.authorize(context)


@pytest.mark.asyncio
async def test_multisource_start_refuses_a_second_manifest_for_the_same_story_cluster(multi_source_repository) -> None:
    repository, session_factory, settings, ids = multi_source_repository
    original = await repository.load_multi_source_context(ids["anchor"], settings)
    await repository.start_multi_source_run(
        original,
        settings,
        requested_sector_slug="finance-banking",
        refuse_existing=True,
    )
    async with session_factory() as session:
        item = await session.get(RSSItem, ids["member"])
        item.summary = "Updated retained summary creates a new manifest for the same confirmed story."
        await session.commit()
    updated = await repository.load_multi_source_context(ids["anchor"], settings)
    assert updated.context_id != original.context_id

    with pytest.raises(MultiSourceSelectionError, match="already exists for this confirmed story cluster"):
        await repository.start_multi_source_run(
            updated,
            settings,
            requested_sector_slug="finance-banking",
            refuse_existing=True,
        )


@pytest.mark.asyncio
async def test_ineligible_anchor_and_nonlocal_or_workbook_policy_fail_closed(multi_source_repository) -> None:
    repository, session_factory, settings, ids = multi_source_repository
    context = await repository.load_multi_source_context(ids["anchor"], settings)
    with pytest.raises(MultiSourceSelectionError, match="selected anchor is ineligible"):
        await repository.authorize_multi_source_context(
            context, Settings(_env_file=None, app_env="test")
        )

    async with session_factory() as session:
        source = await session.get(NewsSource, ids["anchor_source"])
        source.permission_status = "unknown"
        await session.commit()
    with pytest.raises(MultiSourceSelectionError, match="source_permission_not_approved"):
        await repository.load_multi_source_context(ids["anchor"], settings)

    async with session_factory() as session:
        source = await session.get(NewsSource, ids["anchor_source"])
        source.permission_status = "development_testing_only"
        source.source_type = "workbook"
        await session.commit()
    with pytest.raises(MultiSourceSelectionError, match="source_type_not_supported"):
        await repository.load_multi_source_context(ids["anchor"], settings)


@pytest.mark.asyncio
async def test_active_membership_uniqueness_prevents_duplicate_rss_item_membership(multi_source_repository) -> None:
    _, session_factory, _, ids = multi_source_repository
    async with session_factory() as session:
        existing = await session.scalar(
            select(StoryClusterMembership).where(
                StoryClusterMembership.rss_item_id == ids["anchor"],
                StoryClusterMembership.status == "active",
            )
        )
        duplicate = StoryClusterMembership(
            id=uuid4(),
            cluster_id=existing.cluster_id,
            rss_item_id=existing.rss_item_id,
            status="active",
            created_by_decision_id=existing.created_by_decision_id,
            joined_at=utc_now(),
        )
        session.add(duplicate)
        with pytest.raises(IntegrityError):
            await session.flush()
        await session.rollback()


@pytest.mark.asyncio
async def test_multisource_start_refuses_to_overwrite_existing_single_source_run(multi_source_repository) -> None:
    repository, session_factory, settings, ids = multi_source_repository
    context = await repository.load_multi_source_context(ids["anchor"], settings)
    anchor = next(item for item in context.observations if item.rss_item_id == ids["anchor"])
    async with session_factory() as session:
        session.add(
            AIWorkflowRun(
                id=context.context_id,
                source_id=anchor.source_id,
                rss_item_id=anchor.rss_item_id,
                workflow_name="rss_source_grounded_article",
                workflow_version="3.0.0",
                status="started",
                provider=settings.ai_provider,
                model=settings.ai_model,
                provider_endpoint=settings.ai_ollama_base_url,
                source_snapshot=anchor.source_snapshot(),
                started_at=utc_now(),
            )
        )
        await session.commit()

    with pytest.raises(MultiSourceSelectionError, match="different workflow or selection manifest"):
        await repository.start_multi_source_run(context, settings)


def _finance_multisource_article(
    context,
    *,
    unknown_reference: bool = False,
    include_url: bool = False,
    independence_claim: bool = False,
    include_key_development: bool = False,
):
    summary_ids = [item.id for item in context.evidence if item.field_name == "summary"]
    if unknown_reference:
        summary_ids = [uuid4()]
    headline = "RBI policy update across retained sources"
    if include_url:
        headline = "RBI policy update https://model-authored.example/story"
    return MultiSourceArticleManufacturingOutput(
        headline=headline,
        headline_evidence_fields=["headline"],
        standfirst=(
            "The retained Finance feeds describe an RBI policy announcement, while keeping each publisher's report and source details separate."
        ),
        standfirst_evidence_fields=["summary"],
        opening=(
            "The records identify the Reserve Bank of India as the institution associated with the announcement. The RSS summaries describe the reported policy measure and the context supplied by each feed. The underlying observations are retained separately, with a distinct publisher label, item identifier, URL and publication timestamp for each. This draft follows the reported announcement and does not treat the second feed as proof of independent verification. The retained material does not establish later implementation or measured consequences."
        ),
        opening_evidence_fields=["summary"],
        sections=[{
            "heading": "Reported RBI development",
            "text": (
                "The available summaries place the announcement within monetary policy and banking regulation. They provide the reported scope of the measure and identify the institution responsible for it. They do not include evidence about subsequent lending volumes, deposit rates, liquidity conditions or consumer decisions. Those outcomes remain outside the facts available in the retained RSS records and should not be described as observed effects."
            ),
            "evidence_fields": ["summary"],
        }],
        sector_impact=(
            "Financial institutions may need to assess the official measure against their own operations, but the supplied observations do not describe implementation by individual banks. They also provide no basis for an investment recommendation, price forecast or personal financial advice. The affected parties and timing should be confirmed from later evidence."
        ),
        sector_impact_evidence_fields=["summary"],
        analysis=(
            "Three independent publishers corroborated that the update is effective."
            if independence_claim
            else (
                "The records support reporting the announcement and stated scope, but establish no downstream effects. The summaries contain no quantified outcome, market movement or change in customer behavior. Two observations do not establish independent verification. This draft attributes the development to the retained reports, leaves implications unresolved and presents no forecast as fact. Official details could clarify implementation; later reporting would be needed to assess realized effects."
            )
        ),
        analysis_evidence_fields=["summary"],
        primary_sector="finance-banking",
        secondary_sectors=[],
        sector_confidence=0.8,
        sector_rationale="The retained headline reports an RBI policy update.",
        sector_rationale_evidence_fields=["headline"],
        key_developments=(
            [{
                "text": "The retained reports describe the announced banking policy update.",
                "evidence_fields": ["summary"],
                "evidence_ids": summary_ids,
                "attribution_kind": "inference",
                "confidence": 0.8,
            }]
            if include_key_development
            else []
        ),
        claims=[{
            "text": "The retained RSS summaries report an RBI policy update.",
            "evidence_fields": ["summary"],
            "evidence_ids": summary_ids,
            "attribution_kind": "inference",
            "confidence": 0.8,
        }],
        uncertainties=["The evidence does not establish publisher independence."],
        missing_information=["The records do not describe measured effects."],
        risk_level="moderate",
        seo_title="RBI policy update described in RSS reports",
        meta_description="The retained RSS records describe a monetary policy update and identify information that remains unavailable.",
        seo_evidence_fields=["summary"],
    )


class _MockFinanceRunner:
    def __init__(self, *, article=None, error: Exception | None = None) -> None:
        self.article = article
        self.error = error
        self.profile = None

    async def preflight(self):
        return {"provider": "mock-local-ollama", "cloud_fallback": False}

    async def run_flow(self, context, hooks, profile):
        self.profile = profile
        if self.error is not None:
            raise self.error
        article = self.article or _finance_multisource_article(context)
        await hooks.started("article_manufacturing", {"evidence_ids": [str(item.id) for item in context.evidence]})
        await hooks.succeeded("article_manufacturing", article.model_dump(mode="json", exclude_none=True))
        return FlowOutput(
            analysis=EvidenceAnalysis(useful_for_brief=True, rationale="Mock Finance output."),
            writing=None,
            editorial_check=None,
            article=article,
        )


@pytest.mark.asyncio
async def test_finance_multisource_workflow_persists_review_held_draft_and_exact_claim_links(multi_source_repository) -> None:
    repository, session_factory, settings, ids = multi_source_repository
    authorizer = SQLAlchemyMultiSourceEligibilityAuthorizer(repository, settings)
    context = await repository.load_multi_source_context(ids["anchor"], settings)
    runner = _MockFinanceRunner(article=_finance_multisource_article(context, include_key_development=True))
    service = MultiSourceFinanceWorkflowService(repository, runner, settings, authorizer)

    result = await service.run(ids["anchor"], sector_slug="finance-banking")

    assert result.status == "needs_review"
    assert runner.profile.sector_slug == "finance-banking"
    assert runner.profile.generation.target_word_range == (200, 300)
    assert runner.profile.generation.max_sections == 3
    assert runner.profile.generation.max_claims == 6
    assert runner.profile.generation.max_output_tokens == 1_536
    assert runner.profile.generation.temperature == 0.2
    async with session_factory() as session:
        run = await session.get(AIWorkflowRun, result.run_id)
        draft = await session.scalar(select(AIDraftVersion).where(AIDraftVersion.run_id == result.run_id))
        claims = list((await session.scalars(select(AIDraftClaim).where(AIDraftClaim.draft_version_id == draft.id))).all())
        links = list((await session.scalars(select(AIDraftClaimEvidence).where(AIDraftClaimEvidence.claim_id.in_([claim.id for claim in claims])))).all())
        evidence = list((await session.scalars(select(AIWorkflowEvidence).where(AIWorkflowEvidence.run_id == result.run_id))).all())
        findings = list((await session.scalars(select(AIEditorialFinding).where(AIEditorialFinding.draft_version_id == draft.id))).all())
    assert run is not None and run.status == "needs_review"
    assert run.requested_sector_slug == "finance-banking"
    independence = run.source_snapshot["publisher_independence"]
    assert independence["status"] == "verified"
    assert independence["verified_organization_count"] == 3
    assert draft is not None and draft.status == "needs_review"
    assert "UNAPPROVED" in draft.markdown and "PUBLICATION HOLD" in draft.markdown
    assert "Publisher independence gate passed: 3 verified publisher organizations" in draft.markdown
    assert {item.rss_item_id for item in evidence} == {
        ids["anchor"],
        ids["member"],
        ids["third"],
    }
    assert all(link.evidence_id in {row.id for row in evidence} for link in links)
    assert len(claims) == 2
    assert len(links) == 6
    assert any(item.code == "multi_source_human_review_required" and item.severity == "blocking" for item in findings)
    assert any(
        item.code == "publisher_independence_verified" and item.severity == "info"
        for item in findings
    )


@pytest.mark.parametrize(
    ("quality_case", "expected_code"),
    [
        ("short", "article_word_count_out_of_range"),
        ("incomplete", "incomplete_article_output"),
        ("wrong_sector", "article_sector_mismatch"),
    ],
)
@pytest.mark.asyncio
async def test_finance_multisource_quality_checks_reject_incomplete_short_and_wrong_sector_output(
    multi_source_repository, quality_case: str, expected_code: str
) -> None:
    repository, session_factory, settings, ids = multi_source_repository
    authorizer = SQLAlchemyMultiSourceEligibilityAuthorizer(repository, settings)
    context = await repository.load_multi_source_context(ids["anchor"], settings)
    complete_article = _finance_multisource_article(context)
    article = complete_article
    if quality_case == "short":
        article = complete_article.model_copy(
            update={
            "standfirst": "The RSS records describe a banking policy announcement.",
            "opening": "The supplied feeds report a policy announcement by the RBI.",
            "sections": [
                complete_article.sections[0].model_copy(
                    update={
                        "heading": "Reported update",
                        "text": "The summaries do not establish wider effects.",
                    }
                )
            ],
            "sector_impact": "The report concerns the banking sector.",
            "analysis": "The evidence does not establish wider effects.",
            }
        )
    elif quality_case == "incomplete":
        article = complete_article.model_copy(update={"analysis": " " * 40})
    elif quality_case == "wrong_sector":
        article = complete_article.model_copy(update={"primary_sector": "technology"})

    result = await MultiSourceFinanceWorkflowService(
        repository, _MockFinanceRunner(article=article), settings, authorizer
    ).run(ids["anchor"], sector_slug="finance-banking")
    assert result.status == "failed"
    async with session_factory() as session:
        run = await session.get(AIWorkflowRun, result.run_id)
        assert run.error_code == expected_code
        assert await session.scalar(
            select(AIDraftVersion.id).where(AIDraftVersion.run_id == result.run_id)
        ) is None


@pytest.mark.asyncio
async def test_finance_multisource_workflow_rejects_nonfinance_and_missing_cluster(multi_source_repository) -> None:
    repository, session_factory, settings, ids = multi_source_repository
    authorizer = SQLAlchemyMultiSourceEligibilityAuthorizer(repository, settings)
    service = MultiSourceFinanceWorkflowService(repository, _MockFinanceRunner(), settings, authorizer)
    with pytest.raises(MultiSourceSelectionError, match="restricted to Finance"):
        await service.run(ids["anchor"], sector_slug="sports")
    with pytest.raises(MultiSourceSelectionError, match="no active, confirmed membership"):
        await service.run(ids["merged"], sector_slug="finance-banking")
    async with session_factory() as session:
        assert await session.scalar(select(AIWorkflowRun.id)) is None


@pytest.mark.asyncio
async def test_finance_multisource_workflow_blocks_when_fewer_than_two_observations_remain_eligible(multi_source_repository) -> None:
    repository, session_factory, settings, ids = multi_source_repository
    async with session_factory() as session:
        member_source = await session.get(NewsSource, ids["member_source"])
        member_source.permission_status = "pending_review"
        third_source = await session.get(NewsSource, ids["third_source"])
        third_source.permission_status = "pending_review"
        await session.commit()
    service = MultiSourceFinanceWorkflowService(
        repository,
        _MockFinanceRunner(),
        settings,
        SQLAlchemyMultiSourceEligibilityAuthorizer(repository, settings),
    )
    with pytest.raises(MultiSourceSelectionError, match="does not contain two eligible"):
        await service.run(ids["anchor"], sector_slug="finance-banking")
    async with session_factory() as session:
        assert await session.scalar(select(AIWorkflowRun.id)) is None


@pytest.mark.asyncio
async def test_finance_multisource_workflow_fails_closed_on_denied_or_stale_authorization(multi_source_repository) -> None:
    repository, session_factory, settings, ids = multi_source_repository

    class DeniedAuthorizer(TrustedMultiSourceEligibilityAuthorizer):
        async def authorize(self, context):
            raise MultiSourceSelectionError("stale or changed selection manifest")

    service = MultiSourceFinanceWorkflowService(repository, _MockFinanceRunner(), settings, DeniedAuthorizer())
    with pytest.raises(MultiSourceSelectionError, match="stale or changed"):
        await service.run(ids["anchor"], sector_slug="finance-banking")
    async with session_factory() as session:
        assert await session.scalar(select(AIWorkflowRun.id)) is None


@pytest.mark.asyncio
async def test_finance_multisource_workflow_persists_provider_timeout_and_rejects_unknown_ids_or_urls(multi_source_repository) -> None:
    repository, session_factory, settings, ids = multi_source_repository
    authorizer = SQLAlchemyMultiSourceEligibilityAuthorizer(repository, settings)

    timeout_runner = _MockFinanceRunner(error=AIProviderError("workflow_timeout", "mock timeout"))
    timeout_result = await MultiSourceFinanceWorkflowService(repository, timeout_runner, settings, authorizer).run(
        ids["anchor"], sector_slug="finance-banking"
    )
    assert timeout_result.status == "failed"
    async with session_factory() as session:
        failed_run = await session.get(AIWorkflowRun, timeout_result.run_id)
        assert failed_run.status == "failed" and failed_run.error_code == "workflow_timeout"
        assert await session.scalar(select(AIDraftVersion.id).where(AIDraftVersion.run_id == timeout_result.run_id)) is None

    for index, (output_options, expected_code) in enumerate(
        (
            ({"unknown_reference": True}, "invalid_evidence_reference"),
            (None, "model_authored_url_rejected"),
            ({"independence_claim": True}, "unsupported_source_independence_claim"),
        ),
        start=1,
    ):
        async with session_factory() as session:
            anchor_row = await session.get(RSSItem, ids["anchor"])
            anchor_row.summary += f" Manifest revision {index} for an isolated failure case."
            await session.commit()
        current_context = await repository.load_multi_source_context(ids["anchor"], settings)
        article = _finance_multisource_article(
            current_context,
            include_url=output_options is None,
            **(output_options or {}),
        )
        result = await MultiSourceFinanceWorkflowService(
            repository, _MockFinanceRunner(article=article), settings, authorizer
        ).run(ids["anchor"], sector_slug="finance-banking")
        assert result.status == "failed"
        async with session_factory() as session:
            failed_run = await session.get(AIWorkflowRun, result.run_id)
            assert failed_run.error_code == expected_code
            assert await session.scalar(select(AIDraftVersion.id).where(AIDraftVersion.run_id == result.run_id)) is None
