from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Protocol
from uuid import UUID, uuid4

from sqlalchemy import and_, or_, select
from sqlalchemy.dialects.postgresql import insert as postgresql_insert
from sqlalchemy.ext.asyncio import AsyncSession

from india_global_news_api.db.models import ArticleIdentity, ArticleIdentityObservation, RSSItem
from india_global_news_api.rss.dedupe import normalize_url


@dataclass(frozen=True, slots=True)
class ArticleIdentityLinkResult:
    status: str
    article_identity_id: UUID | None
    rss_item_id: UUID
    match_method: str | None
    matched_to_rss_item_id: UUID | None
    normalized_rss_url: str | None


class ArticleIdentityStore(Protocol):
    async def find_observation_link(
        self, rss_item_id: UUID
    ) -> ArticleIdentityObservation | None: ...

    async def find_identity(self, normalized_rss_url: str) -> ArticleIdentity | None: ...

    async def get_or_create_identity(
        self, identity: ArticleIdentity
    ) -> tuple[ArticleIdentity, bool]: ...

    async def add_observation_link(
        self, link: ArticleIdentityObservation
    ) -> tuple[ArticleIdentityObservation, bool]: ...

    async def list_unlinked_observations(
        self,
        *,
        after_fetched_at: datetime | None,
        after_id: UUID | None,
        limit: int,
    ) -> list[RSSItem]: ...


class SQLAlchemyArticleIdentityStore:
    """Session adapter; the caller owns commit/rollback and retry policy."""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def find_observation_link(
        self, rss_item_id: UUID
    ) -> ArticleIdentityObservation | None:
        return await self.session.scalar(
            select(ArticleIdentityObservation).where(
                ArticleIdentityObservation.rss_item_id == rss_item_id
            )
        )

    async def find_identity(self, normalized_rss_url: str) -> ArticleIdentity | None:
        return await self.session.scalar(
            select(ArticleIdentity).where(
                ArticleIdentity.normalized_rss_url == normalized_rss_url
            )
        )

    async def get_or_create_identity(
        self, identity: ArticleIdentity
    ) -> tuple[ArticleIdentity, bool]:
        # Flush the pending RSSItem first because ArticleIdentity.origin_rss_item_id
        # references it. The unique URL insert is conflict-safe across pollers.
        await self.session.flush()
        statement = (
            postgresql_insert(ArticleIdentity)
            .values(
                id=identity.id,
                normalized_rss_url=identity.normalized_rss_url,
                origin_rss_item_id=identity.origin_rss_item_id,
                created_at=identity.created_at,
            )
            .on_conflict_do_nothing(
                constraint="uq_article_identities_normalized_rss_url"
            )
            .returning(ArticleIdentity.id)
        )
        inserted_id = await self.session.scalar(statement)
        persisted = await self.find_identity(identity.normalized_rss_url)
        if persisted is None:
            raise RuntimeError("Article identity insert was not visible in its transaction.")
        return persisted, inserted_id is not None

    async def add_observation_link(
        self, link: ArticleIdentityObservation
    ) -> tuple[ArticleIdentityObservation, bool]:
        statement = (
            postgresql_insert(ArticleIdentityObservation)
            .values(
                id=link.id,
                article_identity_id=link.article_identity_id,
                rss_item_id=link.rss_item_id,
                match_method=link.match_method,
                matched_to_rss_item_id=link.matched_to_rss_item_id,
            )
            .on_conflict_do_nothing(
                constraint="uq_article_identity_observations_rss_item"
            )
            .returning(ArticleIdentityObservation.id)
        )
        inserted_id = await self.session.scalar(statement)
        persisted = await self.find_observation_link(link.rss_item_id)
        if persisted is None:
            raise RuntimeError("Article observation link was not visible in its transaction.")
        return persisted, inserted_id is not None

    async def list_unlinked_observations(
        self,
        *,
        after_fetched_at: datetime | None,
        after_id: UUID | None,
        limit: int,
    ) -> list[RSSItem]:
        statement = (
            select(RSSItem)
            .outerjoin(
                ArticleIdentityObservation,
                ArticleIdentityObservation.rss_item_id == RSSItem.id,
            )
            .where(ArticleIdentityObservation.id.is_(None))
            .order_by(RSSItem.fetched_at, RSSItem.id)
            .limit(limit)
        )
        if after_fetched_at is not None and after_id is not None:
            statement = statement.where(
                or_(
                    RSSItem.fetched_at > after_fetched_at,
                    and_(RSSItem.fetched_at == after_fetched_at, RSSItem.id > after_id),
                )
            )
        return list(await self.session.scalars(statement))


@dataclass(frozen=True, slots=True)
class ArticleIdentityBackfillSummary:
    scanned_observation_count: int
    linked_observation_count: int
    skipped_missing_url_count: int
    skipped_invalid_url_count: int
    already_linked_count: int


async def link_rss_observation(
    store: ArticleIdentityStore,
    observation: RSSItem,
    *,
    now: datetime | None = None,
) -> ArticleIdentityLinkResult:
    """Link one retained RSS observation by normalized feed URL only.

    This records article-reference identity, not event identity. It neither
    fetches the item URL nor claims to have extracted or compared article text.
    """

    if observation.id is None:
        raise ValueError("RSS observation must have a stable ID before identity linking.")
    normalized_rss_url = normalize_url(observation.item_url)
    if normalized_rss_url is None:
        return ArticleIdentityLinkResult(
            status=(
                "unlinked_missing_url"
                if observation.item_url is None or not observation.item_url.strip()
                else "unlinked_invalid_url"
            ),
            article_identity_id=None,
            rss_item_id=observation.id,
            match_method=None,
            matched_to_rss_item_id=None,
            normalized_rss_url=None,
        )

    existing_link = await store.find_observation_link(observation.id)
    if existing_link is not None:
        return ArticleIdentityLinkResult(
            status="already_linked",
            article_identity_id=existing_link.article_identity_id,
            rss_item_id=observation.id,
            match_method=existing_link.match_method,
            matched_to_rss_item_id=existing_link.matched_to_rss_item_id,
            normalized_rss_url=normalized_rss_url,
        )

    candidate_identity = ArticleIdentity(
        id=uuid4(),
        normalized_rss_url=normalized_rss_url,
        origin_rss_item_id=observation.id,
        created_at=now or datetime.now(timezone.utc),
    )
    identity, is_origin = await store.get_or_create_identity(candidate_identity)

    if is_origin:
        match_method = "identity_origin"
        matched_to_rss_item_id = None
    else:
        match_method = "normalized_rss_url"
        matched_to_rss_item_id = identity.origin_rss_item_id

    link = ArticleIdentityObservation(
        id=uuid4(),
        article_identity_id=identity.id,
        rss_item_id=observation.id,
        match_method=match_method,
        matched_to_rss_item_id=matched_to_rss_item_id,
    )
    persisted_link, inserted = await store.add_observation_link(link)
    if not inserted:
        return ArticleIdentityLinkResult(
            status="already_linked",
            article_identity_id=persisted_link.article_identity_id,
            rss_item_id=observation.id,
            match_method=persisted_link.match_method,
            matched_to_rss_item_id=persisted_link.matched_to_rss_item_id,
            normalized_rss_url=normalized_rss_url,
        )
    return ArticleIdentityLinkResult(
        status="linked",
        article_identity_id=identity.id,
        rss_item_id=observation.id,
        match_method=match_method,
        matched_to_rss_item_id=matched_to_rss_item_id,
        normalized_rss_url=normalized_rss_url,
    )


async def backfill_rss_observation_identities(
    store: ArticleIdentityStore,
    *,
    batch_size: int = 500,
) -> ArticleIdentityBackfillSummary:
    """Link prior RSS observations without committing or fetching external URLs.

    Only observations with a valid normalized HTTP(S) item URL receive an
    identity. Invalid or absent URLs remain retained and source-linked in
    ``rss_items`` and are counted as skipped. Re-running the backfill creates
    no duplicate identities or observation links.
    """

    if batch_size < 1:
        raise ValueError("batch_size must be at least one.")

    scanned = 0
    linked = 0
    skipped_missing_url = 0
    skipped_invalid_url = 0
    already_linked = 0
    last_fetched_at: datetime | None = None
    last_id: UUID | None = None
    while True:
        batch = await store.list_unlinked_observations(
            after_fetched_at=last_fetched_at,
            after_id=last_id,
            limit=batch_size,
        )
        if not batch:
            break
        for observation in batch:
            scanned += 1
            result = await link_rss_observation(store, observation)
            if result.status == "linked":
                linked += 1
            elif result.status == "unlinked_missing_url":
                skipped_missing_url += 1
            elif result.status == "unlinked_invalid_url":
                skipped_invalid_url += 1
            elif result.status == "already_linked":
                already_linked += 1
        last_fetched_at = batch[-1].fetched_at
        last_id = batch[-1].id

    return ArticleIdentityBackfillSummary(
        scanned_observation_count=scanned,
        linked_observation_count=linked,
        skipped_missing_url_count=skipped_missing_url,
        skipped_invalid_url_count=skipped_invalid_url,
        already_linked_count=already_linked,
    )
