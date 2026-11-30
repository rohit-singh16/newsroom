"""Newsroom API for the Editorial Studio: sector rooms, candidates, generation, agent monitor,
draft review data, images, sources/permissions, publishers, settings, jobs, health and audit.

Every value returned comes from database rows or live checks; nothing is synthesized. Human approval and
publication stay in the existing review/publish endpoints."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import UUID

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy import and_, func, or_, select, text

from india_global_news_api.api.routes.studio import (
    _reader_publication_context, _session, require_local_studio_access, require_local_studio_write,
)
from india_global_news_api.db.models import (
    AIDraftClaim, AIDraftClaimEvidence, AIDraftVersion, AIWorkflowEvidence, AIWorkflowRun, AIWorkflowStep, AppSetting,
    ArticleImage, ArticleQACheck, AuditEvent, EditorialArticleRevision, EditorialEditorProfile, EditorialReviewDecision,
    JobRun, NewsSource, NewsSourceSector, PublishedArticle, PublisherOrganization, RSSItem, Sector,
    SourcePermissionEvent, StoryCandidate, StoryCandidateItem,
)
from india_global_news_api.newsroom import jobs
from india_global_news_api.newsroom.admin_ops import (
    AdminOperationError, set_publisher_ownership, set_source_permission,
)
from india_global_news_api.newsroom.audit import record_audit
from india_global_news_api.newsroom.candidates import ai_use_blockers, accept_candidate, refresh_sector_candidates
from india_global_news_api.newsroom.crew import agent_models, check_ollama
from india_global_news_api.newsroom.generation import WORKFLOW_NAME, WORKFLOW_VERSION
from india_global_news_api.newsroom.profiles import PROFILES
from india_global_news_api.newsroom.workflow_identity import is_local_demo_run
from india_global_news_api.newsroom.requalify import latest_revision_claims, requalify_draft
from india_global_news_api.newsroom.settings_store import SPECS, SettingError, all_settings, set_setting
from india_global_news_api.rss.fetch import resolve_public_addresses, validate_url_syntax, SafeFetchError

router = APIRouter(prefix="/api/v1/studio/newsroom", tags=["newsroom"])
READ = [Depends(require_local_studio_access)]
WRITE = [Depends(require_local_studio_write)]
AGENT_STEPS = (
    "research_analyst", "staff_writer", "fact_checking_editor",
    "staff_writer_revision", "fact_checking_editor_revision",
)
RIGHTS_FOR_PUBLICATION = ("publisher_permitted", "licensed", "original_ai", "editor_confirmed")


def _actor(request: Request) -> str:
    return getattr(request.state, "editorial_identity", None) or request.app.state.settings.editorial_editor_identity or "editor"


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


def _ago(value: datetime | None) -> int | None:
    if value is None:
        return None
    value = value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    return int((datetime.now(timezone.utc) - value).total_seconds())


# ----------------------------------------------------------------------------- overview & health
@router.get("/overview", dependencies=READ)
async def overview(request: Request) -> dict[str, Any]:
    async with _session(request) as s:
        async def count(*criteria, model=None):
            q = select(func.count()).select_from(model)
            return await s.scalar(q.where(*criteria) if criteria else q) or 0
        cutoff = datetime.now(timezone.utc) - timedelta(days=1)
        healthy = await count(NewsSource.enabled.is_(True), NewsSource.health_status == "healthy", model=NewsSource)
        status_rows = dict((await s.execute(select(StoryCandidate.status, func.count()).group_by(StoryCandidate.status))).all())
        run_rows = dict((await s.execute(select(AIWorkflowRun.status, func.count()).where(AIWorkflowRun.workflow_name == WORKFLOW_NAME, AIWorkflowRun.workflow_version == WORKFLOW_VERSION).group_by(AIWorkflowRun.status))).all())
        job_rows = dict((await s.execute(select(JobRun.status, func.count()).group_by(JobRun.status))).all())
        published_drafts = select(PublishedArticle.draft_version_id).where(
            PublishedArticle.publication_status == "published"
        )
        latest_decisions = (
            select(
                EditorialReviewDecision.draft_version_id.label("draft_version_id"),
                EditorialReviewDecision.decision.label("decision"),
                EditorialReviewDecision.revision_id.label("revision_id"),
                func.row_number().over(
                    partition_by=EditorialReviewDecision.draft_version_id,
                    order_by=(
                        EditorialReviewDecision.created_at.desc(),
                        EditorialReviewDecision.id.desc(),
                    ),
                ).label("decision_rank"),
            )
            .subquery()
        )
        latest_revisions = (
            select(
                EditorialArticleRevision.draft_version_id.label("draft_version_id"),
                func.max(EditorialArticleRevision.revision_number).label("revision_number"),
            )
            .group_by(EditorialArticleRevision.draft_version_id)
            .subquery()
        )
        approved_articles = await s.scalar(
            select(func.count())
            .select_from(latest_decisions)
            .outerjoin(
                EditorialArticleRevision,
                EditorialArticleRevision.id == latest_decisions.c.revision_id,
            )
            .outerjoin(
                latest_revisions,
                latest_revisions.c.draft_version_id == latest_decisions.c.draft_version_id,
            )
            .where(
                latest_decisions.c.decision_rank == 1,
                latest_decisions.c.decision == "approve",
                or_(
                    latest_decisions.c.revision_id.is_(None),
                    and_(
                        EditorialArticleRevision.id.is_not(None),
                        EditorialArticleRevision.revision_number == latest_revisions.c.revision_number,
                    ),
                ),
            )
        ) or 0
        return {
            "sectors": await count(Sector.directory_code.is_not(None), model=Sector),
            "sectors_total": await count(Sector.active.is_(True), model=Sector),
            "sources_total": await count(model=NewsSource),
            "sources_enabled": await count(NewsSource.enabled.is_(True), model=NewsSource),
            "sources_healthy": healthy,
            "sources_failing": await count(NewsSource.enabled.is_(True), NewsSource.health_status.in_(("failing", "failed", "error")), model=NewsSource),
            "observations": await count(model=RSSItem),
            "observations_24h": await count(RSSItem.fetched_at >= cutoff, model=RSSItem),
            "duplicates": await count(RSSItem.duplicate_of_id.is_not(None), model=RSSItem),
            "candidates": status_rows,
            "eligible_stories": status_rows.get("eligible", 0),
            "workflow_runs": run_rows,
            "workflow_runs_total": sum(run_rows.values()),
            "drafts_awaiting_review": await count(
                AIDraftVersion.qa_outcome.is_not(None),
                AIDraftVersion.status.in_(("ready_for_review", "needs_review")),
                AIDraftVersion.id.not_in(published_drafts),
                model=AIDraftVersion,
            ),
            "articles_approved": approved_articles,
            "articles_published": await count(PublishedArticle.publication_status == "published", PublishedArticle.is_local_demo.is_(False), model=PublishedArticle),
            "articles_published_local_demo": await count(PublishedArticle.publication_status == "published", PublishedArticle.is_local_demo.is_(True), model=PublishedArticle),
            "articles_published_total": await count(PublishedArticle.publication_status == "published", model=PublishedArticle),
            "jobs": job_rows,
            "recent_failures": [
                {"run_id": str(r.id), "sector": r.requested_sector_slug, "error_code": r.error_code, "at": _iso(r.completed_at)}
                for r in (await s.scalars(select(AIWorkflowRun).where(AIWorkflowRun.status == "failed").order_by(AIWorkflowRun.started_at.desc()).limit(5))).all()
            ],
            "recent_activity": [
                {"at": _iso(a.occurred_at), "actor": a.actor, "action": a.action, "entity": a.entity_type, "id": a.entity_id}
                for a in (await s.scalars(select(AuditEvent).order_by(AuditEvent.occurred_at.desc()).limit(8))).all()
            ],
        }


@router.get("/health", dependencies=READ)
async def system_health(request: Request) -> dict[str, Any]:
    settings = request.app.state.settings
    async with _session(request) as s:
        db_ok = (await s.scalar(text("SELECT 1"))) == 1
        beats = {r.key: r for r in (await s.scalars(select(AppSetting).where(AppSetting.key.like("heartbeat:%")))).all()}
        job_rows = dict((await s.execute(select(JobRun.status, func.count()).group_by(JobRun.status))).all())
        stuck = await s.scalar(select(func.count()).where(JobRun.status == "running", JobRun.lease_expires_at < datetime.now(timezone.utc)).select_from(JobRun)) or 0
        recent_errors = [
            {"run_id": str(r.id), "error_code": r.error_code, "detail": (r.error_detail or "")[:200], "at": _iso(r.completed_at)}
            for r in (await s.scalars(select(AIWorkflowRun).where(AIWorkflowRun.status == "failed").order_by(AIWorkflowRun.started_at.desc()).limit(5))).all()
        ]
    ollama = await check_ollama(settings)
    workers = [
        {"name": k.removeprefix("heartbeat:"), "last_seen_seconds_ago": _ago(datetime.fromisoformat(v.value["at"])), "detail": {x: y for x, y in v.value.items() if x != "at"}}
        for k, v in beats.items() if k.startswith("heartbeat:worker:")
    ]
    scheduler = beats.get("heartbeat:scheduler")
    scheduler_age = _ago(datetime.fromisoformat(scheduler.value["at"])) if scheduler else None
    return {
        "api": {"status": "ok", "environment": settings.app_env},
        "postgresql": {"status": "ok" if db_ok else "down"},
        "ollama": {**ollama, "base_url": settings.ai_ollama_base_url, "agent_models": agent_models(settings)},
        "workers": workers,
        "worker_status": "running" if any((w["last_seen_seconds_ago"] or 9e9) < 120 for w in workers) else "not running",
        "scheduler": {"status": "running" if scheduler_age is not None and scheduler_age < 300 else "not running",
                      "last_tick_seconds_ago": scheduler_age, "detail": scheduler.value if scheduler else None},
        "jobs": {**job_rows, "stuck_expired_leases": stuck},
        "recent_ai_errors": recent_errors,
        "nats": "not used (PostgreSQL-backed jobs)",
    }


# ----------------------------------------------------------------------------- sectors & rooms
@router.get("/sectors", dependencies=READ)
async def list_sectors(request: Request) -> dict[str, Any]:
    cutoff = datetime.now(timezone.utc) - timedelta(hours=72)
    async with _session(request) as s:
        sectors = (await s.scalars(select(Sector).where(Sector.active.is_(True)).order_by(Sector.sort_order.nulls_last(), Sector.display_name))).all()
        src = {r[0]: (r[1], r[2]) for r in (await s.execute(
            select(NewsSourceSector.sector_slug, func.count(), func.count().filter(NewsSource.enabled.is_(True)))
            .join(NewsSource, NewsSource.id == NewsSourceSector.source_id)
            .where(NewsSourceSector.mapping_status == "reviewed").group_by(NewsSourceSector.sector_slug))).all()}
        cand: dict[str, dict[str, int]] = {}
        for slug, status, n in (await s.execute(select(StoryCandidate.sector_slug, StoryCandidate.status, func.count()).group_by(StoryCandidate.sector_slug, StoryCandidate.status))).all():
            cand.setdefault(slug, {})[status] = n
        published_drafts = select(PublishedArticle.draft_version_id).where(
            PublishedArticle.publication_status == "published"
        )
        drafts = {r[0]: r[1] for r in (await s.execute(
            select(AIWorkflowRun.requested_sector_slug, func.count()).join(AIDraftVersion, AIDraftVersion.run_id == AIWorkflowRun.id)
            .where(
                AIDraftVersion.qa_outcome.is_not(None),
                AIDraftVersion.status.in_(("ready_for_review", "needs_review", "insufficient_evidence")),
                AIDraftVersion.id.not_in(published_drafts),
            ).group_by(AIWorkflowRun.requested_sector_slug))).all()}
        pub = {r[0]: r[1] for r in (await s.execute(select(PublishedArticle.sector_slug, func.count()).where(PublishedArticle.publication_status == "published").group_by(PublishedArticle.sector_slug))).all()}
        pub_local = {r[0]: r[1] for r in (await s.execute(select(PublishedArticle.sector_slug, func.count()).where(PublishedArticle.publication_status == "published", PublishedArticle.is_local_demo.is_(True)).group_by(PublishedArticle.sector_slug))).all()}
        obs = {r[0]: r[1] for r in (await s.execute(
            select(NewsSourceSector.sector_slug, func.count(RSSItem.id)).join(RSSItem, RSSItem.source_id == NewsSourceSector.source_id)
            .where(RSSItem.fetched_at >= cutoff, RSSItem.duplicate_of_id.is_(None), NewsSourceSector.mapping_status == "reviewed").group_by(NewsSourceSector.sector_slug))).all()}
    return {"sectors": [
        {"slug": x.slug, "code": x.directory_code, "name": x.display_name, "ministry": x.ministry, "taxonomy_version": x.taxonomy_version,
         "feeds": src.get(x.slug, (0, 0))[0], "enabled_feeds": src.get(x.slug, (0, 0))[1],
         "observations_72h": obs.get(x.slug, 0), "candidates": cand.get(x.slug, {}),
         "eligible": cand.get(x.slug, {}).get("eligible", 0), "awaiting_coverage": cand.get(x.slug, {}).get("awaiting_coverage", 0),
         "drafts_for_review": drafts.get(x.slug, 0), "published": pub.get(x.slug, 0),
         "published_local_demo": pub_local.get(x.slug, 0), "has_profile": x.slug in PROFILES}
        for x in sectors]}


async def _candidate_observations(
    session,
    candidate_ids: list[UUID],
    app_env: str,
    *,
    per_candidate_limit: int = 8,
) -> dict[UUID, list[dict[str, Any]]]:
    if not candidate_ids:
        return {}
    ranked = (
        select(
            StoryCandidateItem.candidate_id.label("candidate_id"),
            RSSItem.id.label("rss_item_id"),
            func.row_number().over(
                partition_by=StoryCandidateItem.candidate_id,
                order_by=(
                    func.coalesce(RSSItem.published_at, RSSItem.fetched_at).desc(),
                    RSSItem.id,
                ),
            ).label("observation_rank"),
        )
        .join(RSSItem, RSSItem.id == StoryCandidateItem.rss_item_id)
        .where(StoryCandidateItem.candidate_id.in_(candidate_ids))
        .subquery()
    )
    rows = (
        await session.execute(
            select(ranked.c.candidate_id, RSSItem, NewsSource)
            .join(RSSItem, RSSItem.id == ranked.c.rss_item_id)
            .join(NewsSource, NewsSource.id == RSSItem.source_id)
            .where(ranked.c.observation_rank <= per_candidate_limit)
            .order_by(ranked.c.candidate_id, ranked.c.observation_rank)
        )
    ).all()
    result: dict[UUID, list[dict[str, Any]]] = {}
    for candidate_id, item, source in rows:
        blockers = ai_use_blockers(item, source, app_env)
        result.setdefault(candidate_id, []).append({
            "id": str(item.id),
            "headline": item.headline,
            "url": item.item_url,
            "publisher": source.name,
            "publisher_key": source.publisher_key,
            "published_at": _iso(item.published_at),
            "collected_at": _iso(item.fetched_at),
            "duplicate": item.duplicate_of_id is not None,
            "duplicate_of_id": str(item.duplicate_of_id) if item.duplicate_of_id else None,
            "usable": not blockers,
            "blockers": blockers,
        })
    return result


def _candidate_row(
    c: StoryCandidate,
    observations: list[dict[str, Any]] | None = None,
    *,
    generation_status: str | None = None,
    generation_run_id: str | None = None,
    generation_job_id: str | None = None,
    generation_blockers: list[str] | None = None,
) -> dict[str, Any]:
    d = c.detail or {}
    observation_rows = observations or []
    return {
        "id": str(c.id), "sector": c.sector_slug, "headline": c.headline, "status": c.status, "breaking": c.breaking,
        "items": c.item_count, "organizations": c.organization_count, "independent": c.independent_count, "required": c.required_count,
        "missing": d.get("missing_independent_publishers"), "confidence": d.get("confidence_percent"),
        "lifecycle": d.get("lifecycle"), "coverage_mode": d.get("coverage_mode"), "local_demo": bool(d.get("local_demo")),
        "first_seen": _iso(c.first_seen_at), "last_seen": _iso(c.last_seen_at),
        "cluster_id": str(c.cluster_id) if c.cluster_id else None,
        "conflicts": d.get("conflicting_details", []), "syndication_suspected": d.get("syndication_suspected", []),
        "excluded": d.get("excluded", []), "blocked_items": len(d.get("blocked_items", [])),
        "organization_keys": d.get("organizations", []), "qualifying_groups": d.get("qualifying_groups", []),
        "observations": observation_rows,
        "supporting_publishers": list(dict.fromkeys(row["publisher"] for row in observation_rows)),
        "latest_publication_at": next((row["published_at"] for row in observation_rows if row["published_at"]), None),
        "generation_status": generation_status or ("generated" if c.status == "generated" else "not_started"),
        "generation_run_id": generation_run_id,
        "generation_job_id": generation_job_id,
        "generation_blockers": generation_blockers or [],
    }


def _candidate_generation_blockers(
    candidate: StoryCandidate,
    observations: list[dict[str, Any]],
    *,
    local_demo_enabled: bool,
    production_minimum: int,
) -> list[str]:
    """Report candidate-level blockers without promoting observation duplicates to candidate state."""
    blockers: list[str] = []
    is_local_demo = bool((candidate.detail or {}).get("local_demo"))
    if is_local_demo:
        if candidate.status not in {"eligible", "awaiting_coverage", "accepted", "generated"}:
            blockers.append(f"Candidate status is {candidate.status}.")
        if not local_demo_enabled:
            blockers.append("Local-demo generation is disabled in this runtime.")
        if not any(observation["usable"] for observation in observations):
            blockers.append("No supporting RSS observation currently passes the local-demo evidence checks.")
    else:
        if candidate.status not in {"eligible", "accepted", "generated"}:
            blockers.append(f"Candidate coverage status is {candidate.status}.")
        required = max(3, int(production_minimum))
        if int(candidate.independent_count or 0) < required:
            blockers.append(f"Production generation requires at least {required} verified independent publishers.")
    return blockers


@router.get("/sectors/{sector_slug}/room", dependencies=READ)
async def sector_room(request: Request, sector_slug: str) -> dict[str, Any]:
    async with _session(request) as s:
        sector = await s.get(Sector, sector_slug)
        if sector is None:
            raise HTTPException(status_code=404, detail="Sector not found")
        cfg = await all_settings(s)
        incoming_rows = (await s.execute(
            select(RSSItem, NewsSource).join(NewsSource, NewsSource.id == RSSItem.source_id)
            .join(NewsSourceSector, and_(NewsSourceSector.source_id == NewsSource.id, NewsSourceSector.sector_slug == sector_slug, NewsSourceSector.mapping_status == "reviewed"))
            .where(RSSItem.duplicate_of_id.is_(None)).order_by(func.coalesce(RSSItem.published_at, RSSItem.fetched_at).desc()).limit(40))).all()
        incoming_ids = [item.id for item, _source in incoming_rows]
        clustered_ids = set((await s.scalars(
            select(StoryCandidateItem.rss_item_id)
            .join(StoryCandidate, StoryCandidate.id == StoryCandidateItem.candidate_id)
            .where(
                StoryCandidate.sector_slug == sector_slug,
                StoryCandidateItem.rss_item_id.in_(incoming_ids),
            )
        )).all()) if incoming_ids else set()
        candidates = (await s.scalars(select(StoryCandidate).where(StoryCandidate.sector_slug == sector_slug, StoryCandidate.status != "dismissed").order_by(StoryCandidate.breaking.desc(), StoryCandidate.last_seen_at.desc()).limit(60))).all()
        candidate_ids = [candidate.id for candidate in candidates]
        observations_by_candidate = await _candidate_observations(
            s, candidate_ids, request.app.state.settings.app_env,
        )
        latest_candidate_runs: dict[UUID, AIWorkflowRun] = {}
        active_candidate_jobs: dict[UUID, JobRun] = {}
        if candidate_ids:
            ranked_runs = (
                select(
                    AIWorkflowRun.id.label("run_id"),
                    AIWorkflowRun.candidate_id.label("candidate_id"),
                    func.row_number().over(
                        partition_by=AIWorkflowRun.candidate_id,
                        order_by=(AIWorkflowRun.started_at.desc(), AIWorkflowRun.id.desc()),
                    ).label("run_rank"),
                )
                .where(
                    AIWorkflowRun.candidate_id.in_(candidate_ids),
                    AIWorkflowRun.workflow_name == WORKFLOW_NAME,
                    AIWorkflowRun.workflow_version == WORKFLOW_VERSION,
                )
                .subquery()
            )
            for run in (await s.scalars(
                select(AIWorkflowRun)
                .join(ranked_runs, ranked_runs.c.run_id == AIWorkflowRun.id)
                .where(ranked_runs.c.run_rank == 1)
            )).all():
                if run.candidate_id is not None:
                    latest_candidate_runs[run.candidate_id] = run
            candidate_id_values = [str(candidate_id) for candidate_id in candidate_ids]
            for job in (await s.scalars(
                select(JobRun)
                .where(
                    JobRun.job_type == "generate_article",
                    JobRun.status.in_(("queued", "running")),
                    JobRun.payload["candidate_id"].as_string().in_(candidate_id_values),
                )
                .order_by(JobRun.updated_at.desc(), JobRun.id.desc())
            )).all():
                try:
                    candidate_id = UUID((job.payload or {}).get("candidate_id", ""))
                except (TypeError, ValueError):
                    continue
                active_candidate_jobs.setdefault(candidate_id, job)
        runs = (await s.scalars(select(AIWorkflowRun).where(AIWorkflowRun.requested_sector_slug == sector_slug, AIWorkflowRun.workflow_name == WORKFLOW_NAME, AIWorkflowRun.workflow_version == WORKFLOW_VERSION).order_by(AIWorkflowRun.started_at.desc()).limit(15))).all()
        drafts = (await s.execute(select(AIDraftVersion, AIWorkflowRun).join(AIWorkflowRun, AIWorkflowRun.id == AIDraftVersion.run_id).where(AIWorkflowRun.requested_sector_slug == sector_slug, AIDraftVersion.qa_outcome.is_not(None)).order_by(AIDraftVersion.created_at.desc()).limit(15))).all()
        draft_ids = [d.id for d, _r in drafts]
        published_by_draft = {
            str(draft_id): (slug, headline)
            for draft_id, slug, headline in (
                await s.execute(
                    select(
                        PublishedArticle.draft_version_id,
                        PublishedArticle.slug,
                        PublishedArticle.headline,
                    ).where(
                        PublishedArticle.draft_version_id.in_(draft_ids),
                        PublishedArticle.publication_status == "published",
                    )
                )
            ).all()
        } if draft_ids else {}
        published = (await s.scalars(select(PublishedArticle).where(PublishedArticle.sector_slug == sector_slug).order_by(PublishedArticle.published_at.desc()).limit(10))).all()
        sources = (await s.execute(select(NewsSource, PublisherOrganization).join(NewsSourceSector, NewsSourceSector.source_id == NewsSource.id).outerjoin(PublisherOrganization, PublisherOrganization.key == NewsSource.publisher_key).where(NewsSourceSector.sector_slug == sector_slug).order_by(NewsSource.name))).all()
        failed_jobs = (await s.scalars(select(JobRun).where(JobRun.status.in_(("dead", "failed")), JobRun.payload["sector_slug"].as_string() == sector_slug).order_by(JobRun.updated_at.desc()).limit(10))).all()
    profile = PROFILES.get(sector_slug)
    app_settings = request.app.state.settings
    local_demo_enabled = app_settings.app_env == "local" and app_settings.local_demo_enabled
    candidate_rows: list[dict[str, Any]] = []
    for candidate in candidates:
        observations = observations_by_candidate.get(candidate.id, [])
        run = latest_candidate_runs.get(candidate.id)
        job = active_candidate_jobs.get(candidate.id)
        generation_status = "not_started"
        generation_run_id = str(run.id) if run else None
        generation_job_id = str(job.id) if job else None
        blockers: list[str] = []
        if job is not None:
            generation_status = job.status
            blockers.append(f"A generation job is already {job.status}.")
        elif run is not None:
            generation_status = run.status
            if run.status != "failed":
                blockers.append(f"A generation run already exists ({run.status}); inspect it in Agent Monitor or Draft Review.")
        elif candidate.status == "generated":
            generation_status = "generated"

        blockers.extend(_candidate_generation_blockers(
            candidate,
            observations,
            local_demo_enabled=local_demo_enabled,
            production_minimum=cfg["min_independent_publishers"],
        ))
        candidate_rows.append(_candidate_row(
            candidate,
            observations,
            generation_status=generation_status,
            generation_run_id=generation_run_id,
            generation_job_id=generation_job_id,
            generation_blockers=blockers,
        ))
    return {
        "sector": {"slug": sector.slug, "code": sector.directory_code, "name": sector.display_name, "ministry": sector.ministry, "definition": sector.definition},
        "profile": profile.snapshot() | {"topics": list(profile.topics), "entities": list(profile.entities), "regulators": list(profile.regulators), "terminology": list(profile.terminology), "metrics": list(profile.metrics)} if profile else None,
        "requirement": {"min_independent_publishers": cfg["min_independent_publishers"], "require_verified_ownership": cfg["require_verified_ownership"]},
        "local_demo_enabled": local_demo_enabled,
        "incoming": [{"id": str(i.id), "headline": i.headline, "summary": i.summary, "publisher": src.name, "publisher_key": src.publisher_key,
                      "url": i.item_url, "published_at": _iso(i.published_at), "collected_at": _iso(i.fetched_at),
                      "eligible": bool(i.processing_eligible), "age_policy": i.age_policy_status,
                      "clustered": i.id in clustered_ids} for i, src in incoming_rows],
        "candidates": candidate_rows,
        "runs": [{"id": str(r.id), "status": r.status, "error_code": r.error_code, "started_at": _iso(r.started_at), "candidate_id": str(r.candidate_id) if r.candidate_id else None, "model": r.model} for r in runs],
        "drafts": [{
            "id": str(d.id),
            "title": (published_by_draft.get(str(d.id)) or (None, d.title))[1],
            "status": d.status,
            "qa_outcome": d.qa_outcome,
            "created_at": _iso(d.created_at),
            "run_id": str(r.id),
            "published_slug": (published_by_draft.get(str(d.id)) or (None, None))[0],
        } for d, r in drafts],
        "published": [{"id": str(p.id), "headline": p.headline, "slug": p.slug, "published_at": _iso(p.published_at), "status": p.publication_status, "local": p.is_local_demo} for p in published],
        "sources": [{"id": str(x.id), "name": x.name, "feed_url": x.feed_url, "enabled": x.enabled, "permission": x.permission_status, "scope": x.environment_scope,
                     "health": x.health_status, "last_success": _iso(x.last_successful_poll_at), "last_error": x.last_error_summary,
                     "publisher": o.display_name if o else None, "publisher_key": x.publisher_key, "org_type": o.org_type if o else None,
                     "ownership": o.ownership_status if o else None, "ownership_group": o.ownership_group if o else None} for x, o in sources],
        "failed_jobs": [{"id": str(j.id), "type": j.job_type, "error": j.last_error, "attempts": j.attempts} for j in failed_jobs],
    }


class RefreshBody(BaseModel):
    sector_slug: str


@router.post("/candidates/refresh", dependencies=WRITE)
async def refresh_candidates(request: Request, body: RefreshBody) -> dict[str, Any]:
    async with _session(request) as s:
        if await s.get(Sector, body.sector_slug) is None:
            raise HTTPException(status_code=404, detail="Sector not found")
        settings = request.app.state.settings
        cfg = await all_settings(s)
        local_demo = settings.app_env == "local" and settings.local_demo_enabled
        touched = await refresh_sector_candidates(
            s, body.sector_slug, settings=cfg, app_env=settings.app_env,
            allow_local_demo=local_demo,
        )
        await s.commit()
        return {
            "candidates": [_candidate_row(c) for c in touched],
            "local_demo": local_demo,
            "message": (
                f"{len(touched)} candidate(s) refreshed."
                if touched else "No usable story group was found in the current source window."
            ),
        }


@router.get("/candidates/{candidate_id}", dependencies=READ)
async def candidate_detail(request: Request, candidate_id: UUID) -> dict[str, Any]:
    async with _session(request) as s:
        c = await s.get(StoryCandidate, candidate_id)
        if c is None:
            raise HTTPException(status_code=404, detail="Story candidate not found")
        runs = (await s.scalars(select(AIWorkflowRun).where(AIWorkflowRun.candidate_id == c.id).order_by(AIWorkflowRun.started_at.desc()).limit(20))).all()
        observations = await _candidate_observations(s, [c.id], request.app.state.settings.app_env)
        return {**_candidate_row(c, observations.get(c.id, [])), "detail": c.detail,
                "runs": [{"id": str(r.id), "status": r.status, "error_code": r.error_code, "started_at": _iso(r.started_at)} for r in runs]}


class DecisionBody(BaseModel):
    reason: str = Field(min_length=5, max_length=1000)


@router.post("/candidates/{candidate_id}/accept", dependencies=WRITE)
async def accept(request: Request, candidate_id: UUID, body: DecisionBody) -> dict[str, Any]:
    actor = _actor(request)
    async with _session(request) as s:
        try:
            c = await accept_candidate(
                s, candidate_id, actor=actor, reason=body.reason,
                allow_local_demo=(
                    request.app.state.settings.app_env == "local"
                    and request.app.state.settings.local_demo_enabled
                ),
            )
        except LookupError:
            raise HTTPException(status_code=404, detail="Story candidate not found") from None
        except ValueError as error:
            raise HTTPException(status_code=409, detail=str(error)) from None
        record_audit(s, actor=actor, action="candidate.accepted", entity_type="story_candidate", entity_id=str(c.id), detail={"reason": body.reason, "cluster_id": str(c.cluster_id)})
        await s.commit()
        return _candidate_row(c)


class SectorGenerateBody(BaseModel):
    candidate_id: UUID | None = None


@router.post("/sectors/{sector_slug}/generate", status_code=202, dependencies=WRITE)
async def generate_sector_news(request: Request, sector_slug: str, body: SectorGenerateBody | None = None) -> dict[str, Any]:
    """Queue a production-gated run from the sector's best current eligible story."""
    settings = request.app.state.settings
    actor = _actor(request)
    async with _session(request) as s:
        sector = await s.get(Sector, sector_slug)
        if sector is None or not sector.active:
            raise HTTPException(status_code=404, detail="Sector not found")
        if sector_slug not in PROFILES:
            raise HTTPException(status_code=422, detail="No specialist newsroom profile exists for this sector.")
        cfg = await all_settings(s)
        touched = await refresh_sector_candidates(
            s, sector_slug, settings=cfg, app_env=settings.app_env, allow_local_demo=False,
        )
        required = max(3, int(cfg["min_independent_publishers"]))
        touched_by_id = {c.id: c for c in touched}
        if body and body.candidate_id is not None:
            candidate = touched_by_id.get(body.candidate_id)
            if candidate is None:
                stored = await s.get(StoryCandidate, body.candidate_id)
                if stored is None or stored.sector_slug != sector_slug:
                    raise HTTPException(status_code=404, detail="Story candidate not found in this sector")
                raise HTTPException(
                    status_code=409,
                    detail="This story is not in the current refreshed candidate set. Refresh the sector room and choose a recent eligible story.",
                )
            if candidate.sector_slug != sector_slug:
                raise HTTPException(status_code=404, detail="Story candidate not found in this sector")
        else:
            pool = [
                c for c in touched
                if c.status in ("eligible", "accepted")
                and not (c.detail or {}).get("local_demo")
                and int(c.independent_count or 0) >= required
                and int(c.required_count or 0) >= required
            ]
            pool.sort(
                key=lambda c: (
                    c.breaking,
                    int(c.independent_count or 0),
                    c.item_count,
                    c.last_seen_at.isoformat() if c.last_seen_at else "",
                ),
                reverse=True,
            )
            if not pool:
                blockers: list[str] = []
                best = max(
                    (c for c in touched if not (c.detail or {}).get("local_demo")),
                    key=lambda c: (int(c.independent_count or 0), c.item_count,
                                   c.last_seen_at.isoformat() if c.last_seen_at else ""),
                    default=None,
                )
                if best is not None:
                    blockers.append(
                        f"Generation blocked: {int(best.independent_count or 0)} of {required} "
                        "required verified independent publishers for the best current story."
                    )
                    blockers.extend(
                        f"{row.get('publisher_key', 'publisher')}: {row.get('reason', 'not eligible')}"
                        for row in (best.detail or {}).get("excluded", [])[:5]
                    )
                    blockers.extend(
                        f"Observation {row.get('rss_item_id', '')}: " + ", ".join(row.get("reasons", []))
                        for row in (best.detail or {}).get("blocked_items", [])[:5]
                    )
                else:
                    blockers.append(
                        "No current sector-relevant story is available from reviewed RSS observations "
                        "that are authorized for local AI use."
                    )
                raise HTTPException(
                    status_code=409,
                    detail={
                        "message": "No production-eligible story is available for generation.",
                        "blockers": blockers,
                    },
                )
            candidate = pool[0]

        detail = candidate.detail or {}
        if detail.get("local_demo"):
            raise HTTPException(status_code=409, detail="Local-demo candidates cannot use production generation.")
        if candidate.status not in ("eligible", "accepted"):
            actual = int(candidate.independent_count or 0)
            blockers = [
                f"Generation blocked: {actual} of {required} required verified independent publishers."
            ]
            blockers.extend(
                f"{row.get('publisher_key', 'publisher')}: {row.get('reason', 'not eligible')}"
                for row in detail.get("excluded", [])[:5]
            )
            raise HTTPException(
                status_code=409,
                detail={"message": "This story has not met the production source gate.", "blockers": blockers},
            )
        if int(candidate.independent_count or 0) < required:
            raise HTTPException(
                status_code=409,
                detail={
                    "message": f"Generation blocked: {int(candidate.independent_count or 0)} of {required} required verified independent publishers.",
                    "blockers": list(detail.get("excluded", [])),
                },
            )
        if candidate.status == "eligible":
            try:
                candidate = await accept_candidate(
                    s, candidate.id, actor=actor,
                    reason="Editor requested production generation from the best eligible sector story.",
                    allow_local_demo=False,
                )
            except ValueError as error:
                raise HTTPException(status_code=409, detail=str(error)) from None
        if candidate.cluster_id is None:
            raise HTTPException(status_code=409, detail="The eligible story has no accepted cluster; refresh and review it again.")

        runs = (await s.scalars(select(AIWorkflowRun).where(
            AIWorkflowRun.candidate_id == candidate.id,
            AIWorkflowRun.workflow_name == WORKFLOW_NAME,
            AIWorkflowRun.workflow_version == WORKFLOW_VERSION,
        ))).all()
        active_or_completed = [run for run in runs if run.status != "failed"]
        if active_or_completed:
            raise HTTPException(
                status_code=409,
                detail="This story already has a generation run. Review its draft or choose another story.",
            )
        previous_revisions = [
            int((run.source_snapshot or {}).get("revision", 1))
            for run in runs
        ]
        revision = max(previous_revisions, default=0) + 1
        job, created = await jobs.enqueue(
            s, "generate_article",
            {"candidate_id": str(candidate.id), "actor": actor, "revision": revision, "feedback": None},
            dedupe_key=f"generate:{candidate.id}:{revision}", priority=20, max_attempts=3,
        )
        record_audit(
            s, actor=actor, action="generation.requested", entity_type="story_candidate",
            entity_id=str(candidate.id),
            detail={"job_id": str(job.id), "revision": revision, "local_demo": False, "sector": sector_slug},
        )
        await s.commit()
        return {
            "job_id": str(job.id), "created": created, "candidate_id": str(candidate.id),
            "status": job.status, "local_demo": False, "revision": revision,
        }


@router.post("/sectors/{sector_slug}/generate-local-demo", status_code=202, dependencies=WRITE)
async def generate_sector_local_demo(request: Request, sector_slug: str, body: SectorGenerateBody | None = None) -> dict[str, Any]:
    """Keep the explicitly labelled local-demo path separate from production generation."""
    settings = request.app.state.settings
    if settings.app_env != "local" or not settings.local_demo_enabled:
        raise HTTPException(status_code=404, detail="Not found")
    actor = _actor(request)
    async with _session(request) as s:
        sector = await s.get(Sector, sector_slug)
        if sector is None or not sector.active:
            raise HTTPException(status_code=404, detail="Sector not found")
        if sector_slug not in PROFILES:
            raise HTTPException(status_code=422, detail="No specialist newsroom profile exists for this sector.")
        cfg = await all_settings(s)
        touched = await refresh_sector_candidates(
            s, sector_slug, settings=cfg, app_env=settings.app_env, allow_local_demo=True,
        )
        if body and body.candidate_id is not None:
            candidate = await s.get(StoryCandidate, body.candidate_id)
            if candidate is None or candidate.sector_slug != sector_slug:
                raise HTTPException(status_code=404, detail="Story candidate not found in this sector")
        else:
            pool = [c for c in touched if (c.detail or {}).get("local_demo") and c.status not in ("generated", "dismissed")]
            if not pool:
                raise HTTPException(status_code=409, detail="No local-demo story candidate is available.")
            pool.sort(key=lambda c: (c.item_count, c.last_seen_at.isoformat() if c.last_seen_at else ""), reverse=True)
            candidate = pool[0]
        if not (candidate.detail or {}).get("local_demo"):
            raise HTTPException(status_code=409, detail="This action only accepts explicitly labelled local-demo candidates.")
        if candidate.status not in ("accepted", "generated"):
            try:
                candidate = await accept_candidate(
                    s, candidate.id, actor=actor,
                    reason="Local demo generation requested from the sector room.",
                    allow_local_demo=True,
                )
            except ValueError as error:
                raise HTTPException(status_code=409, detail=str(error)) from None
        prior_runs = (await s.scalars(select(AIWorkflowRun).where(
            AIWorkflowRun.candidate_id == candidate.id,
            AIWorkflowRun.workflow_name == WORKFLOW_NAME,
            AIWorkflowRun.workflow_version == WORKFLOW_VERSION,
        ))).all()
        if any(run.status != "failed" for run in prior_runs):
            raise HTTPException(status_code=409, detail="This demo story already has a generation run.")
        candidate_id_text = str(candidate.id)
        active_job = await s.scalar(select(JobRun.id).where(
            JobRun.job_type == "generate_article",
            JobRun.status.in_(("queued", "running")),
            JobRun.payload["candidate_id"].as_string() == candidate_id_text,
        ).limit(1))
        if active_job is not None:
            raise HTTPException(status_code=409, detail="This demo story already has an active generation job.")
        previous_revisions = [int((run.source_snapshot or {}).get("revision", 1)) for run in prior_runs]
        revision = max(previous_revisions, default=0) + 1
        job, created = await jobs.enqueue(
            s, "generate_article",
            {"candidate_id": candidate_id_text, "actor": actor, "revision": revision, "feedback": None},
            dedupe_key=f"generate:{candidate.id}:{revision}", priority=20, max_attempts=3,
        )
        record_audit(s, actor=actor, action="generation.requested", entity_type="story_candidate",
                     entity_id=str(candidate.id), detail={"job_id": str(job.id), "revision": revision,
                                                          "local_demo": True, "sector": sector_slug})
        await s.commit()
        return {"job_id": str(job.id), "created": created, "candidate_id": str(candidate.id),
                "status": job.status, "local_demo": True, "revision": revision}


@router.post("/candidates/{candidate_id}/dismiss", dependencies=WRITE)
async def dismiss(request: Request, candidate_id: UUID, body: DecisionBody) -> dict[str, Any]:
    actor = _actor(request)
    async with _session(request) as s:
        c = await s.get(StoryCandidate, candidate_id, with_for_update=True)
        if c is None:
            raise HTTPException(status_code=404, detail="Story candidate not found")
        if c.status in ("accepted", "generated"):
            raise HTTPException(status_code=409, detail="An accepted cluster cannot be dismissed")
        c.status = "dismissed"
        c.detail = {**c.detail, "dismissed_by": actor, "dismiss_reason": body.reason}
        record_audit(s, actor=actor, action="candidate.dismissed", entity_type="story_candidate", entity_id=str(c.id), detail={"reason": body.reason})
        await s.commit()
        return _candidate_row(c)


class GenerateBody(BaseModel):
    feedback: str | None = Field(default=None, max_length=3000)


@router.post("/candidates/{candidate_id}/generate", status_code=202, dependencies=WRITE)
async def generate(request: Request, candidate_id: UUID, body: GenerateBody | None = None) -> dict[str, Any]:
    """Queue one generation. The queue's dedupe key makes a double click return the same job."""
    actor = _actor(request)
    async with _session(request) as s:
        c = await s.get(StoryCandidate, candidate_id)
        if c is None:
            raise HTTPException(status_code=404, detail="Story candidate not found")
        if c.status not in ("accepted", "generated") or c.cluster_id is None:
            raise HTTPException(status_code=409, detail="Accept the story cluster before generating an article.")
        local_demo = bool((c.detail or {}).get("local_demo"))
        if local_demo and (
            request.app.state.settings.app_env != "local"
            or not request.app.state.settings.local_demo_enabled
        ):
            raise HTTPException(status_code=404, detail="Not found")
        if local_demo:
            raise HTTPException(
                status_code=409,
                detail="Use the sector room's explicitly labelled local-demo generation action.",
            )
        cfg = await all_settings(s)
        required = max(3, int(cfg["min_independent_publishers"]))
        if not local_demo and int(c.independent_count or 0) < required:
            raise HTTPException(
                status_code=409,
                detail=f"Generation blocked: {int(c.independent_count or 0)} of {required} required verified independent publishers.",
            )
        runs = (await s.scalars(select(AIWorkflowRun).where(
            AIWorkflowRun.candidate_id == c.id,
            AIWorkflowRun.workflow_name == WORKFLOW_NAME,
            AIWorkflowRun.workflow_version == WORKFLOW_VERSION,
        ))).all()
        prior = [run for run in runs if run.status != "failed"]
        if prior and not (body and body.feedback):
            raise HTTPException(status_code=409, detail="A draft already exists for this story. Use 'Request AI revision' with feedback for another version.")
        prior_revisions = [int((run.source_snapshot or {}).get("revision", 1)) for run in runs]
        revision = max(prior_revisions, default=0) + 1
        job, created = await jobs.enqueue(
            s, "generate_article", {"candidate_id": str(c.id), "actor": actor, "revision": revision, "feedback": body.feedback if body else None},
            dedupe_key=f"generate:{c.id}:{revision}", priority=20, max_attempts=3)
        record_audit(s, actor=actor, action="generation.requested", entity_type="story_candidate", entity_id=str(c.id), detail={"job_id": str(job.id), "revision": revision, "local_demo": local_demo})
        await s.commit()
        return {"job_id": str(job.id), "created": created, "revision": revision, "status": job.status}


# ----------------------------------------------------------------------------- runs / agent monitor
def _step_view(step: AIWorkflowStep | None, name: str) -> dict[str, Any]:
    if step is None:
        return {"agent": name, "status": "NOT STARTED"}
    result = step.result or {}
    return {
        "agent": name, "status": step.status.upper(), "model": step.model, "provider": step.provider,
        "started_at": _iso(step.started_at), "completed_at": _iso(step.completed_at),
        "duration_ms": result.get("duration_ms"), "attempts": result.get("attempts"),
        "input_reference": step.input_reference, "output": result.get("output"), "parsed": result.get("parsed"),
        "error_code": step.error_code, "error_detail": step.error_detail,
    }


@router.get("/runs", dependencies=READ)
async def list_runs(request: Request, sector_slug: str | None = None, status: str | None = None, limit: int = Query(50, ge=1, le=200)) -> dict[str, Any]:
    async with _session(request) as s:
        q = select(AIWorkflowRun).where(AIWorkflowRun.workflow_name == WORKFLOW_NAME, AIWorkflowRun.workflow_version == WORKFLOW_VERSION)
        if sector_slug:
            q = q.where(AIWorkflowRun.requested_sector_slug == sector_slug)
        if status:
            q = q.where(AIWorkflowRun.status == status)
        runs = (await s.scalars(q.order_by(AIWorkflowRun.started_at.desc()).limit(limit))).all()
        out = []
        for r in runs:
            steps = {x.step_name: x for x in (await s.scalars(select(AIWorkflowStep).where(AIWorkflowStep.run_id == r.id))).all()}
            draft = await s.scalar(select(AIDraftVersion).where(AIDraftVersion.run_id == r.id))
            out.append({"id": str(r.id), "sector": r.requested_sector_slug, "status": r.status, "error_code": r.error_code,
                        "started_at": _iso(r.started_at), "completed_at": _iso(r.completed_at), "candidate_id": str(r.candidate_id) if r.candidate_id else None,
                        "local_demo": is_local_demo_run(r), "coverage_mode": (r.source_snapshot or {}).get("coverage_mode"),
                        "agents": {n: (steps[n].status if n in steps else "not_started") for n in AGENT_STEPS},
                        "draft_id": str(draft.id) if draft else None, "qa_outcome": draft.qa_outcome if draft else None})
        return {"runs": out}


@router.get("/runs/{run_id}", dependencies=READ)
async def run_detail(request: Request, run_id: UUID) -> dict[str, Any]:
    async with _session(request) as s:
        r = await s.get(AIWorkflowRun, run_id)
        if r is None:
            raise HTTPException(status_code=404, detail="Run not found")
        steps = {x.step_name: x for x in (await s.scalars(select(AIWorkflowStep).where(AIWorkflowStep.run_id == r.id))).all()}
        draft = await s.scalar(select(AIDraftVersion).where(AIDraftVersion.run_id == r.id))
        snap = r.source_snapshot or {}
        generation_qa = steps["deterministic_qa"].result if "deterministic_qa" in steps else None
        initial_qa = steps["deterministic_qa_initial"].result if "deterministic_qa_initial" in steps else None
        qa = generation_qa
        qa_source = "generation_step"
        draft_status = None
        published_slug = None
        if draft is not None:
            draft_status = draft.status
            checks = (await s.scalars(
                select(ArticleQACheck)
                .where(ArticleQACheck.draft_version_id == draft.id)
                .order_by(ArticleQACheck.created_at.desc())
            )).all()
            newest: dict[str, ArticleQACheck] = {}
            for check in checks:
                newest.setdefault(check.check_name, check)
            report = draft.quality_report or {}
            qa = {
                "outcome": draft.qa_outcome,
                "breakdown": report.get("breakdown"),
                "checks": [
                    {
                        "name": check.check_name,
                        "status": check.status,
                        "blocking": check.blocking,
                        "metric": check.metric,
                        "detail": check.detail,
                    }
                    for check in newest.values()
                ],
            }
            qa_source = "latest_draft"
            published_slug = await s.scalar(
                select(PublishedArticle.slug).where(
                    PublishedArticle.draft_version_id == draft.id,
                    PublishedArticle.publication_status == "published",
                ).order_by(PublishedArticle.published_at.desc()).limit(1)
            )
        return {
            "id": str(r.id), "workflow": r.workflow_name, "version": r.workflow_version, "sector": r.requested_sector_slug, "status": r.status,
            "error_code": r.error_code, "error_detail": r.error_detail, "started_at": _iso(r.started_at), "completed_at": _iso(r.completed_at),
            "candidate_id": str(r.candidate_id) if r.candidate_id else None, "cluster_id": str(r.cluster_id) if r.cluster_id else None,
            "local_demo": is_local_demo_run(r), "coverage_mode": snap.get("coverage_mode"),
            "idempotency_key": r.idempotency_key, "requested_by": snap.get("requested_by"), "agent_models": snap.get("agent_models"),
            "sector_profile": r.sector_profile, "independence": {"independent": snap.get("independent_publishers"), "required": snap.get("required_publishers"), "organizations": snap.get("organizations")},
            "evidence": snap.get("evidence", []),
            "agents": [_step_view(steps.get(n), n) for n in AGENT_STEPS],
            # New runs record a provider-aware preflight step; keep showing older
            # Ollama-only runs without rewriting their history.
            "preflight": (
                _step_view(step, step.step_name)
                if (step := steps.get("provider_preflight") or steps.get("ollama_preflight"))
                else None
            ),
            "qa": qa,
            "qa_source": qa_source,
            "initial_qa": initial_qa,
            "generation_qa": generation_qa,
            "draft_id": str(draft.id) if draft else None,
            "draft_status": draft_status,
            "published_slug": published_slug,
        }


# ----------------------------------------------------------------------------- drafts / review
@router.get("/drafts", dependencies=READ)
async def list_drafts(request: Request, sector_slug: str | None = None, qa: str | None = None, limit: int = Query(50, ge=1, le=200)) -> dict[str, Any]:
    async with _session(request) as s:
        q = select(AIDraftVersion, AIWorkflowRun).join(AIWorkflowRun, AIWorkflowRun.id == AIDraftVersion.run_id).where(AIDraftVersion.qa_outcome.is_not(None))
        if sector_slug:
            q = q.where(AIWorkflowRun.requested_sector_slug == sector_slug)
        if qa:
            q = q.where(AIDraftVersion.qa_outcome == qa.upper())
        rows = (await s.execute(q.order_by(AIDraftVersion.created_at.desc()).limit(limit))).all()
        out = []
        for d, r in rows:
            decision = await s.scalar(select(EditorialReviewDecision.decision).where(EditorialReviewDecision.draft_version_id == d.id).order_by(EditorialReviewDecision.created_at.desc()).limit(1))
            pub = await s.scalar(select(PublishedArticle.slug).where(PublishedArticle.draft_version_id == d.id, PublishedArticle.publication_status == "published"))
            out.append({"id": str(d.id), "title": d.title, "sector": r.requested_sector_slug, "status": d.status, "qa_outcome": d.qa_outcome,
                        "created_at": _iso(d.created_at), "latest_decision": decision, "published_slug": pub, "run_id": str(r.id),
                        "coverage": (d.quality_report or {}).get("breakdown", {}).get("evidence_coverage_percent")})
        return {"drafts": out}


@router.get("/drafts/{draft_id}", dependencies=READ)
async def draft_review(request: Request, draft_id: UUID) -> dict[str, Any]:
    settings = request.app.state.settings
    async with _session(request) as s:
        d = await s.get(AIDraftVersion, draft_id)
        if d is None:
            raise HTTPException(status_code=404, detail="Draft not found")
        run = await s.get(AIWorkflowRun, d.run_id)
        revisions = (await s.scalars(select(EditorialArticleRevision).where(EditorialArticleRevision.draft_version_id == d.id).order_by(EditorialArticleRevision.revision_number.desc()))).all()
        latest = revisions[0] if revisions else None
        claims = latest_revision_claims(list((await s.scalars(select(AIDraftClaim).where(AIDraftClaim.draft_version_id == d.id).order_by(AIDraftClaim.ordinal))).all()))
        evidence_rows = {e.id: e for e in (await s.scalars(select(AIWorkflowEvidence).where(AIWorkflowEvidence.run_id == d.run_id))).all()}
        items = {str(i.id): i for i in (await s.scalars(select(RSSItem).where(RSSItem.id.in_([e.rss_item_id for e in evidence_rows.values()])))).all()} if evidence_rows else {}
        claim_out = []
        for c in claims:
            links = (await s.scalars(select(AIDraftClaimEvidence).where(AIDraftClaimEvidence.claim_id == c.id))).all()
            seen, refs = set(), []
            for link in links:
                e = evidence_rows.get(link.evidence_id)
                if e is None or str(e.rss_item_id) in seen:
                    continue
                seen.add(str(e.rss_item_id))
                it = items.get(str(e.rss_item_id))
                refs.append({"publisher": e.publisher, "url": e.source_url, "excerpt": ((it.summary or it.headline) if it else "")[:300]})
            claim_out.append({"ordinal": c.ordinal, "text": c.claim_text, "status": c.verification_status, "evidence": refs, "detail": c.verification_detail})
        checks = (await s.scalars(select(ArticleQACheck).where(ArticleQACheck.draft_version_id == d.id).order_by(ArticleQACheck.created_at.desc()))).all()
        newest = {}
        for ch in checks:  # newest result per check name
            newest.setdefault(ch.check_name, ch)
        images = (await s.scalars(select(ArticleImage).where(ArticleImage.draft_version_id == d.id).order_by(ArticleImage.created_at))).all()
        decisions = (await s.scalars(select(EditorialReviewDecision).where(EditorialReviewDecision.draft_version_id == d.id).order_by(EditorialReviewDecision.created_at.desc()))).all()
        published = await s.scalar(select(PublishedArticle).where(PublishedArticle.draft_version_id == d.id).order_by(PublishedArticle.published_at.desc()).limit(1))
        local_demo = is_local_demo_run(run)
        approval_blockers = (await _reader_publication_context(s, d, settings, require_approval=False, local_demo=local_demo))[0]
        publish_blockers = (await _reader_publication_context(s, d, settings, require_approval=True, local_demo=local_demo))[0]
        steps = {x.step_name: x for x in (await s.scalars(select(AIWorkflowStep).where(AIWorkflowStep.run_id == d.run_id))).all()}
        report = d.quality_report or {}
        return {
            "id": str(d.id), "status": d.status, "qa_outcome": d.qa_outcome, "sector": run.requested_sector_slug, "run_id": str(run.id),
            "local_demo": local_demo, "coverage_mode": (run.source_snapshot or {}).get("coverage_mode"),
            "headline": latest.title if latest else d.title, "markdown": latest.markdown if latest else d.markdown,
            "revision_number": latest.revision_number if latest else None,
            "ai_assisted": True, "sector_profile": run.sector_profile,
            "breakdown": report.get("breakdown"),
            "checks": [{"name": c.check_name, "status": c.status, "blocking": c.blocking, "metric": c.metric, "detail": c.detail} for c in newest.values()],
            "claims": claim_out,
            "agents": [_step_view(steps.get(n), n) for n in AGENT_STEPS],
            "images": [{"id": str(i.id), "url": i.image_url, "provider": i.provider, "attribution": i.attribution, "source_page_url": i.source_page_url,
                        "rights_status": i.rights_status, "rights_reference": i.rights_reference, "status": i.status, "retrieved_at": _iso(i.retrieved_at)} for i in images],
            "revisions": [{"number": r.revision_number, "editor": r.editor_identity, "note": r.change_note, "at": _iso(r.created_at)} for r in revisions],
            "decisions": [{"decision": x.decision, "reviewer": x.reviewer_identity, "rationale": x.rationale.split("\n[igen-approval")[0], "at": _iso(x.created_at)} for x in decisions],
            "approval_blockers": approval_blockers, "publish_blockers": publish_blockers,
            "published": {"slug": published.slug, "status": published.publication_status, "published_at": _iso(published.published_at), "local": published.is_local_demo} if published else None,
            "sources": (run.source_snapshot or {}).get("evidence", []),
            "independence": {"independent": (run.source_snapshot or {}).get("independent_publishers"), "required": (run.source_snapshot or {}).get("required_publishers")},
        }


@router.post("/drafts/{draft_id}/request-revision", status_code=202, dependencies=WRITE)
async def request_revision(request: Request, draft_id: UUID, body: GenerateBody) -> dict[str, Any]:
    if not body.feedback or len(body.feedback.strip()) < 10:
        raise HTTPException(status_code=422, detail="Provide revision feedback of at least 10 characters.")
    actor = _actor(request)
    async with _session(request) as s:
        d = await s.get(AIDraftVersion, draft_id)
        run = await s.get(AIWorkflowRun, d.run_id) if d else None
        if run is None or run.candidate_id is None:
            raise HTTPException(status_code=404, detail="Draft has no story candidate to regenerate from")
        revision = (await s.scalar(select(func.count()).select_from(AIWorkflowRun).where(AIWorkflowRun.candidate_id == run.candidate_id, AIWorkflowRun.status != "failed")) or 0) + 1
        job, created = await jobs.enqueue(s, "generate_article", {"candidate_id": str(run.candidate_id), "actor": actor, "revision": revision, "feedback": body.feedback},
                                          dedupe_key=f"generate:{run.candidate_id}:{revision}", priority=20, max_attempts=3)
        record_audit(s, actor=actor, action="revision.requested", entity_type="ai_draft_version", entity_id=str(d.id), detail={"job_id": str(job.id)})
        await s.commit()
        return {"job_id": str(job.id), "created": created, "revision": revision}


# ----------------------------------------------------------------------------- images
class ImageBody(BaseModel):
    image_url: str = Field(min_length=8, max_length=2000)
    provider: str = Field(min_length=2, max_length=120)
    attribution: str = Field(min_length=2, max_length=500)
    source_page_url: str | None = Field(default=None, max_length=2000)
    rights_status: str = Field(pattern="^(publisher_permitted|licensed|original_ai|editor_confirmed)$")
    rights_reference: str = Field(min_length=8, max_length=1000)


class ImageRightsBody(BaseModel):
    rights_status: str = Field(pattern="^(publisher_permitted|licensed|original_ai|editor_confirmed)$")
    rights_reference: str = Field(min_length=8, max_length=1000)
    attribution: str | None = Field(default=None, min_length=2, max_length=500)


async def verify_image_url(request: Request, url: str) -> tuple[bool, str]:
    """Reject private addresses and broken links before an image can be selected (no scraping)."""
    override = getattr(request.app.state, "image_checker", None)
    if override is not None:
        return await override(url)
    try:
        host, port = validate_url_syntax(url)
        await resolve_public_addresses(host, port)
        async with httpx.AsyncClient(timeout=8.0, follow_redirects=False) as client:
            response = await client.head(url)
            ctype = response.headers.get("content-type", "")
            if response.status_code >= 400 or not ctype.startswith("image/"):
                return False, f"image URL answered {response.status_code} {ctype or 'without an image content type'}"
    except (SafeFetchError, httpx.HTTPError, OSError) as error:
        return False, f"image URL could not be verified: {type(error).__name__}"
    return True, "ok"


@router.post("/drafts/{draft_id}/images", status_code=201, dependencies=WRITE)
async def add_image(request: Request, draft_id: UUID, body: ImageBody) -> dict[str, Any]:
    actor = _actor(request)
    ok, why = await verify_image_url(request, body.image_url)
    if not ok:
        raise HTTPException(status_code=422, detail=why)
    async with _session(request) as s:
        d = await s.get(AIDraftVersion, draft_id)
        if d is None:
            raise HTTPException(status_code=404, detail="Draft not found")
        img = ArticleImage(draft_version_id=d.id, image_url=body.image_url, provider=body.provider, attribution=body.attribution,
                           source_page_url=body.source_page_url, rights_status=body.rights_status, rights_reference=body.rights_reference,
                           status="candidate", retrieved_at=datetime.now(timezone.utc), decided_by=actor)
        s.add(img)
        record_audit(s, actor=actor, action="image.added", entity_type="ai_draft_version", entity_id=str(d.id), detail={"url": body.image_url, "rights": body.rights_status})
        await s.commit()
        return {"id": str(img.id)}


@router.post("/images/{image_id}/select", dependencies=WRITE)
async def select_image(request: Request, image_id: UUID, body: ImageRightsBody) -> dict[str, Any]:
    actor = _actor(request)
    async with _session(request) as s:
        img = await s.get(ArticleImage, image_id)
        if img is None:
            raise HTTPException(status_code=404, detail="Image not found")
        ok, why = await verify_image_url(request, img.image_url)
        if not ok:
            img.status = "broken"
            await s.commit()
            raise HTTPException(status_code=422, detail=why)
        for other in (await s.scalars(select(ArticleImage).where(ArticleImage.draft_version_id == img.draft_version_id, ArticleImage.status == "selected"))).all():
            other.status = "candidate"
        img.status, img.rights_status, img.rights_reference, img.decided_by = "selected", body.rights_status, body.rights_reference, actor
        if body.attribution:
            img.attribution = body.attribution
        d = await s.get(AIDraftVersion, img.draft_version_id)
        report = await requalify_draft(s, d, actor=actor, reason="image selected")
        record_audit(s, actor=actor, action="image.selected", entity_type="article_image", entity_id=str(img.id), detail={"rights": body.rights_status, "reference": body.rights_reference})
        await s.commit()
        return {"selected": True, "qa_outcome": report.outcome if report else None}


@router.post("/images/{image_id}/remove", dependencies=WRITE)
async def remove_image(request: Request, image_id: UUID) -> dict[str, Any]:
    actor = _actor(request)
    async with _session(request) as s:
        img = await s.get(ArticleImage, image_id)
        if img is None:
            raise HTTPException(status_code=404, detail="Image not found")
        img.status, img.decided_by = "removed", actor
        d = await s.get(AIDraftVersion, img.draft_version_id)
        report = await requalify_draft(s, d, actor=actor, reason="image removed")
        record_audit(s, actor=actor, action="image.removed", entity_type="article_image", entity_id=str(img.id), detail={})
        await s.commit()
        return {"removed": True, "qa_outcome": report.outcome if report else None}


# ----------------------------------------------------------------------------- sources & publishers
@router.get("/sources", dependencies=READ)
async def list_sources(request: Request, sector_slug: str | None = None, q: str | None = None, permission: str | None = None,
                       health: str | None = None, enabled: bool | None = None, limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0)) -> dict[str, Any]:
    async with _session(request) as s:
        base = select(NewsSource, PublisherOrganization).outerjoin(PublisherOrganization, PublisherOrganization.key == NewsSource.publisher_key)
        if sector_slug:
            base = base.join(NewsSourceSector, NewsSourceSector.source_id == NewsSource.id).where(NewsSourceSector.sector_slug == sector_slug)
        if q:
            like = f"%{q.lower()}%"
            base = base.where(or_(func.lower(NewsSource.name).like(like), func.lower(NewsSource.feed_url).like(like)))
        if permission:
            base = base.where(NewsSource.permission_status == permission)
        if health:
            base = base.where(NewsSource.health_status == health)
        if enabled is not None:
            base = base.where(NewsSource.enabled.is_(enabled))
        total = await s.scalar(select(func.count()).select_from(base.subquery()))
        rows = (await s.execute(base.order_by(NewsSource.name).limit(limit).offset(offset))).all()
        counts = {r[0]: (r[1], r[2]) for r in (await s.execute(
            select(RSSItem.source_id, func.count(), func.count().filter(RSSItem.duplicate_of_id.is_not(None))).where(RSSItem.source_id.in_([x.id for x, _ in rows])).group_by(RSSItem.source_id))).all()} if rows else {}
        sectors = {}
        for sid, slug in (await s.execute(select(NewsSourceSector.source_id, NewsSourceSector.sector_slug).where(NewsSourceSector.source_id.in_([x.id for x, _ in rows])))).all() if rows else []:
            sectors.setdefault(sid, []).append(slug)
        return {"total": total, "sources": [{
            "id": str(x.id), "code": x.code, "name": x.name, "feed_url": x.feed_url, "publisher": o.display_name if o else None,
            "publisher_key": x.publisher_key, "org_type": o.org_type if o else None, "ownership": o.ownership_status if o else None,
            "kind": x.source_kind, "sectors": sectors.get(x.id, []), "enabled": x.enabled, "permission": x.permission_status,
            "scope": x.environment_scope, "extraction": x.article_extraction_permission_status, "retention": x.article_text_retention_permission_status,
            "health": x.health_status, "last_poll": _iso(x.last_poll_at), "last_success": _iso(x.last_successful_poll_at), "last_error": x.last_error_summary,
            "observations": counts.get(x.id, (0, 0))[0], "duplicates": counts.get(x.id, (0, 0))[1]} for x, o in rows]}


class PermissionBody(BaseModel):
    permission_status: str | None = None
    enabled: bool | None = None
    environment_scope: str | None = None
    extraction_status: str | None = None
    retention_status: str | None = None
    reference: str = Field(min_length=8, max_length=1000)
    reason: str | None = Field(default=None, max_length=1000)


@router.post("/sources/{source_id}/permission", dependencies=WRITE)
async def change_permission(request: Request, source_id: UUID, body: PermissionBody) -> dict[str, Any]:
    async with _session(request) as s:
        try:
            result = await set_source_permission(s, source_id, actor=_actor(request), reference=body.reference, reason=body.reason,
                                                 permission_status=body.permission_status, enabled=body.enabled, environment_scope=body.environment_scope,
                                                 extraction_status=body.extraction_status, retention_status=body.retention_status)
        except LookupError:
            raise HTTPException(status_code=404, detail="Source not found") from None
        except AdminOperationError as error:
            raise HTTPException(status_code=422, detail=str(error)) from None
        await s.commit()
        return result


@router.get("/sources/{source_id}/permission-history", dependencies=READ)
async def permission_history(request: Request, source_id: UUID) -> dict[str, Any]:
    async with _session(request) as s:
        rows = (await s.scalars(select(SourcePermissionEvent).where(SourcePermissionEvent.source_id == source_id).order_by(SourcePermissionEvent.created_at.desc()))).all()
        return {"events": [{"at": _iso(e.created_at), "actor": e.actor, "reference": e.authorization_reference, "reason": e.reason, "change": e.change} for e in rows]}


class PollBody(BaseModel):
    source_id: UUID
    sector_slug: str


@router.post("/poll", status_code=202, dependencies=WRITE)
async def queue_poll(request: Request, body: PollBody) -> dict[str, Any]:
    async with _session(request) as s:
        job, created = await jobs.enqueue(s, "poll_source", {"source_id": str(body.source_id), "sector_slug": body.sector_slug}, dedupe_key=f"poll:{body.source_id}", priority=10)
        record_audit(s, actor=_actor(request), action="poll.requested", entity_type="news_source", entity_id=str(body.source_id), detail={"sector": body.sector_slug})
        await s.commit()
        return {"job_id": str(job.id), "created": created}


@router.get("/publishers", dependencies=READ)
async def list_publishers(request: Request, q: str | None = None, status: str | None = None, limit: int = Query(100, ge=1, le=500), offset: int = Query(0, ge=0)) -> dict[str, Any]:
    async with _session(request) as s:
        base = select(PublisherOrganization)
        if q:
            base = base.where(or_(func.lower(PublisherOrganization.key).like(f"%{q.lower()}%"), func.lower(PublisherOrganization.display_name).like(f"%{q.lower()}%")))
        if status:
            base = base.where(PublisherOrganization.ownership_status == status)
        total = await s.scalar(select(func.count()).select_from(base.subquery()))
        orgs = (await s.scalars(base.order_by(PublisherOrganization.key).limit(limit).offset(offset))).all()
        counts = dict((await s.execute(select(NewsSource.publisher_key, func.count()).group_by(NewsSource.publisher_key))).all())
        return {"total": total, "publishers": [{"key": o.key, "name": o.display_name, "type": o.org_type, "domain": o.registrable_domain, "group": o.ownership_group,
                                               "ownership": o.ownership_status, "notes": o.independence_notes, "verified_by": o.verified_by, "verified_at": _iso(o.verified_at),
                                               "feeds": counts.get(o.key, 0)} for o in orgs]}


class OwnershipBody(BaseModel):
    ownership_status: str
    ownership_group: str | None = Field(default=None, max_length=120)
    org_type: str | None = None
    notes: str | None = Field(default=None, max_length=1000)
    reference: str = Field(min_length=8, max_length=1000)


@router.post("/publishers/{key}/ownership", dependencies=WRITE)
async def change_ownership(request: Request, key: str, body: OwnershipBody) -> dict[str, Any]:
    async with _session(request) as s:
        try:
            result = await set_publisher_ownership(s, key, actor=_actor(request), reference=body.reference, ownership_status=body.ownership_status,
                                                   ownership_group=body.ownership_group, org_type=body.org_type, notes=body.notes)
        except LookupError:
            raise HTTPException(status_code=404, detail="Publisher organization not found") from None
        except AdminOperationError as error:
            raise HTTPException(status_code=422, detail=str(error)) from None
        await s.commit()
        return result


# ----------------------------------------------------------------------------- settings, jobs, audit, users
@router.get("/settings", dependencies=READ)
async def get_settings(request: Request) -> dict[str, Any]:
    async with _session(request) as s:
        values = await all_settings(s)
    return {"settings": [{"name": k, "value": values[k], "default": v.default, "description": v.description, "min": v.minimum, "max": v.maximum} for k, v in SPECS.items()]}


class SettingBody(BaseModel):
    value: Any


@router.put("/settings/{name}", dependencies=WRITE)
async def put_setting(request: Request, name: str, body: SettingBody) -> dict[str, Any]:
    async with _session(request) as s:
        try:
            value = await set_setting(s, name, body.value, actor=_actor(request))
        except SettingError as error:
            raise HTTPException(status_code=422, detail=str(error)) from None
        await s.commit()
        return {"name": name, "value": value}


@router.get("/jobs", dependencies=READ)
async def list_jobs(request: Request, status: str | None = None, job_type: str | None = None, limit: int = Query(60, ge=1, le=200)) -> dict[str, Any]:
    async with _session(request) as s:
        q = select(JobRun)
        if status:
            q = q.where(JobRun.status == status)
        if job_type:
            q = q.where(JobRun.job_type == job_type)
        rows = (await s.scalars(q.order_by(JobRun.created_at.desc()).limit(limit))).all()
        return {"jobs": [{"id": str(j.id), "type": j.job_type, "status": j.status, "attempts": j.attempts, "max_attempts": j.max_attempts, "payload": j.payload,
                          "run_after": _iso(j.run_after), "locked_by": j.locked_by, "lease_expires_at": _iso(j.lease_expires_at), "error": j.last_error,
                          "result": j.result, "created_at": _iso(j.created_at), "finished_at": _iso(j.finished_at)} for j in rows]}


@router.get("/jobs/{job_id}", dependencies=READ)
async def job_detail(request: Request, job_id: UUID) -> dict[str, Any]:
    async with _session(request) as s:
        j = await s.get(JobRun, job_id)
        if j is None:
            raise HTTPException(status_code=404, detail="Job not found")
        return {"id": str(j.id), "type": j.job_type, "status": j.status, "attempts": j.attempts, "error": j.last_error, "result": j.result}


@router.post("/jobs/{job_id}/retry", dependencies=WRITE)
async def retry_job(request: Request, job_id: UUID) -> dict[str, Any]:
    async with _session(request) as s:
        j = await s.get(JobRun, job_id, with_for_update=True)
        if j is None:
            raise HTTPException(status_code=404, detail="Job not found")
        if j.status not in ("dead", "failed"):
            raise HTTPException(status_code=409, detail="Only dead or failed jobs can be retried")
        if j.job_type == "generate_article":
            payload = dict(j.payload or {})
            payload["revision"] = int(payload.get("revision", 1)) + max(1, int(j.attempts or 0))
            j.payload = payload
        j.status, j.attempts, j.run_after, j.last_error, j.finished_at = "queued", 0, datetime.now(timezone.utc), None, None
        record_audit(s, actor=_actor(request), action="job.retried", entity_type="job_run", entity_id=str(j.id), detail={"type": j.job_type})
        await s.commit()
        return {"status": j.status}


@router.get("/audit", dependencies=READ)
async def audit_log(request: Request, entity_type: str | None = None, action: str | None = None, limit: int = Query(100, ge=1, le=500)) -> dict[str, Any]:
    async with _session(request) as s:
        q = select(AuditEvent)
        if entity_type:
            q = q.where(AuditEvent.entity_type == entity_type)
        if action:
            q = q.where(AuditEvent.action.like(f"{action}%"))
        rows = (await s.scalars(q.order_by(AuditEvent.occurred_at.desc()).limit(limit))).all()
        return {"events": [{"at": _iso(a.occurred_at), "actor": a.actor, "action": a.action, "entity_type": a.entity_type, "entity_id": a.entity_id, "detail": a.detail} for a in rows]}


@router.get("/users", dependencies=READ)
async def list_users(request: Request) -> dict[str, Any]:
    async with _session(request) as s:
        rows = (await s.scalars(select(EditorialEditorProfile).order_by(EditorialEditorProfile.created_at))).all()
        return {"users": [{"identity": u.identity, "role": u.role, "adult_declaration": u.adult_eligibility_status, "created_at": _iso(u.created_at)} for u in rows],
                "note": "The Studio is a local-only, single configured-editor workspace; multi-user roles are not enforced beyond this account."}
