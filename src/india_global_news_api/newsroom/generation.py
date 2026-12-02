"""Cluster-driven article generation: three persisted agent steps, deterministic QA, a reviewable draft.

Nothing here approves or publishes. The result is always an unapproved draft (or a visible failure).
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import re
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Protocol
from uuid import UUID, uuid4

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from india_global_news_api.db.models import (
    AIDraftClaim, AIDraftClaimEvidence, AIDraftVersion, AIEditorialFinding, AIWorkflowEvidence, AIWorkflowRun,
    AIWorkflowStep, ArticleImage, ArticleQACheck, EditorialArticleRevision, NewsSource, PublishedArticle,
    RSSItem, StoryCandidate, StoryCandidateItem,
)
from india_global_news_api.newsroom import crew as crew_module
from india_global_news_api.newsroom import providers
from india_global_news_api.newsroom.audit import record_audit
from india_global_news_api.newsroom.candidates import ai_use_blockers, refresh_sector_candidates
from india_global_news_api.newsroom.crew import AgentOutputError, AgentResult
from india_global_news_api.newsroom.images import extract_image_candidates
from india_global_news_api.newsroom.profiles import SectorProfile, get_profile
from india_global_news_api.newsroom.qa import ArticleInput, EvidenceItem, QAReport, run_qa
from india_global_news_api.newsroom.relevance import assess_sector_relevance
from india_global_news_api.newsroom.settings_store import all_settings
from india_global_news_api.newsroom.workflow_identity import (
    CURRENT_WORKFLOW_NAME,
    CURRENT_WORKFLOW_VERSION,
)

logger = logging.getLogger("india_global_news_api.generation")
WORKFLOW_NAME = CURRENT_WORKFLOW_NAME
WORKFLOW_VERSION = CURRENT_WORKFLOW_VERSION
MAX_EVIDENCE_ITEMS = 8
_CITE = re.compile(r"\s*\[\d{1,2}\]")

DRAFT_STATUS = {"PASS": "ready_for_review", "NEEDS_REVISION": "needs_review", "HOLD": "insufficient_evidence", "REJECT": "withheld"}
RUN_STATUS = {"PASS": "ready_for_review", "NEEDS_REVISION": "needs_review", "HOLD": "insufficient_evidence", "REJECT": "blocked"}


class NotEligible(Exception):
    def __init__(self, reasons: list[str]):
        super().__init__("; ".join(reasons))
        self.reasons = reasons


@dataclass
class GenerationResult:
    run_id: UUID
    status: str
    draft_id: UUID | None = None
    qa_outcome: str | None = None
    error_code: str | None = None
    reused: bool = False


class Runner(Protocol):
    def research(self, evidence, profile, model) -> AgentResult: ...
    def write(self, evidence, research, profile, model, feedback) -> AgentResult: ...
    def edit(self, evidence, article, profile, model) -> AgentResult: ...


class CrewRunner:
    """Default runner: real CrewAI agents with one explicit primary -> fallback hop.

    The same evidence object is passed to both providers. A provider failure is
    never retried on the same provider here; the durable job queue owns retries.
    Once a fallback succeeds, later agents in the same run stay on that provider.
    """

    def __init__(self, settings) -> None:
        self.settings = settings
        self.primary_provider = settings.ai_provider
        self.fallback_provider = self._configured_fallback()
        self.active_provider = self.primary_provider
        self.fallback_used = False
        self.provider_events: list[dict[str, Any]] = []

    def _configured_fallback(self) -> str | None:
        fallback = self.settings.ai_fallback_provider
        if fallback == "none" or fallback == self.primary_provider:
            return None
        if fallback == "groq" and not self.settings.ai_groq_enabled:
            return None
        if fallback in {"gemini", "groq"} and not providers.provider_key_present(
            self.settings, fallback
        ):
            return None
        return fallback

    def activate(self, provider: str) -> None:
        if provider not in {self.primary_provider, self.fallback_provider}:
            raise ValueError(f"Unknown provider {provider!r}")
        self.active_provider = provider
        if provider != self.primary_provider:
            self.fallback_used = True

    def _call(self, agent: str, model: str, call):
        candidates = [self.active_provider]
        if self.fallback_provider and self.fallback_provider != self.active_provider:
            candidates.append(self.fallback_provider)
        last: BaseException | None = None
        for index, provider in enumerate(candidates):
            effective_model = (
                self.settings.ai_fallback_model
                if provider != self.primary_provider
                else model
            )
            try:
                llm = crew_module.build_llm(self.settings, effective_model, provider)
                result = call(llm, effective_model)
                result.provider = provider
                result.fallback_used = provider != self.primary_provider
                self.activate(provider)
                self.provider_events.append({
                    "agent": agent, "provider": provider, "model": effective_model,
                    "status": "succeeded", "fallback": result.fallback_used,
                })
                return result
            except BaseException as error:  # noqa: BLE001 - classified and re-raised
                code = providers.classify_provider_error(error)
                self.provider_events.append({
                    "agent": agent, "provider": provider, "model": effective_model,
                    "status": "failed", "error_code": code,
                })
                last = error
                if index + 1 < len(candidates) and providers.should_fallback(error, code):
                    continue
                raise
        raise last  # pragma: no cover - the loop always returns or raises

    def research(self, evidence, profile, model):
        return self._call(
            "research_analyst", model,
            lambda llm, effective_model: crew_module.run_research(
                evidence, profile, self.settings, effective_model, llm=llm
            ),
        )

    def write(self, evidence, research, profile, model, feedback):
        return self._call(
            "staff_writer", model,
            lambda llm, effective_model: crew_module.run_writer(
                evidence, research, profile, self.settings, effective_model,
                feedback=feedback, llm=llm,
            ),
        )

    def edit(self, evidence, article, profile, model):
        return self._call(
            "fact_checking_editor", model,
            lambda llm, effective_model: crew_module.run_editor(
                evidence, article, profile, self.settings, effective_model, llm=llm
            ),
        )


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _sha(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _error_code(error: BaseException) -> str:
    if isinstance(error, AgentOutputError):
        return "invalid_agent_output"
    code = providers.classify_provider_error(error)
    # Keep the historical Ollama codes for the local provider so existing
    # operators, tests and job diagnostics remain valid.
    if providers.error_mentions_ollama(error):
        if code == "provider_server_error":
            return "ollama_server_error"
        if code == "provider_unavailable":
            return "ollama_unavailable"
        if code == "provider_model_not_found":
            return "model_not_installed"
    if code != "agent_error":
        return code
    text = f"{type(error).__name__} {error}".lower()
    if any(f"{status} internal server error" in text or f"server error '{status}" in text for status in (500, 502, 503, 504)):
        return "provider_server_error"
    if any(k in text for k in ("connect", "connection", "refused", "unreachable", "apiconnection")):
        return "provider_unavailable"
    if "timeout" in text or "timed out" in text:
        return "agent_timeout"
    return "agent_error"


def _bound_evidence_text(evidence: list[EvidenceItem], max_characters: int) -> list[EvidenceItem]:
    """Bound headline + summary text while preserving source identity and provenance fields.

    Headlines remain intact; only summaries are shortened. The budget is shared across all
    selected observations so one very long RSS description cannot crowd out the other sources.
    """
    budget = max(0, int(max_characters))
    fixed_chars = sum(len(item.headline) for item in evidence)
    summary_budget = max(0, budget - fixed_chars)
    remaining = summary_budget
    bounded: list[EvidenceItem] = []
    for index, item in enumerate(evidence):
        summaries_left = len(evidence) - index
        allocation = min(len(item.summary), (remaining + summaries_left - 1) // summaries_left) if summaries_left else 0
        bounded.append(EvidenceItem(
            index=item.index,
            rss_item_id=item.rss_item_id,
            publisher=item.publisher,
            publisher_key=item.publisher_key,
            url=item.url,
            headline=item.headline,
            summary=item.summary[:allocation],
            published_text=item.published_text,
        ))
        remaining -= allocation
    return bounded


async def _select_evidence(
    session: AsyncSession,
    candidate: StoryCandidate,
    app_env: str,
    *,
    max_characters: int = 12_000,
) -> tuple[list[EvidenceItem], list[tuple[RSSItem, NewsSource]]]:
    rows = (await session.execute(
        select(RSSItem, NewsSource).join(StoryCandidateItem, StoryCandidateItem.rss_item_id == RSSItem.id)
        .join(NewsSource, RSSItem.source_id == NewsSource.id)
        .where(StoryCandidateItem.candidate_id == candidate.id)
        .order_by(func.coalesce(RSSItem.published_at, RSSItem.fetched_at), RSSItem.id)
    )).all()
    usable = [(i, s) for i, s in rows if not ai_use_blockers(i, s, app_env) and i.summary and i.item_url]
    chosen: list[tuple[RSSItem, NewsSource]] = []
    seen: set[str] = set()
    for item, source in usable:  # one per publisher organization first
        if (source.publisher_key or str(source.id)) not in seen:
            seen.add(source.publisher_key or str(source.id))
            chosen.append((item, source))
    for pair in usable:
        if len(chosen) >= MAX_EVIDENCE_ITEMS:
            break
        if pair not in chosen:
            chosen.append(pair)
    chosen = chosen[:MAX_EVIDENCE_ITEMS]
    evidence = [
        EvidenceItem(
            index=n, rss_item_id=str(item.id), publisher=source.name, publisher_key=source.publisher_key,
            url=item.item_url, headline=item.headline or "", summary=item.summary or "",
            published_text=item.published_at.strftime("%d %B %Y") if item.published_at else "",
        )
        for n, (item, source) in enumerate(chosen, start=1)
    ]
    return _bound_evidence_text(evidence, max_characters), chosen


async def check_eligibility(
    session: AsyncSession, candidate: StoryCandidate, cfg: dict[str, Any], app_env: str, *, revision: int
) -> list[str]:
    reasons: list[str] = []
    allowed = {"accepted"} if revision == 1 else {"accepted", "generated"}
    if candidate.status not in allowed or candidate.cluster_id is None:
        reasons.append(f"Candidate must be an accepted cluster (status is {candidate.status}).")
    detail = candidate.detail or {}
    local_demo = bool(detail.get("local_demo"))
    if local_demo and app_env != "local":
        reasons.append("A local-demo story candidate can only run when APP_ENV=local.")
    generation_required = (
        1
        if local_demo
        else max(3, int(cfg.get("min_independent_publishers", 3)), int(candidate.required_count or 3))
    )
    if not local_demo and candidate.independent_count < generation_required:
        reasons.append(
            f"Generation blocked: {candidate.independent_count} of {generation_required} "
            "required verified independent publishers."
        )
    since = _now() - timedelta(hours=1)
    recent = await session.scalar(
        select(func.count()).select_from(AIWorkflowRun).where(
            AIWorkflowRun.workflow_name == WORKFLOW_NAME,
            AIWorkflowRun.workflow_version == WORKFLOW_VERSION,
            AIWorkflowRun.started_at >= since,
        )
    )
    if (recent or 0) >= cfg["max_generations_per_hour"]:
        reasons.append("Hourly generation cap reached.")
    return reasons


async def _step_start(
    factory, run_id: UUID, name: str, model: str, input_reference: dict[str, Any], *,
    provider: str = "ollama",
) -> UUID:
    async with factory() as session:
        step = AIWorkflowStep(
            run_id=run_id, step_name=name, status="started", provider=provider, model=model,
            input_reference=input_reference, started_at=_now(),
        )
        session.add(step)
        await session.commit()
        return step.id


async def _step_finish(
    factory, step_id: UUID, *, ok: bool, result: dict | None = None, code: str | None = None,
    detail: str | None = None, provider: str | None = None, model: str | None = None,
) -> None:
    async with factory() as session:
        step = await session.get(AIWorkflowStep, step_id)
        step.status = "succeeded" if ok else "failed"
        step.result = result
        step.error_code, step.error_detail = code, (detail or "")[:1500] or None
        if provider:
            step.provider = provider
        if model:
            step.model = model
        step.completed_at = _now()
        await session.commit()


async def _record_qa_checkpoint(factory, run_id: UUID, name: str, report: QAReport) -> None:
    now = _now()
    async with factory() as session:
        session.add(AIWorkflowStep(
            run_id=run_id,
            step_name=name,
            status="succeeded",
            provider="deterministic",
            model="qa-v1",
            input_reference={"checks": [check.name for check in report.checks]},
            result=report.as_json(),
            started_at=now,
            completed_at=now,
        ))
        await session.commit()


def _publisher_inventory(
    evidence: list[EvidenceItem], *, independent_count: int, required_count: int, coverage_mode: str,
) -> str:
    counts = Counter(item.publisher.strip() or "Unlabelled publisher" for item in evidence)
    labels = ", ".join(f"{name} ({count} observation{'s' if count != 1 else ''})" for name, count in sorted(counts.items()))
    base = f"{len(evidence)} RSS observations from {len(counts)} distinct named publisher label(s): {labels or 'none'}."
    if coverage_mode == "local_demo":
        return base + " This local demo has no verified independent publisher count; do not call it corroborated or independent."
    return base + f" System-verified independent publisher organizations: {independent_count} of {required_count} required."


def _revision_feedback(report: QAReport, editor: AgentResult) -> str:
    """Build bounded, actionable correction instructions from deterministic QA and fact-check notes."""
    lines = [
        "Rewrite the full article from the numbered evidence, fixing each item below. Do not defend or repeat unsupported claims.",
        "Missing-information notes are not facts: remove claims about developments being absent unless a source explicitly states that fact.",
        "Preserve correct source attribution, the exact reported numbers and dates, and the existing publisher-independence safeguards.",
    ]
    failures = [check for check in report.checks if check.status == "fail" and check.blocking]
    if failures:
        lines.append("Deterministic QA blockers:")
        for check in failures:
            metric = f" Metrics: {check.metric}." if check.metric else ""
            lines.append(f"- {check.name}: {check.detail or 'Correct this failed check.'}{metric}")
        structure = next((check for check in failures if check.name == "article_structure"), None)
        if structure is not None:
            lines.append(
                f"Length requirement: the BODY has {structure.metric.get('words', 'too few')} words. "
                "Rewrite it as exactly 3 short paragraphs with at least 90 words, adding only details that the "
                "numbered evidence supports. Do not move body sentences into the SUMMARY to satisfy the count."
            )
    unsupported = [claim for claim in report.claims if claim.status in {"unsupported", "contradicted"}]
    if unsupported:
        lines.append("Unsupported or contradicted sentences to remove or rewrite using evidence that directly supports them:")
        lines.extend(f"- [{claim.status}] {claim.text[:700]}" for claim in unsupported[:8])
    corrections = str(editor.parsed.get("corrections") or "").strip()
    if corrections and corrections.lower() not in {"none", "n/a"}:
        lines.append("Fact-check editor corrections (verify each against the evidence before applying):")
        lines.append(corrections[:3000])
    return "\n".join(lines)[:7000]


async def _fail_run(factory, run_id: UUID, code: str, detail: str) -> None:
    async with factory() as session:
        run = await session.get(AIWorkflowRun, run_id)
        run.status, run.error_code, run.error_detail, run.completed_at = "failed", code[:100], detail[:1500], _now()
        # Free the idempotency key so a retry can start a fresh attempt; the failed run stays on record.
        if run.idempotency_key and ":failed:" not in run.idempotency_key:
            run.idempotency_key = f"{run.idempotency_key}:failed:{str(run_id)[:8]}"
        record_audit(session, actor="newsroom-worker", action="generation.failed", entity_type="ai_workflow_run",
                     entity_id=str(run_id), detail={"error_code": code})
        await session.commit()


async def _run_agent(
    factory, settings, run_id: UUID, name: str, model: str, input_reference: dict[str, Any],
    call, *, attempts: int = 1, provider: str = "ollama",
) -> AgentResult:
    """Run an agent once; the CrewAI stage itself may make one formatting-only repair call."""
    step_id = await _step_start(factory, run_id, name, model, input_reference, provider=provider)
    last: BaseException | None = None
    for attempt in range(1, attempts + 1):
        try:
            result: AgentResult = await asyncio.wait_for(
                asyncio.to_thread(call), timeout=float(settings.ai_model_timeout_seconds) + 30
            )
            await _step_finish(factory, step_id, ok=True, result={
                "model": result.model, "provider": result.provider,
                "fallback_used": result.fallback_used,
                "duration_ms": result.duration_ms,
                "attempts": getattr(result, "inference_calls", attempt),
                "format_repair_used": bool(getattr(result, "initial_parse_error", None)),
                "initial_parse_error": getattr(result, "initial_parse_error", None),
                "initial_output": (getattr(result, "initial_output", None) or "")[:12000] or None,
                "output": result.raw[:12000], "parsed": result.parsed,
            }, provider=result.provider, model=result.model)
            return result
        except AgentOutputError as error:
            last = error
            continue
        except BaseException as error:  # noqa: BLE001 - recorded and re-raised as a failed run
            last = error
            break
    code = _error_code(last)
    detail = _diagnostic_agent_error(last, settings)
    await _step_finish(factory, step_id, ok=False, code=code, detail=detail, provider=provider)
    raise _AgentFailure(name, code, detail) from last


def _provider_label(error: BaseException) -> str:
    current: BaseException | None = error
    seen: set[int] = set()
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        response = getattr(current, "response", None)
        url = getattr(current, "url", None) or getattr(response, "url", None)
        text = f"{url or ''} {current}".lower()
        if "generativelanguage" in text:
            return "Gemini"
        if "groq" in text:
            return "Groq"
        if "ollama" in text or "/api/chat" in text or "/api/tags" in text:
            return "Ollama"
        current = current.__cause__ or current.__context__
    return "Provider"


def _diagnostic_agent_error(error: BaseException | None, settings=None) -> str:
    """Keep actionable provider response errors while removing credential values."""
    if error is None:
        return "Agent failed without an exception detail."
    parts = [providers.redact_secrets(f"{type(error).__name__}: {error}", settings)]
    parse_error = getattr(error, "format_repair_parse_error", None)
    if parse_error:
        parts.append(
            "Initial output parse error before format-repair inference: "
            + providers.redact_secrets(parse_error, settings)
        )
    label = _provider_label(error)
    current: BaseException | None = error
    seen: set[int] = set()
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        response = getattr(current, "response", None)
        if response is not None:
            status = getattr(response, "status_code", None)
            if status is not None:
                detail = ""
                try:
                    payload = response.json()
                except Exception:
                    payload = None
                if isinstance(payload, dict):
                    error_value = payload.get("error")
                    if isinstance(error_value, dict):
                        detail = str(error_value.get("message") or error_value.get("status") or "")
                    elif error_value:
                        detail = str(error_value)
                    else:
                        detail = str(payload.get("message") or "")
                if not detail:
                    detail = getattr(response, "text", "") or ""
                if detail:
                    detail = providers.redact_secrets(detail, settings)
                    detail = re.sub(
                        r"https?://\S+", "[endpoint]",
                        detail.replace("\r", " ").replace("\n", " "),
                    )[:500]
                    parts.append(f"HTTP {status}; {label} response: {detail}")
                else:
                    parts.append(f"HTTP {status} response did not include a usable detail body.")
                break
        current = current.__cause__ or current.__context__
    excerpt = getattr(error, "response_excerpt", None)
    if excerpt:
        parts.append(
            "Sanitized response excerpt: "
            + providers.redact_secrets(excerpt, settings)[:500]
        )
    detail = providers.redact_secrets("; ".join(parts), settings)
    return detail[:1500]


class _AgentFailure(RuntimeError):
    def __init__(self, agent: str, code: str, detail: str):
        super().__init__(f"{agent}: {detail}")
        self.agent, self.code, self.detail = agent, code, detail


async def _provider_preflight(factory, settings, run_id: UUID, runner, models: dict[str, str], provider: str):
    """Check the primary; switch the whole run to the fallback only if it is healthy."""
    health = await providers.check_provider(settings, set(models.values()), provider=provider)
    if health.get("ok"):
        step_id = await _step_start(
            factory, run_id, "provider_preflight", models["staff_writer"],
            {"models": models, "provider": provider}, provider=provider,
        )
        await _step_finish(
            factory, step_id, ok=True,
            result={"health": health, "active_provider": provider}, provider=provider,
        )
        return provider, health

    fallback = getattr(runner, "fallback_provider", None)
    if not fallback or fallback == provider:
        return provider, health

    fallback_health = await providers.check_provider(
        settings, {settings.ai_fallback_model}, provider=fallback
    )
    if not fallback_health.get("ok"):
        return provider, {**health, "fallback": fallback_health}

    activate = getattr(runner, "activate", None)
    if callable(activate):
        activate(fallback)
    async with factory() as session:
        run = await session.get(AIWorkflowRun, run_id)
        snapshot = dict(run.source_snapshot or {})
        chain = dict(snapshot.get("provider_chain") or {})
        chain.update({"active": fallback, "fallback_used": True})
        snapshot["provider_chain"] = chain
        snapshot["agent_models"] = {name: settings.ai_fallback_model for name in models}
        snapshot["fallback_model"] = settings.ai_fallback_model
        run.provider = fallback
        run.model = settings.ai_fallback_model
        run.provider_endpoint = providers.provider_endpoint(
            settings, fallback, settings.ai_fallback_model
        )
        run.source_snapshot = snapshot
        await session.commit()
    step_id = await _step_start(
        factory, run_id, "provider_preflight", settings.ai_fallback_model,
        {"models": {name: settings.ai_fallback_model for name in models},
         "primary": health, "fallback": fallback},
        provider=fallback,
    )
    await _step_finish(
        factory, step_id, ok=True,
        result={"primary": health, "fallback": fallback_health,
                "active_provider": fallback, "fallback_used": True},
        provider=fallback, model=settings.ai_fallback_model,
    )
    return fallback, {**fallback_health, "primary": health, "fallback_used": True}


async def generate_article(
    factory: async_sessionmaker[AsyncSession], settings, candidate_id: UUID, *, actor: str, revision: int = 1,
    feedback: str | None = None, runner: Runner | None = None,
) -> GenerationResult:
    runner = runner or CrewRunner(settings)
    key = f"candidate:{candidate_id}:rev:{revision}"
    async with factory() as session:
        existing = await session.scalar(select(AIWorkflowRun).where(AIWorkflowRun.idempotency_key == key))
        if existing is not None:
            draft_id = await session.scalar(select(AIDraftVersion.id).where(AIDraftVersion.run_id == existing.id))
            return GenerationResult(existing.id, existing.status, draft_id, None, existing.error_code, reused=True)
        cfg = await all_settings(session)
        candidate = await session.get(StoryCandidate, candidate_id)
        if candidate is None:
            raise LookupError("Story candidate not found")
        local_demo = bool((candidate.detail or {}).get("local_demo"))
        await refresh_sector_candidates(
            session, candidate.sector_slug, settings=cfg, app_env=settings.app_env,
            allow_local_demo=local_demo,
        )
        await session.refresh(candidate)
        local_demo = bool((candidate.detail or {}).get("local_demo"))
        reasons = await check_eligibility(session, candidate, cfg, settings.app_env, revision=revision)
        evidence, chosen = await _select_evidence(
            session, candidate, settings.app_env,
            max_characters=settings.ai_max_evidence_characters,
        )
        coverage_mode = (candidate.detail or {}).get("coverage_mode", "multi_source")
        generation_required = (
            1
            if local_demo
            else max(3, int(cfg.get("min_independent_publishers", 3)), int(candidate.required_count or 3))
        )
        if len(evidence) < generation_required and not reasons:
            reasons.append("Not enough permitted observations with summaries to build the evidence pack.")
        if not evidence and not reasons:
            reasons.append("No permitted source evidence is available.")
        profile = get_profile(candidate.sector_slug)
        if not reasons:
            relevance = assess_sector_relevance(
                candidate.headline or "",
                "",
                " ".join(item.text for item in evidence),
                profile,
            )
            if not relevance.matched:
                reasons.append(f"Story is not relevant to {profile.name}: {relevance.reason}")
        if reasons:
            raise NotEligible(reasons)
        models = crew_module.agent_models(settings)
        provider = getattr(runner, "active_provider", settings.ai_provider)
        anchor_item, anchor_source = chosen[0]
        run = AIWorkflowRun(
            id=uuid4(), workflow_name=WORKFLOW_NAME, workflow_version=WORKFLOW_VERSION,
            source_id=anchor_source.id, rss_item_id=anchor_item.id, requested_sector_slug=candidate.sector_slug,
            status="started", provider=provider, model=models["staff_writer"],
            provider_endpoint=providers.provider_endpoint(settings, provider, models["staff_writer"]),
            source_snapshot={
                "origin": "newsroom_cluster", "candidate_id": str(candidate.id), "revision": revision,
                "required_publishers": generation_required, "policy_minimum_publishers": candidate.required_count,
                "independent_publishers": candidate.independent_count, "coverage_mode": coverage_mode,
                "local_demo": local_demo, "organizations": candidate.detail.get("organizations", []),
                "evidence": [e.__dict__ for e in evidence], "agent_models": models, "requested_by": actor,
                "provider_chain": {
                    "primary": settings.ai_provider,
                    "fallback": getattr(runner, "fallback_provider", None),
                    "active": provider,
                    "fallback_model": settings.ai_fallback_model,
                    "groq_enabled": bool(settings.ai_groq_enabled),
                },
            },
            started_at=_now(), candidate_id=candidate.id, cluster_id=candidate.cluster_id, idempotency_key=key,
            sector_profile=profile.snapshot(),
        )
        session.add(run)
        try:
            await session.flush()
        except IntegrityError:  # a concurrent identical request won the race
            await session.rollback()
            async with factory() as again:
                prior = await again.scalar(select(AIWorkflowRun).where(AIWorkflowRun.idempotency_key == key))
                return GenerationResult(prior.id, prior.status, None, None, prior.error_code, reused=True)
        for (item, source), ev in zip(chosen, evidence):
            for field_name in ("headline", "summary"):
                value = item.headline if field_name == "headline" else item.summary
                session.add(AIWorkflowEvidence(
                    run_id=run.id, source_id=source.id, rss_item_id=item.id, field_name=field_name,
                    value_sha256=_sha(value), publisher=source.name, source_url=item.item_url,
                    source_published_at=item.published_at, license=source.permission_status,
                    retrieval_method="retained_rss_observation",
                ))
        record_audit(session, actor=actor, action="generation.started", entity_type="ai_workflow_run",
                     entity_id=str(run.id), detail={"candidate_id": str(candidate.id), "revision": revision})
        run_id, sector_slug = run.id, candidate.sector_slug
        conflicts = list(candidate.detail.get("conflicting_details", []))
        independent, required = candidate.independent_count, int((candidate.detail or {}).get("generation_required_count", candidate.required_count))
        await session.commit()

    refs = {"rss_item_ids": [e.rss_item_id for e in evidence]}
    # Provider preflight: missing credentials/server/model is a visible failure.
    # The run moves to the fallback only when that fallback is explicitly enabled
    # and its own preflight succeeds.
    provider, health = await _provider_preflight(factory, settings, run_id, runner, models, provider)
    if not health.get("ok"):
        code = str(health.get("error") or "provider_unavailable")
        detail = f"Provider preflight failed: {health}"
        step_id = await _step_start(
            factory, run_id, "provider_preflight", models["staff_writer"],
            {"models": models, "provider": provider}, provider=provider,
        )
        await _step_finish(factory, step_id, ok=False, code=code, detail=detail, provider=provider)
        await _fail_run(factory, run_id, code, detail)
        return GenerationResult(run_id, "failed", error_code=code)

    try:
        provider = getattr(runner, "active_provider", provider)
        research = await _run_agent(
            factory, settings, run_id, "research_analyst", models["research_analyst"],
            {**refs, "profile": profile.code},
            lambda: runner.research(evidence, profile, models["research_analyst"]),
            provider=provider,
        )
        research_notes = {
            **research.parsed,
            "publisher_inventory": _publisher_inventory(
                evidence,
                independent_count=independent,
                required_count=generation_required,
                coverage_mode=coverage_mode,
            ),
        }
        provider = getattr(runner, "active_provider", provider)
        writer = await _run_agent(
            factory, settings, run_id, "staff_writer", models["staff_writer"],
            {**refs, "research_step": "research_analyst", "feedback": bool(feedback)},
            lambda: runner.write(evidence, research_notes, profile, models["staff_writer"], feedback),
            provider=provider,
        )
        provider = getattr(runner, "active_provider", provider)
        editor = await _run_agent(
            factory, settings, run_id, "fact_checking_editor", models["fact_checking_editor"],
            {**refs, "article_step": "staff_writer"},
            lambda: runner.edit(evidence, writer.parsed, profile, models["fact_checking_editor"]),
            provider=provider,
        )
    except _AgentFailure as failure:
        await _fail_run(factory, run_id, failure.code, f"{failure.agent}: {failure.detail}")
        return GenerationResult(run_id, "failed", error_code=failure.code)

    article = writer.parsed
    async with factory() as session:
        existing_texts = [
            f"{h} {m or ''}" for h, m in (await session.execute(
                select(PublishedArticle.headline, PublishedArticle.markdown)
                .where(PublishedArticle.sector_slug == sector_slug).order_by(PublishedArticle.published_at.desc()).limit(50)
            )).all()
        ] + [
            f"{t or ''} {m or ''}" for t, m in (await session.execute(
                select(AIDraftVersion.title, AIDraftVersion.markdown).join(AIWorkflowRun, AIWorkflowRun.id == AIDraftVersion.run_id)
                .where(AIWorkflowRun.requested_sector_slug == sector_slug, AIWorkflowRun.candidate_id != candidate_id)
                .order_by(AIDraftVersion.created_at.desc()).limit(50)
            )).all()
        ]
    report = run_qa(
        ArticleInput(article["headline"], article["summary"], article["body"], editor.parsed["verdict"]),
        evidence, profile, independent_count=independent, required_publishers=required,
        conflicts=conflicts, existing_texts=existing_texts, coverage_mode=coverage_mode,
    )
    if report.outcome != "PASS":
        initial_report = report
        correction_feedback = _revision_feedback(initial_report, editor)
        await _record_qa_checkpoint(factory, run_id, "deterministic_qa_initial", initial_report)
        try:
            revision_writer = await _run_agent(
                factory,
                settings,
                run_id,
                "staff_writer_revision",
                models["staff_writer"],
                {**refs, "source_step": "staff_writer", "fact_check_step": "fact_checking_editor",
                 "qa_step": "deterministic_qa_initial"},
                lambda: runner.write(evidence, research_notes, profile, models["staff_writer"], correction_feedback),
                provider=getattr(runner, "active_provider", provider),
            )
            revision_editor = await _run_agent(
                factory,
                settings,
                run_id,
                "fact_checking_editor_revision",
                models["fact_checking_editor"],
                {**refs, "article_step": "staff_writer_revision"},
                lambda: runner.edit(evidence, revision_writer.parsed, profile, models["fact_checking_editor"]),
                provider=getattr(runner, "active_provider", provider),
            )
        except _AgentFailure as failure:
            await _fail_run(factory, run_id, failure.code, f"{failure.agent}: {failure.detail}")
            return GenerationResult(run_id, "failed", error_code=failure.code)
        article, writer, editor = revision_writer.parsed, revision_writer, revision_editor
        report = run_qa(
            ArticleInput(article["headline"], article["summary"], article["body"], editor.parsed["verdict"]),
            evidence, profile, independent_count=independent, required_publishers=required,
            conflicts=conflicts, existing_texts=existing_texts, coverage_mode=coverage_mode,
        )
    return await _persist_draft(factory, settings, run_id, candidate_id, sector_slug, profile, evidence, chosen,
                                article, report, writer, editor, revision, models)


def render_markdown(summary: str, body: str, *, coverage_mode: str = "multi_source") -> str:
    """Render an article with a visible disclosure when publisher corroboration is limited."""
    clean = _CITE.sub("", body).strip()
    disclosure = {
        "single_source": "**Coverage note:** Single-source reporting — this article is not independently corroborated.",
        "limited_corroboration": "**Coverage note:** Limited corroboration — fewer than the default three independent publishers were available.",
        "local_demo": "**Local demo:** Generated from retained RSS evidence for a local demonstration. Publisher independence is not verified; this is not corroborated production reporting.",
    }.get(coverage_mode)
    parts = [part for part in (disclosure, summary.strip(), clean) if part]
    return "\n\n".join(parts)


async def _load_run_coverage(factory, run_id: UUID) -> str:
    async with factory() as session:
        run = await session.get(AIWorkflowRun, run_id)
        snapshot = run.source_snapshot if run and isinstance(run.source_snapshot, dict) else {}
        return str(snapshot.get("coverage_mode", "multi_source"))


async def _persist_draft(factory, settings, run_id, candidate_id, sector_slug, profile: SectorProfile, evidence, chosen,
                         article, report: QAReport, writer: AgentResult, editor: AgentResult, revision: int, models) -> GenerationResult:
    now = _now()
    coverage_mode = str((await _load_run_coverage(factory, run_id)) or "multi_source")
    markdown = render_markdown(article["summary"], article["body"], coverage_mode=coverage_mode)
    async with factory() as session:
        qa_step = AIWorkflowStep(
            run_id=run_id, step_name="deterministic_qa", status="succeeded", provider="deterministic", model="qa-v1",
            input_reference={"checks": [c.name for c in report.checks]}, result=report.as_json(),
            started_at=now, completed_at=now,
        )
        manufacture = AIWorkflowStep(
            run_id=run_id, step_name="article_manufacturing", status="succeeded",
            provider=writer.provider, model=writer.model,
            input_reference={"source": "staff_writer"},
            result={"headline": article["headline"], "summary": article["summary"], "body": article["body"],
                    "primary_sector": sector_slug, "sector_profile": profile.snapshot(), "qa_outcome": report.outcome},
            started_at=now, completed_at=now,
        )
        session.add_all([qa_step, manufacture])
        draft = AIDraftVersion(
            id=uuid4(), run_id=run_id, version=revision, status=DRAFT_STATUS[report.outcome], title=article["headline"],
            markdown=markdown, content_sha256=_sha(f"{article['headline']}\n{markdown}"),
            qa_outcome=report.outcome, quality_report=report.as_json(), created_at=now,
        )
        session.add(draft)
        await session.flush()
        evidence_rows = {
            (str(r.rss_item_id), r.field_name): r.id for r in (await session.scalars(
                select(AIWorkflowEvidence).where(AIWorkflowEvidence.run_id == run_id))).all()
        }
        for claim in report.claims:
            row = AIDraftClaim(
                draft_version_id=draft.id, ordinal=claim.ordinal, claim_text=claim.text[:2000],
                attribution_kind="publisher_attributed", evidence_status=claim.status,
                verification_status=claim.status, verification_detail={**claim.detail, "revision": 1, "supported_by": claim.supported_by},
                reviewer_note=None,
            )
            session.add(row)
            await session.flush()
            for index in claim.supported_by:
                item_id = evidence[index - 1].rss_item_id
                for field_name in ("headline", "summary"):
                    evid = evidence_rows.get((item_id, field_name))
                    if evid:
                        session.add(AIDraftClaimEvidence(claim_id=row.id, evidence_id=evid))
        for check in report.checks:
            session.add(ArticleQACheck(
                draft_version_id=draft.id, check_name=check.name, status=check.status, blocking=check.blocking,
                metric=check.metric, detail=check.detail, created_at=now,
            ))
            if check.status in {"fail", "warn"}:
                session.add(AIEditorialFinding(
                    draft_version_id=draft.id, code=f"qa_{check.name}", severity="warning",
                    detail=(check.detail or f"{check.name}: {check.status}")[:1500], created_at=now,
                ))
        for flag in editor.parsed.get("unsupported_lines", [])[:10]:
            session.add(AIEditorialFinding(
                draft_version_id=draft.id, code="editor_agent_unsupported_claim", severity="info",
                detail=f"Fact-checking agent flagged: {flag}"[:1500], created_at=now,
            ))
        session.add(EditorialArticleRevision(
            draft_version_id=draft.id, revision_number=1, title=article["headline"], markdown=markdown,
            article_json={"headline": article["headline"], "summary": article["summary"], "body": article["body"],
                          "primary_sector": sector_slug, "ai_assisted": True, "profile_version": profile.version,
                          "coverage_mode": coverage_mode, "local_demo": coverage_mode == "local_demo"},
            editor_identity=f"AI: {writer.model}",
            change_note="Generated by the Research Analyst, Staff Writer and Fact-Checking Copy Editor agents.",
            created_at=now,
        ))
        for (item, source), ev in zip(chosen, evidence):
            for cand in extract_image_candidates(item.raw_payload, item_url=item.item_url, publisher=source.name)[:2]:
                session.add(ArticleImage(draft_version_id=draft.id, source_rss_item_id=item.id, rights_status="unknown",
                                         status="candidate", retrieved_at=now, **cand))
        run = await session.get(AIWorkflowRun, run_id)
        run.status, run.completed_at = RUN_STATUS[report.outcome], now
        candidate = await session.get(StoryCandidate, candidate_id)
        candidate.status = "generated"
        record_audit(session, actor="newsroom-worker", action="generation.completed", entity_type="ai_workflow_run",
                     entity_id=str(run_id), detail={"qa_outcome": report.outcome, "draft_id": str(draft.id)})
        await session.commit()
        return GenerationResult(run_id, run.status, draft.id, report.outcome)
