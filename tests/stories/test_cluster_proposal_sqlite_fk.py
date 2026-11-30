from __future__ import annotations

from datetime import datetime, timezone
from uuid import UUID, uuid4

import pytest
from sqlalchemy import event, func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from india_global_news_api.db.base import Base
from india_global_news_api.db.models import (
    NewsSource,
    PollRun,
    RSSItem,
    StoryCluster,
    StoryClusterDecision,
    StoryClusterMembership,
    StoryClusterProposal,
)
from india_global_news_api.stories.clustering import EvidenceReference
from india_global_news_api.stories.clusters import (
    SQLAlchemyStoryClusterStore,
    StoryClusterService,
)


def _foreign_key_enforcing_engine():
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        poolclass=StaticPool,
    )

    @event.listens_for(engine.sync_engine, "connect")
    def _enable_foreign_keys(dbapi_connection, _connection_record):
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    return engine


async def _seed_observation(factory, *, suffix: str) -> UUID:
    now = datetime(2026, 11, 10, 10, tzinfo=timezone.utc)
    source_id, poll_id, item_id = uuid4(), uuid4(), uuid4()
    feed_url = f"https://foreign-keys-{suffix}.example.test/feed.xml"
    async with factory() as session:
        session.add(
            NewsSource(
                id=source_id,
                code=f"foreign_keys_{suffix}",
                name=f"Foreign Keys Publisher {suffix}",
                feed_url=feed_url,
                source_type="newsroom_rss",
                permission_status="development_testing_only",
                environment_scope="local",
                enabled=True,
                health_status="healthy",
            )
        )
        session.add(
            PollRun(
                id=poll_id,
                source_id=source_id,
                feed_url=feed_url,
                status="succeeded",
                started_at=now,
            )
        )
        session.add(
            RSSItem(
                id=item_id,
                source_id=source_id,
                poll_run_id=poll_id,
                feed_url=feed_url,
                item_url=f"https://foreign-keys-{suffix}.example.test/story",
                guid=f"foreign-keys-{suffix}",
                headline=f"Publisher {suffix} reports a banking update",
                summary=f"Retained summary for the {suffix} banking update.",
                published_at=now,
                fetched_at=now,
                raw_payload={},
                dedupe_keys=[],
                duplicate_reasons=[],
                age_policy_status="within_maximum_age",
                processing_eligible=True,
            )
        )
        await session.commit()
    return item_id


def _evidence(item_id: UUID) -> tuple[EvidenceReference, ...]:
    return (
        EvidenceReference(item_id, "headline"),
        EvidenceReference(item_id, "summary"),
    )


async def _row_counts(factory) -> tuple[int, int]:
    async with factory() as session:
        clusters = await session.scalar(select(func.count()).select_from(StoryCluster))
        memberships = await session.scalar(
            select(func.count())
            .select_from(StoryClusterMembership)
            .where(StoryClusterMembership.status == "active")
        )
    return int(clusters or 0), int(memberships or 0)


@pytest.mark.asyncio
async def test_initial_proposal_with_enforced_foreign_keys_then_acceptance_creates_membership() -> None:
    engine = _foreign_key_enforcing_engine()
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    item_id = await _seed_observation(factory, suffix="accept")

    async with factory() as session:
        service = StoryClusterService(SQLAlchemyStoryClusterStore(session))
        proposal = await service.propose_membership(
            item_id,
            actor_reference="editor:foreign-keys",
            reason="Initial proposal must not reference a nonexistent cluster row.",
            idempotency_key="foreign-keys-proposal-accept",
            evidence=_evidence(item_id),
        )
        proposal_id = proposal.id
        proposed_cluster_id = proposal.proposed_cluster_id
        assert proposal.target_cluster_id is None
        assert proposed_cluster_id is not None

        decision = await session.scalar(
            select(StoryClusterDecision).where(
                StoryClusterDecision.idempotency_key == f"proposal:{proposal_id}"
            )
        )
        assert decision is not None
        assert decision.operation == "membership_proposed"
        assert decision.target_cluster_id is None

    assert await _row_counts(factory) == (0, 0)

    async with factory() as session:
        service = StoryClusterService(SQLAlchemyStoryClusterStore(session))
        result = await service.accept_membership(
            proposal_id,
            actor_reference="editor:foreign-keys",
            reason="Explicit acceptance creates the cluster and active membership.",
            idempotency_key="foreign-keys-accept",
        )
        assert result.operation == "membership_accepted"
        assert result.cluster_id == proposed_cluster_id

        cluster = await session.get(StoryCluster, proposed_cluster_id)
        assert cluster is not None
        assert cluster.status == "active"
        membership = await session.scalar(
            select(StoryClusterMembership).where(
                StoryClusterMembership.cluster_id == proposed_cluster_id,
                StoryClusterMembership.status == "active",
            )
        )
        assert membership is not None
        assert membership.rss_item_id == item_id

        stored = await session.get(StoryClusterProposal, proposal_id)
        assert stored is not None
        assert stored.status == "accepted"
        assert stored.proposed_cluster_id == proposed_cluster_id

    assert await _row_counts(factory) == (1, 1)

    await engine.dispose()


@pytest.mark.asyncio
async def test_initial_proposal_with_enforced_foreign_keys_then_rejection_creates_nothing() -> None:
    engine = _foreign_key_enforcing_engine()
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    item_id = await _seed_observation(factory, suffix="reject")

    async with factory() as session:
        service = StoryClusterService(SQLAlchemyStoryClusterStore(session))
        proposal = await service.propose_membership(
            item_id,
            actor_reference="editor:foreign-keys",
            reason="Initial proposal must satisfy enforced foreign keys.",
            idempotency_key="foreign-keys-proposal-reject",
            evidence=_evidence(item_id),
        )
        proposal_id = proposal.id
        proposed_cluster_id = proposal.proposed_cluster_id

    assert await _row_counts(factory) == (0, 0)

    async with factory() as session:
        service = StoryClusterService(SQLAlchemyStoryClusterStore(session))
        result = await service.reject_relationship(
            proposal_id,
            actor_reference="editor:foreign-keys",
            reason="Explicit rejection creates neither a cluster nor a membership.",
            idempotency_key="foreign-keys-reject",
        )
        assert result.operation == "relationship_rejected"
        assert result.cluster_id is None

    async with factory() as session:
        stored = await session.get(StoryClusterProposal, proposal_id)
        assert stored is not None
        assert stored.status == "rejected"
        assert stored.proposed_cluster_id == proposed_cluster_id

    assert await _row_counts(factory) == (0, 0)

    await engine.dispose()
