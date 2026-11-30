from __future__ import annotations

import argparse
import asyncio
import json
import logging
from dataclasses import asdict
from urllib.parse import urlsplit
from uuid import UUID, uuid4

from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from india_global_news_api.core.config import get_settings
from india_global_news_api.core.logging import configure_logging
from india_global_news_api.db.models import NewsSource, NewsSourceSector, Sector
from india_global_news_api.rss.sources import SOURCE_CANDIDATES, SOURCE_CANDIDATES_BY_CODE
from india_global_news_api.rss.discovery import SOURCE_DISCOVERY_CATALOGUE

logger = logging.getLogger("india_global_news_api.rss.cli")


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m india_global_news_api.rss_cli",
        description="Explicit RSS registration, local polling, and article-identity backfill commands.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)
    subparsers.add_parser(
        "register-candidates",
        help="Register/update the five user-supplied RSS candidates without fetching feeds.",
    )
    subparsers.add_parser(
        "list-discovery-catalogue",
        help="List source-discovery references without registering or polling them.",
    )
    backfill = subparsers.add_parser(
        "backfill-article-identities",
        help="Link existing RSS observations to URL identities without fetching feeds.",
    )
    backfill.add_argument(
        "--batch-size",
        type=int,
        default=500,
        help="Maximum RSS observations read per batch (default: 500).",
    )
    poll = subparsers.add_parser("poll", help="Poll one registered source once.")
    poll.add_argument(
        "--source-code",
        required=True,
        choices=sorted(SOURCE_CANDIDATES_BY_CODE),
        help="A registered candidate code; arbitrary feed URLs are not accepted.",
    )
    from india_global_news_api.rss.source_directory import SOURCE_DIRECTORY

    poll.add_argument(
        "--sector-slug",
        required=True,
        choices=sorted(sector.slug for sector in SOURCE_DIRECTORY.sectors),
        help="Canonical directory sector assigned to this registered feed.",
    )
    poll.add_argument(
        "--confirm-live-fetch",
        action="store_true",
        help="Required explicit confirmation before making an outbound RSS request.",
    )
    extract = subparsers.add_parser(
        "extract-article",
        help="Fetch and extract one RSS-linked article when source permissions allow it.",
    )
    extract.add_argument(
        "--rss-item-id",
        required=True,
        help="Stable ID of a persisted RSS observation with a linked article identity.",
    )
    extract.add_argument(
        "--confirm-live-fetch",
        action="store_true",
        help="Required explicit confirmation before making an outbound article-page request.",
    )
    brief = subparsers.add_parser(
        "draft-brief",
        help="Run a source-grounded AI brief on one persisted RSS observation using local Ollama/Qwen.",
    )
    brief.add_argument(
        "--rss-item-id",
        required=True,
        type=UUID,
        help="UUID of an existing RSS observation; no feed or article-page fetch occurs.",
    )
    brief.add_argument(
        "--confirm-local-model",
        action="store_true",
        help="Required explicit confirmation before invoking the configured local Qwen model.",
    )
    return parser


def _source_values(source) -> dict[str, object]:
    return {
        "code": source.code,
        "name": source.name,
        "feed_url": source.feed_url,
        "source_type": source.source_type,
        "terms_url": source.terms_url,
        "permission_status": source.permission_status,
        "permission_notes": source.permission_notes,
        "article_extraction_permission_status": source.article_extraction_permission_status,
        "article_text_retention_permission_status": source.article_text_retention_permission_status,
        "enabled": source.enabled,
        "environment_scope": source.environment_scope,
        "source_tags": list(source.source_tags),
        "language": source.language,
        "country": source.country,
        "category": source.category,
        "polling_interval_minutes": source.polling_interval_minutes,
        "maximum_article_age_days": source.maximum_article_age_days,
        "reliability_tier": source.reliability_tier,
    }


async def _ensure_candidate_sector_hints(session, source: NewsSource, candidate) -> None:
    if not candidate.sector_slugs:
        return
    known_slugs = set(
        (
            await session.scalars(
                select(Sector.slug).where(Sector.slug.in_(candidate.sector_slugs))
            )
        ).all()
    )
    missing = sorted(set(candidate.sector_slugs) - known_slugs)
    if missing:
        raise RuntimeError(
            "Cannot register candidate sector hints before canonical sectors exist: "
            + ", ".join(missing)
        )
    existing_slugs = set(
        (
            await session.scalars(
                select(NewsSourceSector.sector_slug).where(
                    NewsSourceSector.source_id == source.id,
                    NewsSourceSector.sector_slug.in_(candidate.sector_slugs),
                )
            )
        ).all()
    )
    for slug in candidate.sector_slugs:
        if slug not in existing_slugs:
            session.add(
                NewsSourceSector(
                    source_id=source.id,
                    sector_slug=slug,
                    mapping_status="review_required",
                    provenance="source_candidate_configuration",
                )
            )


async def register_source_candidates(session) -> tuple[int, int]:
    """Insert missing candidates and refresh metadata for existing source codes."""

    added = 0
    updated = 0
    for candidate in SOURCE_CANDIDATES:
        existing = await session.scalar(
            select(NewsSource).where(NewsSource.code == candidate.code)
        )
        values = _source_values(candidate)
        if existing is None:
            source = NewsSource(id=uuid4(), **values)
            session.add(source)
            if candidate.sector_slugs:
                await session.flush()
                await _ensure_candidate_sector_hints(session, source, candidate)
            added += 1
        else:
            # Refresh URLs and permission/environment restrictions, but never
            # re-enable a source that an operator has subsequently disabled.
            for key, value in values.items():
                if key != "enabled":
                    setattr(existing, key, value)
            await _ensure_candidate_sector_hints(session, existing, candidate)
            updated += 1
    await session.commit()
    return added, updated


async def _run(args: argparse.Namespace) -> int:
    if args.command == "list-discovery-catalogue":
        print(json.dumps([asdict(candidate) for candidate in SOURCE_DISCOVERY_CATALOGUE], sort_keys=True))
        return 0
    settings = get_settings()
    configure_logging(settings.log_level)
    database_url = settings.database_url.get_secret_value()
    if settings.app_env != "local":
        raise SystemExit(
            "Local registry, polling, identity backfill, and article extraction commands require APP_ENV=local."
        )
    if args.command in {"poll", "extract-article"} and not args.confirm_live_fetch:
        raise SystemExit(
            "Refusing outbound fetch: pass --confirm-live-fetch to confirm the live request."
        )
    if args.command == "draft-brief" and not args.confirm_local_model:
        raise SystemExit(
            "Refusing local model invocation: pass --confirm-local-model to confirm this real inference."
        )
    if urlsplit(database_url).hostname not in {"localhost", "127.0.0.1", "::1"}:
        raise SystemExit(
            "Local registry, polling, identity backfill, and article extraction require a loopback PostgreSQL database."
        )
    engine = create_async_engine(
        database_url,
        pool_pre_ping=True,
        connect_args={"timeout": settings.database_connect_timeout_seconds},
    )
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with session_factory() as session:
            if args.command == "draft-brief":
                from india_global_news_api.ai.persistence import SQLAlchemyAIWorkflowRepository
                from india_global_news_api.ai.provider import CrewAIQwenFlowRunner
                from india_global_news_api.ai.workflow import AIWorkflowService

                result = await AIWorkflowService(
                    SQLAlchemyAIWorkflowRepository(session_factory),
                    CrewAIQwenFlowRunner(settings),
                    settings,
                ).run(args.rss_item_id)
                print(
                    json.dumps(
                        {"run_id": str(result.run_id), "status": result.status},
                        sort_keys=True,
                    )
                )
                return 1 if result.status == "failed" else 0

            if args.command == "register-candidates":
                added, updated = await register_source_candidates(session)
                print(json.dumps({"added": added, "updated": updated}, sort_keys=True))
                return 0

            if args.command == "backfill-article-identities":
                from india_global_news_api.stories.identity import (
                    SQLAlchemyArticleIdentityStore,
                    backfill_rss_observation_identities,
                )

                try:
                    summary = await backfill_rss_observation_identities(
                        SQLAlchemyArticleIdentityStore(session),
                        batch_size=args.batch_size,
                    )
                    await session.commit()
                except Exception:
                    await session.rollback()
                    raise
                print(json.dumps(asdict(summary), sort_keys=True))
                return 0

            if args.command == "extract-article":
                from india_global_news_api.extraction.service import (
                    SQLAlchemyArticleExtractionStore,
                    extract_rss_observation_article,
                )

                result = await extract_rss_observation_article(
                    SQLAlchemyArticleExtractionStore(session),
                    rss_item_id=UUID(args.rss_item_id),
                    settings=settings,
                )
                print(json.dumps(asdict(result), sort_keys=True, default=str))
                return 0 if result.status == "succeeded" else 1

            from india_global_news_api.rss.directory_registry import (
                authorize_directory_source_collection,
                directory_blocker_messages,
            )
            from india_global_news_api.rss.service import (
                DirectoryCollectionBlockedError,
                poll_registered_source,
            )

            candidate = SOURCE_CANDIDATES_BY_CODE[args.source_code]
            source = await session.scalar(
                select(NewsSource).where(NewsSource.code == candidate.code)
            )
            if source is None:
                raise SystemExit(
                    f"Source {candidate.code!r} is not registered. "
                    "Run the explicit register-candidates command first."
                )
            authorization = await authorize_directory_source_collection(
                session,
                source_id=source.id,
                sector_slug=args.sector_slug,
                app_env=settings.app_env,
            )
            if not authorization.allowed:
                reasons = "; ".join(
                    item["message"] for item in directory_blocker_messages(authorization.reasons)
                )
                raise SystemExit(f"Directory collection blocked: {reasons}")
            try:
                result = await poll_registered_source(
                    session,
                    source_id=UUID(str(source.id)),
                    sector_slug=args.sector_slug,
                    settings=settings,
                )
            except DirectoryCollectionBlockedError as exc:
                reasons = "; ".join(item["message"] for item in exc.blockers)
                raise SystemExit(f"Directory collection blocked: {reasons}") from None
            output = asdict(result)
            output["poll_run_id"] = str(result.poll_run_id)
            output["source_id"] = str(result.source_id)
            print(json.dumps(output, sort_keys=True, default=str))
            if result.status in {"failed", "blocked", "partial"}:
                return 1
            return 0
    finally:
        await engine.dispose()


def main() -> None:
    args = _parser().parse_args()
    raise SystemExit(asyncio.run(_run(args)))


if __name__ == "__main__":
    main()
