from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from copy import deepcopy
from datetime import datetime, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest

from india_global_news_api.db.models import (
    StoryCluster,
    StoryClusterDecision,
    StoryClusterDecisionEvidence,
    StoryClusterMembership,
    StoryClusterProposal,
    StoryClusterProposalEvidence,
)
from india_global_news_api.stories.clustering import EvidenceReference
from india_global_news_api.stories.clusters import (
    ClusterDecisionConflict,
    ClusterDecisionError,
    StoryClusterService,
)


class MemoryClusterStore:
    """Isolated repository double; no engine, database, network, or external source."""

    def __init__(self) -> None:
        self.items: dict = {}
        self.assessments: dict = {}
        self.clusters: dict = {}
        self.proposals: dict = {}
        self.decisions: dict = {}
        self.memberships: dict = {}
        self.proposal_evidence: list = []
        self.decision_evidence: list = []
        self._transaction_lock = asyncio.Lock()

    @asynccontextmanager
    async def transaction(self):
        async with self._transaction_lock:
            state = deepcopy((self.clusters, self.proposals, self.decisions, self.memberships,
                              self.proposal_evidence, self.decision_evidence))
            try:
                yield
            except Exception:
                (self.clusters, self.proposals, self.decisions, self.memberships,
                 self.proposal_evidence, self.decision_evidence) = state
                raise

    async def get_rss_item(self, item_id):
        return self.items.get(item_id)

    async def get_assessment(self, assessment_id):
        return self.assessments.get(assessment_id)

    async def get_cluster(self, cluster_id, *, for_update=False):
        return self.clusters.get(cluster_id)

    async def get_proposal(self, proposal_id, *, for_update=False):
        return self.proposals.get(proposal_id)

    async def get_active_membership(self, rss_item_id, *, for_update=False):
        return next((row for row in self.memberships.values()
                     if row.rss_item_id == rss_item_id and row.status == "active"), None)

    async def list_active_memberships(self, cluster_id, *, for_update=False):
        return [row for row in self.memberships.values()
                if row.cluster_id == cluster_id and row.status == "active"]

    async def find_proposal_by_key(self, key):
        return next((row for row in self.proposals.values() if row.idempotency_key == key), None)

    async def find_decision_by_key(self, key):
        return next((row for row in self.decisions.values() if row.idempotency_key == key), None)

    async def list_proposal_evidence(self, proposal_id):
        return [EvidenceReference(row.rss_item_id, row.field_name) for row in self.proposal_evidence
                if row.proposal_id == proposal_id]

    async def add(self, row):
        if isinstance(row, StoryCluster):
            self.clusters[row.id] = row
        elif isinstance(row, StoryClusterProposal):
            self.proposals[row.id] = row
        elif isinstance(row, StoryClusterDecision):
            self.decisions[row.id] = row
        elif isinstance(row, StoryClusterMembership):
            self.memberships[row.id] = row
        elif isinstance(row, StoryClusterProposalEvidence):
            self.proposal_evidence.append(row)
        elif isinstance(row, StoryClusterDecisionEvidence):
            self.decision_evidence.append(row)
        else:
            raise AssertionError(f"Unexpected stored type: {type(row)!r}")

    async def flush(self):
        active = [row.rss_item_id for row in self.memberships.values() if row.status == "active"]
        if len(active) != len(set(active)):
            raise ClusterDecisionConflict("active membership uniqueness violated")


def add_item(store: MemoryClusterStore, *, headline: str, summary: str | None = None):
    item = SimpleNamespace(
        id=uuid4(), source_id=uuid4(), poll_run_id=uuid4(), feed_url="https://feed.example/rss",
        item_url=f"https://news.example/{uuid4()}", guid=f"guid-{uuid4()}", headline=headline,
        summary=summary or f"Source summary for {headline}",
        published_at=datetime(2026, 10, 28, tzinfo=timezone.utc),
        fetched_at=datetime(2026, 10, 28, tzinfo=timezone.utc),
        raw_payload={"title": headline, "summary": summary or f"Source summary for {headline}"},
        dedupe_keys=["rss_guid"], content_hash=None, normalized_text=None, duplicate_of_id=None,
        duplicate_reasons=[], age_policy_status="eligible", processing_eligible=True,
    )
    store.items[item.id] = item
    return item


def refs(*items):
    return tuple(EvidenceReference(item.id, "headline") for item in items)


async def propose_and_accept_new(service, item, suffix: str):
    proposal = await service.propose_membership(
        item.id, actor_reference="operator:reviewer-17", reason=f"reviewed proposal {suffix}",
        idempotency_key=f"proposal-{suffix}", evidence=refs(item),
    )
    result = await service.accept_membership(
        proposal.id, actor_reference="operator:reviewer-17", reason=f"confirmed {suffix}",
        idempotency_key=f"accept-{suffix}",
    )
    return proposal, result


@pytest.mark.asyncio
async def test_accept_is_explicit_idempotent_and_retains_rss_observation_and_audit_evidence():
    store = MemoryClusterStore()
    service = StoryClusterService(store)
    item = add_item(store, headline="Original RSS headline")
    raw_before = deepcopy(item.raw_payload)

    proposal = await service.propose_membership(
        item.id, actor_reference="reviewer-ref:17", reason="Review this candidate.",
        idempotency_key="proposal-one", evidence=refs(item),
    )
    replayed_proposal = await service.propose_membership(
        item.id, actor_reference="reviewer-ref:17", reason="Review this candidate.",
        idempotency_key="proposal-one", evidence=refs(item),
    )
    assert not store.clusters
    assert not store.memberships
    accepted = await service.accept_membership(
        proposal.id, actor_reference="reviewer-ref:17", reason="Source evidence supports membership.",
        idempotency_key="accept-one",
    )
    replayed_accept = await service.accept_membership(
        proposal.id, actor_reference="reviewer-ref:17", reason="Source evidence supports membership.",
        idempotency_key="accept-one",
    )

    assert replayed_proposal.id == proposal.id
    assert replayed_accept == accepted
    assert proposal.status == "accepted"
    assert len(store.memberships) == 1
    assert next(iter(store.memberships.values())).cluster_id == accepted.cluster_id
    assert item.raw_payload == raw_before
    assert item.id in store.items  # Original observation and source provenance remain intact.
    assert {row.operation for row in store.decisions.values()} == {"membership_proposed", "membership_accepted"}
    acceptance = next(row for row in store.decisions.values() if row.operation == "membership_accepted")
    assert acceptance.actor_reference == "reviewer-ref:17"  # Audit reference only; no auth claim.
    assert acceptance.reason == "Source evidence supports membership."
    assert acceptance.created_at.tzinfo is not None
    assert {(row.rss_item_id, row.field_name) for row in store.decision_evidence
            if row.decision_id == acceptance.id} == {(item.id, "headline")}


@pytest.mark.asyncio
async def test_reject_proposal_keeps_observation_unclustered_and_terminal():
    store = MemoryClusterStore()
    service = StoryClusterService(store)
    item = add_item(store, headline="Candidate to reject")
    proposal = await service.propose_membership(
        item.id, actor_reference="reviewer-ref:9", reason="Possible relation needs review.",
        idempotency_key="proposal-reject", evidence=refs(item),
    )

    result = await service.reject_relationship(
        proposal.id, actor_reference="reviewer-ref:9", reason="The reports describe different events.",
        idempotency_key="reject-one",
    )

    assert result.operation == "relationship_rejected"
    assert proposal.status == "rejected"
    assert not store.clusters
    assert not store.memberships
    rejection = next(row for row in store.decisions.values() if row.operation == "relationship_rejected")
    assert rejection.proposal_id == proposal.id
    assert rejection.rss_item_id == item.id
    assert rejection.reason == "The reports describe different events."
    assert any(row.decision_id == rejection.id and row.rss_item_id == item.id for row in store.decision_evidence)
    with pytest.raises(ClusterDecisionConflict, match="terminal decision"):
        await service.accept_membership(
            proposal.id, actor_reference="reviewer-ref:9", reason="Try again.", idempotency_key="accept-rejected",
        )


@pytest.mark.asyncio
async def test_membership_proposal_can_link_review_required_assessment_but_never_auto_accepts_it():
    store = MemoryClusterStore()
    service = StoryClusterService(store)
    first = add_item(store, headline="Confirmed item")
    candidate = add_item(store, headline="Candidate item")
    _, first_result = await propose_and_accept_new(service, first, "assessment-base")
    assessment = SimpleNamespace(
        id=uuid4(), left_rss_item_id=first.id, right_rss_item_id=candidate.id,
        proposed_relationship="same_event", review_status="needs_review",
    )
    store.assessments[assessment.id] = assessment

    proposal = await service.propose_membership(
        candidate.id, target_cluster_id=first_result.cluster_id, event_assessment_id=assessment.id,
        actor_reference="reviewer-ref:4", reason="Propose after comparing source fields.",
        idempotency_key="proposal-assessment", evidence=refs(first, candidate),
    )

    assert proposal.status == "proposed"
    assert assessment.review_status == "needs_review"
    assert len(store.memberships) == 1
    await service.accept_membership(
        proposal.id, actor_reference="reviewer-ref:4", reason="Human separately accepted membership.",
        idempotency_key="accept-assessed-proposal",
    )
    assert assessment.review_status == "needs_review"  # Assessment is not an authorization signal.
    assert len(store.memberships) == 2


@pytest.mark.asyncio
async def test_split_preserves_old_membership_history_and_original_source_observations():
    store = MemoryClusterStore()
    service = StoryClusterService(store)
    first = add_item(store, headline="First member")
    second = add_item(store, headline="Second member")
    _, initial = await propose_and_accept_new(service, first, "split-first")
    proposal = await service.propose_membership(
        second.id, target_cluster_id=initial.cluster_id, actor_reference="reviewer-ref:5",
        reason="Propose same-event grouping.", idempotency_key="proposal-second",
        evidence=refs(first, second),
    )
    await service.accept_membership(
        proposal.id, actor_reference="reviewer-ref:5", reason="Confirmed from RSS evidence.",
        idempotency_key="accept-second",
    )
    old_membership = await store.get_active_membership(second.id)
    assert old_membership is not None
    source_snapshot = {item.id: (deepcopy(item.raw_payload), item.source_id, item.poll_run_id)
                       for item in (first, second)}

    split = await service.split_membership(
        second.id, actor_reference="reviewer-ref:5", reason="Human review found separate events.",
        idempotency_key="split-second", evidence=refs(first, second),
    )

    assert old_membership.status == "split"
    assert old_membership.ended_by_decision_id == split.decision_id
    active = await store.get_active_membership(second.id)
    assert active is not None and active.cluster_id == split.cluster_id
    assert split.cluster_id != initial.cluster_id
    assert {item.id: (item.raw_payload, item.source_id, item.poll_run_id)
            for item in (first, second)} == source_snapshot
    decision = store.decisions[split.decision_id]
    assert decision.source_cluster_id == initial.cluster_id
    assert decision.target_cluster_id == split.cluster_id
    assert len([row for row in store.memberships.values() if row.rss_item_id == second.id]) == 2


@pytest.mark.asyncio
async def test_merge_moves_active_memberships_and_retains_prior_membership_audit_history():
    store = MemoryClusterStore()
    service = StoryClusterService(store)
    left = add_item(store, headline="Left confirmed event")
    right = add_item(store, headline="Right confirmed event")
    _, left_result = await propose_and_accept_new(service, left, "merge-left")
    _, right_result = await propose_and_accept_new(service, right, "merge-right")
    old_right = await store.get_active_membership(right.id)
    assert old_right is not None

    result = await service.merge_clusters(
        right_result.cluster_id, left_result.cluster_id,
        actor_reference="reviewer-ref:11", reason="Editor confirmed one event from both source records.",
        idempotency_key="merge-once", evidence=refs(left, right),
    )

    assert result.operation == "clusters_merged"
    assert store.clusters[right_result.cluster_id].status == "merged"
    assert store.clusters[right_result.cluster_id].merged_into_id == left_result.cluster_id
    assert old_right.status == "merged"
    assert old_right.ended_by_decision_id == result.decision_id
    assert (await store.get_active_membership(left.id)).cluster_id == left_result.cluster_id
    assert (await store.get_active_membership(right.id)).cluster_id == left_result.cluster_id
    merge = store.decisions[result.decision_id]
    assert merge.source_cluster_id == right_result.cluster_id
    assert merge.target_cluster_id == left_result.cluster_id
    assert {row.rss_item_id for row in store.decision_evidence if row.decision_id == merge.id} == {left.id, right.id}


@pytest.mark.asyncio
async def test_cross_record_evidence_and_invalid_cluster_references_are_rejected():
    store = MemoryClusterStore()
    service = StoryClusterService(store)
    item = add_item(store, headline="Candidate")
    unrelated = add_item(store, headline="Unrelated")

    with pytest.raises(ClusterDecisionError, match="involved in this operation"):
        await service.propose_membership(
            item.id, actor_reference="reviewer-ref:1", reason="Check this.",
            idempotency_key="bad-evidence", evidence=refs(unrelated),
        )
    with pytest.raises(ClusterDecisionError, match="does not exist or is not active"):
        await service.propose_membership(
            item.id, actor_reference="reviewer-ref:1", reason="Check this.",
            idempotency_key="missing-cluster", evidence=refs(item), target_cluster_id=uuid4(),
        )
    assert not store.proposals
    assert item.id in store.items


@pytest.mark.asyncio
async def test_competing_proposals_cannot_confirm_two_active_cluster_memberships():
    store = MemoryClusterStore()
    service = StoryClusterService(store)
    item = add_item(store, headline="One observation")
    first = await service.propose_membership(
        item.id, actor_reference="reviewer-ref:1", reason="First proposal.",
        idempotency_key="competing-one", evidence=refs(item),
    )
    second = await service.propose_membership(
        item.id, actor_reference="reviewer-ref:2", reason="Second proposal before a decision.",
        idempotency_key="competing-two", evidence=refs(item),
    )
    await service.accept_membership(
        first.id, actor_reference="reviewer-ref:1", reason="Accept first.", idempotency_key="competing-accept-one",
    )

    with pytest.raises(ClusterDecisionConflict, match="assigned by another"):
        await service.accept_membership(
            second.id, actor_reference="reviewer-ref:2", reason="Accept second.", idempotency_key="competing-accept-two",
        )
    assert len([row for row in store.memberships.values()
                if row.rss_item_id == item.id and row.status == "active"]) == 1
    assert second.status == "proposed"  # Failed decision is rolled back and remains reviewable.


@pytest.mark.asyncio
async def test_concurrent_replay_returns_one_persisted_decision():
    store = MemoryClusterStore()
    service = StoryClusterService(store)
    item = add_item(store, headline="Concurrent replay candidate")
    proposal = await service.propose_membership(
        item.id, actor_reference="reviewer-ref:31", reason="Propose membership.",
        idempotency_key="concurrent-proposal", evidence=refs(item),
    )

    results = await asyncio.gather(*[
        service.accept_membership(
            proposal.id, actor_reference="reviewer-ref:31", reason="Confirmed after review.",
            idempotency_key="concurrent-accept",
        )
        for _ in range(2)
    ])

    assert results[0] == results[1]
    assert len([row for row in store.decisions.values() if row.operation == "membership_accepted"]) == 1
    assert len([row for row in store.memberships.values() if row.status == "active"]) == 1


@pytest.mark.asyncio
async def test_merge_requires_two_distinct_nonempty_confirmed_clusters_and_unique_idempotency_payload():
    store = MemoryClusterStore()
    service = StoryClusterService(store)
    first = add_item(store, headline="First")
    second = add_item(store, headline="Second")
    _, left = await propose_and_accept_new(service, first, "conflict-first")
    _, right = await propose_and_accept_new(service, second, "conflict-second")
    result = await service.merge_clusters(
        right.cluster_id, left.cluster_id, actor_reference="reviewer-ref:22", reason="Merge after review.",
        idempotency_key="merge-idempotent", evidence=refs(first, second),
    )
    replay = await service.merge_clusters(
        right.cluster_id, left.cluster_id, actor_reference="reviewer-ref:22", reason="Merge after review.",
        idempotency_key="merge-idempotent", evidence=refs(first, second),
    )
    assert replay == result
    with pytest.raises(ClusterDecisionConflict, match="different decision"):
        await service.merge_clusters(
            right.cluster_id, left.cluster_id, actor_reference="reviewer-ref:22", reason="Changed rationale.",
            idempotency_key="merge-idempotent", evidence=refs(first, second),
        )
    with pytest.raises(ClusterDecisionError, match="cannot be merged into itself"):
        await service.merge_clusters(
            left.cluster_id, left.cluster_id, actor_reference="reviewer-ref:22", reason="Invalid merge.",
            idempotency_key="merge-self", evidence=refs(first),
        )
