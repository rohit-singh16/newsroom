from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Protocol
from uuid import UUID, uuid4

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from india_global_news_api.core.config import Settings
from india_global_news_api.db.models import (
    ArticleExtractionAttempt,
    ArticleIdentity,
    ArticleIdentityObservation,
    NewsSource,
    RSSItem,
)
from india_global_news_api.extraction.content import (
    ArticleTextExtractor,
    ExtractorUnavailable,
    TrafilaturaTextExtractor,
    fingerprint_extracted_text,
    normalize_extracted_text,
)
from india_global_news_api.extraction.fetch import ArticlePageFetchError, ArticlePageFetcher
from india_global_news_api.rss.dedupe import normalize_url
from india_global_news_api.rss.fetch import SafeFetchError
from india_global_news_api.rss.policy import authorize_article_extraction

logger = logging.getLogger("india_global_news_api.extraction.service")


@dataclass(frozen=True, slots=True)
class ExtractionContext:
    observation: RSSItem
    source: NewsSource
    identity: ArticleIdentity | None


@dataclass(frozen=True, slots=True)
class ExtractionSourcePolicy:
    enabled: bool
    permission_status: str
    environment_scope: str
    article_extraction_permission_status: str


@dataclass(slots=True)
class ExtractionAttemptState:
    id: UUID
    rss_item_id: UUID
    article_identity_id: UUID | None
    requested_url: str | None
    requested_at: datetime
    status: str
    extractor: str
    extractor_version: str | None
    article_extraction_permission_status: str
    text_retention_permission_status: str
    final_url: str | None = None
    fetched_at: datetime | None = None
    http_status: int | None = None
    content_type: str | None = None
    extracted_text: str | None = None
    text_fingerprint: str | None = None
    text_retained: bool = False
    failure_code: str | None = None
    failure_detail: str | None = None
    duration_ms: int | None = None


@dataclass(frozen=True, slots=True)
class ExtractionSummary:
    attempt_id: UUID
    rss_item_id: UUID
    article_identity_id: UUID | None
    status: str
    requested_url: str | None
    final_url: str | None
    fetched_at: datetime | None
    http_status: int | None
    content_type: str | None
    extractor: str
    extractor_version: str | None
    text_fingerprint: str | None
    text_retained: bool
    failure_code: str | None


class ExtractionStore(Protocol):
    async def get_context(self, rss_item_id: UUID) -> ExtractionContext | None: ...

    async def create_attempt(self, attempt: ExtractionAttemptState) -> None: ...

    async def update_attempt(self, attempt: ExtractionAttemptState) -> None: ...


class SQLAlchemyArticleExtractionStore:
    """Session adapter that commits the attempt before network work and its outcome after."""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def get_context(self, rss_item_id: UUID) -> ExtractionContext | None:
        statement = (
            select(RSSItem, NewsSource, ArticleIdentity)
            .join(NewsSource, NewsSource.id == RSSItem.source_id)
            .outerjoin(
                ArticleIdentityObservation,
                ArticleIdentityObservation.rss_item_id == RSSItem.id,
            )
            .outerjoin(
                ArticleIdentity,
                ArticleIdentity.id == ArticleIdentityObservation.article_identity_id,
            )
            .where(RSSItem.id == rss_item_id)
        )
        row = (await self.session.execute(statement)).one_or_none()
        if row is None:
            return None
        observation, source, identity = row
        return ExtractionContext(observation=observation, source=source, identity=identity)

    async def create_attempt(self, attempt: ExtractionAttemptState) -> None:
        self.session.add(
            ArticleExtractionAttempt(
                id=attempt.id,
                rss_item_id=attempt.rss_item_id,
                article_identity_id=attempt.article_identity_id,
                requested_url=attempt.requested_url,
                requested_at=attempt.requested_at,
                status=attempt.status,
                extractor=attempt.extractor,
                extractor_version=attempt.extractor_version,
                article_extraction_permission_status=(
                    attempt.article_extraction_permission_status
                ),
                text_retention_permission_status=attempt.text_retention_permission_status,
            )
        )
        await self.session.commit()

    async def update_attempt(self, attempt: ExtractionAttemptState) -> None:
        persisted = await self.session.get(ArticleExtractionAttempt, attempt.id)
        if persisted is None:
            raise RuntimeError("Extraction attempt disappeared before result persistence.")
        for field_name in (
            "status",
            "final_url",
            "fetched_at",
            "http_status",
            "content_type",
            "extractor_version",
            "extracted_text",
            "text_fingerprint",
            "text_retained",
            "failure_code",
            "failure_detail",
            "duration_ms",
        ):
            setattr(persisted, field_name, getattr(attempt, field_name))
        await self.session.commit()


class ArticleObservationNotFoundError(LookupError):
    pass


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _summary(attempt: ExtractionAttemptState) -> ExtractionSummary:
    return ExtractionSummary(
        attempt_id=attempt.id,
        rss_item_id=attempt.rss_item_id,
        article_identity_id=attempt.article_identity_id,
        status=attempt.status,
        requested_url=attempt.requested_url,
        final_url=attempt.final_url,
        fetched_at=attempt.fetched_at,
        http_status=attempt.http_status,
        content_type=attempt.content_type,
        extractor=attempt.extractor,
        extractor_version=attempt.extractor_version,
        text_fingerprint=attempt.text_fingerprint,
        text_retained=attempt.text_retained,
        failure_code=attempt.failure_code,
    )


async def extract_rss_observation_article(
    store: ExtractionStore,
    *,
    rss_item_id: UUID,
    settings: Settings,
    app_env: str | None = None,
    fetcher: ArticlePageFetcher | None = None,
    extractor: ArticleTextExtractor | None = None,
) -> ExtractionSummary:
    """Explicitly extract one RSS-linked article without altering RSS or cluster state."""

    context = await store.get_context(rss_item_id)
    if context is None:
        raise ArticleObservationNotFoundError(f"RSS observation {rss_item_id} was not found.")

    active_extractor = extractor or TrafilaturaTextExtractor()
    identity = context.identity
    observation_id = context.observation.id
    observation_url = context.observation.item_url
    source_policy = ExtractionSourcePolicy(
        enabled=context.source.enabled,
        permission_status=context.source.permission_status,
        environment_scope=context.source.environment_scope,
        article_extraction_permission_status=(
            context.source.article_extraction_permission_status
        ),
    )
    text_retention_permission_status = (
        context.source.article_text_retention_permission_status
    )
    extraction_permission_status = source_policy.article_extraction_permission_status
    requested_url = identity.normalized_rss_url if identity is not None else observation_url
    attempt = ExtractionAttemptState(
        id=uuid4(),
        rss_item_id=observation_id,
        article_identity_id=identity.id if identity is not None else None,
        requested_url=requested_url,
        requested_at=_now(),
        status="running",
        extractor=active_extractor.name,
        extractor_version=active_extractor.version,
        article_extraction_permission_status=extraction_permission_status,
        text_retention_permission_status=text_retention_permission_status,
    )
    started = time.perf_counter()
    await store.create_attempt(attempt)

    authorization = authorize_article_extraction(source_policy, app_env or settings.app_env)
    if not authorization.allowed:
        attempt.status = "blocked"
        attempt.failure_code = authorization.reason or "article_extraction_blocked"
        attempt.failure_detail = "Source policy did not authorize article-page extraction."
        return await _persist_result(store, attempt, started, authorization_status="blocked")

    if identity is None:
        normalized_url = normalize_url(observation_url)
        attempt.status = "failed"
        attempt.failure_code = (
            "missing_article_url"
            if observation_url is None or not observation_url.strip()
            else "invalid_article_url"
        ) if normalized_url is None else "article_identity_missing"
        attempt.failure_detail = "The RSS observation has no linked URL-based article identity."
        return await _persist_result(store, attempt, started, authorization_status="failed")

    active_fetcher = fetcher or ArticlePageFetcher(settings)
    try:
        fetched = await active_fetcher.fetch(identity.normalized_rss_url)
    except ArticlePageFetchError as exc:
        attempt.status = "failed"
        attempt.failure_code = exc.code
        attempt.failure_detail = str(exc)
        attempt.http_status = exc.http_status
        attempt.content_type = exc.content_type
        attempt.final_url = exc.final_url
        attempt.fetched_at = exc.fetched_at
        return await _persist_result(store, attempt, started, authorization_status="failed")
    except SafeFetchError as exc:
        attempt.status = "failed"
        attempt.failure_code = exc.code
        attempt.failure_detail = str(exc)
        return await _persist_result(store, attempt, started, authorization_status="failed")

    attempt.http_status = fetched.http_status
    attempt.content_type = fetched.content_type
    attempt.final_url = fetched.final_url
    attempt.fetched_at = fetched.fetched_at
    try:
        extracted = await asyncio.to_thread(active_extractor.extract, fetched.content)
    except ExtractorUnavailable:
        attempt.status = "failed"
        attempt.failure_code = "extractor_unavailable"
        attempt.failure_detail = "Configured Trafilatura extraction dependency is unavailable."
        return await _persist_result(store, attempt, started, authorization_status="failed")
    except Exception as exc:
        attempt.status = "failed"
        attempt.failure_code = "extractor_error"
        attempt.failure_detail = f"Extractor raised {type(exc).__name__}."
        return await _persist_result(store, attempt, started, authorization_status="failed")

    normalized_text = normalize_extracted_text(extracted)
    if normalized_text is None:
        attempt.status = "failed"
        attempt.failure_code = "empty_extraction"
        attempt.failure_detail = "The page contained no extractable article text."
        return await _persist_result(store, attempt, started, authorization_status="failed")

    attempt.status = "succeeded"
    if text_retention_permission_status == "approved":
        attempt.extracted_text = normalized_text
        attempt.text_fingerprint = fingerprint_extracted_text(normalized_text)
        attempt.text_retained = True
    return await _persist_result(store, attempt, started, authorization_status="succeeded")


async def _persist_result(
    store: ExtractionStore,
    attempt: ExtractionAttemptState,
    started: float,
    *,
    authorization_status: str,
) -> ExtractionSummary:
    attempt.duration_ms = max(0, round((time.perf_counter() - started) * 1000))
    await store.update_attempt(attempt)
    log = logger.info if attempt.status == "succeeded" else logger.warning
    log(
        "article_extraction_%s" % authorization_status,
        extra={
            "extraction_attempt_id": str(attempt.id),
            "rss_item_id": str(attempt.rss_item_id),
            "article_identity_id": (
                str(attempt.article_identity_id) if attempt.article_identity_id else None
            ),
            "status": attempt.status,
            "failure_code": attempt.failure_code,
            "extractor": attempt.extractor,
            "extractor_version": attempt.extractor_version,
            "text_retained": attempt.text_retained,
            "duration_ms": attempt.duration_ms,
        },
    )
    return _summary(attempt)
