from __future__ import annotations

import hashlib
import logging
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from uuid import UUID, uuid4

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from india_global_news_api.core.config import Settings
from india_global_news_api.db.models import NewsSource, PollRun, RSSItem, SourceError
from india_global_news_api.rss.dedupe import (
    ExistingItemIdentity,
    decide_dedupe,
    normalize_url,
)
from india_global_news_api.rss.fetch import RssHttpFetcher, SafeFetchError
from india_global_news_api.rss.parser import FeedParseError, parse_rss
from india_global_news_api.rss.policy import authorize_source_poll
from india_global_news_api.rss.directory_registry import (
    authorize_directory_source_collection,
    directory_blocker_messages,
)
from india_global_news_api.stories.identity import (
    ArticleIdentityStore,
    SQLAlchemyArticleIdentityStore,
    link_rss_observation,
)

logger = logging.getLogger("india_global_news_api.rss.poll")


class _ArticleIdentityLinkFailure(Exception):
    """Marks a failed identity insert so the observation savepoint is rolled back."""


class SourceNotFoundError(LookupError):
    pass


class DirectoryCollectionBlockedError(PermissionError):
    def __init__(self, reasons: tuple[str, ...]) -> None:
        self.reasons = reasons
        self.blockers = directory_blocker_messages(reasons)
        super().__init__("Directory collection is blocked: " + "; ".join(item["code"] for item in self.blockers))


@dataclass(frozen=True, slots=True)
class PollSummary:
    poll_run_id: UUID
    source_id: UUID
    status: str
    http_status: int | None
    parsed_item_count: int
    stored_item_count: int
    stored_observation_count: int
    new_unique_item_count: int
    duplicate_item_count: int
    stale_item_count: int
    error_summary: str | None
    error_code: str | None = None
    retryable: bool = False


def _new_error(
    source_id: UUID,
    poll_run_id: UUID,
    code: str,
    message: str,
    *,
    retryable: bool = False,
    details: dict[str, object] | None = None,
) -> SourceError:
    return SourceError(
        source_id=source_id,
        poll_run_id=poll_run_id,
        error_code=code,
        message=message,
        retryable=retryable,
        details=details or {},
        occurred_at=datetime.now(timezone.utc),
    )


def _age_policy(
    published_at: datetime | None,
    fetched_at: datetime,
    maximum_days: int | None,
) -> str:
    if published_at is None:
        return "unknown"
    if maximum_days is None:
        return "maximum_age_not_configured"
    if published_at.tzinfo is None:
        published_at = published_at.replace(tzinfo=timezone.utc)
    else:
        published_at = published_at.astimezone(timezone.utc)
    if published_at > fetched_at + timedelta(hours=24):
        return "future_timestamp"
    if published_at < fetched_at - timedelta(days=maximum_days):
        return "stale"
    return "within_maximum_age"


async def _recent_canonical_identities(
    session: AsyncSession, source_id: UUID, limit: int
) -> list[ExistingItemIdentity]:
    result = await session.scalars(
        select(RSSItem)
        .where(RSSItem.source_id == source_id, RSSItem.duplicate_of_id.is_(None))
        .order_by(RSSItem.fetched_at.desc())
        .limit(limit)
    )
    return [
        ExistingItemIdentity(
            id=item.id,
            guid=item.guid,
            normalized_url=normalize_url(item.item_url),
            content_hash=item.content_hash,
            normalized_text=item.normalized_text,
        )
        for item in result
    ]


async def _finish_failure(
    session: AsyncSession,
    *,
    source: NewsSource,
    run: PollRun,
    started_clock: float,
    status: str,
    code: str,
    message: str,
    retryable: bool,
    details: dict[str, object] | None = None,
    source_health_status: str = "degraded",
) -> PollSummary:
    completed = datetime.now(timezone.utc)
    run.status = status
    run.completed_at = completed
    run.duration_ms = round((time.perf_counter() - started_clock) * 1000)
    run.error_summary = message
    source.health_status = source_health_status
    source.last_error_summary = message
    session.add(
        _new_error(
            source.id,
            run.id,
            code,
            message,
            retryable=retryable,
            details=details,
        )
    )
    await session.commit()
    logger.warning(
        "rss_poll_failed",
        extra={
            "source_id": str(source.id),
            "poll_run_id": str(run.id),
            "status": status,
            "error_code": code,
            "retryable": retryable,
            "stored_item_count": run.stored_item_count,
            "stored_observation_count": run.stored_item_count,
            "new_unique_item_count": 0,
            "duplicate_item_count": run.duplicate_item_count,
            "stale_item_count": run.stale_item_count,
        },
    )
    return PollSummary(
        poll_run_id=run.id,
        source_id=source.id,
        status=run.status,
        http_status=run.http_status,
        parsed_item_count=run.parsed_item_count,
        stored_item_count=run.stored_item_count,
        stored_observation_count=run.stored_item_count,
        new_unique_item_count=0,
        duplicate_item_count=run.duplicate_item_count,
        stale_item_count=run.stale_item_count,
        error_summary=run.error_summary,
        error_code=code,
        retryable=retryable,
    )


async def poll_registered_source(
    session: AsyncSession,
    *,
    source_id: UUID,
    sector_slug: str,
    settings: Settings,
    fetcher: RssHttpFetcher | None = None,
    identity_store: ArticleIdentityStore | None = None,
) -> PollSummary:
    """Poll one source only after exact directory-sector authorization."""

    decision = await authorize_directory_source_collection(
        session,
        source_id=source_id,
        sector_slug=sector_slug,
        app_env=settings.app_env,
    )
    if decision.source is None:
        raise SourceNotFoundError(f"No registered source has ID {source_id}.")
    if not decision.allowed:
        raise DirectoryCollectionBlockedError(decision.reasons)
    return await _poll_registered_source(
        session,
        source_id=source_id,
        settings=settings,
        fetcher=fetcher,
        identity_store=identity_store,
    )


async def _poll_registered_source(
    session: AsyncSession,
    *,
    source_id: UUID,
    settings: Settings,
    fetcher: RssHttpFetcher | None = None,
    identity_store: ArticleIdentityStore | None = None,
) -> PollSummary:
    """Run one explicit poll. This function is never called during API startup."""

    source = await session.get(NewsSource, source_id)
    if source is None:
        raise SourceNotFoundError(f"No registered source has ID {source_id}.")

    run_id = uuid4()
    poll_started_at = datetime.now(timezone.utc)
    started_clock = time.perf_counter()
    run = PollRun(
        id=run_id,
        source_id=source.id,
        trigger="manual_cli",
        status="running",
        started_at=poll_started_at,
        feed_url=source.feed_url,
        parsed_item_count=0,
        stored_item_count=0,
        duplicate_item_count=0,
        stale_item_count=0,
    )
    source.last_poll_at = poll_started_at
    session.add(run)
    await session.commit()
    locked_source = await session.scalar(
        select(NewsSource)
        .where(NewsSource.id == source.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if locked_source is None:
        raise SourceNotFoundError(f"Registered source {source_id} disappeared during polling.")
    source = locked_source
    logger.info(
        "rss_poll_started",
        extra={"source_id": str(source.id), "poll_run_id": str(run.id)},
    )

    authorization = authorize_source_poll(source, settings.app_env)
    if not authorization.allowed:
        return await _finish_failure(
            session,
            source=source,
            run=run,
            started_clock=started_clock,
            status="blocked",
            code=authorization.reason or "source_poll_blocked",
            message="Source poll was blocked by source permission or environment policy.",
            retryable=False,
            details={"authorization_reason": authorization.reason},
            source_health_status="blocked",
        )

    active_fetcher = fetcher or RssHttpFetcher(settings)
    try:
        fetched = await active_fetcher.fetch(
            source.feed_url, etag=source.etag, last_modified=source.last_modified
        )
    except SafeFetchError as exc:
        http_status = exc.details.get("http_status")
        if isinstance(http_status, int):
            run.http_status = http_status
        return await _finish_failure(
            session,
            source=source,
            run=run,
            started_clock=started_clock,
            status="failed",
            code=exc.code,
            message=str(exc),
            retryable=exc.retryable,
            details=exc.details,
        )

    run.http_status = fetched.http_status
    run.final_url = fetched.final_url
    run.content_type = fetched.content_type
    run.response_bytes = len(fetched.content)
    run.response_etag = fetched.etag
    run.response_last_modified = fetched.last_modified
    run.raw_feed_content = fetched.content or None
    run.raw_feed_sha256 = hashlib.sha256(fetched.content).hexdigest() if fetched.content else None
    new_unique_item_count = 0

    if fetched.status == "not_modified":
        source.etag = fetched.etag or source.etag
        source.last_modified = fetched.last_modified or source.last_modified
        run.status = "not_modified"
        source.health_status = "healthy"
        source.last_successful_poll_at = datetime.now(timezone.utc)
        source.last_error_summary = None
    elif fetched.status == "no_content":
        source.etag = fetched.etag or source.etag
        source.last_modified = fetched.last_modified or source.last_modified
        run.status = "no_content"
        source.health_status = "healthy"
        source.last_successful_poll_at = datetime.now(timezone.utc)
        source.last_error_summary = None
    else:
        source.etag = fetched.etag
        source.last_modified = fetched.last_modified
        try:
            parsed = parse_rss(
                fetched.content,
                summary_limit=settings.rss_max_summary_characters,
            )
        except Exception as exc:
            run.parsed_item_count = 0
            run.status = "failed"
            source.health_status = "degraded"
            if isinstance(exc, FeedParseError):
                error_code = exc.code
                error_message = str(exc)
                error_details = exc.details
            else:
                error_code = "parser_internal_error"
                error_message = "Feed parser failed unexpectedly."
                error_details = {"error_type": type(exc).__name__}
            source.last_error_summary = error_message
            run.error_summary = error_message
            session.add(
                _new_error(
                    source.id,
                    run.id,
                    error_code,
                    error_message,
                    retryable=False,
                    details=error_details,
                )
            )
            return await _commit_completed(
                session, source, run, started_clock, warning=True, log_code=error_code,
                error_code=error_code,
            )

        run.status = parsed.status
        run.parsed_item_count = len(parsed.items)
        fetched_at = datetime.now(timezone.utc)
        candidates = await _recent_canonical_identities(
            session, source.id, settings.rss_dedupe_candidate_limit
        )
        stored_observation_count = 0
        duplicate_count = 0
        stale_count = 0

        active_identity_store = identity_store or SQLAlchemyArticleIdentityStore(session)
        try:
            # The savepoint keeps the observation rows and their identity links
            # atomic as one poll batch. A failed identity insert cannot leave a
            # partially linked feed in the caller's transaction.
            async with session.begin_nested():
                for parsed_item in parsed.items:
                    decision = decide_dedupe(
                        guid=parsed_item.guid,
                        item_url=parsed_item.item_url,
                        headline=parsed_item.headline,
                        summary=parsed_item.summary,
                        candidates=candidates,
                        near_duplicate_threshold=settings.rss_near_duplicate_threshold,
                        near_duplicate_candidate_limit=settings.rss_near_duplicate_candidate_limit,
                    )
                    age_status = _age_policy(
                        parsed_item.published_at,
                        fetched_at,
                        source.maximum_article_age_days,
                    )
                    if age_status == "stale":
                        stale_count += 1
                    item = RSSItem(
                        id=uuid4(),
                        source_id=source.id,
                        poll_run_id=run.id,
                        feed_url=source.feed_url,
                        item_url=parsed_item.item_url,
                        guid=parsed_item.guid,
                        headline=parsed_item.headline,
                        published_at=parsed_item.published_at,
                        summary=parsed_item.summary,
                        fetched_at=fetched_at,
                        raw_payload=parsed_item.raw_payload,
                        dedupe_keys=list(decision.keys),
                        content_hash=decision.content_hash,
                        normalized_text=decision.normalized_text,
                        duplicate_of_id=decision.duplicate_of_id,
                        duplicate_reasons=list(decision.reasons),
                        age_policy_status=age_status,
                        processing_eligible=age_status == "within_maximum_age",
                    )
                    session.add(item)
                    try:
                        await link_rss_observation(active_identity_store, item)
                    except Exception as exc:
                        raise _ArticleIdentityLinkFailure from exc

                    stored_observation_count += 1
                    if decision.duplicate_of_id is not None:
                        duplicate_count += 1
                    else:
                        # This is the canonical insertion decision. Staleness is an
                        # independent age-policy flag and does not change identity.
                        new_unique_item_count += 1
                        candidates.insert(
                            0,
                            ExistingItemIdentity(
                                id=item.id,
                                guid=item.guid,
                                normalized_url=normalize_url(item.item_url),
                                content_hash=item.content_hash,
                                normalized_text=item.normalized_text,
                            ),
                        )
                        if len(candidates) > settings.rss_dedupe_candidate_limit:
                            candidates.pop()
        except _ArticleIdentityLinkFailure as exc:
            cause = exc.__cause__
            return await _finish_failure(
                session,
                source=source,
                run=run,
                started_clock=started_clock,
                status="failed",
                code="article_identity_link_failed",
                message="RSS observations could not be linked to article identities; the poll batch was rolled back.",
                retryable=True,
                details={"error_type": type(cause).__name__ if cause else "unknown"},
            )

        run.stored_item_count = stored_observation_count
        run.duplicate_item_count = duplicate_count
        run.stale_item_count = stale_count
        if parsed.warning_code:
            run.error_summary = "Feed parser returned a partial result."
            source.health_status = "degraded"
            source.last_error_summary = run.error_summary
            session.add(
                _new_error(
                    source.id,
                    run.id,
                    parsed.warning_code,
                    run.error_summary,
                    retryable=False,
                    details=parsed.warning_details,
                )
            )
        else:
            source.health_status = "healthy"
            source.last_error_summary = None
            source.last_successful_poll_at = fetched_at

    return await _commit_completed(
        session,
        source,
        run,
        started_clock,
        warning=bool(run.error_summary),
        log_code="rss_poll_completed",
        new_unique_item_count=new_unique_item_count,
    )


async def _commit_completed(
    session: AsyncSession,
    source: NewsSource,
    run: PollRun,
    started_clock: float,
    *,
    warning: bool,
    log_code: str,
    new_unique_item_count: int = 0,
    error_code: str | None = None,
) -> PollSummary:
    completed = datetime.now(timezone.utc)
    run.completed_at = completed
    run.duration_ms = round((time.perf_counter() - started_clock) * 1000)
    await session.commit()
    log_method = logger.warning if warning else logger.info
    log_method(
        log_code,
        extra={
            "source_id": str(source.id),
            "poll_run_id": str(run.id),
            "status": run.status,
            "http_status": run.http_status,
            "parsed_item_count": run.parsed_item_count,
            "stored_item_count": run.stored_item_count,
            "stored_observation_count": run.stored_item_count,
            "new_unique_item_count": new_unique_item_count,
            "duplicate_item_count": run.duplicate_item_count,
            "stale_item_count": run.stale_item_count,
        },
    )
    return PollSummary(
        poll_run_id=run.id,
        source_id=source.id,
        status=run.status,
        http_status=run.http_status,
        parsed_item_count=run.parsed_item_count,
        stored_item_count=run.stored_item_count,
        stored_observation_count=run.stored_item_count,
        new_unique_item_count=new_unique_item_count,
        duplicate_item_count=run.duplicate_item_count,
        stale_item_count=run.stale_item_count,
        error_summary=run.error_summary,
        error_code=error_code,
    )
