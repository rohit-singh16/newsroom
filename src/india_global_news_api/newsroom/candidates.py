"""Sector newsroom queue: group related observations into story candidates and judge eligibility."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from india_global_news_api.db.models import (
    NewsSource, NewsSourceSector, PublisherOrganization, RSSItem, StoryCandidate, StoryCandidateItem,
)
from india_global_news_api.newsroom.matching import Match, Signature, compare, signature
from india_global_news_api.newsroom.profiles import get_profile
from india_global_news_api.newsroom.publishers import OrgView, evaluate_independence
from india_global_news_api.newsroom.relevance import assess_sector_relevance
from india_global_news_api.rss.policy import authorize_rss_ai_use

LOCKED_STATUSES = frozenset({"accepted", "generated", "dismissed"})


@dataclass
class _Entry:
    item: RSSItem
    source: NewsSource
    sig: Signature
    when: datetime


def _utc(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def group_entries(entries: list[_Entry], threshold: float) -> list[list[tuple[_Entry, Match | None]]]:
    """Greedy, order-stable grouping: join the best group whose members match well on average."""
    groups: list[list[tuple[_Entry, Match | None]]] = []
    for entry in sorted(entries, key=lambda e: (e.when, str(e.item.id))):
        best_index, best_match, best_avg = None, None, 0.0
        for index, group in enumerate(groups):
            matches = [compare(entry.sig, member.sig) for member, _ in group]
            top = max(matches, key=lambda m: m.score)
            average = sum(m.score for m in matches) / len(matches)
            if top.score >= threshold and average >= threshold * 0.6 and average > best_avg:
                best_index, best_match, best_avg = index, top, average
        if best_index is None:
            groups.append([(entry, None)])
        else:
            groups[best_index].append((entry, best_match))
    return groups


async def _load_entries(session: AsyncSession, sector_slug: str, window_hours: int) -> list[_Entry]:
    cutoff = datetime.now(timezone.utc) - timedelta(hours=window_hours)
    try:
        profile = get_profile(sector_slug)
    except KeyError:
        profile = None
    when = func.coalesce(RSSItem.published_at, RSSItem.fetched_at)
    rows = (
        await session.execute(
            select(RSSItem, NewsSource)
            .join(NewsSource, RSSItem.source_id == NewsSource.id)
            .join(NewsSourceSector, NewsSourceSector.source_id == NewsSource.id)
            .where(
                NewsSourceSector.sector_slug == sector_slug,
                NewsSourceSector.mapping_status == "reviewed",
                RSSItem.duplicate_of_id.is_(None),
                RSSItem.headline.is_not(None),
                when >= cutoff,
            )
            .order_by(when.desc())
            .limit(600)
        )
    ).all()
    return [
        _Entry(item, source, signature(item.headline, item.summary), _utc(item.published_at or item.fetched_at))
        for item, source in rows
        if profile is None
        or assess_sector_relevance(item.headline or "", item.summary or "", "", profile).matched
    ]


def ai_use_blockers(item: RSSItem, source: NewsSource, app_env: str) -> tuple[str, ...]:
    view = SimpleNamespace(
        enabled=source.enabled, environment_scope=source.environment_scope,
        permission_status=source.permission_status, source_type=source.source_type,
        duplicate_of_id=item.duplicate_of_id, processing_eligible=item.processing_eligible,
        age_policy_status=item.age_policy_status, published_at=item.published_at,
    )
    return authorize_rss_ai_use(view, app_env).reasons


def _org_view(org: PublisherOrganization | None) -> OrgView | None:
    if org is None:
        return None
    return OrgView(org.key, org.org_type, org.ownership_group, org.ownership_status, org.display_name)


async def evaluate_group(
    session: AsyncSession,
    group: list[tuple[_Entry, Match | None]],
    *,
    settings: dict[str, Any],
    app_env: str,
) -> dict[str, Any]:
    keys = {e.source.publisher_key for e, _ in group if e.source.publisher_key}
    orgs = {o.key: o for o in (await session.scalars(
        select(PublisherOrganization).where(PublisherOrganization.key.in_(keys))
    )).all()} if keys else {}
    usable_orgs: list[OrgView | None] = []
    items_detail, blocked = [], []
    syndicated: list[tuple[str, str]] = []
    for entry, match in group:
        blockers = ai_use_blockers(entry.item, entry.source, app_env)
        org = orgs.get(entry.source.publisher_key or "")
        record = {
            "rss_item_id": str(entry.item.id), "headline": entry.item.headline,
            "publisher_key": entry.source.publisher_key, "source": entry.source.name,
            "published_at": entry.item.published_at.isoformat() if entry.item.published_at else None,
            "match_percent": match.percent if match else 100,
            "shared_entities": list(match.shared_entities)[:8] if match else [],
            "conflicts": list(match.conflicting_numbers) if match else [],
            "ai_use_blockers": list(blockers),
        }
        items_detail.append(record)
        if blockers:
            blocked.append({"rss_item_id": record["rss_item_id"], "reasons": list(blockers)})
            continue
        usable_orgs.append(_org_view(org))
        if match and match.syndication_suspected:
            syndicated.append((entry.source.publisher_key or "?", str(entry.item.id)))
    # Suspected syndication: collapse the organizations involved into one ownership group.
    synd_keys = {key for key, _ in syndicated}
    if len(synd_keys) >= 2:
        merged = "syndicated:" + "+".join(sorted(synd_keys))
        usable_orgs = [
            OrgView(o.key, o.org_type, merged, o.ownership_status, o.display_name) if o and o.key in synd_keys else o
            for o in usable_orgs
        ]
    result = evaluate_independence(
        usable_orgs, required=settings["min_independent_publishers"],
        require_verified=settings["require_verified_ownership"],
    )
    times = sorted(e.when for e, _ in group)
    breaking_window = timedelta(minutes=settings["breaking_window_minutes"])
    distinct_orgs = {o.key for o in usable_orgs if o}
    breaking = len(distinct_orgs) >= 3 and (times[-1] - times[0]) <= breaking_window
    conflicts = sorted({c for item in items_detail for c in item["conflicts"]})
    return {
        "independence": result,
        "items": items_detail,
        "blocked": blocked,
        "syndication_suspected": sorted(synd_keys) if len(synd_keys) >= 2 else [],
        "organizations": sorted(distinct_orgs),
        "breaking": breaking,
        "conflicts": conflicts,
        "first": times[0], "last": times[-1],
    }


async def refresh_sector_candidates(
    session: AsyncSession, sector_slug: str, *, settings: dict[str, Any], app_env: str = "local",
    allow_local_demo: bool = False,
) -> list[StoryCandidate]:
    """Idempotently (re)build the sector queue. Accepted/generated/dismissed candidates keep their status.

    Local demo mode retains uncorroborated groups and labels them explicitly; it never changes the
    production eligibility rules for normal candidates.
    """
    entries = await _load_entries(session, sector_slug, settings["candidate_window_hours"])
    groups = group_entries(entries, settings["match_threshold"])
    existing = {
        c.anchor_rss_item_id: c
        for c in (await session.scalars(select(StoryCandidate).where(StoryCandidate.sector_slug == sector_slug))).all()
    }
    item_to_candidate: dict[UUID, StoryCandidate] = {}
    for candidate in existing.values():
        for link in (await session.scalars(
            select(StoryCandidateItem).where(StoryCandidateItem.candidate_id == candidate.id)
        )).all():
            item_to_candidate[link.rss_item_id] = candidate

    touched: list[StoryCandidate] = []
    for group in groups:
        distinct_sources = {e.source.id for e, _ in group}
        candidate = next((item_to_candidate[e.item.id] for e, _ in group if e.item.id in item_to_candidate), None)
        existing_local_demo = bool(candidate and (candidate.detail or {}).get("local_demo"))
        evaluation = await evaluate_group(session, group, settings=settings, app_env=app_env)
        local_demo_mode = existing_local_demo or (allow_local_demo and not evaluation["independence"].meets_requirement)
        # A lone usable observation is retained as a single-source candidate for a local
        # demonstration. It is never treated as corroborated; production queues still skip it.
        if len(group) == 1 and evaluation["independence"].independent_count < 1 and not local_demo_mode:
            continue
        anchor = group[0][0]
        if candidate is None:
            candidate = StoryCandidate(
                sector_slug=sector_slug, anchor_rss_item_id=anchor.item.id, headline=anchor.item.headline or "",
                status="observing", first_seen_at=evaluation["first"], last_seen_at=evaluation["last"],
                detail={},
            )
            session.add(candidate)
            await session.flush()
        result = evaluation["independence"]
        scores = [m.percent for _, m in group if m]
        candidate.item_count = len(group)
        candidate.organization_count = len(evaluation["organizations"])
        candidate.independent_count = result.independent_count
        candidate.required_count = result.required
        candidate.breaking = evaluation["breaking"]
        candidate.last_seen_at = evaluation["last"]
        if local_demo_mode:
            coverage_mode = "local_demo"
            effective_required = 1
        else:
            # Production generation always requires the configured publisher threshold.
            # Limited corroboration remains visible in the queue, but cannot lower the gate.
            effective_required = result.required
            coverage_mode = ("multi_source" if result.independent_count >= result.required else
                             "limited_corroboration" if result.independent_count == 2 else "single_source")
        detail = {
            "confidence_percent": int(sum(scores) / len(scores)) if scores else 100,
            "coverage_mode": coverage_mode,
            "generation_required_count": effective_required,
            "policy_minimum_publishers": result.required,
            "items": evaluation["items"],
            "blocked_items": evaluation["blocked"],
            "organizations": evaluation["organizations"],
            "qualifying_groups": list(result.qualifying_groups),
            "excluded": list(result.excluded),
            "missing_independent_publishers": max(0, result.required - result.independent_count),
            "syndication_suspected": evaluation["syndication_suspected"],
            "conflicting_details": evaluation["conflicts"],
            "lifecycle": "confirmed_multi_publisher" if result.meets_requirement else (
                "limited_corroboration" if result.independent_count == 2 else
                "single_source" if result.independent_count == 1 else "blocked"),
        }
        if local_demo_mode:
            detail["local_demo"] = True
        candidate.detail = ({**candidate.detail, **detail} if candidate.status in LOCKED_STATUSES or local_demo_mode else detail)
        if candidate.status not in LOCKED_STATUSES:
            candidate.status = "eligible" if result.meets_requirement else "awaiting_coverage"
        known = {l.rss_item_id for l in (await session.scalars(
            select(StoryCandidateItem).where(StoryCandidateItem.candidate_id == candidate.id))).all()}
        for entry, match in group:
            if entry.item.id not in known:
                session.add(StoryCandidateItem(
                    candidate_id=candidate.id, rss_item_id=entry.item.id,
                    publisher_key=entry.source.publisher_key, similarity=match.percent if match else 100,
                ))
                item_to_candidate[entry.item.id] = candidate
        touched.append(candidate)
    await session.flush()
    return touched


async def accept_candidate(
    session: AsyncSession, candidate_id: UUID, *, actor: str, reason: str, allow_local_demo: bool = False,
) -> StoryCandidate:
    """An editor accepts an eligible candidate: record a real, review-gated story cluster.

    Uses the existing cluster service (proposal + decision per observation) so the full
    membership history, evidence references and reviewer identity are retained. A candidate
    explicitly marked for a local demonstration may be accepted below the production
    independent-publisher threshold; normally that remains an error.
    """
    from india_global_news_api.stories.clustering import EvidenceReference
    from india_global_news_api.stories.clusters import SQLAlchemyStoryClusterStore, StoryClusterService

    candidate = await session.get(StoryCandidate, candidate_id, with_for_update=True)
    if candidate is None:
        raise LookupError("Story candidate not found")
    if candidate.status == "accepted" and candidate.cluster_id:
        return candidate
    local_demo = bool((candidate.detail or {}).get("local_demo"))
    if candidate.status != "eligible" and not (allow_local_demo and local_demo and candidate.status == "awaiting_coverage"):
        raise ValueError(f"Only eligible candidates can be accepted (status is {candidate.status}).")
    links = list((await session.scalars(
        select(StoryCandidateItem).where(StoryCandidateItem.candidate_id == candidate.id)
        .order_by(StoryCandidateItem.added_at, StoryCandidateItem.rss_item_id)
    )).all())
    ordered = sorted(links, key=lambda l: (l.rss_item_id != candidate.anchor_rss_item_id, str(l.rss_item_id)))
    service = StoryClusterService(SQLAlchemyStoryClusterStore(session))
    cluster_id: UUID | None = None
    skipped: list[str] = []
    for link in ordered:
        key = f"candidate:{candidate.id}:item:{link.rss_item_id}"
        try:
            if cluster_id is None:
                proposal = await service.propose_membership(
                    link.rss_item_id, actor_reference=actor, reason=reason, idempotency_key=f"{key}:propose",
                    evidence=(EvidenceReference(link.rss_item_id, "headline"),),
                )
            else:
                proposal = await service.propose_membership(
                    link.rss_item_id, actor_reference=actor, reason=reason, idempotency_key=f"{key}:propose",
                    target_cluster_id=cluster_id,
                    evidence=(EvidenceReference(link.rss_item_id, "headline"),
                              EvidenceReference(ordered[0].rss_item_id, "headline")),
                )
            result = await service.accept_membership(
                proposal.id, actor_reference=actor, reason=reason, idempotency_key=f"{key}:accept"
            )
            cluster_id = cluster_id or result.cluster_id or proposal.proposed_cluster_id
        except Exception as error:  # an observation already in another cluster must not block the rest
            if cluster_id is None:
                raise
            skipped.append(f"{link.rss_item_id}: {error}")
    candidate.cluster_id = cluster_id
    candidate.status = "accepted"
    candidate.detail = {
        **candidate.detail, "accepted_by": actor, "accept_reason": reason, "skipped_memberships": skipped,
        **({"accepted_as_local_demo": True} if local_demo else {}),
    }
    await session.flush()
    return candidate
