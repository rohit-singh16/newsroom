"""Read-only onboarding and collection authorization for directory feeds."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from india_global_news_api.db.models import NewsSource, NewsSourceSector, Sector
from india_global_news_api.rss.policy import source_poll_blockers
from india_global_news_api.rss.source_directory import (
    RSSFeedAssignment,
    SOURCE_DIRECTORY,
    get_sector_rss_feed_assignments,
)


@dataclass(frozen=True, slots=True)
class DirectoryCollectionDecision:
    allowed: bool
    assignment: RSSFeedAssignment | None
    source: NewsSource | None
    reasons: tuple[str, ...]


def _reason_message(reason: str) -> str:
    messages = {
        "source_not_registered": "Feed URL has no registered NewsSource record.",
        "directory_sector_not_active": "Directory sector has no active canonical database sector.",
        "sector_mapping_missing": "Registered source has no source-to-sector mapping for this directory sector.",
        "sector_mapping_not_reviewed": "Source-to-sector mapping is not explicitly reviewed.",
        "sector_mapping_stale": "Source-to-sector mapping does not point to an active canonical sector.",
        "not_assigned_to_requested_sector": "Registered feed is not selected for the requested directory sector.",
        "source_disabled": "Registered source is disabled; directory metadata cannot enable it.",
        "source_permission_not_approved": "Source permission is not approved for polling.",
        "source_environment_not_allowed": "Source environment scope does not allow this poll.",
        "live_poll_requires_local_environment": "RSS polling is restricted to APP_ENV=local.",
        "development_candidate_requires_local_scope": "Development-only sources require local environment scope.",
    }
    return messages.get(reason, reason.replace("_", " "))


async def _registry_snapshot(session: AsyncSession):
    sources = list((await session.scalars(select(NewsSource))).all())
    source_by_url = {source.feed_url: source for source in sources}
    mapping_rows = list((await session.scalars(select(NewsSourceSector))).all())
    mappings_by_key = {(mapping.source_id, mapping.sector_slug): mapping for mapping in mapping_rows}
    sectors = list((await session.scalars(select(Sector))).all())
    sectors_by_slug = {sector.slug: sector for sector in sectors}
    return source_by_url, mappings_by_key, sectors_by_slug


async def onboard_directory_sector_sources(
    session: AsyncSession,
    *,
    sector_slug: str,
    app_env: str,
    management_authorization_reference: str,
    maximum_article_age_days: int,
) -> dict[str, Any]:
    """Register missing selected feeds for one locally authorized demonstration.

    Existing source records and mappings are never edited. New records reflect
    IGEN's local RSS-metadata authorization only; publisher article extraction
    and full-text retention remain unknown.
    """

    authorization_reference = management_authorization_reference.strip()
    if not authorization_reference:
        raise ValueError("An explicit IGEN management authorization reference is required.")
    if app_env != "local":
        raise ValueError("Directory demonstration onboarding is restricted to APP_ENV=local.")
    if (
        not isinstance(maximum_article_age_days, int)
        or isinstance(maximum_article_age_days, bool)
        or maximum_article_age_days < 1
    ):
        raise ValueError("A positive maximum article age is required for eligible RSS evidence.")

    assignments = get_sector_rss_feed_assignments(sector_slug)
    if not assignments:
        raise ValueError(f"No selected directory feed assignments exist for {sector_slug!r}.")
    sector = await session.get(Sector, sector_slug)
    if sector is None or not sector.active:
        raise ValueError("The selected directory sector is not active in the canonical database taxonomy.")

    permission_note = (
        f"IGEN management authorization ({authorization_reference}) is limited to local RSS metadata "
        "collection and AI-assisted draft generation for this demonstration. This does not assert "
        "publisher licensing; article-page extraction and full-text retention remain unknown."
    )
    created_count = 0
    results: list[dict[str, Any]] = []
    for assignment in assignments:
        source = await session.scalar(
            select(NewsSource).where(NewsSource.feed_url == assignment.feed_url)
        )
        created = False
        if source is None:
            code = (
                f"directory_{assignment.workbook_sector_code.lower().replace('-', '_')}"
                f"_feed_{assignment.rank:02d}"
            )
            code_owner = await session.scalar(select(NewsSource).where(NewsSource.code == code))
            if code_owner is not None:
                raise ValueError(
                    f"Cannot register {assignment.feed_url!r}: stable directory code {code!r} is already in use."
                )
            metadata = assignment.metadata
            source = NewsSource(
                id=uuid4(),
                code=code,
                name=assignment.publisher,
                feed_url=assignment.feed_url,
                source_type=(
                    "official_press_release_feed"
                    if metadata.get("kind") == "regulator"
                    else "newsroom_rss"
                ),
                permission_status="development_testing_only",
                permission_notes=permission_note,
                article_extraction_permission_status="unknown",
                article_text_retention_permission_status="unknown",
                enabled=True,
                environment_scope="local",
                source_tags=["source_directory", assignment.workbook_sector_code, sector_slug],
                country="IN" if metadata.get("region") == "India" else None,
                sector=assignment.sector_name,
                category=assignment.sector_name,
                maximum_article_age_days=maximum_article_age_days,
                mapping_reference=(
                    f"source-directory:{assignment.workbook_sector_code}:{assignment.rank}"
                ),
            )
            session.add(source)
            await session.flush()
            session.add(
                NewsSourceSector(
                    source_id=source.id,
                    sector_slug=sector_slug,
                    mapping_status="reviewed",
                    provenance=f"canonical_source_directory:{assignment.workbook_sector_code}",
                    reviewed_by="IGEN management authorization",
                    reviewed_at=datetime.now(timezone.utc),
                )
            )
            await session.flush()
            created = True
            created_count += 1

        decision = await authorize_directory_source_collection(
            session,
            source_id=source.id,
            sector_slug=sector_slug,
            app_env=app_env,
        )
        results.append(
            {
                "rank": assignment.rank,
                "publisher": assignment.publisher,
                "feed_url": assignment.feed_url,
                "source_id": str(source.id),
                "created": created,
                "collection_eligible": decision.allowed,
                "blockers": list(decision.reasons),
            }
        )

    await session.commit()
    return {
        "sector_slug": sector_slug,
        "selected_assignment_count": len(assignments),
        "created_source_count": created_count,
        "collection_eligible_count": sum(item["collection_eligible"] for item in results),
        "assignments": results,
    }


async def source_directory_onboarding_report(
    session: AsyncSession,
    *,
    app_env: str,
) -> dict[str, Any]:
    """Return each selected assignment and its current registry/policy blockers."""

    source_by_url, mappings_by_key, sectors_by_slug = await _registry_snapshot(session)
    assignments: list[dict[str, Any]] = []
    eligible_count = 0
    registered_count = 0
    for sector in SOURCE_DIRECTORY.sectors:
        canonical_sector = sectors_by_slug.get(sector.slug)
        for assignment in sector.feeds:
            source = source_by_url.get(assignment.feed_url)
            reasons: list[str] = []
            mapping = None
            if source is None:
                reasons.append("source_not_registered")
            else:
                registered_count += 1
                if canonical_sector is None or not canonical_sector.active:
                    reasons.append("directory_sector_not_active")
                else:
                    mapping = mappings_by_key.get((source.id, sector.slug))
                    if mapping is None:
                        reasons.append("sector_mapping_missing")
                    elif mapping.mapping_status != "reviewed":
                        reasons.append("sector_mapping_not_reviewed")
                    elif mapping.sector_slug != canonical_sector.slug:
                        reasons.append("sector_mapping_stale")
                reasons.extend(source_poll_blockers(source, app_env))
            eligible = not reasons
            eligible_count += int(eligible)
            assignments.append(
                {
                    "sector_code": assignment.workbook_sector_code,
                    "sector_name": assignment.sector_name,
                    "sector_slug": assignment.sector_slug,
                    "rank": assignment.rank,
                    "publisher": assignment.publisher,
                    "feed_url": assignment.feed_url,
                    "workbook_status": assignment.status,
                    "registration_status": "registered" if source is not None else "missing",
                    "registered_source_id": str(source.id) if source else None,
                    "registered_publisher": source.name if source else None,
                    "enabled": source.enabled if source else False,
                    "permission_status": source.permission_status if source else None,
                    "environment_scope": source.environment_scope if source else None,
                    "sector_mapping_status": mapping.mapping_status if mapping else None,
                    "collection_eligible": eligible,
                    "blockers": [
                        {"code": reason, "message": _reason_message(reason)}
                        for reason in reasons
                    ],
                }
            )
    return {
        "directory_generated": SOURCE_DIRECTORY.generated,
        "sector_count": len(SOURCE_DIRECTORY.sectors),
        "selected_assignment_count": len(SOURCE_DIRECTORY.assignments),
        "registered_assignment_count": registered_count,
        "collection_eligible_assignment_count": eligible_count,
        "assignments": assignments,
    }


async def authorize_directory_source_collection(
    session: AsyncSession,
    *,
    source_id: UUID,
    sector_slug: str,
    app_env: str,
) -> DirectoryCollectionDecision:
    """Authorize one explicit poll against its exact selected sector/feed row."""

    source = await session.get(NewsSource, source_id)
    if source is None:
        return DirectoryCollectionDecision(False, None, None, ("source_not_registered",))
    assignment = next(
        (
            row
            for row in get_sector_rss_feed_assignments(sector_slug)
            if row.feed_url == source.feed_url
        ),
        None,
    )
    if assignment is None:
        return DirectoryCollectionDecision(
            False, None, source, ("not_assigned_to_requested_sector",)
        )
    reasons: list[str] = []
    sector = await session.get(Sector, sector_slug)
    if sector is None or not sector.active:
        reasons.append("directory_sector_not_active")
    else:
        mapping = await session.get(NewsSourceSector, (source.id, sector_slug))
        if mapping is None:
            reasons.append("sector_mapping_missing")
        elif mapping.mapping_status != "reviewed":
            reasons.append("sector_mapping_not_reviewed")
        elif mapping.sector_slug != sector.slug:
            reasons.append("sector_mapping_stale")
    reasons.extend(source_poll_blockers(source, app_env))
    return DirectoryCollectionDecision(not reasons, assignment, source, tuple(dict.fromkeys(reasons)))


def directory_blocker_messages(reasons: tuple[str, ...]) -> list[dict[str, str]]:
    return [{"code": reason, "message": _reason_message(reason)} for reason in reasons]
