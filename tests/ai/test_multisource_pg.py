"""PostgreSQL-only Finance multi-source harness for the isolated igen_pgtest database.

The PostgreSQL tests fail closed without an explicit DATABASE_URL for the isolated
test database on port 55434. The guard unit tests run without a database. This
module never loads .env, creates or drops schema, runs migrations, fetches RSS,
or calls a model.
"""

from __future__ import annotations

import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import delete, func, or_, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from india_global_news_api.ai.persistence import (
    SQLAlchemyAIWorkflowRepository,
    SQLAlchemyMultiSourceEligibilityAuthorizer,
)
from india_global_news_api.ai.workflow import MultiSourceFinanceWorkflowService
from india_global_news_api.core.config import Settings
from india_global_news_api.newsroom.workflow_identity import (
    is_current_generation_run,
    is_historical_multisource_run,
)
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
    PollRun,
    RSSItem,
    Sector,
    StoryCluster,
    StoryClusterDecision,
    StoryClusterDecisionEvidence,
    StoryClusterMembership,
    StoryClusterProposal,
    StoryClusterProposalEvidence,
)
from india_global_news_api.rss.source_directory import (
    RSSFeedAssignment,
    get_sector_rss_feed_assignments,
)
from india_global_news_api.stories.clustering import EvidenceReference
from india_global_news_api.stories.clusters import (
    ClusterDecisionConflict,
    SQLAlchemyStoryClusterStore,
    StoryClusterService,
)

try:
    from .test_multisource_persistence import (
        _MockFinanceRunner,
        _finance_multisource_article,
        _verified_finance_registry,
    )
except ImportError:
    from test_multisource_persistence import (
        _MockFinanceRunner,
        _finance_multisource_article,
        _verified_finance_registry,
    )


_EXPECTED_SCHEME = "postgresql+asyncpg"
_ALLOWED_HOST = "127.0.0.1"
_ALLOWED_DATABASE = "igen_pgtest"
_FORBIDDEN_PORTS = {55433}
_ROOT = Path(__file__).resolve().parents[2]


@dataclass(frozen=True, slots=True)
class _PgHarness:
    url: str
    engine: AsyncEngine
    session_factory: async_sessionmaker[AsyncSession]
    settings: Settings


@dataclass(frozen=True, slots=True)
class _FinanceFixture:
    harness: _PgHarness
    source_ids: dict[str, UUID]
    poll_ids: dict[str, UUID]
    item_ids: dict[str, UUID]
    feed_urls: dict[str, str]
    now: datetime
    created_cluster_ids: set[UUID]


def _validate_test_database_url(raw: str) -> str:
    if not isinstance(raw, str) or not raw or raw != raw.strip():
        raise ValueError(
            "IGEN_PG_TEST_URL must be set explicitly, without surrounding whitespace; "
            "refusing to fall back to DATABASE_URL, .env, or the application database."
        )
    try:
        url = make_url(raw)
        port = url.port
    except ValueError as error:
        raise ValueError(
            "IGEN_PG_TEST_URL contains an invalid port; refusing to connect."
        ) from error
    if (
        url.drivername != _EXPECTED_SCHEME
        or url.host != _ALLOWED_HOST
        or url.database != _ALLOWED_DATABASE
    ):
        raise ValueError(
            "IGEN_PG_TEST_URL must explicitly target the isolated PostgreSQL test database "
            f"{_ALLOWED_DATABASE!r} on host {_ALLOWED_HOST}; refusing to connect."
        )
    if port in _FORBIDDEN_PORTS:
        raise ValueError(
            f"IGEN_PG_TEST_URL refuses port {port}: that is the development database."
        )
    return raw


def _expected_revision() -> str:
    """Read the migration head from the repository so stale schema pins fail closed."""

    config = Config(str(_ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(_ROOT / "alembic"))
    head = ScriptDirectory.from_config(config).get_current_head()
    if head is None:
        raise RuntimeError("The repository has no Alembic migration head.")
    return head


def _test_database_url() -> str:
    try:
        return _validate_test_database_url(os.environ.get("IGEN_PG_TEST_URL", ""))
    except ValueError as error:
        pytest.fail(str(error), pytrace=False)


def test_test_database_url_guard_accepts_only_the_isolated_target() -> None:
    raw = "postgresql+asyncpg://igen_pgtest:test-only-password@127.0.0.1:55434/igen_pgtest"
    assert _validate_test_database_url(raw) == raw


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "   ",
        "postgresql+asyncpg://igen_pgtest:test-only-password@localhost:55434/igen_pgtest",
        "postgresql+asyncpg://igen_pgtest:test-only-password@127.0.0.1:55434/india_global_news",
        "postgresql+asyncpg://igen_pgtest:test-only-password@127.0.0.1:55433/igen_pgtest",
        "postgresql+asyncpg://igen_pgtest:test-only-password@db.example/igen_pgtest",
        "postgresql://igen_pgtest:test-only-password@127.0.0.1:55434/igen_pgtest",
        "postgresql+asyncpg://igen_pgtest:test-only-password@127.0.0.1:not-a-port/igen_pgtest",
    ],
)
def test_test_database_url_guard_fails_closed(raw: str) -> None:
    with pytest.raises(ValueError) as error:
        _validate_test_database_url(raw)
    assert "test-only-password" not in str(error.value)


def _settings_for(test_url: str) -> Settings:
    settings = Settings(_env_file=None, app_env="local", database_url=test_url)
    if settings.database_url.get_secret_value() != test_url:
        pytest.fail("Settings did not retain the explicit isolated test database URL.")
    return settings


@pytest_asyncio.fixture
async def pg_harness() -> AsyncIterator[_PgHarness]:
    test_url = _test_database_url()
    settings = _settings_for(test_url)
    engine = create_async_engine(test_url, pool_pre_ping=True)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with engine.connect() as connection:
            database = await connection.scalar(text("SELECT current_database()"))
            if database != _ALLOWED_DATABASE:
                pytest.fail(
                    f"Connected to unexpected database {database!r}; refusing to create or delete test rows."
                )
            try:
                revision_rows = list(
                    (
                        await connection.execute(
                            text("SELECT version_num FROM alembic_version")
                        )
                    )
                    .scalars()
                    .all()
                )
            except Exception as error:
                pytest.fail(
                    f"Could not read alembic_version from the isolated test database: {error}"
                )
        if len(revision_rows) != 1:
            pytest.fail(
                "Expected exactly one alembic_version row in the isolated test database, "
                f"found {len(revision_rows)}; refusing to create test rows."
            )
        revision = revision_rows[0]
        expected_revision = _expected_revision()
        if revision != expected_revision:
            pytest.fail(
                f"Expected Alembic revision {expected_revision!r} (the repository head), found {revision!r}; "
                "refusing to create test rows."
            )
        # The shared isolated test database may retain rows from other PostgreSQL suites.
        # Truncate only inside the guarded igen_pgtest database so this harness stays repeatable.
        async with engine.begin() as connection:
            assert (await connection.scalar(text("SELECT current_database()"))) == _ALLOWED_DATABASE
            tables = (
                await connection.execute(
                    text(
                        "SELECT tablename FROM pg_tables "
                        "WHERE schemaname='public' AND tablename <> 'alembic_version'"
                    )
                )
            ).scalars().all()
            if tables:
                await connection.execute(
                    text(
                        "TRUNCATE "
                        + ", ".join(f'"{table}"' for table in tables)
                        + " RESTART IDENTITY CASCADE"
                    )
                )
        yield _PgHarness(test_url, engine, session_factory, settings)
    finally:
        await engine.dispose()


_PUBLISHER_ORGANIZATIONS = {
    "rbi.org.in": "Reserve Bank of India",
    "economictimes.indiatimes.com": "Economic Times",
    "thehindubusinessline.com": "The Hindu BusinessLine",
    "livemint.com": "Mint",
    "finextra.com": "Finextra",
    "wealthmanagement.com": "WealthManagement.com",
    "insurancejournal.com": "Insurance Journal",
    "bankingdive.com": "Banking Dive",
}


def _publisher_organization(feed_url: str) -> str | None:
    host = (urlsplit(feed_url).hostname or "").casefold()
    if host.startswith("www."):
        host = host[4:]
    if host == "economictimes.indiatimes.com" or host.endswith(
        ".economictimes.indiatimes.com"
    ):
        return _PUBLISHER_ORGANIZATIONS["economictimes.indiatimes.com"]
    return _PUBLISHER_ORGANIZATIONS.get(host)


def _finance_feed_assignments(
    *, organization_start_index: int = 0, count: int = 4
) -> list[RSSFeedAssignment]:
    assignments_by_organization: dict[str, RSSFeedAssignment] = {}
    for assignment in get_sector_rss_feed_assignments("finance-banking"):
        organization = _publisher_organization(assignment.feed_url)
        if organization is None:
            continue
        assignments_by_organization.setdefault(organization, assignment)
    selected = list(assignments_by_organization.items())[
        organization_start_index : organization_start_index + count
    ]
    if len(selected) < count:
        pytest.fail(
            "The Finance source directory must expose at least eight recognized distinct "
            "publisher organizations for the two fixtures."
        )
    if len({assignment.feed_url for _, assignment in selected}) != count:
        pytest.fail(
            f"The selected Finance organizations must use {count} distinct feed URLs."
        )
    return [assignment for _, assignment in selected]


def _source_type_for(assignment: RSSFeedAssignment) -> str:
    kind = str(assignment.metadata.get("kind", "")).strip().casefold()
    return "official_press_release_feed" if kind == "regulator" else "newsroom_rss"


def test_finance_fixture_assignments_use_distinct_organizations_and_urls() -> None:
    first = _finance_feed_assignments(organization_start_index=0)
    second = _finance_feed_assignments(organization_start_index=4)
    first_organizations = {_publisher_organization(item.feed_url) for item in first}
    second_organizations = {_publisher_organization(item.feed_url) for item in second}
    assert len(first) == 4
    assert len(second) == 4
    assert len({item.feed_url for item in first}) == 4
    assert len({item.feed_url for item in second}) == 4
    assert None not in first_organizations
    assert None not in second_organizations
    assert len(first_organizations) == 4
    assert len(second_organizations) == 4
    assert {item.feed_url for item in first}.isdisjoint(
        {item.feed_url for item in second}
    )


async def _seed_finance(
    harness: _PgHarness,
    *,
    source_ids: dict[str, UUID],
    poll_ids: dict[str, UUID],
    item_ids: dict[str, UUID],
    now: datetime,
    organization_start_index: int = 0,
) -> dict[str, str]:
    keys = ("anchor", "member", "third", "rejected")
    assignments = dict(
        zip(
            keys,
            _finance_feed_assignments(
                organization_start_index=organization_start_index
            ),
            strict=True,
        )
    )
    feed_urls = {key: assignments[key].feed_url for key in keys}
    async with harness.session_factory() as session:
        sector = await session.get(Sector, "finance-banking")
        if sector is None:
            sector = Sector(
                slug="finance-banking",
                display_name="Finance and Banking",
                definition=(
                    "Banking, financial services, monetary policy, and financial markets."
                ),
                taxonomy_version="v1-provisional",
                active=True,
            )
            session.add(sector)
            await session.flush()
        existing_source_id = await session.scalar(
            select(NewsSource.id).where(NewsSource.feed_url.in_(tuple(feed_urls.values())))
        )
        if existing_source_id is not None:
            pytest.fail(
                "The isolated test database already contains a source for one of this "
                "harness's feed URLs; a prior run may have failed before cleanup."
            )
        for key in keys:
            source_id = source_ids[key]
            poll_id = poll_ids[key]
            item_id = item_ids[key]
            assignment = assignments[key]
            publisher = assignment.publisher
            feed_url = feed_urls[key]
            session.add(
                NewsSource(
                    id=source_id,
                    code=f"pgtest_{key}_{source_id.hex}",
                    name=publisher,
                    feed_url=feed_url,
                    source_type=_source_type_for(assignment),
                    permission_status="development_testing_only",
                    permission_notes=(
                        "igen-pgtest isolated local fixture; not approved for production "
                        "or republication."
                    ),
                    article_extraction_permission_status="unknown",
                    article_text_retention_permission_status="unknown",
                    environment_scope="local",
                    enabled=True,
                    source_tags=["igen-pgtest"],
                    health_status="healthy",
                )
            )
            session.add(
                NewsSourceSector(
                    source_id=source_id,
                    sector_slug="finance-banking",
                    mapping_status="reviewed",
                    provenance="igen-pgtest isolated PostgreSQL harness",
                )
            )
            session.add(
                PollRun(
                    id=poll_id,
                    source_id=source_id,
                    feed_url=feed_url,
                    trigger="manual_test",
                    status="succeeded",
                    started_at=now,
                    completed_at=now,
                    parsed_item_count=1,
                    stored_item_count=1,
                )
            )
            session.add(
                RSSItem(
                    id=item_id,
                    source_id=source_id,
                    poll_run_id=poll_id,
                    feed_url=feed_url,
                    item_url=f"https://igen-pgtest.invalid/{key}/{item_id}",
                    guid=f"igen-pgtest-{key}-{item_id}",
                    headline=f"{publisher} reports an RBI banking policy update",
                    summary=(
                        f"{publisher} reports that the Reserve Bank of India announced a "
                        "banking policy update. This is isolated PostgreSQL test evidence."
                    ),
                    published_at=now,
                    fetched_at=now,
                    raw_payload={
                        "fixture": "igen-pgtest",
                        "nested": {"values": [1, 2, 3]},
                    },
                    dedupe_keys=["igen-pgtest"],
                    duplicate_reasons=[],
                    age_policy_status="within_maximum_age",
                    processing_eligible=True,
                )
            )
        await session.commit()
    return feed_urls


@asynccontextmanager
async def _finance_fixture(
    pg_harness: _PgHarness,
    *,
    organization_start_index: int,
) -> AsyncIterator[_FinanceFixture]:
    keys = ("anchor", "member", "third", "rejected")
    source_ids = {key: uuid4() for key in keys}
    poll_ids = {key: uuid4() for key in keys}
    item_ids = {key: uuid4() for key in keys}
    created_cluster_ids: set[UUID] = set()
    now = datetime(2026, 11, 1, 10, tzinfo=timezone.utc)
    try:
        feed_urls = await _seed_finance(
            pg_harness,
            source_ids=source_ids,
            poll_ids=poll_ids,
            item_ids=item_ids,
            now=now,
            organization_start_index=organization_start_index,
        )
        yield _FinanceFixture(
            harness=pg_harness,
            source_ids=source_ids,
            poll_ids=poll_ids,
            item_ids=item_ids,
            feed_urls=feed_urls,
            now=now,
            created_cluster_ids=created_cluster_ids,
        )
    finally:
        await _cleanup(
            pg_harness.session_factory,
            source_ids=source_ids,
            poll_ids=poll_ids,
            item_ids=item_ids,
            created_cluster_ids=created_cluster_ids,
        )


@pytest_asyncio.fixture
async def pg_finance(pg_harness: _PgHarness) -> AsyncIterator[_FinanceFixture]:
    async with _finance_fixture(pg_harness, organization_start_index=0) as fixture:
        yield fixture


@pytest_asyncio.fixture
async def pg_finance_constraints(
    pg_harness: _PgHarness,
) -> AsyncIterator[_FinanceFixture]:
    async with _finance_fixture(pg_harness, organization_start_index=4) as fixture:
        yield fixture


async def _cleanup(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    source_ids: dict[str, UUID],
    poll_ids: dict[str, UUID],
    item_ids: dict[str, UUID],
    created_cluster_ids: set[UUID],
) -> None:
    """Delete only rows created by this fixture, including only its own clusters."""
    sources = set(source_ids.values())
    polls = set(poll_ids.values())
    items = set(item_ids.values())
    cluster_ids = set(created_cluster_ids)
    async with session_factory() as session:
        async with session.begin():
            proposal_ids = set(
                (
                    await session.scalars(
                        select(StoryClusterProposal.id).where(
                            StoryClusterProposal.rss_item_id.in_(items)
                        )
                    )
                ).all()
            )
            decision_ids = set(
                (
                    await session.scalars(
                        select(StoryClusterDecision.id).where(
                            or_(
                                StoryClusterDecision.proposal_id.in_(proposal_ids),
                                StoryClusterDecision.rss_item_id.in_(items),
                            )
                        )
                    )
                ).all()
            )
            run_ids = set(
                (
                    await session.scalars(
                        select(AIWorkflowRun.id).where(
                            or_(
                                AIWorkflowRun.rss_item_id.in_(items),
                                AIWorkflowRun.source_id.in_(sources),
                            )
                        )
                    )
                ).all()
            )
            draft_ids = set(
                (
                    await session.scalars(
                        select(AIDraftVersion.id).where(
                            AIDraftVersion.run_id.in_(run_ids)
                        )
                    )
                ).all()
            )
            evidence_ids = set(
                (
                    await session.scalars(
                        select(AIWorkflowEvidence.id).where(
                            AIWorkflowEvidence.run_id.in_(run_ids)
                        )
                    )
                ).all()
            )
            claim_ids = set(
                (
                    await session.scalars(
                        select(AIDraftClaim.id).where(
                            AIDraftClaim.draft_version_id.in_(draft_ids)
                        )
                    )
                ).all()
            )
            await session.execute(
                delete(AIDraftClaimEvidence).where(
                    or_(
                        AIDraftClaimEvidence.claim_id.in_(claim_ids),
                        AIDraftClaimEvidence.evidence_id.in_(evidence_ids),
                    )
                )
            )
            await session.execute(
                delete(AIEditorialFinding).where(
                    or_(
                        AIEditorialFinding.draft_version_id.in_(draft_ids),
                        AIEditorialFinding.claim_id.in_(claim_ids),
                    )
                )
            )
            await session.execute(
                delete(AIDraftClaim).where(AIDraftClaim.id.in_(claim_ids))
            )
            await session.execute(
                delete(AIDraftVersion).where(AIDraftVersion.id.in_(draft_ids))
            )
            await session.execute(
                delete(AIWorkflowEvidence).where(
                    AIWorkflowEvidence.id.in_(evidence_ids)
                )
            )
            await session.execute(
                delete(AIWorkflowStep).where(AIWorkflowStep.run_id.in_(run_ids))
            )
            await session.execute(
                delete(AIWorkflowRun).where(AIWorkflowRun.id.in_(run_ids))
            )
            await session.execute(
                delete(StoryClusterMembership).where(
                    or_(
                        StoryClusterMembership.cluster_id.in_(cluster_ids),
                        StoryClusterMembership.rss_item_id.in_(items),
                    )
                )
            )
            await session.execute(
                delete(StoryClusterDecisionEvidence).where(
                    or_(
                        StoryClusterDecisionEvidence.decision_id.in_(decision_ids),
                        StoryClusterDecisionEvidence.rss_item_id.in_(items),
                    )
                )
            )
            await session.execute(
                delete(StoryClusterDecision).where(
                    StoryClusterDecision.id.in_(decision_ids)
                )
            )
            await session.execute(
                delete(StoryClusterProposalEvidence).where(
                    or_(
                        StoryClusterProposalEvidence.proposal_id.in_(proposal_ids),
                        StoryClusterProposalEvidence.rss_item_id.in_(items),
                    )
                )
            )
            await session.execute(
                delete(StoryClusterProposal).where(
                    StoryClusterProposal.id.in_(proposal_ids)
                )
            )
            await session.execute(
                delete(StoryCluster).where(StoryCluster.id.in_(cluster_ids))
            )
            await session.execute(
                delete(NewsSourceSector).where(NewsSourceSector.source_id.in_(sources))
            )
            await session.execute(delete(RSSItem).where(RSSItem.id.in_(items)))
            await session.execute(delete(PollRun).where(PollRun.id.in_(polls)))
            await session.execute(
                delete(NewsSource).where(NewsSource.id.in_(sources))
            )


def _evidence(item_id: UUID, *fields: str) -> tuple[EvidenceReference, ...]:
    return tuple(EvidenceReference(item_id, field) for field in fields)


def _assert_integrity_constraint(error: IntegrityError, expected: str) -> None:
    orig = error.orig
    constraint_name = getattr(orig, "constraint_name", None)
    if constraint_name is None:
        cause = getattr(orig, "__cause__", None)
        constraint_name = getattr(cause, "constraint_name", None)
    actual = str(constraint_name or orig)
    if expected not in actual:
        pytest.fail(
            f"Expected PostgreSQL constraint {expected!r} to reject the row, got {actual!r}."
        )


@pytest.mark.asyncio
async def test_pg_finance_cluster_acceptance_rejection_and_review_held_generation(
    pg_finance: _FinanceFixture,
) -> None:
    harness = pg_finance.harness
    session_factory = harness.session_factory
    settings = harness.settings
    anchor_id = pg_finance.item_ids["anchor"]
    member_id = pg_finance.item_ids["member"]
    third_id = pg_finance.item_ids["third"]
    rejected_id = pg_finance.item_ids["rejected"]
    nonce = uuid4().hex

    anchor_propose_key = f"igen-pgtest-propose-anchor-{nonce}"
    anchor_reason = "PG test: confirm the anchor observation starts the Finance cluster."
    anchor_evidence = _evidence(anchor_id, "headline", "summary")
    async with session_factory() as session:
        service = StoryClusterService(SQLAlchemyStoryClusterStore(session))
        anchor_proposal = await service.propose_membership(
            anchor_id,
            actor_reference="editor:igen-pgtest",
            reason=anchor_reason,
            idempotency_key=anchor_propose_key,
            evidence=anchor_evidence,
        )
        anchor_proposal_id = anchor_proposal.id
        cluster_id = anchor_proposal.proposed_cluster_id
        pg_finance.created_cluster_ids.add(cluster_id)
    assert isinstance(anchor_proposal_id, UUID)
    assert isinstance(cluster_id, UUID)

    async with session_factory() as session:
        service = StoryClusterService(SQLAlchemyStoryClusterStore(session))
        repeated_proposal = await service.propose_membership(
            anchor_id,
            actor_reference="editor:igen-pgtest",
            reason=anchor_reason,
            idempotency_key=anchor_propose_key,
            evidence=anchor_evidence,
        )
        assert repeated_proposal.id == anchor_proposal_id
    async with session_factory() as session:
        service = StoryClusterService(SQLAlchemyStoryClusterStore(session))
        with pytest.raises(ClusterDecisionConflict, match="different proposal"):
            await service.propose_membership(
                anchor_id,
                actor_reference="editor:igen-pgtest",
                reason="PG test: conflicting reuse of the proposal key.",
                idempotency_key=anchor_propose_key,
                evidence=anchor_evidence,
            )

    anchor_accept_key = f"igen-pgtest-accept-anchor-{nonce}"
    anchor_accept_reason = "PG test: editor confirms the anchor membership."
    async with session_factory() as session:
        service = StoryClusterService(SQLAlchemyStoryClusterStore(session))
        accepted = await service.accept_membership(
            anchor_proposal_id,
            actor_reference="editor:igen-pgtest",
            reason=anchor_accept_reason,
            idempotency_key=anchor_accept_key,
        )
        anchor_decision_id = accepted.decision_id
        assert accepted.operation == "membership_accepted"
        assert accepted.cluster_id == cluster_id
    assert isinstance(anchor_decision_id, UUID)

    async with session_factory() as session:
        service = StoryClusterService(SQLAlchemyStoryClusterStore(session))
        repeated_accept = await service.accept_membership(
            anchor_proposal_id,
            actor_reference="editor:igen-pgtest",
            reason=anchor_accept_reason,
            idempotency_key=anchor_accept_key,
        )
        assert repeated_accept.decision_id == anchor_decision_id
    async with session_factory() as session:
        service = StoryClusterService(SQLAlchemyStoryClusterStore(session))
        with pytest.raises(ClusterDecisionConflict, match="terminal"):
            await service.accept_membership(
                anchor_proposal_id,
                actor_reference="editor:igen-pgtest",
                reason="PG test: conflicting second acceptance.",
                idempotency_key=f"igen-pgtest-accept-anchor-again-{nonce}",
            )
    async with session_factory() as session:
        service = StoryClusterService(SQLAlchemyStoryClusterStore(session))
        with pytest.raises(
            ClusterDecisionConflict,
            match="already has confirmed cluster membership",
        ):
            await service.propose_membership(
                anchor_id,
                actor_reference="editor:igen-pgtest",
                reason="PG test: duplicate proposal after acceptance.",
                idempotency_key=f"igen-pgtest-duplicate-anchor-{nonce}",
                evidence=anchor_evidence,
            )

    async with session_factory() as session:
        session.add(
            StoryClusterMembership(
                id=uuid4(),
                cluster_id=cluster_id,
                rss_item_id=anchor_id,
                status="active",
                created_by_decision_id=anchor_decision_id,
                joined_at=pg_finance.now,
            )
        )
        with pytest.raises(IntegrityError) as error:
            await session.flush()
        _assert_integrity_constraint(
            error.value, "uq_story_cluster_memberships_active_rss_item"
        )
        await session.rollback()
    async with session_factory() as session:
        active_count = await session.scalar(
            select(func.count())
            .select_from(StoryClusterMembership)
            .where(
                StoryClusterMembership.rss_item_id == anchor_id,
                StoryClusterMembership.status == "active",
            )
        )
    assert active_count == 1

    member_propose_key = f"igen-pgtest-propose-member-{nonce}"
    member_evidence = (
        *_evidence(member_id, "headline", "summary"),
        *_evidence(anchor_id, "headline", "summary"),
    )
    async with session_factory() as session:
        service = StoryClusterService(SQLAlchemyStoryClusterStore(session))
        member_proposal = await service.propose_membership(
            member_id,
            target_cluster_id=cluster_id,
            actor_reference="editor:igen-pgtest",
            reason="PG test: second publisher reports the same Finance story.",
            idempotency_key=member_propose_key,
            evidence=member_evidence,
        )
        member_proposal_id = member_proposal.id
    async with session_factory() as session:
        service = StoryClusterService(SQLAlchemyStoryClusterStore(session))
        accepted_member = await service.accept_membership(
            member_proposal_id,
            actor_reference="editor:igen-pgtest",
            reason="PG test: editor confirms the second publisher membership.",
            idempotency_key=f"igen-pgtest-accept-member-{nonce}",
        )
        assert accepted_member.cluster_id == cluster_id

    third_evidence = (
        *_evidence(third_id, "headline", "summary"),
        *_evidence(anchor_id, "headline", "summary"),
        *_evidence(member_id, "headline", "summary"),
    )
    async with session_factory() as session:
        service = StoryClusterService(SQLAlchemyStoryClusterStore(session))
        third_proposal = await service.propose_membership(
            third_id,
            target_cluster_id=cluster_id,
            actor_reference="editor:igen-pgtest",
            reason="PG test: third publisher reports the same Finance story.",
            idempotency_key=f"igen-pgtest-propose-third-{nonce}",
            evidence=third_evidence,
        )
        third_proposal_id = third_proposal.id
    async with session_factory() as session:
        service = StoryClusterService(SQLAlchemyStoryClusterStore(session))
        accepted_third = await service.accept_membership(
            third_proposal_id,
            actor_reference="editor:igen-pgtest",
            reason="PG test: editor confirms the third publisher membership.",
            idempotency_key=f"igen-pgtest-accept-third-{nonce}",
        )
        assert accepted_third.cluster_id == cluster_id

    rejected_evidence = (
        *_evidence(rejected_id, "headline", "summary"),
        *_evidence(anchor_id, "headline", "summary"),
        *_evidence(member_id, "headline", "summary"),
        *_evidence(third_id, "headline", "summary"),
    )
    async with session_factory() as session:
        service = StoryClusterService(SQLAlchemyStoryClusterStore(session))
        rejected_proposal = await service.propose_membership(
            rejected_id,
            target_cluster_id=cluster_id,
            actor_reference="editor:igen-pgtest",
            reason="PG test: fourth observation is proposed for explicit rejection.",
            idempotency_key=f"igen-pgtest-propose-rejected-{nonce}",
            evidence=rejected_evidence,
        )
        rejected_proposal_id = rejected_proposal.id
    reject_key = f"igen-pgtest-reject-{nonce}"
    reject_reason = "PG test: editor rejects the fourth observation."
    async with session_factory() as session:
        service = StoryClusterService(SQLAlchemyStoryClusterStore(session))
        rejected = await service.reject_relationship(
            rejected_proposal_id,
            actor_reference="editor:igen-pgtest",
            reason=reject_reason,
            idempotency_key=reject_key,
        )
        assert rejected.operation == "relationship_rejected"
        assert rejected.cluster_id is None
        reject_decision_id = rejected.decision_id
    async with session_factory() as session:
        service = StoryClusterService(SQLAlchemyStoryClusterStore(session))
        repeated_reject = await service.reject_relationship(
            rejected_proposal_id,
            actor_reference="editor:igen-pgtest",
            reason=reject_reason,
            idempotency_key=reject_key,
        )
        assert repeated_reject.decision_id == reject_decision_id
    async with session_factory() as session:
        service = StoryClusterService(SQLAlchemyStoryClusterStore(session))
        with pytest.raises(ClusterDecisionConflict, match="terminal"):
            await service.reject_relationship(
                rejected_proposal_id,
                actor_reference="editor:igen-pgtest",
                reason="PG test: conflicting second rejection.",
                idempotency_key=f"igen-pgtest-reject-again-{nonce}",
            )
    async with session_factory() as session:
        service = StoryClusterService(SQLAlchemyStoryClusterStore(session))
        with pytest.raises(ClusterDecisionConflict, match="terminal"):
            await service.accept_membership(
                rejected_proposal_id,
                actor_reference="editor:igen-pgtest",
                reason="PG test: acceptance after rejection must fail.",
                idempotency_key=f"igen-pgtest-accept-rejected-{nonce}",
            )

    async with session_factory() as session:
        proposal_rows = list(
            (
                await session.scalars(
                    select(StoryClusterProposal).where(
                        StoryClusterProposal.rss_item_id.in_(
                            (anchor_id, member_id, rejected_id)
                        )
                    )
                )
            ).all()
        )
        active_members = list(
            (
                await session.scalars(
                    select(StoryClusterMembership).where(
                        StoryClusterMembership.cluster_id == cluster_id,
                        StoryClusterMembership.status == "active",
                    )
                )
            ).all()
        )
        rejected_membership_count = await session.scalar(
            select(func.count())
            .select_from(StoryClusterMembership)
            .where(
                StoryClusterMembership.rss_item_id == rejected_id,
                StoryClusterMembership.status == "active",
            )
        )
        cluster = await session.get(StoryCluster, cluster_id)
    assert cluster is not None and cluster.status == "active"
    assert cluster.created_at.tzinfo is not None
    assert {row.rss_item_id for row in active_members} == {
        anchor_id,
        member_id,
        third_id,
    }
    assert all(row.joined_at.tzinfo is not None for row in active_members)
    assert all(row.created_at.tzinfo is not None for row in proposal_rows)
    assert rejected_membership_count == 0
    proposal_status = {row.id: row.status for row in proposal_rows}
    assert proposal_status[anchor_proposal_id] == "accepted"
    assert proposal_status[member_proposal_id] == "accepted"
    assert proposal_status[rejected_proposal_id] == "rejected"

    repository = SQLAlchemyAIWorkflowRepository(
        session_factory,
        publisher_registry=_verified_finance_registry(
            "rbi.org.in",
            "economictimes.indiatimes.com",
            "thehindubusinessline.com",
        ),
    )
    authorizer = SQLAlchemyMultiSourceEligibilityAuthorizer(repository, settings)
    context = await repository.load_multi_source_context(anchor_id, settings)
    assert context.story_cluster_id == cluster_id
    assert {item.rss_item_id for item in context.observations} == {
        anchor_id,
        member_id,
        third_id,
    }
    assert context.excluded_observations == ()
    runner = _MockFinanceRunner(
        article=_finance_multisource_article(context, include_key_development=True)
    )
    service = MultiSourceFinanceWorkflowService(
        repository, runner, settings, authorizer
    )
    result = await service.run(anchor_id, sector_slug="finance-banking")
    assert result.status == "needs_review"
    assert runner.profile is not None
    assert runner.profile.sector_slug == "finance-banking"

    async with session_factory() as session:
        run = await session.get(AIWorkflowRun, result.run_id)
        draft = await session.scalar(
            select(AIDraftVersion).where(AIDraftVersion.run_id == result.run_id)
        )
        assert run is not None and run.status == "needs_review"
        assert draft is not None and draft.status == "needs_review"
        claims = list(
            (
                await session.scalars(
                    select(AIDraftClaim).where(
                        AIDraftClaim.draft_version_id == draft.id
                    )
                )
            ).all()
        )
        links = list(
            (
                await session.scalars(
                    select(AIDraftClaimEvidence).where(
                        AIDraftClaimEvidence.claim_id.in_(
                            [claim.id for claim in claims]
                        )
                    )
                )
            ).all()
        )
        evidence = list(
            (
                await session.scalars(
                    select(AIWorkflowEvidence).where(
                        AIWorkflowEvidence.run_id == result.run_id
                    )
                )
            ).all()
        )
        findings = list(
            (
                await session.scalars(
                    select(AIEditorialFinding).where(
                        AIEditorialFinding.draft_version_id == draft.id
                    )
                )
            ).all()
        )
        steps = list(
            (
                await session.scalars(
                    select(AIWorkflowStep).where(
                        AIWorkflowStep.run_id == result.run_id
                    )
                )
            ).all()
        )
        anchor_source = await session.get(
            NewsSource, pg_finance.source_ids["anchor"]
        )
        anchor_item = await session.get(RSSItem, anchor_id)
        sources = list(
            (
                await session.scalars(
                    select(NewsSource).where(
                        NewsSource.id.in_(tuple(pg_finance.source_ids.values()))
                    )
                )
            ).all()
        )
    assert isinstance(run.id, UUID)
    assert isinstance(draft.id, UUID)
    assert run.id == result.run_id
    assert draft.run_id == result.run_id
    assert draft.version == 1
    assert len(evidence) == 6
    assert isinstance(evidence[0].id, UUID)
    assert run.workflow_name == MultiSourceFinanceWorkflowService.WORKFLOW_NAME == "confirmed_cluster_multisource_article"
    assert run.workflow_version == MultiSourceFinanceWorkflowService.WORKFLOW_VERSION == "1.0.0"
    assert MultiSourceFinanceWorkflowService.RETIRED is True
    assert is_current_generation_run(run) is False
    assert is_historical_multisource_run(run) is True
    assert run.requested_sector_slug == "finance-banking"
    assert set(run.source_snapshot) == {
        "kind",
        "sector_slug",
        "selection_manifest",
        "selection_manifest_sha256",
        "publisher_independence",
    }
    assert run.source_snapshot["kind"] == "confirmed_cluster_multi_source_rss"
    assert run.source_snapshot["sector_slug"] == "finance-banking"
    independence = run.source_snapshot["publisher_independence"]
    assert independence["status"] == "verified"
    assert independence["verified_organization_count"] == 3
    assert independence["minimum_required"] == 3
    manifest = run.source_snapshot["selection_manifest"]
    assert isinstance(manifest, dict)
    assert manifest == context.selection_manifest()
    assert run.source_snapshot["selection_manifest_sha256"] == context.selection_manifest_sha256()
    assert len(run.source_snapshot["selection_manifest_sha256"]) == 64
    assert manifest["context_id"] == str(result.run_id)
    assert manifest["story_cluster_id"] == str(cluster_id)
    assert manifest["anchor_rss_item_id"] == str(anchor_id)
    assert [item["rss_item_id"] for item in manifest["observations"]] == [
        str(item.rss_item_id) for item in context.observations
    ]
    assert {item["source_id"] for item in manifest["observations"]} == {
        str(pg_finance.source_ids["anchor"]),
        str(pg_finance.source_ids["member"]),
        str(pg_finance.source_ids["third"]),
    }
    assert {item["rss_item_id"] for item in manifest["memberships"]} == {
        str(anchor_id),
        str(member_id),
        str(third_id),
    }
    assert {item["membership_id"] for item in manifest["memberships"]} == {
        str(row.id) for row in active_members
    }
    assert manifest["excluded_observations"] == []
    assert run.started_at.tzinfo is not None
    assert run.completed_at is not None and run.completed_at.tzinfo is not None
    assert draft.created_at.tzinfo is not None
    assert "UNAPPROVED" in draft.markdown
    assert "PUBLICATION HOLD" in draft.markdown
    context_evidence = {item.id: item for item in context.evidence}
    assert {item.id for item in evidence} == set(context_evidence)
    assert {item.rss_item_id for item in evidence} == {
        anchor_id,
        member_id,
        third_id,
    }
    for row in evidence:
        expected = context_evidence[row.id]
        assert row.run_id == result.run_id
        assert row.source_id == expected.source_id
        assert row.rss_item_id == expected.rss_item_id
        assert row.field_name == expected.field_name
        assert row.value_sha256 == expected.value_sha256
        assert row.publisher == expected.publisher
        assert row.source_url == expected.source_url
        assert row.source_published_at == expected.source_published_at
        assert row.retrieval_method == "retained_rss_observation"
    assert len(claims) == 2
    assert len(links) == 6
    claims_by_ordinal = {claim.ordinal: claim for claim in claims}
    assert set(claims_by_ordinal) == {0, 1}
    assert claims_by_ordinal[0].claim_text == (
        "The retained RSS summaries report an RBI policy update."
    )
    assert claims_by_ordinal[1].claim_text == (
        "The retained reports describe the announced banking policy update."
    )
    assert all(claim.draft_version_id == draft.id for claim in claims)
    assert all(claim.attribution_kind == "inference" for claim in claims)
    assert all(claim.evidence_status == "uncertain" for claim in claims)
    summary_evidence_ids = {
        item.id for item in context.evidence if item.field_name == "summary"
    }
    links_by_claim: dict[UUID, set[UUID]] = {}
    for link in links:
        links_by_claim.setdefault(link.claim_id, set()).add(link.evidence_id)
    assert set(links_by_claim) == {claim.id for claim in claims}
    assert all(ids == summary_evidence_ids for ids in links_by_claim.values())
    assert all(link.evidence_id in set(context_evidence) for link in links)
    assert len(steps) >= 3
    assert all(step.started_at.tzinfo is not None for step in steps)
    assert all(
        step.completed_at is not None and step.completed_at.tzinfo is not None
        for step in steps
    )
    assert any(
        item.code == "multi_source_human_review_required"
        and item.severity == "blocking"
        for item in findings
    )
    assert any(
        item.code == "publisher_independence_verified" and item.severity == "info"
        for item in findings
    )
    assert all(item.created_at.tzinfo is not None for item in findings)
    assert all(
        item.source_published_at is not None
        and item.source_published_at.tzinfo is not None
        for item in evidence
    )
    assert {source.id for source in sources} == set(pg_finance.source_ids.values())
    assert len(sources) == 4
    assert len({source.feed_url for source in sources}) == 4
    source_organizations = {
        _publisher_organization(source.feed_url) for source in sources
    }
    assert None not in source_organizations
    assert len(source_organizations) == 4
    assert all(
        source.permission_status == "development_testing_only" for source in sources
    )
    assert all(source.environment_scope == "local" for source in sources)
    assert all(
        source.article_extraction_permission_status == "unknown" for source in sources
    )
    assert all(
        source.article_text_retention_permission_status == "unknown" for source in sources
    )
    assert anchor_source is not None
    assert anchor_source.permission_status == "development_testing_only"
    assert anchor_source.environment_scope == "local"
    assert anchor_source.article_extraction_permission_status == "unknown"
    assert anchor_source.article_text_retention_permission_status == "unknown"
    assert anchor_source.feed_url == pg_finance.feed_urls["anchor"]
    assert anchor_source.source_tags == ["igen-pgtest"]
    assert anchor_item is not None
    assert anchor_item.source_id == pg_finance.source_ids["anchor"]
    assert anchor_item.poll_run_id == pg_finance.poll_ids["anchor"]
    assert anchor_item.feed_url == pg_finance.feed_urls["anchor"]
    assert anchor_item.raw_payload["nested"]["values"] == [1, 2, 3]
    assert anchor_item.published_at.tzinfo is not None

    async with session_factory() as session:
        session.add(
            AIWorkflowEvidence(
                id=uuid4(),
                run_id=result.run_id,
                source_id=pg_finance.source_ids["anchor"],
                rss_item_id=anchor_id,
                field_name="headline",
                value_sha256="0" * 64,
                retrieval_method="retained_rss_observation",
            )
        )
        with pytest.raises(IntegrityError) as error:
            await session.flush()
        _assert_integrity_constraint(error.value, "uq_ai_workflow_evidence_pointer")
        await session.rollback()
    async with session_factory() as session:
        duplicate_count = await session.scalar(
            select(func.count())
            .select_from(AIWorkflowEvidence)
            .where(
                AIWorkflowEvidence.run_id == result.run_id,
                AIWorkflowEvidence.rss_item_id == anchor_id,
                AIWorkflowEvidence.field_name == "headline",
            )
        )
    assert duplicate_count == 1


@pytest.mark.asyncio
async def test_pg_foreign_keys_unique_constraints_and_rollback(
    pg_finance_constraints: _FinanceFixture,
) -> None:
    session_factory = pg_finance_constraints.harness.session_factory
    anchor_id = pg_finance_constraints.source_ids["anchor"]
    async with session_factory() as session:
        anchor_source = await session.get(NewsSource, anchor_id)
        assert anchor_source is not None
        anchor_code = anchor_source.code
        anchor_feed_url = anchor_source.feed_url

    async with session_factory() as session:
        session.add(
            NewsSourceSector(
                source_id=uuid4(),
                sector_slug="finance-banking",
                mapping_status="reviewed",
                provenance="igen-pgtest invalid foreign key",
            )
        )
        with pytest.raises(IntegrityError) as error:
            await session.flush()
        _assert_integrity_constraint(
            error.value, "fk_news_source_sectors_source_id_news_sources"
        )
        await session.rollback()
    async with session_factory() as session:
        anchor_mapping = await session.get(
            NewsSourceSector, (anchor_id, "finance-banking")
        )
    assert anchor_mapping is not None

    duplicate_code_id = uuid4()
    duplicate_code_feed_url = f"https://igen-pgtest.invalid/duplicate-code/{uuid4().hex}"
    async with session_factory() as session:
        session.add(
            NewsSource(
                id=duplicate_code_id,
                code=anchor_code,
                name="Duplicate Code Publisher",
                feed_url=duplicate_code_feed_url,
                source_type="newsroom_rss",
                permission_status="development_testing_only",
                environment_scope="local",
                enabled=True,
                source_tags=["igen-pgtest"],
                health_status="healthy",
            )
        )
        with pytest.raises(IntegrityError) as error:
            await session.flush()
        _assert_integrity_constraint(error.value, "uq_news_sources_code")
        await session.rollback()

    duplicate_feed_id = uuid4()
    duplicate_feed_code = f"pgtest_duplicate_feed_{uuid4().hex}"
    async with session_factory() as session:
        session.add(
            NewsSource(
                id=duplicate_feed_id,
                code=duplicate_feed_code,
                name="Duplicate Feed URL Publisher",
                feed_url=anchor_feed_url,
                source_type="newsroom_rss",
                permission_status="development_testing_only",
                environment_scope="local",
                enabled=True,
                source_tags=["igen-pgtest"],
                health_status="healthy",
            )
        )
        with pytest.raises(IntegrityError) as error:
            await session.flush()
        _assert_integrity_constraint(error.value, "uq_news_sources_feed_url")
        await session.rollback()

    async with session_factory() as session:
        persisted_duplicates = list(
            (
                await session.scalars(
                    select(NewsSource.id).where(
                        NewsSource.id.in_((duplicate_code_id, duplicate_feed_id))
                    )
                )
            ).all()
        )
        anchor_after_rollback = await session.get(NewsSource, anchor_id)
    assert persisted_duplicates == []
    assert anchor_after_rollback is not None
    assert anchor_after_rollback.code == anchor_code
    assert anchor_after_rollback.feed_url == anchor_feed_url
