from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from india_global_news_api.db.models import NewsSourceSector, Sector, SectorAlias

TAXONOMY_VERSION = "v1-provisional"


@dataclass(frozen=True)
class SectorDefinition:
    slug: str
    display_name: str
    definition: str


PROVISIONAL_SECTORS: tuple[SectorDefinition, ...] = (
    SectorDefinition("finance-banking", "Finance and Banking", "Banking, financial services, monetary policy, and financial markets."),
    SectorDefinition("technology", "Technology", "Technology products, companies, infrastructure, and information technology, excluding stories primarily about AI."),
    SectorDefinition("artificial-intelligence", "Artificial Intelligence", "Artificial intelligence research, products, policy, safety, and their direct impacts."),
    SectorDefinition("sports", "Sports", "Competitive sports, teams, athletes, events, and sports administration."),
    SectorDefinition("pharmaceuticals-healthcare", "Pharmaceuticals and Healthcare", "Medicines, pharmaceutical businesses, healthcare systems, public health, and medical care."),
    SectorDefinition("education", "Education", "Schools, higher education, skills, research institutions, and education policy."),
    SectorDefinition("petroleum-energy", "Petroleum and Energy", "Petroleum, electricity, fuels, energy markets, and energy policy."),
    SectorDefinition("agriculture", "Agriculture", "Farming, agricultural production, rural livelihoods, and agricultural policy."),
    SectorDefinition("automotive", "Automotive", "Vehicles, automotive manufacturers, suppliers, and mobility markets."),
    SectorDefinition("international-trade", "International Trade", "Cross-border trade, trade policy, tariffs, and international commerce."),
    SectorDefinition("government-public-policy", "Government and Public Policy", "Government institutions, public administration, legislation, and public policy not primarily covered by another sector."),
)

ResolutionStatus = Literal[
    "canonical", "resolved_alias", "review_required", "unknown", "ambiguous", "inactive"
]


@dataclass(frozen=True)
class SectorResolution:
    input_value: str
    status: ResolutionStatus
    sector: Sector | None = None
    candidate_slugs: tuple[str, ...] = ()


@dataclass(frozen=True)
class SourceSector:
    slug: str
    display_name: str
    mapping_status: str
    provenance: str


@dataclass(frozen=True)
class ValidatedSectorAssignment:
    primary_sector_slug: str
    secondary_sector_slugs: tuple[str, ...]


def normalize_sector_alias(value: str) -> str:
    normalized = re.sub(r"[\s_]+", "-", value.strip().casefold())
    return re.sub(r"-{2,}", "-", normalized)


async def list_active_sectors(session: AsyncSession) -> list[Sector]:
    result = await session.scalars(
        select(Sector).where(Sector.active.is_(True)).order_by(Sector.display_name, Sector.slug)
    )
    return list(result.all())


async def get_sector_by_slug(session: AsyncSession, slug: str) -> Sector | None:
    return await session.get(Sector, slug)


async def resolve_reviewed_alias(session: AsyncSession, value: str) -> SectorResolution:
    canonical = await get_sector_by_slug(session, value.strip())
    if canonical is not None:
        return SectorResolution(
            value,
            "canonical" if canonical.active else "inactive",
            canonical,
            (canonical.slug,),
        )

    normalized = normalize_sector_alias(value)
    if not normalized:
        return SectorResolution(value, "unknown")
    aliases = list(
        (
            await session.scalars(
                select(SectorAlias).where(SectorAlias.normalized_alias == normalized)
            )
        ).all()
    )
    if not aliases:
        return SectorResolution(value, "unknown")

    targets = tuple(sorted({alias.sector_slug for alias in aliases}))
    reviewed_targets = {
        alias.sector_slug for alias in aliases if alias.review_status == "reviewed"
    }
    if len(targets) > 1 or len(reviewed_targets) > 1:
        return SectorResolution(value, "ambiguous", candidate_slugs=targets)
    if not reviewed_targets:
        return SectorResolution(value, "review_required", candidate_slugs=targets)

    sector = await get_sector_by_slug(session, next(iter(reviewed_targets)))
    if sector is None:
        return SectorResolution(value, "unknown", candidate_slugs=targets)
    if not sector.active:
        return SectorResolution(value, "inactive", sector, targets)
    return SectorResolution(value, "resolved_alias", sector, targets)


async def identify_unresolved_sector_values(
    session: AsyncSession, values: list[str] | tuple[str, ...]
) -> dict[str, SectorResolution]:
    results: dict[str, SectorResolution] = {}
    for value in dict.fromkeys(values):
        resolution = await resolve_reviewed_alias(session, value)
        if resolution.status not in {"canonical", "resolved_alias"}:
            results[value] = resolution
    return results


async def list_source_sectors(
    session: AsyncSession, source_id: UUID
) -> list[SourceSector]:
    rows = (
        await session.execute(
            select(Sector, NewsSourceSector)
            .join(NewsSourceSector, NewsSourceSector.sector_slug == Sector.slug)
            .where(NewsSourceSector.source_id == source_id)
            .order_by(Sector.display_name, Sector.slug)
        )
    ).all()
    return [
        SourceSector(
            slug=sector.slug,
            display_name=sector.display_name,
            mapping_status=mapping.mapping_status,
            provenance=mapping.provenance,
        )
        for sector, mapping in rows
    ]


async def validate_sector_assignments(
    session: AsyncSession,
    primary_sector_slug: str,
    secondary_sector_slugs: list[str] | tuple[str, ...],
) -> ValidatedSectorAssignment:
    if primary_sector_slug in secondary_sector_slugs:
        raise ValueError("The primary sector cannot also be a secondary sector.")
    slugs = (primary_sector_slug, *secondary_sector_slugs)
    await validate_sector_slugs(session, slugs)
    return ValidatedSectorAssignment(primary_sector_slug, tuple(secondary_sector_slugs))


async def validate_sector_slugs(
    session: AsyncSession, sector_slugs: list[str] | tuple[str, ...]
) -> tuple[str, ...]:
    if len(set(sector_slugs)) != len(sector_slugs):
        raise ValueError("Sector slugs must be unique.")
    if not sector_slugs:
        return ()
    rows = list(
        (
            await session.scalars(
                select(Sector).where(
                    Sector.slug.in_(sector_slugs), Sector.active.is_(True)
                )
            )
        ).all()
    )
    active_slugs = {sector.slug for sector in rows}
    missing = [slug for slug in sector_slugs if slug not in active_slugs]
    if missing:
        raise ValueError(f"Unknown or inactive canonical sector slug(s): {', '.join(missing)}.")
    return tuple(sector_slugs)
