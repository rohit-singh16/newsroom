"""Command line for operating the newsroom: python -m india_global_news_api.newsroom <command>."""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from india_global_news_api.core.config import get_settings


def _factory(settings):
    engine = create_async_engine(settings.database_url.get_secret_value(), pool_pre_ping=True)
    return engine, async_sessionmaker(engine, expire_on_commit=False)


async def _sync(args, settings) -> int:
    from india_global_news_api.newsroom.directory_sync import retire_superseded_provisional_sectors, sync_directory
    engine, factory = _factory(settings)
    async with factory() as session:
        report = await sync_directory(session, actor=args.actor)
        if args.retire_provisional:
            retired = await retire_superseded_provisional_sectors(
                session, actor=args.actor, reason=args.reason or "provisional sectors superseded by the canonical directory")
            print(f"Deactivated provisional sectors (rows kept): {retired}")
        await session.commit()
    print(json.dumps(report.as_dict(), indent=2))
    print("New sources are DISABLED with permission 'unknown'. Grant permission deliberately in the Studio.")
    await engine.dispose()
    return 0


async def _run(args, settings) -> int:
    from india_global_news_api.newsroom.worker import Worker, run_scheduler_forever
    engine, factory = _factory(settings)
    worker = Worker(factory, settings, worker_id=args.worker_id)
    tasks = [asyncio.create_task(worker.run_forever())]
    if not args.no_scheduler:
        tasks.append(asyncio.create_task(run_scheduler_forever(factory, settings, every_seconds=args.scheduler_seconds)))
    print(f"Newsroom worker {worker.worker_id} running" + ("" if args.no_scheduler else " with scheduler") + ". Ctrl+C to stop.")
    try:
        await asyncio.gather(*tasks)
    finally:
        await engine.dispose()
    return 0


async def _status(args, settings) -> int:
    from india_global_news_api.db.models import AIDraftVersion, AIWorkflowRun, JobRun, NewsSource, PublishedArticle, RSSItem, Sector, StoryCandidate
    from india_global_news_api.newsroom.crew import check_provider
    from india_global_news_api.newsroom.providers import provider_configuration
    engine, factory = _factory(settings)
    async with factory() as s:
        async def n(model, *where):
            return await s.scalar(select(func.count()).select_from(model).where(*where) if where else select(func.count()).select_from(model))
        print(json.dumps({
            "sectors": await n(Sector, Sector.directory_code.is_not(None)), "sources": await n(NewsSource),
            "sources_enabled": await n(NewsSource, NewsSource.enabled.is_(True)), "observations": await n(RSSItem),
            "story_candidates": dict((await s.execute(select(StoryCandidate.status, func.count()).group_by(StoryCandidate.status))).all()),
            "ai_runs": await n(AIWorkflowRun), "drafts": await n(AIDraftVersion), "published": await n(PublishedArticle),
            "jobs": dict((await s.execute(select(JobRun.status, func.count()).group_by(JobRun.status))).all()),
        }, indent=2))
    print(json.dumps({
        "provider": provider_configuration(settings),
        "preflight": await check_provider(settings, provider=settings.ai_provider),
    }, indent=2))
    await engine.dispose()
    return 0


async def _check_ollama(args, settings) -> int:
    from india_global_news_api.newsroom.crew import agent_models, check_ollama
    result = await check_ollama(settings)
    print(json.dumps({**result, "agent_models": agent_models(settings)}, indent=2))
    return 0 if result["reachable"] and not result["missing"] else 1


async def _benchmark(args, settings) -> int:
    from india_global_news_api.newsroom.benchmark import benchmark_model
    from india_global_news_api.newsroom.crew import check_ollama, check_provider
    if settings.ai_provider == "ollama":
        health = await check_ollama(settings, set(args.models))
        if not health["reachable"]:
            print("Ollama is not reachable; start it first. Nothing was downloaded.")
            return 2
        missing = set(health["missing"])
    else:
        health = await check_provider(settings, set(args.models), provider=settings.ai_provider)
        if not health.get("ok"):
            print(json.dumps(health, indent=2))
            return 2
        missing = set()
    rows = []
    for model in args.models:
        if model in missing:
            rows.append({"model": model, "error": "not installed (this tool never downloads models)"})
            continue
        print(f"Benchmarking {model} ...", flush=True)
        rows.append(await asyncio.to_thread(benchmark_model, settings, model, settings.ai_provider))
    print(json.dumps(rows, indent=2))
    return 0


async def _smoke(args, settings) -> int:
    if settings.app_env != "local":
        print("Refusing: the live model smoke test is only allowed when APP_ENV=local.", file=sys.stderr)
        return 2
    if not args.confirm_live_model:
        print("Pass --confirm-live-model to acknowledge one bounded generation run.", file=sys.stderr)
        return 2

    from india_global_news_api.db.models import (
        AIDraftClaim,
        AIDraftClaimEvidence,
        AIDraftVersion,
        ArticleQACheck,
        PublishedArticle,
    )
    from india_global_news_api.newsroom.crew import agent_models, check_provider
    from india_global_news_api.newsroom.generation import generate_article
    from india_global_news_api.newsroom.providers import redact_secrets

    health = await check_provider(settings)
    print(json.dumps({
        "provider": settings.ai_provider,
        "health": health,
        "agent_models": agent_models(settings),
    }, indent=2))
    if not health.get("ok"):
        print("Smoke test aborted before generation: the configured provider preflight failed.", file=sys.stderr)
        return 2

    engine, factory = _factory(settings)
    started = time.monotonic()
    try:
        try:
            result = await generate_article(
                factory,
                settings,
                UUID(args.candidate_id),
                actor=f"smoke:live-{settings.ai_provider}",
            )
        except Exception as error:  # noqa: BLE001 - report every failure
            print(
                json.dumps(
                    {
                        "status": "error",
                        "error_type": type(error).__name__,
                        "error": redact_secrets(error, settings),
                        "elapsed_seconds": round(time.monotonic() - started, 1),
                        "approved": False,
                        "published": False,
                    },
                    indent=2,
                )
            )
            return 1

        async with factory() as session:
            draft = await session.get(AIDraftVersion, result.draft_id) if result.draft_id else None
            claims = (
                await session.scalars(select(AIDraftClaim).where(AIDraftClaim.draft_version_id == draft.id))
            ).all() if draft else []
            evidence_links = await session.scalar(
                select(func.count())
                .select_from(AIDraftClaimEvidence)
                .where(AIDraftClaimEvidence.claim_id.in_([claim.id for claim in claims]))
            ) if claims else 0
            qa_checks = await session.scalar(
                select(func.count()).select_from(ArticleQACheck).where(ArticleQACheck.draft_version_id == draft.id)
            ) if draft else 0
            published = await session.scalar(
                select(func.count()).select_from(PublishedArticle).where(PublishedArticle.draft_version_id == draft.id)
            ) if draft else 0

        report = {
            "status": result.status,
            "run_id": str(result.run_id),
            "draft_id": str(result.draft_id) if result.draft_id else None,
            "qa_outcome": result.qa_outcome,
            "error_code": result.error_code,
            "reused_existing_run": result.reused,
            "elapsed_seconds": round(time.monotonic() - started, 1),
            "claim_count": len(claims),
            "claim_evidence_links": evidence_links,
            "qa_check_count": qa_checks,
            "published_count": published,
            "approved": False,
            "published": False,
        }
        print(json.dumps(report, indent=2))
        return 0 if result.status in {"ready_for_review", "needs_review"} and draft else 1
    finally:
        await engine.dispose()


async def _check_providers(args, settings) -> int:
    from india_global_news_api.newsroom.benchmark import benchmark_model
    from india_global_news_api.newsroom.crew import agent_models
    from india_global_news_api.newsroom.providers import check_provider, provider_configuration

    if (args.probe or args.full_prompts) and not args.confirm_live_model:
        print(
            "Pass --confirm-live-model to acknowledge the live provider call.",
            file=sys.stderr,
        )
        return 2

    report = {
        "configuration": provider_configuration(settings),
        "checks": [],
        "full_prompts": [],
    }
    primary_models = set(agent_models(settings).values())
    primary = await check_provider(
        settings, primary_models, provider=settings.ai_provider, probe=args.probe
    )
    report["checks"].append(primary)

    fallback = None
    if settings.ai_fallback_provider != "none":
        fallback = await check_provider(
            settings,
            {settings.ai_fallback_model},
            provider=settings.ai_fallback_provider,
            probe=args.probe,
        )
        report["checks"].append(fallback)

    if args.full_prompts:
        candidates = [(settings.ai_provider, settings.ai_model)]
        if settings.ai_fallback_provider != "none":
            candidates.append(
                (settings.ai_fallback_provider, settings.ai_fallback_model)
            )
        for provider, model in candidates:
            print(f"Testing full prompts on {provider}/{model} ...", flush=True)
            report["full_prompts"].append(
                await asyncio.to_thread(benchmark_model, settings, model, provider)
            )

    print(json.dumps(report, indent=2))
    if not primary.get("ok"):
        return 1
    if args.require_fallback and fallback is not None and not fallback.get("ok"):
        return 1
    return 0


async def _grant(args, settings) -> int:
    from india_global_news_api.db.models import NewsSource
    from india_global_news_api.newsroom.admin_ops import set_source_permission
    engine, factory = _factory(settings)
    async with factory() as s:
        source = await s.scalar(select(NewsSource).where(NewsSource.code == args.source_code))
        if source is None:
            print("No source with that code")
            return 1
        out = await set_source_permission(s, source.id, actor=args.actor, reference=args.reference, reason=args.reason,
                                          permission_status=args.status, environment_scope=args.scope, enabled=args.enable)
        await s.commit()
    print(json.dumps(out, indent=2))
    await engine.dispose()
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(prog="newsroom")
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("sync-directory", help="load the canonical 60-sector RSS directory (idempotent, conservative)")
    p.add_argument("--actor", default="cli:operator")
    p.add_argument("--retire-provisional", action="store_true", help="deactivate provisional sectors with no canonical code (rows are kept)")
    p.add_argument("--reason")
    p = sub.add_parser("run", help="run the durable worker (and scheduler)")
    p.add_argument("--no-scheduler", action="store_true")
    p.add_argument("--scheduler-seconds", type=float, default=60.0)
    p.add_argument("--worker-id")
    sub.add_parser("status", help="database counts and configured provider status")
    sub.add_parser("check-ollama", help="verify Ollama and the configured Qwen models")
    p = sub.add_parser(
        "check-providers",
        help="check configured AI providers, auth and optional live structured-JSON/prompt probes",
    )
    p.add_argument("--probe", action="store_true", help="send one bounded structured-JSON probe per provider")
    p.add_argument("--full-prompts", action="store_true", help="run research, writer and fact-check prompts on a fixed evidence set")
    p.add_argument("--confirm-live-model", action="store_true", help="acknowledge live provider calls")
    p.add_argument("--require-fallback", action="store_true", help="return non-zero if the configured fallback is not ready")
    p = sub.add_parser("benchmark-models", help="benchmark installed Qwen models (never downloads)")
    p.add_argument("--models", nargs="+", required=True)
    p = sub.add_parser(
        "smoke-generation",
        help="one bounded live generation against an existing candidate; never approves or publishes",
    )
    p.add_argument("--candidate-id", required=True)
    p.add_argument("--confirm-live-model", action="store_true")
    p = sub.add_parser("grant-permission", help="audited source permission change")
    p.add_argument("--source-code", required=True)
    p.add_argument("--status", choices=["unknown", "pending_license_review", "development_testing_only", "approved", "restricted", "revoked"])
    p.add_argument("--scope", choices=["none", "local", "any"])
    p.add_argument("--enable", action="store_true", default=None)
    p.add_argument("--reference", required=True)
    p.add_argument("--reason")
    p.add_argument("--actor", required=True)
    args = parser.parse_args()
    settings = get_settings()
    handler = {"sync-directory": _sync, "run": _run, "status": _status, "check-ollama": _check_ollama,
               "check-providers": _check_providers, "benchmark-models": _benchmark,
               "smoke-generation": _smoke, "grant-permission": _grant}[args.command]
    try:
        return asyncio.run(handler(args, settings))
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    sys.exit(main())
