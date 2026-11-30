"""Durable worker and scheduler. Polling and generation are separate jobs; new RSS items never
trigger unlimited generation - generation only happens when an editor requests it."""
from __future__ import annotations

import asyncio
import logging
import os
import socket
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any, Callable
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from india_global_news_api.db.models import (
    AIWorkflowRun, AppSetting, JobRun, NewsSource, NewsSourceSector, RSSItem, StoryCandidate,
    StoryCandidateItem,
)
from india_global_news_api.newsroom import jobs
from india_global_news_api.newsroom.audit import record_audit
from india_global_news_api.newsroom.candidates import accept_candidate, ai_use_blockers, refresh_sector_candidates
from india_global_news_api.newsroom.generation import (
    WORKFLOW_NAME, WORKFLOW_VERSION, GenerationResult, NotEligible, generate_article,
)
from india_global_news_api.newsroom.settings_store import all_settings
from india_global_news_api.rss.policy import source_poll_blockers
from india_global_news_api.rss.service import DirectoryCollectionBlockedError, poll_registered_source

logger = logging.getLogger("india_global_news_api.worker")
RETRYABLE_AI_CODES = {
    "ollama_unavailable",
    "ollama_server_error",
    "agent_timeout",
    "model_not_installed",
    # Cloud provider failures are retried only when they are transient. Auth,
    # configuration, disabled-fallback and model-not-found errors are terminal.
    "provider_unavailable",
    "provider_server_error",
    "provider_rate_limited",
}


class NonRetryable(Exception):
    pass


def _now() -> datetime:
    return datetime.now(timezone.utc)


async def heartbeat(factory: async_sessionmaker[AsyncSession], name: str, detail: dict[str, Any] | None = None) -> None:
    async with factory() as session:
        row = await session.get(AppSetting, f"heartbeat:{name}")
        value = {"at": _now().isoformat(), **(detail or {})}
        if row is None:
            session.add(AppSetting(key=f"heartbeat:{name}", value=value, updated_by=name))
        else:
            row.value, row.updated_by = value, name
        await session.commit()


class Worker:
    def __init__(
        self, factory, settings, *, worker_id: str | None = None,
        fetcher_factory: Callable[[], Any] | None = None, runner=None,
        lease_seconds: int = jobs.DEFAULT_LEASE_SECONDS,
        lease_renew_interval_seconds: float | None = None,
    ):
        self.factory, self.settings = factory, settings
        self.worker_id = worker_id or f"{socket.gethostname()}:{os.getpid()}"
        self.fetcher_factory, self.runner = fetcher_factory, runner
        if lease_seconds <= 0:
            raise ValueError("lease_seconds must be positive")
        self.lease_seconds = lease_seconds
        self.lease_renew_interval_seconds = (
            lease_renew_interval_seconds
            if lease_renew_interval_seconds is not None
            else min(60.0, float(lease_seconds) / 3.0)
        )
        if self.lease_renew_interval_seconds <= 0:
            raise ValueError("lease_renew_interval_seconds must be positive")
        self.handlers = {"poll_source": self._poll, "refresh_candidates": self._refresh, "generate_article": self._generate}

    async def _poll(self, payload: dict[str, Any]) -> dict[str, Any]:
        source_id, sector_slug = UUID(payload["source_id"]), payload["sector_slug"]
        fetcher = self.fetcher_factory() if self.fetcher_factory else None
        async with self.factory() as session:
            try:
                summary = await poll_registered_source(
                    session, source_id=source_id, sector_slug=sector_slug, settings=self.settings, fetcher=fetcher)
            except DirectoryCollectionBlockedError as blocked:
                raise NonRetryable(f"collection blocked: {blocked.blockers}") from None
            except LookupError as missing:
                raise NonRetryable(str(missing)) from None
            sectors = list((await session.scalars(
                select(NewsSourceSector.sector_slug).where(
                    NewsSourceSector.source_id == source_id, NewsSourceSector.mapping_status == "reviewed")
            )).all())
            if summary.status not in {"failed", "blocked"}:
                for slug in sectors:
                    await jobs.enqueue(session, "refresh_candidates", {"sector_slug": slug},
                                       dedupe_key=f"refresh:{slug}", priority=50)
            await session.commit()
        if summary.status in {"failed", "blocked"}:
            message = f"RSS poll {summary.status}: {summary.error_code or 'poll_failed'}"
            if summary.error_summary:
                message += f" — {summary.error_summary}"
            if summary.retryable:
                raise RuntimeError(message)
            raise NonRetryable(message)
        return {"status": summary.status, "new_items": summary.new_unique_item_count,
                "duplicates": summary.duplicate_item_count, "http_status": summary.http_status,
                "error_code": summary.error_code, "error": summary.error_summary}

    async def _refresh(self, payload: dict[str, Any]) -> dict[str, Any]:
        async with self.factory() as session:
            cfg = await all_settings(session)
            touched = await refresh_sector_candidates(
                session, payload["sector_slug"], settings=cfg, app_env=self.settings.app_env
            )
            auto_queued = 0
            if cfg["auto_generate_eligible_stories"]:
                pending = await session.scalar(
                    select(func.count()).select_from(JobRun).where(
                        JobRun.job_type == "generate_article",
                        JobRun.status.in_(("queued", "running")),
                    )
                )
                recent_runs = await session.scalar(
                    select(func.count()).select_from(AIWorkflowRun).where(
                        AIWorkflowRun.workflow_name == WORKFLOW_NAME,
                        AIWorkflowRun.workflow_version == WORKFLOW_VERSION,
                        AIWorkflowRun.started_at >= _now() - timedelta(hours=1),
                    )
                )
                if (
                    int(pending or 0) < int(cfg["max_queued_generation_jobs"])
                    and int(recent_runs or 0) < int(cfg["max_generations_per_hour"])
                ):
                    auto_queued = await self._auto_queue_new_eligible(session, touched, cfg)
            await session.commit()
            return {
                "candidates": len(touched),
                "eligible": sum(1 for c in touched if c.status == "eligible"),
                "auto_generation_jobs_queued": auto_queued,
            }

    async def _auto_queue_new_eligible(self, session, candidates, cfg: dict[str, Any]) -> int:
        """Queue at most one fresh production-eligible candidate without changing source gates.

        Explicit local-demo candidates are deliberately left to the editor's local-demo action.
        Existing candidates are never backfilled: at least one usable RSS observation must have
        been fetched within the recent collection window.
        """
        recent_cutoff = _now() - timedelta(minutes=max(10, int(cfg["poll_interval_minutes"]) * 2))
        ordered = sorted(
            candidates,
            key=lambda item: item.last_seen_at or datetime.min.replace(tzinfo=timezone.utc),
            reverse=True,
        )
        for candidate in ordered:
            if (
                candidate.status not in {"eligible", "accepted"}
                or (candidate.detail or {}).get("local_demo")
                or candidate.cluster_id is None and candidate.status == "accepted"
            ):
                continue
            dedupe_key = f"generate:{candidate.id}:1"
            existing_job = await session.scalar(
                select(JobRun.id).where(JobRun.dedupe_key == dedupe_key).limit(1)
            )
            existing_run = await session.scalar(
                select(AIWorkflowRun.id).where(AIWorkflowRun.candidate_id == candidate.id).limit(1)
            )
            if existing_job is not None or existing_run is not None:
                continue
            evidence_rows = (await session.execute(
                select(RSSItem, NewsSource)
                .join(StoryCandidateItem, StoryCandidateItem.rss_item_id == RSSItem.id)
                .join(NewsSource, NewsSource.id == RSSItem.source_id)
                .where(
                    StoryCandidateItem.candidate_id == candidate.id,
                    RSSItem.fetched_at >= recent_cutoff,
                )
            )).all()
            if not any(
                item.processing_eligible
                and item.summary
                and item.item_url
                and item.duplicate_of_id is None
                and not ai_use_blockers(item, source, self.settings.app_env)
                for item, source in evidence_rows
            ):
                continue
            if candidate.status == "eligible":
                candidate = await accept_candidate(
                    session,
                    candidate.id,
                    actor="newsroom-auto",
                    reason="Automatically accepted after the full production eligibility gates passed.",
                )
            job, created = await jobs.enqueue(
                session,
                "generate_article",
                {"candidate_id": str(candidate.id), "actor": "newsroom-auto", "revision": 1, "feedback": None},
                dedupe_key=dedupe_key,
                priority=50,
                max_attempts=3,
            )
            if created:
                record_audit(
                    session,
                    actor="newsroom-auto",
                    action="generation.automatically_queued",
                    entity_type="story_candidate",
                    entity_id=str(candidate.id),
                    detail={"job_id": str(job.id), "sector": candidate.sector_slug, "local_demo": False},
                )
                return 1
        return 0

    async def _generate(self, payload: dict[str, Any]) -> dict[str, Any]:
        try:
            base_revision = int(payload.get("revision", 1))
            job_attempt = max(1, int(payload.get("_job_attempt", 1)))
            result: GenerationResult = await generate_article(
                self.factory, self.settings, UUID(payload["candidate_id"]), actor=payload.get("actor", "worker"),
                revision=base_revision + job_attempt - 1,
                feedback=payload.get("feedback"), runner=self.runner)
        except NotEligible as error:
            raise NonRetryable("; ".join(error.reasons)) from None
        if result.status == "failed":
            message = f"generation failed ({result.error_code or 'unknown_error'})"
            if result.error_code in RETRYABLE_AI_CODES:
                raise RuntimeError(f"{message}; will retry")
            raise NonRetryable(message)
        return {"run_id": str(result.run_id), "status": result.status, "qa_outcome": result.qa_outcome,
                "error_code": result.error_code, "reused": result.reused}

    async def _execute_with_lease(self, handler, payload: dict[str, Any], job: JobRun) -> tuple[Any, bool]:
        owner_token = job.locked_by
        if not owner_token:
            raise RuntimeError("claimed job did not receive a lease owner token")
        stop = asyncio.Event()

        async def renew_until_stopped() -> bool:
            while not stop.is_set():
                try:
                    await asyncio.wait_for(stop.wait(), timeout=self.lease_renew_interval_seconds)
                    return True
                except asyncio.TimeoutError:
                    pass
                try:
                    renewed = await jobs.renew_lease(
                        self.factory, job.id, owner_token, lease_seconds=self.lease_seconds
                    )
                except Exception:  # noqa: BLE001 - on uncertainty, stop work before it can outlive its lease
                    logger.exception("could not renew lease for job %s", job.id)
                    return False
                if not renewed:
                    logger.warning("lease ownership lost for job %s; cancelling handler", job.id)
                    return False
            return True

        handler_task = asyncio.create_task(handler(payload), name=f"job-handler-{job.id}")
        lease_task = asyncio.create_task(renew_until_stopped(), name=f"job-lease-{job.id}")
        try:
            done, _pending = await asyncio.wait(
                {handler_task, lease_task}, return_when=asyncio.FIRST_COMPLETED
            )
            if handler_task in done:
                stop.set()
                lease_task.cancel()
                await asyncio.gather(lease_task, return_exceptions=True)
                return await handler_task, False

            handler_task.cancel()
            await asyncio.gather(handler_task, return_exceptions=True)
            return None, True
        finally:
            stop.set()
            if not handler_task.done():
                handler_task.cancel()
            if not lease_task.done():
                lease_task.cancel()
            await asyncio.gather(handler_task, lease_task, return_exceptions=True)

    async def run_once(self, *, job_types: tuple[str, ...] | None = None) -> bool:
        job = await jobs.claim_next(
            self.factory, self.worker_id, job_types=job_types, lease_seconds=self.lease_seconds
        )
        if job is None:
            return False
        owner_token = job.locked_by
        handler = self.handlers.get(job.job_type)
        try:
            if handler is None:
                raise NonRetryable(f"unknown job type {job.job_type}")
            payload = dict(job.payload)
            if job.job_type == "generate_article":
                payload["_job_attempt"] = job.attempts
            result, lease_lost = await self._execute_with_lease(handler, payload, job)
            if lease_lost:
                return True
            if not await jobs.complete(self.factory, job.id, result, owner_token=owner_token):
                logger.warning("job %s completed after its lease was taken over; ignoring stale result", job.id)
        except NonRetryable as error:
            await jobs.fail(self.factory, job.id, str(error), owner_token=owner_token, retryable=False)
        except Exception as error:  # noqa: BLE001 - recorded; retried with backoff
            logger.exception("job %s failed", job.id)
            await jobs.fail(self.factory, job.id, f"{type(error).__name__}: {error}", owner_token=owner_token)
        return True

    async def run_forever(self, *, idle_seconds: float = 2.0) -> None:
        while True:
            await heartbeat(self.factory, f"worker:{self.worker_id}")
            if not await self.run_once():
                await asyncio.sleep(idle_seconds)


async def scheduler_tick(factory, settings, *, now: datetime | None = None) -> dict[str, int]:
    """Enqueue due poll jobs (idempotent per source). Never enqueues article generation."""
    now = now or _now()
    queued = skipped = 0
    async with factory() as session:
        cfg = await all_settings(session)
        interval_default = cfg["poll_interval_minutes"]
        limit = cfg["max_poll_jobs_per_cycle"]
        rows = (await session.execute(
            select(NewsSource, NewsSourceSector.sector_slug)
            .join(NewsSourceSector, NewsSourceSector.source_id == NewsSource.id)
            .where(NewsSource.enabled.is_(True), NewsSourceSector.mapping_status == "reviewed")
            .order_by(NewsSource.last_poll_at.asc().nullsfirst(), NewsSource.code)
        )).all()
        breaking = set((await session.scalars(
            select(StoryCandidate.sector_slug).where(
                StoryCandidate.breaking.is_(True), StoryCandidate.last_seen_at >= now - timedelta(hours=6)))).all())
        seen: set[UUID] = set()
        for source, sector_slug in rows:
            if source.id in seen:
                continue
            seen.add(source.id)
            view = SimpleNamespace(
                enabled=source.enabled, environment_scope=source.environment_scope,
                permission_status=source.permission_status, source_type=source.source_type)
            if source_poll_blockers(view, settings.app_env):
                skipped += 1
                continue
            interval = timedelta(minutes=source.polling_interval_minutes or interval_default)
            if source.last_poll_at is not None:
                last = source.last_poll_at if source.last_poll_at.tzinfo else source.last_poll_at.replace(tzinfo=timezone.utc)
                if now - last < interval:
                    continue
            if queued >= limit:
                break
            _, created = await jobs.enqueue(
                session, "poll_source", {"source_id": str(source.id), "sector_slug": sector_slug},
                dedupe_key=f"poll:{source.id}", priority=10 if sector_slug in breaking else 100)
            queued += int(created)
        await session.commit()
    await heartbeat(factory, "scheduler", {"queued": queued, "skipped": skipped})
    return {"queued": queued, "skipped_blocked": skipped}


async def run_scheduler_forever(factory, settings, *, every_seconds: float = 60.0) -> None:
    while True:
        try:
            await scheduler_tick(factory, settings)
        except Exception:  # noqa: BLE001
            logger.exception("scheduler tick failed")
        await asyncio.sleep(every_seconds)
