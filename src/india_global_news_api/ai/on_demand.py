from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
from collections.abc import Sequence
from datetime import datetime, timezone
from difflib import SequenceMatcher
from typing import Any
from urllib.parse import urlsplit
from uuid import UUID, uuid4

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from india_global_news_api.ai.contracts import (
    PermissionedSourceContext,
    RSSFieldEvidence,
    WorkflowResult,
)
from india_global_news_api.ai.persistence import PersistedClaim, PersistedFinding
from india_global_news_api.ai.provider import WorkflowRunner, _safe_error
from india_global_news_api.ai.sector_agents import (
    SectorAgentProfile,
    resolve_sector_agent_profile,
)
from india_global_news_api.core.config import Settings
from india_global_news_api.db.models import (
    AIDraftClaim,
    AIDraftClaimEvidence,
    AIDraftVersion,
    AIEditorialFinding,
    AIWorkflowEvidence,
    AIWorkflowRun,
    AIWorkflowStep,
    utc_now,
)
from india_global_news_api.news_sources import (
    DiscoveryArticle,
    GdeltDocDiscovery,
    OpenFDAEnforcementAdapter,
    OpenGovernmentDataIndiaAdapter,
    PermittedSourceEvidence,
    ProviderSearchDiagnostics,
    PubMedCentralOpenAccessAdapter,
    SOURCE_RIGHTS_REGISTRY,
    SourceProviderError,
)

logger = logging.getLogger("india_global_news_api.ai.on_demand")


class _PersistingHooks:
    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        run_id: UUID,
        settings: Settings,
    ) -> None:
        self._session_factory = session_factory
        self._run_id = run_id
        self._settings = settings

    async def started(self, name: str, input_reference: dict[str, Any]) -> None:
        async with self._session_factory() as session:
            session.add(
                AIWorkflowStep(
                    id=uuid4(),
                    run_id=self._run_id,
                    step_name=name,
                    status="started",
                    provider=self._settings.ai_provider,
                    model=self._settings.ai_model,
                    input_reference=input_reference,
                    started_at=utc_now(),
                )
            )
            await session.commit()

    async def succeeded(self, name: str, result: dict[str, Any]) -> None:
        await self._finish_step(name, "succeeded", result=result)

    async def skipped(self, name: str, reason: str) -> None:
        await self._finish_step(name, "skipped", result={"reason": reason})

    async def failed(self, name: str, code: str, detail: str) -> None:
        await self._finish_step(name, "failed", error_code=code, error_detail=detail)

    async def _finish_step(
        self,
        name: str,
        status: str,
        *,
        result: dict[str, Any] | None = None,
        error_code: str | None = None,
        error_detail: str | None = None,
    ) -> None:
        async with self._session_factory() as session:
            step = await session.scalar(
                select(AIWorkflowStep).where(
                    AIWorkflowStep.run_id == self._run_id,
                    AIWorkflowStep.step_name == name,
                )
            )
            if step is None:
                raise RuntimeError(f"AI step {name!r} has no persisted start record")
            step.status = status
            step.result = result
            step.error_code = error_code
            step.error_detail = error_detail
            step.completed_at = utc_now()
            await session.commit()


class OnDemandSourceGeneration:
    """Runs an explicitly requested, rights-checked source bundle through local Qwen."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        runner: WorkflowRunner,
        settings: Settings,
        *,
        openfda: OpenFDAEnforcementAdapter | None = None,
        pmc: PubMedCentralOpenAccessAdapter | None = None,
        ogd: OpenGovernmentDataIndiaAdapter | None = None,
        gdelt: GdeltDocDiscovery | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._runner = runner
        self._settings = settings
        self._openfda = openfda or OpenFDAEnforcementAdapter()
        self._pmc = pmc or PubMedCentralOpenAccessAdapter()
        self._ogd = ogd or OpenGovernmentDataIndiaAdapter(
            resource_id=None,
            api_key=None,
            licence=None,
            attribution=None,
        )
        self._gdelt = gdelt or GdeltDocDiscovery()

    async def create_run(self, run_id: UUID, topic: str, profile: SectorAgentProfile) -> None:
        async with self._session_factory() as session:
            session.add(
                AIWorkflowRun(
                    id=run_id,
                    source_id=None,
                    rss_item_id=None,
                    workflow_name="on_demand_permissioned_source_article",
                    workflow_version="1.0.0",
                    requested_sector_slug=profile.sector_slug,
                    status="started",
                    provider=self._settings.ai_provider,
                    model=self._settings.ai_model,
                    provider_endpoint=f"{self._settings.ai_ollama_base_url}/api/chat",
                    source_snapshot={
                        "origin": "generate_news_now",
                        "topic": topic,
                        "sector_slug": profile.sector_slug,
                        "providers": [
                            "GDELT Project DOC API",
                            "openFDA",
                            "PubMed Central Open Access",
                            "Open Government Data India",
                        ],
                        "source_content_persisted": False,
                    },
                    started_at=utc_now(),
                )
            )
            await session.commit()

    async def run(self, run_id: UUID, topic: str, profile: SectorAgentProfile) -> WorkflowResult:
        started = datetime.now(timezone.utc)
        hooks = _PersistingHooks(self._session_factory, run_id, self._settings)
        failures: dict[str, str] = {}
        try:
            await hooks.started(
                "source_search",
                {
                    "query": topic,
                    "providers": ["GDELT", "openFDA", "PubMed Central", "Open Government Data India"],
                },
            )
            evidence, discovery, provider_searches = await self._search(topic, failures)
            await hooks.succeeded(
                "source_search",
                {
                    "metadata_results": len(discovery),
                    "permitted_evidence_records": len(evidence),
                    "provider_searches": provider_searches,
                    "provider_failures": failures,
                },
            )
            evidence = _group_related_evidence(evidence, topic)
            if not evidence:
                detail = (
                    "No source returned evidence that passed provider and licence checks. "
                    "GDELT results are metadata only and cannot be used as article evidence."
                )
                await hooks.started("source_licence_validation", {"evidence_records": 0})
                await hooks.succeeded(
                    "source_licence_validation",
                    {"accepted": 0, "rejected_unknown_or_insufficient_rights": True},
                )
                await self._finish_failure(run_id, "no_permitted_evidence", detail, failures)
                return WorkflowResult(run_id, "insufficient_evidence")

            usable_chars = sum(len(item.title) + len(item.text) for item in evidence)
            if usable_chars < max(200, profile.evidence_requirements.minimum_characters):
                detail = (
                    f"Permitted sources supplied only {usable_chars} characters of useful evidence; "
                    "no article was generated."
                )
                await self._persist_evidence(run_id, evidence, topic, profile, failures, discovery)
                await self._finish_failure(run_id, "insufficient_permitted_evidence", detail, failures)
                return WorkflowResult(run_id, "insufficient_evidence")

            await hooks.started(
                "source_licence_validation",
                {"evidence_records": len(evidence), "providers": sorted({item.provider for item in evidence})},
            )
            await hooks.succeeded(
                "source_licence_validation",
                {
                    "accepted": len(evidence),
                    "licenses": sorted({item.license for item in evidence}),
                    "full_text_persisted": False,
                },
            )
            context = await self._persist_evidence(
                run_id, evidence, topic, profile, failures, discovery
            )
            resolved = resolve_sector_agent_profile(
                {
                    field_name: "\n".join(
                        item.value for item in context.evidence if item.field_name == field_name
                    )
                    for field_name in ("headline", "summary")
                },
                requested_sector_slug=profile.sector_slug,
            )
            await hooks.started(
                "taxonomy_classification",
                {
                    "requested_sector_slug": profile.sector_slug,
                    "evidence_ids": [str(item.id) for item in context.evidence],
                    "source_mapping_used": False,
                },
            )
            await hooks.succeeded(
                "taxonomy_classification",
                {
                    "status": resolved.status,
                    "sector_slug": resolved.profile.sector_slug if resolved.profile else None,
                    "matched_terms": list(resolved.matched_terms),
                    "matched_evidence_fields": list(resolved.matched_evidence_fields),
                    "candidate_sector_slugs": list(resolved.candidate_sector_slugs),
                },
            )
            if resolved.profile is None:
                detail = "Retrieved source evidence does not support the selected sector; no draft was generated."
                await self._finish_failure(run_id, "sector_evidence_mismatch", detail, failures)
                return WorkflowResult(run_id, "blocked")

            await hooks.started("provider_preflight", {"provider": "ollama_native_chat"})
            provider_info = await self._runner.preflight()
            await hooks.succeeded("provider_preflight", provider_info)
            await hooks.started(
                "flow_orchestration",
                {
                    "workflow": "on_demand_permissioned_source_article",
                    "generation_context_id": str(context.context_id),
                    "sector_profile_id": profile.profile_id,
                    "sector_slug": profile.sector_slug,
                    "evidence_ids": [str(item.id) for item in context.evidence],
                },
            )
            output = await self._runner.run_flow(context, hooks, profile)
            article = output.article
            await hooks.succeeded(
                "flow_orchestration",
                {"article_generated": article is not None, "drafting_completed": output.writing is not None},
            )
            if article is None:
                await self._finish_failure(
                    run_id,
                    "generation_returned_no_article",
                    "The local AI workflow returned no complete article. No draft was created.",
                    failures,
                )
                return WorkflowResult(run_id, "insufficient_evidence")
            if article.primary_sector != profile.sector_slug:
                await self._finish_failure(
                    run_id,
                    "generated_sector_mismatch",
                    "Generated article classification did not match evidence-resolved sector; draft withheld.",
                    failures,
                )
                return WorkflowResult(run_id, "blocked")
            await self._persist_draft(
                run_id,
                profile,
                evidence,
                context,
                article.model_dump(mode="json"),
                failures,
            )
            return WorkflowResult(run_id, "needs_review")
        except Exception as error:
            logger.exception(
                "Permissioned-source generation failed",
                extra={"ai_run_id": str(run_id), "error_type": type(error).__name__},
            )
            await self._finish_failure(
                run_id,
                getattr(error, "code", type(error).__name__),
                _safe_error(error),
                failures,
            )
            return WorkflowResult(run_id, "failed")

    async def _search(
        self,
        topic: str,
        failures: dict[str, str],
    ) -> tuple[
        list[PermittedSourceEvidence],
        list[DiscoveryArticle],
        list[dict[str, Any]],
    ]:
        async def collect(provider: str, awaitable):
            try:
                result = await awaitable
                if (
                    isinstance(result, tuple)
                    and len(result) == 2
                    and isinstance(result[1], ProviderSearchDiagnostics)
                ):
                    values, diagnostics = result
                else:
                    values = result
                    diagnostics = ProviderSearchDiagnostics(
                        topic,
                        len(values),
                        len(values) if provider != "GDELT" else 0,
                    )
                return provider, values, diagnostics
            except Exception as error:
                failures[provider] = f"{type(error).__name__}; no provider content used."
                return provider, [], ProviderSearchDiagnostics(
                    topic,
                    0,
                    0,
                    query_performed=True,
                )

        results = await asyncio.gather(
            collect(
                "openFDA",
                self._provider_search(self._openfda, topic),
            ),
            collect(
                "PubMed Central",
                self._provider_search(self._pmc, topic),
            ),
            collect(
                "Open Government Data India",
                self._provider_search(self._ogd, topic),
            ),
            collect("GDELT", self._gdelt.search(topic, limit=10)),
        )
        values: list[PermittedSourceEvidence] = []
        metadata: list[DiscoveryArticle] = []
        diagnostics_rows: list[dict[str, Any]] = []
        for provider, result, diagnostics in results:
            accepted = (
                [item for item in result if _source_evidence_is_permitted(item)]
                if provider != "GDELT"
                else []
            )
            diagnostics_rows.append(
                {
                    "provider": provider,
                    "query_performed": diagnostics.query_performed,
                    "query": diagnostics.query,
                    "result_count": diagnostics.result_count,
                    "accepted_evidence_count": len(accepted),
                    "rejected_license_count": diagnostics.rejected_license_count,
                    "license_classifications": diagnostics.license_classifications,
                    "failure": failures.get(provider),
                }
            )
            if provider == "GDELT":
                metadata = result
            else:
                values.extend(accepted)
        return values, metadata, diagnostics_rows

    @staticmethod
    def _provider_search(adapter, topic: str):
        detailed_search = getattr(adapter, "search_with_diagnostics", None)
        if detailed_search is not None:
            return detailed_search(topic)
        return adapter.search(topic)

    async def _persist_evidence(
        self,
        run_id: UUID,
        sources: Sequence[PermittedSourceEvidence],
        topic: str,
        profile: SectorAgentProfile,
        failures: dict[str, str],
        discovery: Sequence[DiscoveryArticle],
    ) -> PermissionedSourceContext:
        evidence: list[RSSFieldEvidence] = []
        source_records: list[dict[str, Any]] = []
        for source in sources:
            if not _source_evidence_is_permitted(source):
                continue
            source_date = _parse_source_date(source.published_at)
            source_record = {
                "provider": source.provider,
                "publisher": source.publisher,
                "title": source.title,
                "url": source.url,
                "published_at": source_date.isoformat() if source_date else None,
                "license": source.license,
                "retrieval_method": source.retrieval_method,
                "attribution": source.attribution,
                "rights_status": "approved",
            }
            source_records.append(source_record)
            for field_name, value in (("headline", source.title), ("summary", source.text)):
                evidence.append(
                    RSSFieldEvidence(
                        id=uuid4(),
                        field_name=field_name,
                        value=value,
                        value_sha256=hashlib.sha256(value.encode("utf-8")).hexdigest(),
                        source_provider=source.provider,
                        publisher=source.publisher,
                        source_url=source.url,
                        source_published_at=source_date,
                        license=source.license,
                        retrieval_method=source.retrieval_method,
                    )
                )
        context = PermissionedSourceContext(
            context_id=run_id,
            topic=topic,
            evidence=tuple(evidence),
        )
        snapshot = {
            "origin": "generate_news_now",
            "topic": topic,
            "sector_slug": profile.sector_slug,
            "source_count": len(source_records),
            "publisher_count": len({row["publisher"] for row in source_records}),
            "coverage": (
                "multiple_publishers"
                if len({row["publisher"] for row in source_records}) > 1
                else "single_publisher"
            ),
            "sources": source_records,
            "source_errors": dict(failures),
            "gdelt_metadata": [
                {
                    "title": item.title,
                    "url": item.url,
                    "publisher": item.publisher,
                    "seen_at": item.seen_at,
                }
                for item in discovery
            ],
            "source_content_persisted": False,
        }
        async with self._session_factory() as session:
            run = await session.get(AIWorkflowRun, run_id)
            if run is None:
                raise RuntimeError("On-demand AI workflow run disappeared before evidence persistence.")
            run.source_snapshot = snapshot
            session.add_all(
                AIWorkflowEvidence(
                    id=item.id,
                    run_id=run_id,
                    source_id=None,
                    rss_item_id=None,
                    field_name=item.field_name,
                    value_sha256=item.value_sha256,
                    source_provider=item.source_provider,
                    publisher=item.publisher,
                    source_url=item.source_url,
                    source_published_at=item.source_published_at,
                    license=item.license,
                    retrieval_method=item.retrieval_method,
                )
                for item in evidence
            )
            await session.commit()
        return context

    async def _persist_draft(
        self,
        run_id: UUID,
        profile: SectorAgentProfile,
        sources: Sequence[PermittedSourceEvidence],
        context: PermissionedSourceContext,
        article: dict[str, Any],
        failures: dict[str, str],
    ) -> None:
        source_records = [
            {
                "provider": item.provider,
                "publisher": item.publisher,
                "title": item.title,
                "url": item.url,
                "published_at": item.published_at,
                "license": item.license,
                "retrieval_method": item.retrieval_method,
                "attribution": item.attribution,
            }
            for item in sources
            if _source_evidence_is_permitted(item)
        ]
        article["sources"] = source_records
        article["source_count"] = len(source_records)
        article["publisher_count"] = len({item["publisher"] for item in source_records})
        article["coverage"] = (
            "multiple_publishers"
            if article["publisher_count"] > 1
            else "single_publisher"
        )
        article["primary_sector"] = profile.sector_slug
        article["sector_slug"] = profile.sector_slug
        article["publication_readiness"] = "HOLD"
        article["public_visibility"] = False
        evidence_by_field: dict[str, list[RSSFieldEvidence]] = {}
        for row in context.evidence:
            evidence_by_field.setdefault(row.field_name, []).append(row)
        findings: list[PersistedFinding] = []
        claim_rows: list[PersistedClaim] = []
        for claim in article.get("claims", []):
            fields = claim.get("evidence_fields", [])
            links = tuple(
                row.id
                for field_name in fields
                for row in evidence_by_field.get(field_name, [])
            )
            if not links:
                findings.append(
                    PersistedFinding(
                        "missing_source_evidence_link",
                        "blocking",
                        "Generated claim did not link to retained, permission-checked evidence.",
                    )
                )
            claim_rows.append(
                PersistedClaim(
                    text=str(claim.get("text", ""))[:700],
                    attribution_kind=str(claim.get("attribution_kind", "inference")),
                    evidence_status="uncertain",
                    evidence_ids=links,
                    reviewer_note="AI references are advisory; the editor must verify each cited source.",
                )
            )
        if article.get("risk_level") in {"high", "critical"}:
            findings.append(
                PersistedFinding(
                    "high_risk_human_review",
                    "blocking",
                    "The generated article was marked high risk and is withheld pending editorial assessment.",
                )
            )
        if len({item.publisher for item in sources}) == 1:
            findings.append(
                PersistedFinding(
                    "single_source_coverage",
                    "info",
                    "This draft is based on one permitted source; independent corroboration is not established.",
                )
            )
        if failures:
            findings.append(
                PersistedFinding(
                    "provider_search_partial_failure",
                    "warning",
                    "One or more discovery providers failed: " + ", ".join(sorted(failures)),
                )
            )

        evidence_ids_by_field: dict[str, list[UUID]] = {}
        for row in context.evidence:
            evidence_ids_by_field.setdefault(row.field_name, []).append(row.id)
        citations = " ".join(
            f"[Source evidence {row.id}]"
            for row in context.evidence
            if row.field_name == "summary"
        )
        lines = [
            "> AI-GENERATED DRAFT — UNAPPROVED — HUMAN PUBLISH ACTION REQUIRED",
            f"> Evidence coverage: {len(source_records)} source record(s) from "
            f"{len({item['publisher'] for item in source_records})} publisher(s); "
            "independent reporting is not established by provider count alone.",
            "",
            f"# {article.get('headline', 'Untitled draft')}",
            "",
            f"*{article.get('standfirst', '')}*",
            "",
            str(article.get("opening", "")),
            "",
        ]
        for section in article.get("sections", []):
            lines.extend(
                [
                    f"## {section.get('heading', 'Report')}",
                    "",
                    f"{section.get('text', '')} {citations}".rstrip(),
                    "",
                ]
            )
        lines.extend(
            [
                "## Sector context",
                "",
                f"{article.get('sector_impact', '')} {citations}".rstrip(),
                "",
                "## Analysis (unverified)",
                "",
                f"{article.get('analysis', '')} {citations}".rstrip(),
                "",
                "## Sources and licences",
                "",
            ]
        )
        for source in source_records:
            date_label = source["published_at"] or "Source date unavailable"
            lines.append(
                f"- [{source['publisher']}]({source['url']}) — {date_label}; "
                f"{source['provider']}; {source['license']}. {source['attribution']}"
            )
        if failures:
            lines.extend(["", "## Provider limitations", ""])
            lines.extend(f"- {provider}: {message}" for provider, message in sorted(failures.items()))
        markdown = "\n".join(lines) + "\n"
        status = "needs_review" if any(item.severity == "blocking" for item in findings) else "ready_for_review"
        now = utc_now()
        async with self._session_factory() as session:
            run = await session.get(AIWorkflowRun, run_id)
            if run is None:
                raise RuntimeError("On-demand AI workflow run disappeared before draft persistence.")
            run.status = status
            run.completed_at = now
            article_step = await session.scalar(
                select(AIWorkflowStep).where(
                    AIWorkflowStep.run_id == run_id,
                    AIWorkflowStep.step_name == "article_manufacturing",
                )
            )
            if article_step is None:
                article_step = AIWorkflowStep(
                    id=uuid4(),
                    run_id=run_id,
                    step_name="article_manufacturing",
                    status="succeeded",
                    provider=self._settings.ai_provider,
                    model=self._settings.ai_model,
                    input_reference={
                        "generation_context_id": str(context.context_id),
                        "evidence_ids": [str(row.id) for row in context.evidence],
                    },
                    result=article,
                    started_at=now,
                    completed_at=now,
                )
                session.add(article_step)
            else:
                article_step.result = article
            draft_id = uuid4()
            session.add(
                AIDraftVersion(
                    id=draft_id,
                    run_id=run_id,
                    version=1,
                    status=status,
                    title=str(article.get("headline", ""))[:240],
                    markdown=markdown,
                    content_sha256=hashlib.sha256(markdown.encode("utf-8")).hexdigest(),
                    created_at=now,
                )
            )
            await session.flush()
            claim_ids: list[UUID] = []
            claim_evidence: list[AIDraftClaimEvidence] = []
            for index, claim in enumerate(claim_rows):
                claim_id = uuid4()
                claim_ids.append(claim_id)
                session.add(
                    AIDraftClaim(
                        id=claim_id,
                        draft_version_id=draft_id,
                        ordinal=index,
                        claim_text=claim.text,
                        attribution_kind=claim.attribution_kind,
                        evidence_status=claim.evidence_status,
                        reviewer_note=claim.reviewer_note,
                    )
                )
                claim_evidence.extend(
                    AIDraftClaimEvidence(
                        id=uuid4(),
                        claim_id=claim_id,
                        evidence_id=evidence_id,
                    )
                    for evidence_id in claim.evidence_ids
                )
            session.add_all(claim_evidence)
            session.add_all(
                AIEditorialFinding(
                    id=uuid4(),
                    draft_version_id=draft_id,
                    claim_id=claim_ids[item.claim_index]
                    if item.claim_index is not None and item.claim_index < len(claim_ids)
                    else None,
                    code=item.code,
                    severity=item.severity,
                    detail=item.detail,
                    created_at=now,
                )
                for item in findings
            )
            await session.commit()

    async def _finish_failure(
        self,
        run_id: UUID,
        error_code: str,
        detail: str,
        source_failures: dict[str, str],
    ) -> None:
        async with self._session_factory() as session:
            run = await session.get(AIWorkflowRun, run_id)
            if run is None:
                raise RuntimeError("On-demand AI workflow run disappeared before failure persistence.")
            run.status = (
                "insufficient_evidence"
                if error_code in {"no_permitted_evidence", "insufficient_permitted_evidence"}
                else "blocked"
                if "sector" in error_code
                else "failed"
            )
            run.error_code = error_code[:100]
            run.error_detail = detail[:2_000]
            run.completed_at = utc_now()
            run.source_snapshot = {
                **(run.source_snapshot or {}),
                "source_errors": dict(source_failures),
                "failure": detail[:2_000],
            }
            started_steps = list(
                (
                    await session.scalars(
                        select(AIWorkflowStep).where(
                            AIWorkflowStep.run_id == run_id,
                            AIWorkflowStep.status == "started",
                        )
                    )
                ).all()
            )
            for step in started_steps:
                step.status = "failed"
                step.error_code = error_code[:100]
                step.error_detail = detail[:2_000]
                step.completed_at = utc_now()
            await session.commit()
            logger.info(
                "On-demand permissioned source run finished without publication",
                extra={"ai_run_id": str(run_id), "status": run.status, "error_code": error_code},
            )


def _source_evidence_is_permitted(item: PermittedSourceEvidence) -> bool:
    if not item.text.strip():
        return False
    try:
        parsed = urlsplit(item.url)
    except ValueError:
        return False
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
        return False
    rights_name = (
        "openFDA"
        if item.provider == "openFDA Drug Enforcement"
        else item.provider
    )
    rights = next(
        (record for record in SOURCE_RIGHTS_REGISTRY if record.provider == rights_name),
        None,
    )
    if rights is None or rights.status != "active":
        return False
    if item.provider == "openFDA Drug Enforcement":
        return (
            parsed.hostname == "api.fda.gov"
            and item.license.startswith("CC0 1.0; structured Drug Enforcement")
        )
    if item.provider == "PubMed Central Open Access":
        return parsed.hostname == "pmc.ncbi.nlm.nih.gov" and item.license in {
            "CC0 1.0", "CC BY 2.0", "CC BY 2.1", "CC BY 3.0", "CC BY 4.0"
        }
    if item.provider == "Open Government Data India":
        return (
            rights.status == "active"
            and parsed.hostname == "data.gov.in"
            and item.license == "Open Government Data License - India"
        )
    return False


def _parse_source_date(value: str | None) -> datetime | None:
    if value is None:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _group_related_evidence(
    evidence: Sequence[PermittedSourceEvidence], topic: str
) -> list[PermittedSourceEvidence]:
    unique: list[PermittedSourceEvidence] = []
    seen_urls: set[str] = set()
    seen_titles: set[str] = set()
    for item in evidence:
        normalized_url = item.url.rstrip("/").casefold()
        normalized_title = re.sub(r"\W+", " ", item.title.casefold()).strip()
        if normalized_url in seen_urls or normalized_title in seen_titles:
            continue
        seen_urls.add(normalized_url)
        seen_titles.add(normalized_title)
        unique.append(item)
    if len(unique) < 2:
        return unique
    query_tokens = _meaningful_tokens(topic)
    ranked = sorted(
        unique,
        key=lambda item: (
            len(query_tokens & _meaningful_tokens(item.title)),
            len(item.text),
        ),
        reverse=True,
    )
    lead = ranked[0]
    grouped = [lead]
    lead_tokens = _meaningful_tokens(lead.title)
    for candidate in ranked[1:]:
        candidate_tokens = _meaningful_tokens(candidate.title)
        overlap = len(lead_tokens & candidate_tokens) / max(1, len(lead_tokens | candidate_tokens))
        title_similarity = SequenceMatcher(
            None,
            re.sub(r"\W+", " ", lead.title.casefold()),
            re.sub(r"\W+", " ", candidate.title.casefold()),
        ).ratio()
        if overlap >= 0.55 or title_similarity >= 0.70:
            grouped.append(candidate)
    return grouped


def _meaningful_tokens(value: str) -> set[str]:
    stopwords = {"about", "after", "among", "from", "into", "with", "that", "this", "report", "record"}
    return {
        token
        for token in re.findall(r"[a-z0-9]{3,}", value.casefold())
        if token not in stopwords
    }
