from __future__ import annotations

from dataclasses import dataclass, replace
import hashlib
import json
from typing import Any, Protocol
from uuid import UUID, uuid4, uuid5

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from india_global_news_api.core.config import Settings
from india_global_news_api.db.models import (
    AIDraftClaim,
    AIDraftClaimEvidence,
    AIDraftVersion,
    AIEditorialFinding,
    AIWorkflowEvidence,
    AIWorkflowRun,
    AIWorkflowStep,
    NewsSource,
    NewsSourceSector,
    RSSItem,
    StoryCluster,
    StoryClusterDecision,
    StoryClusterMembership,
    StoryClusterProposal,
    utc_now,
)
from india_global_news_api.ai.contracts import (
    MultiSourceExcludedObservation,
    MultiSourceMembershipReference,
    MultiSourceRSSContext,
    RSSBriefContext,
    snapshot_multi_source_rss_context,
)
from india_global_news_api.ai.provider import (
    MultiSourceAuthorizationGrant,
    TrustedMultiSourceEligibilityAuthorizer,
)
from india_global_news_api.ai.publisher_identity import (
    DEFAULT_PUBLISHER_INDEPENDENCE_REGISTRY,
    PublisherIndependenceAssessment,
    PublisherIndependenceRegistry,
)
from india_global_news_api.rss.policy import authorize_rss_ai_use
from india_global_news_api.rss.source_directory import get_sector_rss_feed_assignments

_MULTISOURCE_RUN_NAMESPACE = UUID("8b59fb4f-7784-4aa9-b3f5-6a8fd12037f3")
_MULTISOURCE_WORKFLOW_NAME = "confirmed_cluster_multisource_article"


class RSSObservationNotFound(LookupError):
    pass


class MultiSourceSelectionError(RuntimeError):
    """A selected cluster cannot safely supply an eligible multi-source context."""


class WorkflowRepository(Protocol):
    async def load_context(self, rss_item_id: UUID) -> RSSBriefContext: ...
    async def find_completed_article_run(self, rss_item_id: UUID) -> UUID | None: ...
    async def start_run(self, context: RSSBriefContext, settings: Settings) -> UUID: ...
    async def start_step(self, run_id: UUID, name: str, input_reference: dict[str, Any], settings: Settings) -> None: ...
    async def complete_step(self, run_id: UUID, name: str, result: dict[str, Any]) -> None: ...
    async def skip_step(self, run_id: UUID, name: str, reason: str, settings: Settings) -> None: ...
    async def fail_step(self, run_id: UUID, name: str, code: str, detail: str) -> None: ...
    async def finish_run(self, run_id: UUID, **values: Any) -> None: ...


@dataclass(frozen=True)
class PersistedClaim:
    text: str
    attribution_kind: str
    evidence_status: str
    evidence_ids: tuple[UUID, ...]
    reviewer_note: str | None = None


@dataclass(frozen=True)
class PersistedFinding:
    code: str
    severity: str
    detail: str
    claim_index: int | None = None


class SQLAlchemyAIWorkflowRepository:
    """Each state transition commits independently so failed runs remain inspectable."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        publisher_registry: PublisherIndependenceRegistry | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._publisher_registry = (
            publisher_registry or DEFAULT_PUBLISHER_INDEPENDENCE_REGISTRY
        )

    @property
    def publisher_registry(self) -> PublisherIndependenceRegistry:
        return self._publisher_registry

    def assess_publisher_independence(
        self, observations
    ) -> PublisherIndependenceAssessment:
        return self._publisher_registry.assess(observations)

    async def load_context(self, rss_item_id: UUID) -> RSSBriefContext:
        async with self._session_factory() as session:
            row = await session.execute(
                select(RSSItem, NewsSource)
                .join(NewsSource, NewsSource.id == RSSItem.source_id)
                .where(RSSItem.id == rss_item_id)
            )

            pair = row.one_or_none()
            if pair is None:
                raise RSSObservationNotFound(f"RSS observation {rss_item_id} was not found")
            item, source = pair
            return self._build_rss_context(item, source)

    @staticmethod
    def _build_rss_context(item: RSSItem, source: NewsSource) -> RSSBriefContext:
        return RSSBriefContext.build(
                rss_item_id=item.id,
                source_id=source.id,
                source_name=source.name,
                source_type=source.source_type,
                feed_url=source.feed_url,
                terms_url=source.terms_url,
                permission_status=source.permission_status,
                environment_scope=source.environment_scope,
                enabled=source.enabled,
                source_tags=tuple(source.source_tags or ()),
                language=source.language,
                country=source.country,
                sector=source.sector,
                category=source.category,
                reliability_tier=source.reliability_tier,
                polling_interval_minutes=source.polling_interval_minutes,
                maximum_article_age_days=source.maximum_article_age_days,
                mapping_reference=source.mapping_reference,
                health_status=source.health_status,
                headline=item.headline,
                summary=item.summary,
                item_url=item.item_url,
                guid=item.guid,
                duplicate_of_id=item.duplicate_of_id,
                age_policy_status=item.age_policy_status,
                processing_eligible=item.processing_eligible,
                published_at=item.published_at,
                fetched_at=item.fetched_at,
            )

    async def load_multi_source_context(
        self,
        anchor_rss_item_id: UUID,
        settings: Settings,
        *,
        sector_slug: str = "finance-banking",
    ) -> MultiSourceRSSContext:
        """Load eligible retained RSS evidence from confirmed active cluster membership only."""
        assignments = get_sector_rss_feed_assignments(sector_slug)
        if not assignments:
            raise MultiSourceSelectionError(
                f"No selected workbook RSS assignments are enabled for sector {sector_slug!r}."
            )
        assigned_feed_urls = {assignment.feed_url for assignment in assignments}
        async with self._session_factory() as session:
            anchor_query = (
                select(StoryClusterMembership, StoryCluster, StoryClusterDecision, StoryClusterProposal)
                .join(StoryCluster, StoryCluster.id == StoryClusterMembership.cluster_id)
                .join(StoryClusterDecision, StoryClusterDecision.id == StoryClusterMembership.created_by_decision_id)
                .outerjoin(StoryClusterProposal, StoryClusterProposal.id == StoryClusterDecision.proposal_id)
                .where(
                    StoryClusterMembership.rss_item_id == anchor_rss_item_id,
                    StoryClusterMembership.status == "active",
                    StoryCluster.status == "active",
                    StoryCluster.merged_into_id.is_(None),
                )
            )
            anchor_rows = (await session.execute(anchor_query)).all()
            anchor_row = None
            for row in anchor_rows:
                if await _membership_row_is_confirmed(session, row):
                    anchor_row = row
                    break
            if anchor_row is None:
                raise MultiSourceSelectionError(
                    "The selected RSS observation has no active, confirmed membership in an active cluster."
                )
            anchor_membership, cluster, _, _ = anchor_row

            member_query = (
                select(StoryClusterMembership, StoryClusterDecision, StoryClusterProposal)
                .join(StoryClusterDecision, StoryClusterDecision.id == StoryClusterMembership.created_by_decision_id)
                .outerjoin(StoryClusterProposal, StoryClusterProposal.id == StoryClusterDecision.proposal_id)
                .where(
                    StoryClusterMembership.cluster_id == cluster.id,
                    StoryClusterMembership.status == "active",
                )
                .order_by(StoryClusterMembership.rss_item_id, StoryClusterMembership.id)
            )
            raw_members = (await session.execute(member_query)).all()
            deduplicated: dict[UUID, tuple] = {}
            for membership, decision, proposal in raw_members:
                if membership.rss_item_id not in deduplicated and await _membership_row_is_confirmed(
                    session, (membership, cluster, decision, proposal)
                ):
                    deduplicated[membership.rss_item_id] = (membership, decision, proposal)
            if anchor_rss_item_id not in deduplicated:
                raise MultiSourceSelectionError("The anchor membership is not explicitly confirmed.")

            included: list[RSSBriefContext] = []
            included_memberships: list[MultiSourceMembershipReference] = []
            excluded: list[MultiSourceExcludedObservation] = []
            candidates = list(deduplicated.items())
            candidates.sort(key=lambda pair: (pair[0] != anchor_rss_item_id, str(pair[0])))
            for item_id, (membership, decision, _) in candidates:
                item_source = await session.execute(
                    select(RSSItem, NewsSource)
                    .join(NewsSource, NewsSource.id == RSSItem.source_id)
                    .where(RSSItem.id == item_id)
                )
                pair = item_source.one_or_none()
                if pair is None:
                    if item_id == anchor_rss_item_id:
                        raise MultiSourceSelectionError("The selected anchor observation or source is missing.")
                    continue
                item, source = pair
                observation = self._build_rss_context(item, source)
                authorization = authorize_rss_ai_use(observation, settings.app_env)
                reasons = list(authorization.reasons)
                if source.feed_url not in assigned_feed_urls:
                    reasons.append("rss_feed_not_assigned_to_sector")
                mapping_status = await session.scalar(
                    select(NewsSourceSector.mapping_status).where(
                        NewsSourceSector.source_id == source.id,
                        NewsSourceSector.sector_slug == sector_slug,
                    )
                )
                if mapping_status != "reviewed":
                    reasons.append("source_sector_mapping_not_reviewed")
                if not isinstance(item.item_url, str) or not item.item_url.strip():
                    reasons.append("rss_item_url_missing")
                if not isinstance(item.headline, str) or not item.headline.strip():
                    reasons.append("required_headline_missing")
                if not isinstance(item.summary, str) or not item.summary.strip():
                    reasons.append("required_summary_missing")
                if reasons:
                    if item_id == anchor_rss_item_id:
                        raise MultiSourceSelectionError(
                            "The selected anchor is ineligible or incomplete: " + ", ".join(sorted(set(reasons)))
                        )
                    excluded.append(
                        MultiSourceExcludedObservation(source.id, item.id, tuple(reasons))
                    )
                    continue
                included.append(observation)
                included_memberships.append(
                    MultiSourceMembershipReference(
                        membership_id=membership.id,
                        rss_item_id=item.id,
                        accepted_decision_id=decision.id,
                        joined_at=membership.joined_at,
                    )
                )

            if len(included) < 2:
                exclusion_reasons = sorted(
                    {
                        reason
                        for observation in excluded
                        for reason in observation.reasons
                    }
                )
                reason_detail = (
                    " Excluded observation reasons: " + ", ".join(exclusion_reasons)
                    if exclusion_reasons
                    else ""
                )
                raise MultiSourceSelectionError(
                    "The selected cluster does not contain two eligible retained RSS observations."
                    + reason_detail
                )
            independence = self._publisher_registry.assess(included)
            if not independence.passed:
                reasons = list(independence.reasons)
                reasons.extend(
                    f"excluded_observation:{reason}"
                    for reason in sorted(
                        {
                            reason
                            for observation in excluded
                            for reason in observation.reasons
                        }
                    )
                )
                raise MultiSourceSelectionError(
                    "The selected cluster does not contain at least three verified "
                    "independent publisher organizations. Reasons: "
                    + ", ".join(reasons)
                )
            stable_inputs = {
                "cluster_id": str(cluster.id),
                "anchor_rss_item_id": str(anchor_rss_item_id),
                "observations": [
                    {
                        "source_id": str(item.source_id),
                        "rss_item_id": str(item.rss_item_id),
                        "snapshot": {
                            key: value for key, value in item.source_snapshot().items() if key != "evidence"
                        },
                        "evidence": [
                            {"field_name": evidence.field_name, "value_sha256": evidence.value_sha256}
                            for evidence in item.evidence
                        ],
                    }
                    for item in included
                ],
                "memberships": [
                    {
                        "membership_id": str(item.membership_id),
                        "rss_item_id": str(item.rss_item_id),
                        "accepted_decision_id": str(item.accepted_decision_id),
                        "joined_at": item.joined_at.isoformat(),
                    }
                    for item in included_memberships
                ],
                "excluded": [
                    {"source_id": str(item.source_id), "rss_item_id": str(item.rss_item_id), "reasons": list(item.reasons)}
                    for item in sorted(excluded, key=lambda ref: str(ref.rss_item_id))
                ],
            }
            run_id = uuid5(
                _MULTISOURCE_RUN_NAMESPACE,
                hashlib.sha256(json.dumps(stable_inputs, sort_keys=True, separators=(",", ":")).encode()).hexdigest(),
            )
            deterministic_observations = []
            for observation in included:
                evidence = tuple(
                    replace(
                        item,
                        id=uuid5(run_id, f"{item.rss_item_id}:{item.field_name}:{item.value_sha256}"),
                    )
                    for item in observation.evidence
                )
                deterministic_observations.append(replace(observation, evidence=evidence))
            return MultiSourceRSSContext(
                context_id=run_id,
                observations=tuple(deterministic_observations),
                story_cluster_id=cluster.id,
                anchor_rss_item_id=anchor_rss_item_id,
                membership_references=tuple(included_memberships),
                excluded_observations=tuple(excluded),
            )

    async def start_multi_source_run(
        self,
        context: MultiSourceRSSContext,
        settings: Settings,
        *,
        requested_sector_slug: str | None = None,
        refuse_existing: bool = False,
    ) -> UUID:
        snapshot = snapshot_multi_source_rss_context(context)
        selected_sector_slug = requested_sector_slug or "finance-banking"
        await self.authorize_multi_source_context(
            snapshot, settings, sector_slug=selected_sector_slug
        )
        if (
            snapshot.anchor_rss_item_id is None
            or snapshot.story_cluster_id is None
            or not snapshot.membership_references
        ):
            raise MultiSourceSelectionError("A repository-authorized cluster context is required to persist a run.")
        independence = self._publisher_registry.assess(snapshot.observations)
        if not independence.passed:
            raise MultiSourceSelectionError(
                "Publisher independence gate failed: "
                + ", ".join(independence.reasons)
            )
        manifest = snapshot.selection_manifest()
        manifest_digest = snapshot.selection_manifest_sha256()
        source_snapshot = {
            "kind": "confirmed_cluster_multi_source_rss",
            "sector_slug": selected_sector_slug,
            "selection_manifest": manifest,
            "selection_manifest_sha256": manifest_digest,
            "publisher_independence": independence.snapshot(),
        }
        try:
            async with self._session_factory() as session:
                existing = await session.get(AIWorkflowRun, snapshot.context_id)
                if existing is not None:
                    if existing.workflow_name != _MULTISOURCE_WORKFLOW_NAME or existing.source_snapshot != source_snapshot:
                        raise MultiSourceSelectionError("An existing run ID has a different workflow or selection manifest.")
                    if refuse_existing:
                        raise MultiSourceSelectionError(
                            "A multi-source run already exists for this exact selection; duplicate generation is refused."
                        )
                    return existing.id
                # Serialize starts for one confirmed story cluster. A changed evidence
                # manifest must not create a second article for the same story.
                locked_cluster_id = await session.scalar(
                    select(StoryCluster.id)
                    .where(
                        StoryCluster.id == snapshot.story_cluster_id,
                        StoryCluster.status == "active",
                        StoryCluster.merged_into_id.is_(None),
                    )
                    .with_for_update()
                )
                if locked_cluster_id is None:
                    raise MultiSourceSelectionError(
                        "The selected story cluster is no longer active."
                    )
                existing_cluster_runs = list(
                    (
                        await session.scalars(
                            select(AIWorkflowRun).where(
                                AIWorkflowRun.workflow_name == _MULTISOURCE_WORKFLOW_NAME,
                                AIWorkflowRun.requested_sector_slug == selected_sector_slug,
                                AIWorkflowRun.status.in_(
                                    ("started", "ready_for_review", "needs_review")
                                ),
                            )
                        )
                    ).all()
                )
                if any(_run_belongs_to_cluster(run, snapshot.story_cluster_id) for run in existing_cluster_runs):
                    raise MultiSourceSelectionError(
                        "A draft or active run already exists for this confirmed story cluster; edit or resolve it before generating another."
                    )
                anchor = next(item for item in snapshot.observations if item.rss_item_id == snapshot.anchor_rss_item_id)
                session.add(
                    AIWorkflowRun(
                        id=snapshot.context_id,
                        source_id=anchor.source_id,
                        rss_item_id=anchor.rss_item_id,
                        workflow_name=_MULTISOURCE_WORKFLOW_NAME,
                        workflow_version="1.0.0",
                        requested_sector_slug=selected_sector_slug,
                        status="started",
                        provider=settings.ai_provider,
                        model=settings.ai_model,
                        provider_endpoint=settings.ai_ollama_base_url,
                        source_snapshot=source_snapshot,
                        started_at=utc_now(),
                    )
                )
                await session.flush()
                session.add_all(
                    [
                        AIWorkflowEvidence(
                            id=evidence.id,
                            run_id=snapshot.context_id,
                            source_id=observation.source_id,
                            rss_item_id=observation.rss_item_id,
                            field_name=evidence.field_name,
                            value_sha256=evidence.value_sha256,
                            publisher=evidence.publisher,
                            source_url=evidence.source_url,
                            source_published_at=evidence.source_published_at,
                            retrieval_method="retained_rss_observation",
                        )
                        for observation in snapshot.observations
                        for evidence in observation.evidence
                    ]
                )
                await session.commit()
        except IntegrityError as error:
            async with self._session_factory() as session:
                existing = await session.get(AIWorkflowRun, snapshot.context_id)
                if (
                    existing is not None
                    and existing.workflow_name == _MULTISOURCE_WORKFLOW_NAME
                    and existing.source_snapshot == source_snapshot
                ):
                    if refuse_existing:
                        raise MultiSourceSelectionError(
                            "A concurrent multi-source run already exists for this exact selection; duplicate generation is refused."
                        ) from error
                    return existing.id
            raise MultiSourceSelectionError("A concurrent multi-source run insert conflicted with a different record.") from error
        return snapshot.context_id

    async def fail_multi_source_run(self, run_id: UUID, code: str, detail: str) -> None:
        """Record a terminal provider/workflow failure without creating a draft."""
        async with self._session_factory() as session:
            run = await session.get(AIWorkflowRun, run_id)
            if run is None or run.workflow_name != _MULTISOURCE_WORKFLOW_NAME:
                raise MultiSourceSelectionError("The multi-source workflow run does not exist.")
            if await session.scalar(select(AIDraftVersion.id).where(AIDraftVersion.run_id == run_id)):
                raise MultiSourceSelectionError("A failed multi-source run cannot retain a generated draft.")
            if run.status != "started":
                raise MultiSourceSelectionError("Only a started multi-source run can transition to failed.")
            run.status = "failed"
            run.error_code = str(code)[:100]
            run.error_detail = str(detail)[:2_000]
            run.completed_at = utc_now()
            await session.commit()

    async def authorize_multi_source_context(
        self,
        context: MultiSourceRSSContext,
        settings: Settings,
        *,
        sector_slug: str = "finance-banking",
    ) -> MultiSourceAuthorizationGrant:
        """Re-load policy and membership state and authorize this exact current manifest."""
        snapshot = snapshot_multi_source_rss_context(context)
        if snapshot.anchor_rss_item_id is None or snapshot.story_cluster_id is None:
            raise MultiSourceSelectionError("Cluster and anchor provenance are required for authorization.")
        current = await self.load_multi_source_context(
            snapshot.anchor_rss_item_id, settings, sector_slug=sector_slug
        )
        if current.selection_manifest() != snapshot.selection_manifest():
            raise MultiSourceSelectionError("The multi-source selection manifest is stale or changed.")
        keys = tuple((item.source_id, item.rss_item_id) for item in snapshot.observations)
        return MultiSourceAuthorizationGrant(
            authorized_observation_keys=keys,
            manifest_sha256=snapshot.selection_manifest_sha256(),
        )

    async def finish_multi_source_run(
        self,
        run_id: UUID,
        *,
        title: str | None,
        markdown: str | None,
        claims: list[PersistedClaim],
        findings: list[PersistedFinding],
    ) -> None:
        """Persist a multi-source draft only with evidence IDs owned by this run."""
        async with self._session_factory() as session:
            run = await session.get(AIWorkflowRun, run_id)
            if run is None or run.workflow_name != _MULTISOURCE_WORKFLOW_NAME:
                raise MultiSourceSelectionError("The multi-source workflow run does not exist.")
            existing_draft = await session.scalar(
                select(AIDraftVersion).where(AIDraftVersion.run_id == run_id)
            )
            if existing_draft is not None:
                raise MultiSourceSelectionError(
                    "This multi-source run already has a persisted draft; duplicate completion is refused."
                )
            valid_ids = set(
                (
                    await session.scalars(
                        select(AIWorkflowEvidence.id).where(AIWorkflowEvidence.run_id == run_id)
                    )
                ).all()
            )
            for claim in claims:
                if not claim.evidence_ids or len(set(claim.evidence_ids)) != len(claim.evidence_ids):
                    raise MultiSourceSelectionError("Every multi-source claim must have unique evidence references.")
                if not set(claim.evidence_ids) <= valid_ids:
                    raise MultiSourceSelectionError("A claim references evidence outside this workflow run.")
        await self.finish_run(
            run_id,
            status="needs_review",
            draft_status="needs_review",
            title=title,
            markdown=markdown,
            claims=claims,
            findings=findings,
        )

    async def find_completed_article_run(self, rss_item_id: UUID) -> UUID | None:
        """Return an existing reviewable article run so explicit retries do not duplicate it."""

        async with self._session_factory() as session:
            return await session.scalar(
                select(AIWorkflowRun.id)
                .join(AIDraftVersion, AIDraftVersion.run_id == AIWorkflowRun.id)
                .where(
                    AIWorkflowRun.rss_item_id == rss_item_id,
                    AIWorkflowRun.status.in_(("ready_for_review", "needs_review")),
                    AIDraftVersion.markdown.is_not(None),
                )
                .order_by(AIWorkflowRun.started_at.desc())
                .limit(1)
            )

    async def start_run(
        self,
        context: RSSBriefContext,
        settings: Settings,
        *,
        workflow_name: str = "rss_source_grounded_article",
        workflow_version: str = "3.0.0",
    ) -> UUID:
        run_id = uuid4()
        async with self._session_factory() as session:
            session.add(
                AIWorkflowRun(
                    id=run_id,
                    source_id=context.source_id,
                    rss_item_id=context.rss_item_id,
                    workflow_name=workflow_name,
                    workflow_version=workflow_version,
                    status="started",
                    provider=settings.ai_provider,
                    model=settings.ai_model,
                    provider_endpoint=settings.ai_ollama_base_url,
                    source_snapshot=context.source_snapshot(),
                    started_at=utc_now(),
                )
            )
            await session.flush()
            session.add_all(
                [
                    AIWorkflowEvidence(
                        id=evidence.id,
                        run_id=run_id,
                        source_id=context.source_id,
                        rss_item_id=context.rss_item_id,
                        field_name=evidence.field_name,
                        value_sha256=evidence.value_sha256,
                    )
                    for evidence in context.evidence
                ]
            )
            await session.commit()
        return run_id

    async def start_step(
        self,
        run_id: UUID,
        name: str,
        input_reference: dict[str, Any],
        settings: Settings,
    ) -> None:
        async with self._session_factory() as session:
            session.add(
                AIWorkflowStep(
                    id=uuid4(),
                    run_id=run_id,
                    step_name=name,
                    status="started",
                    provider=settings.ai_provider,
                    model=settings.ai_model,
                    input_reference=input_reference,
                    started_at=utc_now(),
                )
            )
            await session.commit()

    async def complete_step(self, run_id: UUID, name: str, result: dict[str, Any]) -> None:
        await self._finish_step(run_id, name, status="succeeded", result=result)

    async def skip_step(self, run_id: UUID, name: str, reason: str, settings: Settings) -> None:
        async with self._session_factory() as session:
            session.add(
                AIWorkflowStep(
                    id=uuid4(),
                    run_id=run_id,
                    step_name=name,
                    status="skipped",
                    provider=settings.ai_provider,
                    model=settings.ai_model,
                    input_reference={"reason": reason},
                    result={"reason": reason},
                    started_at=utc_now(),
                    completed_at=utc_now(),
                )
            )
            await session.commit()

    async def fail_step(self, run_id: UUID, name: str, code: str, detail: str) -> None:
        await self._finish_step(
            run_id,
            name,
            status="failed",
            error_code=code,
            error_detail=detail,
        )

    async def _finish_step(
        self,
        run_id: UUID,
        name: str,
        *,
        status: str,
        result: dict[str, Any] | None = None,
        error_code: str | None = None,
        error_detail: str | None = None,
    ) -> None:
        async with self._session_factory() as session:
            step = await session.scalar(
                select(AIWorkflowStep).where(
                    AIWorkflowStep.run_id == run_id,
                    AIWorkflowStep.step_name == name,
                )
            )
            if step is None:
                raise RuntimeError(f"AI step {name!r} has no persisted start record")
            step.status = status
            step.result = result
            step.error_code = error_code
            step.error_detail = error_detail
            step.completed_at = utc_now()
            await session.commit()

    async def finish_run(
        self,
        run_id: UUID,
        *,
        status: str,
        draft_status: str,
        title: str | None,
        markdown: str | None,
        claims: list[PersistedClaim],
        findings: list[PersistedFinding],
        error_code: str | None = None,
        error_detail: str | None = None,
    ) -> None:
        async with self._session_factory() as session:
            run = await session.get(AIWorkflowRun, run_id)
            if run is None:
                raise RuntimeError(f"AI workflow run {run_id} disappeared")
            if run.workflow_name == _MULTISOURCE_WORKFLOW_NAME:
                if status != "needs_review" or draft_status != "needs_review":
                    raise MultiSourceSelectionError(
                        "Multi-source generated drafts must remain on human review hold."
                    )
                valid_evidence_ids = set(
                    (
                        await session.scalars(
                            select(AIWorkflowEvidence.id).where(AIWorkflowEvidence.run_id == run_id)
                        )
                    ).all()
                )
                for claim in claims:
                    if (
                        not claim.evidence_ids
                        or len(set(claim.evidence_ids)) != len(claim.evidence_ids)
                        or not set(claim.evidence_ids) <= valid_evidence_ids
                    ):
                        raise MultiSourceSelectionError(
                            "Every multi-source claim must reference unique evidence records from this run."
                        )
                if await session.scalar(select(AIDraftVersion.id).where(AIDraftVersion.run_id == run_id)):
                    raise MultiSourceSelectionError(
                        "This multi-source run already has a persisted draft; duplicate completion is refused."
                    )
            draft_id = uuid4()
            draft = AIDraftVersion(
                id=draft_id,
                run_id=run_id,
                version=1,
                status=draft_status,
                title=title,
                markdown=markdown,
                content_sha256=(
                    __import__("hashlib").sha256(markdown.encode("utf-8")).hexdigest()
                    if markdown is not None
                    else None
                ),
                created_at=utc_now(),
            )
            session.add(draft)
            await session.flush()
            claim_ids: dict[int, UUID] = {}
            claim_evidence_rows: list[AIDraftClaimEvidence] = []
            for index, claim in enumerate(claims):
                claim_id = uuid4()
                claim_ids[index] = claim_id
                session.add(
                    AIDraftClaim(
                        id=claim_id,
                        draft_version_id=draft_id,
                        ordinal=index,
                        claim_text=claim.text,
                        attribution_kind=claim.attribution_kind,
                        evidence_status=claim.evidence_status,
                        reviewer_note=claim.reviewer_note,
                    )
                )
                claim_evidence_rows.extend(
                    AIDraftClaimEvidence(
                        id=uuid4(), claim_id=claim_id, evidence_id=evidence_id
                    )
                    for evidence_id in claim.evidence_ids
                )
            await session.flush()
            session.add_all(claim_evidence_rows)
            session.add_all(
                [
                    AIEditorialFinding(
                        id=uuid4(),
                        draft_version_id=draft_id,
                        claim_id=(claim_ids.get(finding.claim_index) if finding.claim_index is not None else None),
                        code=finding.code,
                        severity=finding.severity,
                        detail=finding.detail,
                        created_at=utc_now(),
                    )
                    for finding in findings
                ]
            )
            run.status = status
            run.error_code = error_code
            run.error_detail = error_detail
            run.completed_at = utc_now()
            await session.commit()


def _membership_tuple_is_confirmed(
    membership: StoryClusterMembership,
    decision: StoryClusterDecision,
    proposal: StoryClusterProposal | None,
    cluster_id: UUID,
) -> bool:
    if membership.status != "active" or membership.cluster_id != cluster_id:
        return False
    if decision.operation == "membership_accepted":
        return bool(
            proposal is not None
            and proposal.status == "accepted"
            and proposal.rss_item_id == membership.rss_item_id
            and proposal.proposed_cluster_id == cluster_id
            and decision.rss_item_id == membership.rss_item_id
            and decision.target_cluster_id == cluster_id
            and decision.proposal_id == proposal.id
        )
    if decision.operation == "membership_split":
        return (
            decision.rss_item_id == membership.rss_item_id
            and decision.target_cluster_id == cluster_id
        )
    if decision.operation == "clusters_merged":
        return decision.target_cluster_id == cluster_id
    return False


def _run_belongs_to_cluster(run: AIWorkflowRun, cluster_id: UUID) -> bool:
    snapshot = run.source_snapshot
    manifest = snapshot.get("selection_manifest") if isinstance(snapshot, dict) else None
    return (
        isinstance(manifest, dict)
        and manifest.get("story_cluster_id") == str(cluster_id)
    )


async def _membership_row_is_confirmed(session: AsyncSession, row: tuple) -> bool:
    membership, cluster, decision, proposal = row
    if (
        cluster.status != "active"
        or cluster.merged_into_id is not None
        or not _membership_tuple_is_confirmed(membership, decision, proposal, cluster.id)
    ):
        return False
    if decision.operation == "membership_split":
        prior_status = "split"
    elif decision.operation == "clusters_merged":
        prior_status = "merged"
    else:
        return True
    prior_membership_id = await session.scalar(
        select(StoryClusterMembership.id).where(
            StoryClusterMembership.rss_item_id == membership.rss_item_id,
            StoryClusterMembership.cluster_id == decision.source_cluster_id,
            StoryClusterMembership.status == prior_status,
            StoryClusterMembership.ended_by_decision_id == decision.id,
        )
    )
    return prior_membership_id is not None


class SQLAlchemyMultiSourceEligibilityAuthorizer(TrustedMultiSourceEligibilityAuthorizer):
    """Trusted app-composition adapter that revalidates a repository selection on each call."""

    def __init__(
        self,
        repository: SQLAlchemyAIWorkflowRepository,
        settings: Settings,
        *,
        sector_slug: str = "finance-banking",
    ) -> None:
        self._repository = repository
        self._settings = settings
        self._sector_slug = sector_slug

    async def authorize(self, context: MultiSourceRSSContext) -> MultiSourceAuthorizationGrant:
        if type(context) is not MultiSourceRSSContext:
            raise MultiSourceSelectionError("Only an immutable multi-source RSS context can be authorized.")
        return await self._repository.authorize_multi_source_context(
            context, self._settings, sector_slug=self._sector_slug
        )
