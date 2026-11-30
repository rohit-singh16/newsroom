from __future__ import annotations

import hashlib
import json
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import AsyncIterator, Protocol
from uuid import UUID, uuid4

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from india_global_news_api.db.models import (
    EventRelationAssessment,
    RSSItem,
    StoryCluster,
    StoryClusterDecision,
    StoryClusterDecisionEvidence,
    StoryClusterMembership,
    StoryClusterProposal,
    StoryClusterProposalEvidence,
)
from india_global_news_api.stories.clustering import ALLOWED_EVIDENCE_FIELDS, EvidenceReference


class ClusterDecisionError(ValueError):
    """A cluster command failed validation or a state/concurrency check."""


class ClusterDecisionConflict(ClusterDecisionError):
    """The requested decision conflicts with a completed or concurrent change."""


class StoryClusterStore(Protocol):
    def transaction(self): ...
    async def get_rss_item(self, rss_item_id: UUID) -> RSSItem | None: ...
    async def get_assessment(self, assessment_id: UUID) -> EventRelationAssessment | None: ...
    async def get_cluster(self, cluster_id: UUID, *, for_update: bool = False) -> StoryCluster | None: ...
    async def get_proposal(self, proposal_id: UUID, *, for_update: bool = False) -> StoryClusterProposal | None: ...
    async def get_active_membership(self, rss_item_id: UUID, *, for_update: bool = False) -> StoryClusterMembership | None: ...
    async def list_active_memberships(self, cluster_id: UUID, *, for_update: bool = False) -> list[StoryClusterMembership]: ...
    async def find_proposal_by_key(self, key: str) -> StoryClusterProposal | None: ...
    async def find_decision_by_key(self, key: str) -> StoryClusterDecision | None: ...
    async def list_proposal_evidence(self, proposal_id: UUID) -> list[EvidenceReference]: ...
    async def add(self, row: object) -> None: ...
    async def flush(self) -> None: ...


class SQLAlchemyStoryClusterStore:
    """Async PostgreSQL repository; the caller retains ownership of an outer transaction."""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[None]:
        # Make a single service command atomic while composing safely with a caller transaction.
        context = self.session.begin_nested() if self.session.in_transaction() else self.session.begin()
        async with context:
            yield

    async def get_rss_item(self, rss_item_id: UUID) -> RSSItem | None:
        return await self.session.get(RSSItem, rss_item_id)

    async def get_assessment(self, assessment_id: UUID) -> EventRelationAssessment | None:
        return await self.session.get(EventRelationAssessment, assessment_id)

    async def get_cluster(self, cluster_id: UUID, *, for_update: bool = False) -> StoryCluster | None:
        statement = select(StoryCluster).where(StoryCluster.id == cluster_id)
        if for_update:
            statement = statement.with_for_update()
        return await self.session.scalar(statement)

    async def get_proposal(self, proposal_id: UUID, *, for_update: bool = False) -> StoryClusterProposal | None:
        statement = select(StoryClusterProposal).where(StoryClusterProposal.id == proposal_id)
        if for_update:
            statement = statement.with_for_update()
        return await self.session.scalar(statement)

    async def get_active_membership(
        self, rss_item_id: UUID, *, for_update: bool = False
    ) -> StoryClusterMembership | None:
        statement = select(StoryClusterMembership).where(
            StoryClusterMembership.rss_item_id == rss_item_id,
            StoryClusterMembership.status == "active",
        )
        if for_update:
            statement = statement.with_for_update()
        return await self.session.scalar(statement)

    async def list_active_memberships(
        self, cluster_id: UUID, *, for_update: bool = False
    ) -> list[StoryClusterMembership]:
        statement = (
            select(StoryClusterMembership)
            .where(
                StoryClusterMembership.cluster_id == cluster_id,
                StoryClusterMembership.status == "active",
            )
            .order_by(StoryClusterMembership.id)
        )
        if for_update:
            statement = statement.with_for_update()
        return list(await self.session.scalars(statement))

    async def find_proposal_by_key(self, key: str) -> StoryClusterProposal | None:
        return await self.session.scalar(
            select(StoryClusterProposal).where(StoryClusterProposal.idempotency_key == key)
        )

    async def find_decision_by_key(self, key: str) -> StoryClusterDecision | None:
        return await self.session.scalar(
            select(StoryClusterDecision).where(StoryClusterDecision.idempotency_key == key)
        )

    async def list_proposal_evidence(self, proposal_id: UUID) -> list[EvidenceReference]:
        rows = await self.session.scalars(
            select(StoryClusterProposalEvidence).where(
                StoryClusterProposalEvidence.proposal_id == proposal_id
            )
        )
        return [EvidenceReference(row.rss_item_id, row.field_name) for row in rows]

    async def add(self, row: object) -> None:
        self.session.add(row)

    async def flush(self) -> None:
        await self.session.flush()


@dataclass(frozen=True, slots=True)
class ClusterCommandResult:
    operation: str
    proposal_id: UUID | None
    decision_id: UUID
    cluster_id: UUID | None = None


def _now(value: datetime | None = None) -> datetime:
    value = value or datetime.now(timezone.utc)
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _required(value: str, label: str, maximum: int = 2_000) -> str:
    clean = value.strip()
    if not clean:
        raise ClusterDecisionError(f"{label} must be non-empty.")
    if len(clean) > maximum:
        raise ClusterDecisionError(f"{label} exceeds {maximum} characters.")
    return clean


def _fingerprint(payload: dict[str, object]) -> str:
    serialized = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()


def _refs_fingerprint(refs: tuple[EvidenceReference, ...]) -> list[tuple[str, str]]:
    return sorted({(str(ref.rss_item_id), ref.field_name) for ref in refs})


class StoryClusterService:
    """Transactional, review-gated cluster membership domain operations.

    ``actor_reference`` is retained for audit correlation only. This service does not
    authenticate that reference; callers must add verified authentication and
    authorization before exposing any mutation endpoint.
    """

    def __init__(self, store: StoryClusterStore) -> None:
        self.store = store

    async def _validate_evidence(
        self,
        refs: tuple[EvidenceReference, ...],
        allowed_item_ids: set[UUID],
        required_item_ids: set[UUID],
        required_any_item_groups: tuple[set[UUID], ...] = (),
    ) -> tuple[EvidenceReference, ...]:
        clean: dict[tuple[UUID, str], EvidenceReference] = {}
        for ref in refs:
            if ref.rss_item_id not in allowed_item_ids:
                raise ClusterDecisionError("Evidence must reference an RSS observation involved in this operation.")
            if ref.field_name not in ALLOWED_EVIDENCE_FIELDS:
                raise ClusterDecisionError(f"Unsupported RSS evidence field: {ref.field_name!r}.")
            item = await self.store.get_rss_item(ref.rss_item_id)
            if item is None:
                raise ClusterDecisionError("Evidence references a missing RSS observation.")
            value = getattr(item, ref.field_name, None)
            if value is None or (isinstance(value, str) and not value.strip()):
                raise ClusterDecisionError("Evidence references an empty RSS field.")
            clean[(ref.rss_item_id, ref.field_name)] = ref
        present = {item_id for item_id, _ in clean}
        if not required_item_ids.issubset(present):
            raise ClusterDecisionError("Supporting evidence must cover each required RSS observation.")
        if any(not (group & present) for group in required_any_item_groups):
            raise ClusterDecisionError("Supporting evidence must cover each affected cluster or membership.")
        if not clean:
            raise ClusterDecisionError("At least one source evidence reference is required.")
        return tuple(clean.values())

    async def _record_decision(
        self,
        *,
        operation: str,
        reason: str,
        actor_reference: str,
        idempotency_key: str,
        request_fingerprint: str,
        refs: tuple[EvidenceReference, ...],
        proposal_id: UUID | None = None,
        rss_item_id: UUID | None = None,
        source_cluster_id: UUID | None = None,
        target_cluster_id: UUID | None = None,
        now: datetime,
    ) -> StoryClusterDecision:
        decision = StoryClusterDecision(
            id=uuid4(),
            proposal_id=proposal_id,
            operation=operation,
            reason=reason,
            actor_reference=actor_reference,
            idempotency_key=idempotency_key,
            request_fingerprint=request_fingerprint,
            rss_item_id=rss_item_id,
            source_cluster_id=source_cluster_id,
            target_cluster_id=target_cluster_id,
            created_at=now,
        )
        await self.store.add(decision)
        for ref in refs:
            await self.store.add(
                StoryClusterDecisionEvidence(
                    id=uuid4(),
                    decision_id=decision.id,
                    rss_item_id=ref.rss_item_id,
                    field_name=ref.field_name,
                )
            )
        return decision

    async def propose_membership(
        self,
        rss_item_id: UUID,
        *,
        actor_reference: str,
        reason: str,
        idempotency_key: str,
        evidence: tuple[EvidenceReference, ...],
        target_cluster_id: UUID | None = None,
        event_assessment_id: UUID | None = None,
        now: datetime | None = None,
    ) -> StoryClusterProposal:
        actor = _required(actor_reference, "actor_reference", 250)
        explanation = _required(reason, "reason")
        key = _required(idempotency_key, "idempotency_key", 200)
        at = _now(now)
        fingerprint = _fingerprint({
            "operation": "membership_proposed", "rss_item_id": rss_item_id,
            "target_cluster_id": target_cluster_id, "event_assessment_id": event_assessment_id,
            "actor": actor, "reason": explanation, "evidence": _refs_fingerprint(evidence),
        })
        try:
            async with self.store.transaction():
                existing = await self.store.find_proposal_by_key(key)
                if existing is not None:
                    if existing.request_fingerprint != fingerprint:
                        raise ClusterDecisionConflict("Idempotency key was already used for a different proposal.")
                    return existing

                item = await self.store.get_rss_item(rss_item_id)
                if item is None:
                    raise ClusterDecisionError("Cannot propose a missing RSS observation.")
                if await self.store.get_active_membership(rss_item_id):
                    raise ClusterDecisionConflict("RSS observation already has confirmed cluster membership.")

                members: list[StoryClusterMembership] = []
                target: StoryCluster | None = None
                if target_cluster_id is not None:
                    target = await self.store.get_cluster(target_cluster_id)
                    if target is None or target.status != "active":
                        raise ClusterDecisionError("Target cluster does not exist or is not active.")
                    members = await self.store.list_active_memberships(target_cluster_id)
                    if not members:
                        raise ClusterDecisionError("A membership proposal must target a confirmed non-empty cluster.")
                required_ids = {rss_item_id}
                allowed_ids = {rss_item_id}
                required_groups: tuple[set[UUID], ...] = ()
                if members:
                    member_ids = {member.rss_item_id for member in members}
                    allowed_ids.update(member_ids)
                    required_groups = (member_ids,)
                refs = await self._validate_evidence(evidence, allowed_ids, required_ids, required_groups)

                if event_assessment_id is not None:
                    assessment = await self.store.get_assessment(event_assessment_id)
                    if assessment is None or assessment.review_status != "needs_review":
                        raise ClusterDecisionError("Linked event assessment must exist and remain review-required.")
                    assessment_items = {assessment.left_rss_item_id, assessment.right_rss_item_id}
                    if rss_item_id not in assessment_items:
                        raise ClusterDecisionError("Linked assessment does not reference the proposed RSS observation.")
                    if members and not (assessment_items & {member.rss_item_id for member in members}):
                        raise ClusterDecisionError("Linked assessment does not reference an observation in the target cluster.")

                proposal_id = uuid4()
                proposed_cluster_id = target_cluster_id or uuid4()
                proposal = StoryClusterProposal(
                    id=proposal_id,
                    rss_item_id=rss_item_id,
                    target_cluster_id=target_cluster_id,
                    proposed_cluster_id=proposed_cluster_id,
                    event_assessment_id=event_assessment_id,
                    status="proposed",
                    reason=explanation,
                    actor_reference=actor,
                    idempotency_key=key,
                    request_fingerprint=fingerprint,
                    created_at=at,
                    decided_at=None,
                )
                await self.store.add(proposal)
                for ref in refs:
                    await self.store.add(
                        StoryClusterProposalEvidence(
                            id=uuid4(), proposal_id=proposal_id,
                            rss_item_id=ref.rss_item_id, field_name=ref.field_name,
                        )
                    )
                await self.store.flush()
                await self._record_decision(
                    operation="membership_proposed", reason=explanation, actor_reference=actor,
                    idempotency_key=f"proposal:{proposal_id}", request_fingerprint=fingerprint,
                    refs=refs, proposal_id=proposal_id, rss_item_id=rss_item_id,
                    target_cluster_id=target_cluster_id, now=at,
                )
                await self.store.flush()
                return proposal
        except IntegrityError as exc:
            raise ClusterDecisionConflict("Concurrent proposal conflicted with a persisted idempotency or membership constraint.") from exc

    async def accept_membership(
        self,
        proposal_id: UUID,
        *,
        actor_reference: str,
        reason: str,
        idempotency_key: str,
        now: datetime | None = None,
    ) -> ClusterCommandResult:
        return await self._decide_proposal(
            proposal_id, operation="membership_accepted", status="accepted",
            actor_reference=actor_reference, reason=reason, idempotency_key=idempotency_key, now=now,
        )

    async def reject_relationship(
        self,
        proposal_id: UUID,
        *,
        actor_reference: str,
        reason: str,
        idempotency_key: str,
        now: datetime | None = None,
    ) -> ClusterCommandResult:
        return await self._decide_proposal(
            proposal_id, operation="relationship_rejected", status="rejected",
            actor_reference=actor_reference, reason=reason, idempotency_key=idempotency_key, now=now,
        )

    async def _decide_proposal(
        self,
        proposal_id: UUID,
        *,
        operation: str,
        status: str,
        actor_reference: str,
        reason: str,
        idempotency_key: str,
        now: datetime | None,
    ) -> ClusterCommandResult:
        actor = _required(actor_reference, "actor_reference", 250)
        explanation = _required(reason, "reason")
        key = _required(idempotency_key, "idempotency_key", 200)
        at = _now(now)
        fingerprint = _fingerprint({"operation": operation, "proposal_id": proposal_id, "actor": actor, "reason": explanation})
        try:
            async with self.store.transaction():
                previous = await self.store.find_decision_by_key(key)
                if previous is not None:
                    if previous.request_fingerprint != fingerprint:
                        raise ClusterDecisionConflict("Idempotency key was already used for a different decision.")
                    return ClusterCommandResult(operation, proposal_id, previous.id, previous.target_cluster_id)
                proposal = await self.store.get_proposal(proposal_id, for_update=True)
                if proposal is None:
                    raise ClusterDecisionError("Membership proposal does not exist.")
                previous = await self.store.find_decision_by_key(key)
                if previous is not None:
                    if previous.request_fingerprint != fingerprint:
                        raise ClusterDecisionConflict("Idempotency key was already used for a different decision.")
                    return ClusterCommandResult(operation, proposal_id, previous.id, previous.target_cluster_id)
                if proposal.status != "proposed":
                    raise ClusterDecisionConflict("Membership proposal has already received a terminal decision.")

                proposal_evidence = await self._proposal_refs(proposal)
                cluster_id: UUID | None = None
                item: RSSItem | None = None
                cluster: StoryCluster | None = None
                if status == "accepted":
                    item = await self.store.get_rss_item(proposal.rss_item_id)
                    if item is None:
                        raise ClusterDecisionError("Proposed RSS observation no longer exists.")
                    if proposal.target_cluster_id is not None:
                        cluster = await self.store.get_cluster(proposal.target_cluster_id, for_update=True)
                        if cluster is None or cluster.status != "active":
                            raise ClusterDecisionConflict("Proposal target cluster is no longer active.")
                        current_members = await self.store.list_active_memberships(cluster.id, for_update=True)
                        if not current_members:
                            raise ClusterDecisionConflict("Proposal target cluster no longer has confirmed members.")
                        proposal_evidence = await self._validate_evidence(
                            proposal_evidence,
                            {item.id} | {member.rss_item_id for member in current_members},
                            {item.id},
                            ({member.rss_item_id for member in current_members},),
                        )
                    if await self.store.get_active_membership(item.id, for_update=True):
                        raise ClusterDecisionConflict("RSS observation was assigned by another confirmed decision.")

                decision = await self._record_decision(
                    operation=operation, reason=explanation, actor_reference=actor,
                    idempotency_key=key, request_fingerprint=fingerprint,
                    refs=proposal_evidence, proposal_id=proposal_id,
                    rss_item_id=proposal.rss_item_id,
                    source_cluster_id=proposal.target_cluster_id,
                    target_cluster_id=proposal.proposed_cluster_id if status == "accepted" else None,
                    now=at,
                )
                if status == "accepted":
                    if cluster is None:
                        cluster = StoryCluster(id=proposal.proposed_cluster_id, status="active", merged_into_id=None, created_at=at, updated_at=at)
                        await self.store.add(cluster)
                    membership = StoryClusterMembership(
                        id=uuid4(), cluster_id=cluster.id, rss_item_id=item.id, status="active",
                        created_by_decision_id=decision.id, ended_by_decision_id=None,
                        joined_at=at, ended_at=None,
                    )
                    await self.store.add(membership)
                    cluster.updated_at = at
                    cluster_id = cluster.id
                proposal.status = status
                proposal.decided_at = at
                await self.store.flush()
                return ClusterCommandResult(operation, proposal_id, decision.id, cluster_id)
        except IntegrityError as exc:
            raise ClusterDecisionConflict("Concurrent membership decision conflicted with the active-membership constraint.") from exc

    async def _proposal_refs(self, proposal: StoryClusterProposal) -> tuple[EvidenceReference, ...]:
        # Load through the generic session query when available; repository method keeps memory stores simple.
        if hasattr(self.store, "list_proposal_evidence"):
            return tuple(await self.store.list_proposal_evidence(proposal.id))
        raise ClusterDecisionError("Store does not expose proposal evidence references.")

    async def split_membership(
        self,
        rss_item_id: UUID,
        *,
        actor_reference: str,
        reason: str,
        idempotency_key: str,
        evidence: tuple[EvidenceReference, ...],
        now: datetime | None = None,
    ) -> ClusterCommandResult:
        actor = _required(actor_reference, "actor_reference", 250)
        explanation = _required(reason, "reason")
        key = _required(idempotency_key, "idempotency_key", 200)
        at = _now(now)
        fingerprint = _fingerprint({"operation": "membership_split", "rss_item_id": rss_item_id,
                                    "actor": actor, "reason": explanation, "evidence": _refs_fingerprint(evidence)})
        return await self._change_membership(rss_item_id, actor, explanation, key, fingerprint, evidence, at)

    async def _change_membership(
        self, rss_item_id: UUID, actor: str, reason: str, key: str,
        fingerprint: str, evidence: tuple[EvidenceReference, ...], at: datetime,
    ) -> ClusterCommandResult:
        try:
            async with self.store.transaction():
                previous = await self.store.find_decision_by_key(key)
                if previous is not None:
                    if previous.request_fingerprint != fingerprint:
                        raise ClusterDecisionConflict("Idempotency key was already used for a different decision.")
                    return ClusterCommandResult("membership_split", None, previous.id, previous.target_cluster_id)
                observed_membership = await self.store.get_active_membership(rss_item_id)
                if observed_membership is None:
                    raise ClusterDecisionError("No confirmed active membership exists for this RSS observation.")
                cluster = await self.store.get_cluster(observed_membership.cluster_id, for_update=True)
                if cluster is None or cluster.status != "active":
                    raise ClusterDecisionConflict("Membership cluster is no longer active.")
                membership = await self.store.get_active_membership(rss_item_id, for_update=True)
                if membership is None:
                    raise ClusterDecisionConflict("Membership changed before the split acquired its lock.")
                if membership.cluster_id != cluster.id:
                    raise ClusterDecisionConflict("Membership moved to a different cluster before the split.")
                members = await self.store.list_active_memberships(cluster.id, for_update=True)
                if len(members) < 2:
                    raise ClusterDecisionError("A split requires at least one other confirmed cluster member to remain.")
                other_member_ids = {member.rss_item_id for member in members if member.rss_item_id != rss_item_id}
                allowed_ids = {rss_item_id} | other_member_ids
                refs = await self._validate_evidence(
                    evidence, allowed_ids, {rss_item_id}, (other_member_ids,)
                )
                previous = await self.store.find_decision_by_key(key)
                if previous is not None:
                    if previous.request_fingerprint != fingerprint:
                        raise ClusterDecisionConflict("Idempotency key was already used for a different decision.")
                    return ClusterCommandResult("membership_split", None, previous.id, previous.target_cluster_id)
                new_cluster_id = uuid4()
                decision = await self._record_decision(
                    operation="membership_split", reason=reason, actor_reference=actor,
                    idempotency_key=key, request_fingerprint=fingerprint, refs=refs,
                    rss_item_id=rss_item_id, source_cluster_id=cluster.id,
                    target_cluster_id=new_cluster_id, now=at,
                )
                cluster_row = StoryCluster(id=new_cluster_id, status="active", merged_into_id=None, created_at=at, updated_at=at)
                await self.store.add(cluster_row)
                membership.status = "split"
                membership.ended_at = at
                membership.ended_by_decision_id = decision.id
                cluster.updated_at = at
                # Release the partial unique active-membership key before creating its replacement.
                await self.store.flush()
                await self.store.add(StoryClusterMembership(
                    id=uuid4(), cluster_id=new_cluster_id, rss_item_id=rss_item_id, status="active",
                    created_by_decision_id=decision.id, ended_by_decision_id=None,
                    joined_at=at, ended_at=None,
                ))
                await self.store.flush()
                return ClusterCommandResult("membership_split", None, decision.id, new_cluster_id)
        except IntegrityError as exc:
            raise ClusterDecisionConflict("Concurrent split conflicted with the active-membership constraint.") from exc

    async def merge_clusters(
        self,
        source_cluster_id: UUID,
        target_cluster_id: UUID,
        *,
        actor_reference: str,
        reason: str,
        idempotency_key: str,
        evidence: tuple[EvidenceReference, ...],
        now: datetime | None = None,
    ) -> ClusterCommandResult:
        if source_cluster_id == target_cluster_id:
            raise ClusterDecisionError("A cluster cannot be merged into itself.")
        actor = _required(actor_reference, "actor_reference", 250)
        explanation = _required(reason, "reason")
        key = _required(idempotency_key, "idempotency_key", 200)
        at = _now(now)
        fingerprint = _fingerprint({"operation": "clusters_merged", "source_cluster_id": source_cluster_id,
                                    "target_cluster_id": target_cluster_id, "actor": actor,
                                    "reason": explanation, "evidence": _refs_fingerprint(evidence)})
        try:
            async with self.store.transaction():
                previous = await self.store.find_decision_by_key(key)
                if previous is not None:
                    if previous.request_fingerprint != fingerprint:
                        raise ClusterDecisionConflict("Idempotency key was already used for a different decision.")
                    return ClusterCommandResult("clusters_merged", None, previous.id, target_cluster_id)
                cluster_ids = sorted((source_cluster_id, target_cluster_id), key=lambda value: value.int)
                locked = {cluster_id: await self.store.get_cluster(cluster_id, for_update=True) for cluster_id in cluster_ids}
                source = locked[source_cluster_id]
                target = locked[target_cluster_id]
                if source is None or target is None or source.status != "active" or target.status != "active":
                    raise ClusterDecisionConflict("Both clusters must exist and be active before merging.")
                source_members = await self.store.list_active_memberships(source_cluster_id, for_update=True)
                target_members = await self.store.list_active_memberships(target_cluster_id, for_update=True)
                if not source_members or not target_members:
                    raise ClusterDecisionError("Only confirmed non-empty clusters can be merged.")
                source_item_ids = {row.rss_item_id for row in source_members}
                target_item_ids = {row.rss_item_id for row in target_members}
                refs = await self._validate_evidence(
                    evidence, source_item_ids | target_item_ids, set(),
                    (source_item_ids, target_item_ids),
                )
                previous = await self.store.find_decision_by_key(key)
                if previous is not None:
                    if previous.request_fingerprint != fingerprint:
                        raise ClusterDecisionConflict("Idempotency key was already used for a different decision.")
                    return ClusterCommandResult("clusters_merged", None, previous.id, target_cluster_id)
                decision = await self._record_decision(
                    operation="clusters_merged", reason=explanation, actor_reference=actor,
                    idempotency_key=key, request_fingerprint=fingerprint, refs=refs,
                    source_cluster_id=source_cluster_id, target_cluster_id=target_cluster_id, now=at,
                )
                for old in source_members:
                    old.status = "merged"
                    old.ended_at = at
                    old.ended_by_decision_id = decision.id
                source.status = "merged"
                source.merged_into_id = target_cluster_id
                source.updated_at = at
                target.updated_at = at
                # Preserve the one-active-cluster invariant without relying on ORM flush ordering.
                await self.store.flush()
                for old in source_members:
                    await self.store.add(StoryClusterMembership(
                        id=uuid4(), cluster_id=target_cluster_id, rss_item_id=old.rss_item_id,
                        status="active", created_by_decision_id=decision.id,
                        ended_by_decision_id=None, joined_at=at, ended_at=None,
                    ))
                await self.store.flush()
                return ClusterCommandResult("clusters_merged", None, decision.id, target_cluster_id)
        except IntegrityError as exc:
            raise ClusterDecisionConflict("Concurrent cluster merge conflicted with a membership or audit constraint.") from exc
