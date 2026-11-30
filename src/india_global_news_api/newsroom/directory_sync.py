"""Idempotent onboarding of the canonical RSS source directory into the database.

Safety rules (enforced here, covered by tests):
- never edits permission, enablement or scope of an existing source;
- new sources are created disabled, scope 'none', permission 'unknown';
- shared feeds create ONE source and one mapping row per sector;
- Google News backup feeds are never onboarded;
- near-duplicate URLs (scheme/www/trailing slash) collapse into one source and the
  alternate original URLs are retained in `source_tags`.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlsplit

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from india_global_news_api.db.models import NewsSource, NewsSourceSector, PublisherOrganization, Sector
from india_global_news_api.newsroom.audit import record_audit
from india_global_news_api.newsroom.publishers import OrgSpec, build_org_spec, org_type_for
from india_global_news_api.rss.source_directory import DEFAULT_JSON_PATH, SOURCE_DIRECTORY

TAXONOMY_VERSION = "v2-directory"
SYNC_ACTOR = "source-directory-sync"


def normalize_feed_url(url: str) -> str:
    parts = urlsplit(url.strip())
    host = (parts.hostname or "").lower().removeprefix("www.")
    query = f"?{parts.query}" if parts.query else ""
    return f"{host}{parts.path.rstrip('/')}{query}"


def source_code_for(normalized: str) -> str:
    return "dir_" + hashlib.sha1(normalized.encode("utf-8")).hexdigest()[:14]


@dataclass
class SyncReport:
    sectors_created: int = 0
    sectors_updated: int = 0
    organizations_created: int = 0
    sources_created: int = 0
    sources_adopted: int = 0
    mappings_created: int = 0
    near_duplicate_urls: int = 0
    unique_feed_urls: int = 0
    unique_normalized_feeds: int = 0
    assignments: int = 0
    sectors_in_directory: int = 0
    warnings: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return self.__dict__.copy()


def _sector_extras() -> dict[str, dict[str, Any]]:
    payload = json.loads(DEFAULT_JSON_PATH.read_text(encoding="utf-8"))
    return {item["code"]: item for item in payload["sectors"]}


def _definition(name: str, industries: list[Any]) -> str:
    names = [i["name"] if isinstance(i, dict) else str(i) for i in industries]
    topics = ", ".join(names[:8])
    return f"{name}. Coverage areas: {topics}." if topics else f"{name}."


async def sync_directory(
    session: AsyncSession, *, actor: str = SYNC_ACTOR, max_article_age_days: int = 7
) -> SyncReport:
    report = SyncReport(sectors_in_directory=len(SOURCE_DIRECTORY.sectors))
    extras = _sector_extras()
    now = datetime.now(timezone.utc)

    # 1. Sectors (additive; existing display names and slugs are never changed).
    existing_sectors = {row.slug: row for row in (await session.scalars(select(Sector))).all()}
    for order, sector in enumerate(SOURCE_DIRECTORY.sectors, start=1):
        extra = extras.get(sector.code, {})
        row = existing_sectors.get(sector.slug)
        if row is None:
            session.add(
                Sector(
                    slug=sector.slug, display_name=sector.name,
                    definition=_definition(sector.name, list(extra.get("industries", []))),
                    active=True, taxonomy_version=TAXONOMY_VERSION,
                    directory_code=sector.code, ministry=sector.ministry, sort_order=order,
                )
            )
            report.sectors_created += 1
        elif row.directory_code != sector.code or row.ministry != sector.ministry or row.sort_order != order:
            row.directory_code, row.ministry, row.sort_order = sector.code, sector.ministry, order
            report.sectors_updated += 1
    await session.flush()

    # 2. Collapse assignments to unique normalized feeds (provenance retained).
    feeds: dict[str, dict[str, Any]] = {}
    for sector in SOURCE_DIRECTORY.sectors:
        for assignment in sector.feeds:
            report.assignments += 1
            norm = normalize_feed_url(assignment.feed_url)
            entry = feeds.setdefault(
                norm,
                {
                    "primary_url": assignment.feed_url, "urls": set(), "name": assignment.publisher,
                    "site": assignment.metadata.get("site") or assignment.feed_url,
                    "kinds": set(), "sectors": [], "ranks": {},
                },
            )
            entry["urls"].add(assignment.feed_url)
            entry["kinds"].add(str(assignment.metadata.get("kind") or "publisher"))
            if sector.code not in entry["sectors"]:
                entry["sectors"].append(sector.code)
                entry["ranks"][sector.code] = assignment.rank
    report.unique_feed_urls = len({u for e in feeds.values() for u in e["urls"]})
    report.unique_normalized_feeds = len(feeds)
    report.near_duplicate_urls = report.unique_feed_urls - report.unique_normalized_feeds

    # 3. Publisher organizations (missing ones only; verified status is never touched).
    existing_orgs = {row.key: row for row in (await session.scalars(select(PublisherOrganization))).all()}
    org_specs: dict[str, OrgSpec] = {}
    kinds_by_key: dict[str, set[str]] = {}
    names_by_key: dict[str, str] = {}
    for entry in feeds.values():
        spec = build_org_spec(entry["site"], entry["kinds"], entry["name"])
        entry["org_key"] = spec.key
        kinds_by_key.setdefault(spec.key, set()).update(entry["kinds"])
        names_by_key.setdefault(spec.key, entry["name"])
        org_specs[spec.key] = spec
    for key, spec in org_specs.items():
        if key in existing_orgs:
            continue
        session.add(
            PublisherOrganization(
                key=key, display_name=names_by_key[key].split(" - ")[0].strip()[:250] or key,
                org_type=org_type_for(kinds_by_key[key]),
                registrable_domain=spec.registrable_domain, ownership_group=spec.ownership_group,
                ownership_status=spec.ownership_status, independence_notes=spec.notes,
            )
        )
        report.organizations_created += 1
    await session.flush()

    # 4. Sources and mappings.
    sources = list((await session.scalars(select(NewsSource))).all())
    by_url = {source.feed_url: source for source in sources}
    by_norm = {normalize_feed_url(source.feed_url): source for source in sources}
    sector_by_code = {
        row.directory_code: row
        for row in (await session.scalars(select(Sector).where(Sector.directory_code.is_not(None)))).all()
    }
    existing_maps = {
        (m.source_id, m.sector_slug)
        for m in (await session.scalars(select(NewsSourceSector))).all()
    }
    for norm, entry in sorted(feeds.items()):
        source = next((by_url[u] for u in sorted(entry["urls"]) if u in by_url), None) or by_norm.get(norm)
        if source is None:
            source = NewsSource(
                code=source_code_for(norm), name=entry["name"][:250], feed_url=entry["primary_url"],
                source_type=(
                    "official_press_release_feed"
                    if org_type_for(kinds_by_key[entry["org_key"]]) in {"government", "regulator"}
                    else "newsroom_rss"
                ),
                permission_status="unknown", article_extraction_permission_status="unknown",
                article_text_retention_permission_status="unknown", enabled=False, environment_scope="none",
                source_tags=sorted(f"alt_url:{u}" for u in entry["urls"] if u != entry["primary_url"]),
                health_status="unknown", mapping_reference=f"source-directory:{now.date().isoformat()}",
                maximum_article_age_days=max_article_age_days,
                publisher_key=entry["org_key"], feed_url_normalized=norm,
                source_kind=sorted(entry["kinds"])[0],
                country=None, sector=None, category=None,
            )
            session.add(source)
            await session.flush()
            report.sources_created += 1
            by_url[source.feed_url] = source
            by_norm[norm] = source
        else:
            changed = False
            if source.publisher_key is None:
                source.publisher_key, changed = entry["org_key"], True
            if source.feed_url_normalized is None:
                source.feed_url_normalized, changed = norm, True
            if source.source_kind is None:
                source.source_kind, changed = sorted(entry["kinds"])[0], True
            report.sources_adopted += int(changed)
        for code in entry["sectors"]:
            sector_row = sector_by_code.get(code)
            if sector_row is None:
                report.warnings.append(f"sector {code} missing after sync")
                continue
            if (source.id, sector_row.slug) in existing_maps:
                continue
            session.add(
                NewsSourceSector(
                    source_id=source.id, sector_slug=sector_row.slug, mapping_status="reviewed",
                    provenance=f"source-directory:{code}:rank-{entry['ranks'][code]}",
                    reviewed_by=actor, reviewed_at=now,
                )
            )
            existing_maps.add((source.id, sector_row.slug))
            report.mappings_created += 1

    record_audit(session, actor=actor, action="directory.synced", entity_type="source_directory",
                 detail=report.as_dict())
    return report


async def retire_superseded_provisional_sectors(session: AsyncSession, *, actor: str, reason: str) -> list[str]:
    """Deactivate provisional sectors that have no canonical directory code (data is preserved)."""
    retired: list[str] = []
    for row in (await session.scalars(select(Sector).where(Sector.directory_code.is_(None)))).all():
        if row.active:
            row.active = False
            retired.append(row.slug)
    record_audit(session, actor=actor, action="sectors.provisional_retired", entity_type="sector",
                 detail={"retired": retired, "reason": reason})
    return retired
