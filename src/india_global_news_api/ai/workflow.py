from __future__ import annotations

import logging
import json
import re
import time
from collections.abc import Awaitable, Callable
from typing import Any
from urllib.parse import quote, urlsplit
from uuid import UUID

from india_global_news_api.ai.contracts import (
    ArticleManufacturingOutput,
    DraftWriting,
    EvidenceAnalysis,
    EvidenceEditorialCheck,
    FlowOutput,
    MultiSourceArticleManufacturingOutput,
    MultiSourceRSSContext,
    RSSBriefContext,
    WorkflowResult,
    snapshot_multi_source_rss_context,
)
from india_global_news_api.ai.persistence import (
    MultiSourceSelectionError,
    PersistedClaim,
    PersistedFinding,
    WorkflowRepository,
)
from india_global_news_api.ai.sector_agents import (
    SECTOR_AGENT_REGISTRY_VERSION,
    SectorAgentProfile,
    get_sector_agent_profile,
    resolve_sector_agent_profile,
)
from india_global_news_api.ai.provider import (
    AIProviderError,
    MultiSourceAuthorizationGrant,
    TrustedMultiSourceEligibilityAuthorizer,
    WorkflowRunner,
    _validate_multisource_claim_references,
    _safe_error,
)
from india_global_news_api.core.config import Settings
from india_global_news_api.taxonomy import TAXONOMY_VERSION
from india_global_news_api.rss.policy import authorize_rss_ai_use

logger = logging.getLogger("india_global_news_api.ai.workflow")
WORKFLOW_NAME = "rss_source_grounded_article"
WORKFLOW_VERSION = "3.0.0"
STEP_NAMES = (
    "provider_preflight",
    "flow_orchestration",
    "rss_evidence_collection",
    "duplicate_event_assessment",
    "taxonomy_classification",
    "claim_evidence_assessment",
    "relevance_originality",
    "article_manufacturing",
    "source_attribution",
    "deterministic_qa",
    "editorial_preparation",
    "publishing_preparation",
)

class _PersistingStepHooks:
    def __init__(self, repository: WorkflowRepository, run_id: UUID, settings: Settings) -> None:
        self._repository = repository
        self._run_id = run_id
        self._settings = settings
        self.started_steps: set[str] = set()
        self.finished_steps: set[str] = set()

    async def started(self, name: str, input_reference: dict[str, Any]) -> None:
        await self._repository.start_step(self._run_id, name, input_reference, self._settings)
        self.started_steps.add(name)

    async def succeeded(self, name: str, result: dict[str, Any]) -> None:
        await self._repository.complete_step(self._run_id, name, result)
        self.finished_steps.add(name)

    async def skipped(self, name: str, reason: str) -> None:
        await self._repository.skip_step(self._run_id, name, reason, self._settings)
        self.finished_steps.add(name)

    async def failed(self, name: str, code: str, detail: str) -> None:
        await self._repository.fail_step(self._run_id, name, code, detail)
        self.finished_steps.add(name)


class AIWorkflowService:
    """Runs an explicitly requested brief workflow on persisted RSS fields only."""

    def __init__(
        self,
        repository: WorkflowRepository,
        runner: WorkflowRunner,
        settings: Settings,
    ) -> None:
        self._repository = repository
        self._runner = runner
        self._settings = settings

    async def run(
        self,
        rss_item_id: UUID,
        *,
        requested_sector_slug: str | None = None,
        on_run_started: Callable[[UUID], Awaitable[None]] | None = None,
    ) -> WorkflowResult:
        context = await self._repository.load_context(rss_item_id)
        existing_run_id = await self._repository.find_completed_article_run(rss_item_id)
        if existing_run_id is not None:
            logger.info(
                "RSS article generation skipped because a reviewable draft already exists",
                extra={"ai_run_id": str(existing_run_id), "rss_item_id": str(rss_item_id)},
            )
            return WorkflowResult(existing_run_id, "already_generated")
        # The run and non-copying evidence pointers commit before any provider call.
        run_id = await self._repository.start_run(context, self._settings)
        if on_run_started is not None:
            await on_run_started(run_id)
        run_started = time.perf_counter()
        logger.info(
            "RSS evidence workflow started",
            extra={"ai_run_id": str(run_id), "rss_item_id": str(context.rss_item_id)},
        )

        if not self._source_is_eligible(context):
            reason = (
                "AI use is limited to enabled local-development or approved sources in local scope; "
                "source permissions and article extraction permissions were not changed."
            )
            for name in STEP_NAMES:
                await self._repository.skip_step(run_id, name, "source_policy_blocked", self._settings)
            await self._repository.finish_run(
                run_id,
                status="blocked",
                draft_status="withheld",
                title=None,
                markdown=None,
                claims=[],
                findings=[PersistedFinding("source_policy_blocked", "blocking", reason)],
            )
            self._log_finished(run_id, "blocked")
            return WorkflowResult(run_id, "blocked")

        available_text = context.model_evidence(self._settings.ai_max_evidence_characters)
        evidence_chars = sum(len(value) for value in available_text.values())
        if evidence_chars < self._settings.ai_min_evidence_characters:
            reason = (
                f"Stored RSS headline and summary contain {evidence_chars} usable characters; "
                f"the configured minimum for a brief is {self._settings.ai_min_evidence_characters}."
            )
            for name in STEP_NAMES:
                await self._repository.skip_step(run_id, name, "insufficient_source_evidence", self._settings)
            await self._repository.finish_run(
                run_id,
                status="insufficient_evidence",
                draft_status="insufficient_evidence",
                title=None,
                markdown=None,
                claims=[],
                findings=[PersistedFinding("insufficient_source_evidence", "blocking", reason)],
            )
            self._log_finished(run_id, "insufficient_evidence")
            return WorkflowResult(run_id, "insufficient_evidence")

        profile_resolution = resolve_sector_agent_profile(
            available_text,
            requested_sector_slug=requested_sector_slug,
        )
        classification_input = {
            "rss_item_id": str(context.rss_item_id),
            "evidence_ids": [str(item.id) for item in context.evidence],
            "source_mapping_used": False,
            "taxonomy_version": TAXONOMY_VERSION,
            "registry_version": SECTOR_AGENT_REGISTRY_VERSION,
        }
        await self._repository.start_step(
            run_id, "taxonomy_classification", classification_input, self._settings
        )
        await self._repository.complete_step(
            run_id,
            "taxonomy_classification",
            {
                "status": profile_resolution.status,
                "profile_id": (
                    profile_resolution.profile.profile_id
                    if profile_resolution.profile is not None
                    else None
                ),
                "sector_slug": (
                    profile_resolution.profile.sector_slug
                    if profile_resolution.profile is not None
                    else None
                ),
                "matched_terms": list(profile_resolution.matched_terms),
                "matched_evidence_fields": list(profile_resolution.matched_evidence_fields),
                "matched_evidence_ids": [
                    str(item.id)
                    for item in context.evidence
                    if item.field_name in profile_resolution.matched_evidence_fields
                ],
                "candidate_sector_slugs": list(profile_resolution.candidate_sector_slugs),
                "taxonomy_version": TAXONOMY_VERSION,
                "registry_version": SECTOR_AGENT_REGISTRY_VERSION,
            },
        )
        profile = profile_resolution.profile
        if profile is None:
            for name in STEP_NAMES:
                if name != "taxonomy_classification":
                    await self._repository.skip_step(
                        run_id, name, "sector_profile_unresolved", self._settings
                    )
            reason = (
                "Stored RSS headline and summary did not uniquely satisfy a configured specialist "
                "profile's classification and evidence requirements; no source-sector mapping was used."
            )
            await self._repository.finish_run(
                run_id,
                status="insufficient_evidence",
                draft_status="withheld",
                title=None,
                markdown=None,
                claims=[],
                findings=[PersistedFinding("sector_profile_unresolved", "blocking", reason)],
            )
            self._log_finished(run_id, "sector_profile_unresolved")
            return WorkflowResult(run_id, "sector_profile_unresolved")

        await self._repository.start_step(
            run_id,
            "provider_preflight",
            {
                    "provider": "ollama_native_chat",
                "model": self._settings.ai_model,
                "endpoint": self._settings.ai_ollama_base_url,
                "automatic_download": False,
                "cloud_fallback": False,
            },
            self._settings,
        )
        try:
            provider_info = await self._runner.preflight()
            await self._repository.complete_step(run_id, "provider_preflight", provider_info)
        except Exception as error:
            code = getattr(error, "code", type(error).__name__)
            detail = _safe_error(error)
            await self._repository.fail_step(run_id, "provider_preflight", code, detail)
            await self._skip_unstarted(
                run_id,
                STEP_NAMES[1:],
                {"taxonomy_classification"},
                "provider_preflight_failed",
            )
            await self._finish_failure(
                run_id,
                code,
                detail,
                duration_ms=round((time.perf_counter() - run_started) * 1000),
                model=self._settings.ai_model,
            )
            self._log_finished(run_id, "failed", error_code=str(code))
            return WorkflowResult(run_id, "failed")

        hooks = _PersistingStepHooks(self._repository, run_id, self._settings)
        await self._repository.start_step(
            run_id,
            "flow_orchestration",
            {
                "workflow": WORKFLOW_NAME,
                "workflow_version": WORKFLOW_VERSION,
                "rss_item_id": str(context.rss_item_id),
                "evidence_ids": [str(value.id) for value in context.evidence],
                "sector_profile_id": profile.profile_id,
                "sector_slug": profile.sector_slug,
            },
            self._settings,
        )
        try:
            result = await self._runner.run_flow(context, hooks, profile)
            await self._repository.complete_step(
                run_id,
                "flow_orchestration",
                {
                    "analysis_completed": True,
                    "drafting_completed": result.writing is not None,
                    "editorial_check_completed": result.editorial_check is not None,
                    "insufficient_evidence": not result.analysis.useful_for_brief,
                },
            )
        except Exception as error:
            code = getattr(error, "code", type(error).__name__)
            detail = _safe_error(error)
            for name in sorted(hooks.started_steps - hooks.finished_steps):
                try:
                    await self._repository.fail_step(run_id, name, str(code), detail)
                    hooks.finished_steps.add(name)
                except Exception:
                    logger.exception(
                        "Could not persist interrupted AI workflow step",
                        extra={"ai_run_id": str(run_id), "step_name": name},
                    )
            try:
                await self._repository.fail_step(run_id, "flow_orchestration", str(code), detail)
            except Exception:
                logger.exception("Could not persist AI flow orchestration failure", extra={"ai_run_id": str(run_id)})
            await self._skip_unstarted(
                run_id,
                STEP_NAMES[2:],
                hooks.finished_steps
                | hooks.started_steps
                | {"taxonomy_classification"},
                "workflow_failed_before_step",
            )
            await self._finish_failure(
                run_id,
                str(code),
                detail,
                duration_ms=round((time.perf_counter() - run_started) * 1000),
                model=self._settings.ai_model,
            )
            self._log_finished(run_id, "failed", error_code=str(code))
            return WorkflowResult(run_id, "failed")

        started_postprocessing: set[str] = set()
        finished_postprocessing: set[str] = set()
        try:
            if result.article is not None:
                draft_values = self._build_article_draft(context, result.article, profile)
                step_results = draft_values.pop("_workflow_step_results")
                for step_name, input_reference, step_result in step_results:
                    if step_name == "taxonomy_classification":
                        continue
                    if step_result is None:
                        await self._repository.skip_step(
                            run_id,
                            step_name,
                            "no_publication_or_human_review_action_in_ai_workflow",
                            self._settings,
                        )
                        finished_postprocessing.add(step_name)
                    else:
                        await self._repository.start_step(
                            run_id, step_name, input_reference, self._settings
                        )
                        started_postprocessing.add(step_name)
                        await self._repository.complete_step(run_id, step_name, step_result)
                        finished_postprocessing.add(step_name)
            else:
                draft_values = self._build_draft(context, result)
            await self._repository.finish_run(run_id, **draft_values)
        except Exception as error:
            code = getattr(error, "code", type(error).__name__)
            detail = _safe_error(error)
            for step_name in sorted(started_postprocessing - finished_postprocessing):
                try:
                    await self._repository.fail_step(run_id, step_name, str(code), detail)
                except Exception:
                    logger.exception(
                        "Could not persist deterministic AI step failure",
                        extra={"ai_run_id": str(run_id), "step_name": step_name},
                    )
            await self._finish_failure(
                run_id,
                str(code),
                detail,
                duration_ms=round((time.perf_counter() - run_started) * 1000),
                model=self._settings.ai_model,
            )
            self._log_finished(run_id, "failed", error_code=str(code))
            return WorkflowResult(run_id, "failed")
        self._log_finished(run_id, draft_values["status"])
        return WorkflowResult(run_id, draft_values["status"])

    def _source_is_eligible(self, context: RSSBriefContext) -> bool:
        return authorize_rss_ai_use(context, self._settings.app_env).allowed

    async def _skip_unstarted(
        self,
        run_id: UUID,
        names: tuple[str, ...],
        finished: set[str],
        reason: str,
    ) -> None:
        for name in names:
            if name not in finished:
                try:
                    await self._repository.skip_step(run_id, name, reason, self._settings)
                except Exception:
                    logger.exception(
                        "Could not persist skipped AI workflow step",
                        extra={"ai_run_id": str(run_id), "step_name": name},
                    )

    async def _finish_failure(
        self,
        run_id: UUID,
        code: str,
        detail: str,
        *,
        duration_ms: int,
        model: str,
    ) -> None:
        audit_detail = (
            f"{detail} [model={model}; run_state=failed; duration_ms={duration_ms}; draft_produced=false]"
        )[:2_000]
        await self._repository.finish_run(
            run_id,
            status="failed",
            draft_status="withheld",
            title=None,
            markdown=None,
            claims=[],
            findings=[PersistedFinding("ai_workflow_failed", "blocking", audit_detail)],
            error_code=code,
            error_detail=audit_detail,
        )

    def _build_draft(self, context: RSSBriefContext, result: FlowOutput) -> dict[str, Any]:
        findings: list[PersistedFinding] = []
        claims: list[PersistedClaim] = []
        evidence_by_field = {item.field_name: item for item in context.evidence}
        analysis = result.analysis

        if not analysis.useful_for_brief or not analysis.claims:
            findings.append(
                PersistedFinding(
                    "insufficient_evidence",
                    "blocking",
                    _clean_text(analysis.rationale),
                )
            )
            for limitation in analysis.limitations:
                findings.append(
                    PersistedFinding("source_limitation", "warning", _clean_text(limitation))
                )
            return {
                "status": "insufficient_evidence",
                "draft_status": "insufficient_evidence",
                "title": None,
                "markdown": None,
                "claims": [],
                "findings": findings,
            }

        if result.writing is None or result.editorial_check is None:
            return self._invalid_flow_result("Draft writing or evidence check did not complete.")

        writing = result.writing
        editorial = result.editorial_check
        if len(writing.claims) != len(analysis.claims):
            return self._invalid_flow_result(
                "Draft claim count did not match the evidence analyst's bounded claim set."
            )
        check_map = {item.claim_index: item for item in editorial.checks}
        if (
            len(check_map) != len(editorial.checks)
            or set(check_map) != set(range(len(writing.claims)))
        ):
            return self._invalid_flow_result(
                "Evidence/editorial check did not return exactly one result for each draft claim."
            )

        included_for_markdown: list[tuple[int, Any, list[UUID]]] = []
        for index, claim in enumerate(writing.claims):
            invalid_fields = [field for field in claim.evidence_fields if field not in evidence_by_field]
            analysis_claim = analysis.claims[index]
            allowed_attribution = (
                {"official_statement", "attributed_statement", "inference"}
                if context.source_type == "official_press_release_feed"
                else {"newsroom_reporting", "attributed_statement", "inference"}
            )
            if not claim.evidence_fields or invalid_fields:
                status = "unsupported"
                evidence_ids: list[UUID] = []
                reason = "Claim evidence references do not resolve to non-empty persisted RSS fields."
                findings.append(PersistedFinding("invalid_evidence_reference", "blocking", reason, index))
            else:
                analysis_fields = set(analysis.claims[index].evidence_fields)
                if not set(claim.evidence_fields).issubset(analysis_fields):
                    status = "unsupported"
                    evidence_ids = []
                    reason = "Draft writer introduced evidence fields not proposed for this claim by the evidence analyst."
                    findings.append(PersistedFinding("writer_evidence_drift", "blocking", reason, index))
                elif claim.attribution_kind != analysis_claim.attribution_kind:
                    status = "unsupported"
                    evidence_ids = []
                    reason = "Draft writer changed the evidence analyst's attribution type."
                    findings.append(PersistedFinding("writer_attribution_drift", "blocking", reason, index))
                elif claim.attribution_kind not in allowed_attribution:
                    status = "unsupported"
                    evidence_ids = []
                    reason = "Claim attribution type does not match the registered source category."
                    findings.append(PersistedFinding("source_attribution_mismatch", "blocking", reason, index))
                else:
                    check = check_map[index]
                    evidence_ids = [evidence_by_field[field].id for field in claim.evidence_fields]
                    if claim.attribution_kind == "inference":
                        status = "uncertain"
                        findings.append(
                            PersistedFinding(
                                "inference_requires_human_review",
                                "warning",
                                "Inferential claims are retained for review but excluded from the draft body.",
                                index,
                            )
                        )
                    else:
                        status = {
                            "supported": "model_supported",
                            "unsupported": "unsupported",
                            "uncertain": "uncertain",
                        }[check.status]
                    if check.status != "supported":
                        findings.append(
                            PersistedFinding(
                                f"claim_{check.status}",
                                "warning" if check.status == "uncertain" else "blocking",
                                _clean_text(check.rationale),
                                index,
                            )
                        )
                    else:
                        if claim.attribution_kind != "inference":
                            included_for_markdown.append((index, claim, evidence_ids))
            claims.append(
                PersistedClaim(
                    text=_clean_text(claim.text),
                    attribution_kind=claim.attribution_kind,
                    evidence_status=status,
                    evidence_ids=tuple(evidence_ids),
                    reviewer_note=(
                        _clean_text(check_map[index].rationale)
                        if status != "model_supported" and index in check_map
                        else None
                    ),
                )
            )

        if editorial.sensitive_content:
            findings.append(
                PersistedFinding(
                    "sensitive_content_flag",
                    "blocking",
                    "The separate AI editorial check flagged potentially sensitive content; human review is required.",
                )
            )
        if editorial.unresolved_conflict:
            findings.append(
                PersistedFinding(
                    "unresolved_evidence_conflict",
                    "blocking",
                    "The separate AI editorial check flagged an unresolved conflict; human review is required.",
                )
            )
        if context.permission_status == "development_testing_only":
            findings.append(
                PersistedFinding(
                    "internal_development_only",
                    "blocking",
                    "This source is permitted only for local development testing; this draft is unapproved and non-publishable.",
                )
            )
        if not context.processing_eligible:
            findings.append(
                PersistedFinding(
                    "rss_item_not_processing_eligible",
                    "blocking",
                    f"The retained RSS item is not eligible for normal automated processing (age status: {context.age_policy_status}). No eligibility field was changed.",
                )
            )
        if context.age_policy_status == "unknown" or not _has_timezone_aware_published_at(context):
            findings.append(
                PersistedFinding(
                    "publication_age_unknown",
                    "blocking",
                    "The RSS publication age is unknown because no parsed publication timestamp is available; no date was inferred.",
                )
            )
        for limitation in analysis.limitations:
            findings.append(PersistedFinding("source_limitation", "warning", _clean_text(limitation)))

        if not included_for_markdown:
            findings.append(
                PersistedFinding(
                    "no_supported_claims",
                    "blocking",
                    "No draft claims passed the separate advisory evidence check; no useful brief was retained.",
                )
            )
            return {
                "status": "insufficient_evidence",
                "draft_status": "insufficient_evidence",
                "title": None,
                "markdown": None,
                "claims": claims,
                "findings": findings,
            }

        draft_status = "needs_review" if findings or len(included_for_markdown) != len(claims) else "ready_for_review"
        final_status = "needs_review" if draft_status == "needs_review" else "ready_for_review"
        # Never synthesize a news headline. A summary-only observation may still
        # support a brief, but its stored title remains absent.
        title = _clean_text(context.headline) if context.headline else None
        markdown = self._render_markdown(context, title, included_for_markdown, evidence_by_field)
        findings.append(
            PersistedFinding(
                "human_review_required",
                "warning",
                "This machine-assisted draft has not been editorially approved and cannot be published by this workflow.",
            )
        )
        if context.source_type == "official_press_release_feed":
            findings.append(
                PersistedFinding(
                    "single_official_source",
                    "warning",
                    "This source is an official statement feed; the workflow did not establish independent reporting or corroboration.",
                )
            )
        else:
            findings.append(
                PersistedFinding(
                    "single_rss_source",
                    "warning",
                    "This draft uses one RSS observation; independent corroboration was not established.",
                )
            )
        return {
            "status": final_status,
            "draft_status": draft_status,
            "title": title,
            "markdown": markdown,
            "claims": claims,
            "findings": findings,
        }

    def _build_article_draft(
        self,
        context: RSSBriefContext,
        article: ArticleManufacturingOutput,
        profile: SectorAgentProfile,
    ) -> dict[str, Any]:
        """Attach persisted citations and run non-AI policy checks on one article response."""

        if (
            len(article.sections) > profile.generation.max_sections
            or len(article.claims) > profile.generation.max_claims
        ):
            return {
                **self._invalid_flow_result(
                    "Generated article exceeded the selected specialist profile's section or claim limit."
                ),
                "_workflow_step_results": [],
            }
        if article.primary_sector != profile.sector_slug:
            return self._invalid_sector_output(
                "sector_agent_output_mismatch",
                "The model returned a primary sector that differs from the evidence-resolved specialist profile.",
            )
        if article.secondary_sectors:
            return self._invalid_sector_output(
                "sector_agent_isolation_violation",
                "A specialist draft cannot assign secondary sectors outside its isolated profile.",
            )

        findings: list[PersistedFinding] = []
        persisted_claims: list[PersistedClaim] = []
        evidence_by_field = {item.field_name: item for item in context.evidence}
        all_source_text = " ".join(evidence_by_field[name].value for name in evidence_by_field)
        normalized_source = all_source_text.replace(",", "")

        def field_refs(fields: list[str], reason: str, claim_index: int | None = None) -> list[UUID]:
            invalid = sorted(set(fields) - set(evidence_by_field))
            if not fields or invalid:
                findings.append(
                    PersistedFinding(
                        "invalid_evidence_reference",
                        "blocking",
                        f"{reason}; references must resolve to stored RSS headline/summary fields.",
                        claim_index,
                    )
                )
                return []
            return [evidence_by_field[name].id for name in dict.fromkeys(fields)]

        source_url = _safe_http_url(context.item_url)
        source_reference = {
            "publisher": context.source_name,
            "source_type": context.source_type,
            "headline": context.headline,
            "article_url": source_url,
            "published_at": context.published_at.isoformat() if context.published_at else None,
            "rss_observation_id": str(context.rss_item_id),
            "evidence": [
                {"id": str(item.id), "field": item.field_name, "sha256": item.value_sha256}
                for item in context.evidence
            ],
        }

        allowed_attribution = (
            {"official_statement", "attributed_statement", "inference"}
            if context.source_type == "official_press_release_feed"
            else {"newsroom_reporting", "attributed_statement", "inference"}
        )
        for index, claim in enumerate(article.claims):
            evidence_ids = field_refs(claim.evidence_fields, "Claim has no valid evidence", index)
            if claim.attribution_kind not in allowed_attribution:
                findings.append(
                    PersistedFinding(
                        "source_attribution_mismatch",
                        "blocking",
                        "Claim attribution does not match the registered source category.",
                        index,
                    )
                )
                evidence_ids = []
            persisted_claims.append(
                PersistedClaim(
                    text=_clean_text(claim.text),
                    attribution_kind=claim.attribution_kind,
                    evidence_status="uncertain",
                    evidence_ids=tuple(evidence_ids),
                    reviewer_note="Semantic support has not been independently verified; AI output is advisory.",
                )
            )

        # Validate every model-provided section/analysis reference before rendering.
        headline_ids = field_refs(article.headline_evidence_fields, "Headline has no valid evidence")
        standfirst_ids = field_refs(article.standfirst_evidence_fields, "Standfirst has no valid evidence")
        opening_ids = field_refs(article.opening_evidence_fields, "Opening has no valid evidence")
        sector_rationale_ids = field_refs(
            article.sector_rationale_evidence_fields, "Sector rationale has no valid evidence"
        )
        seo_ids = field_refs(article.seo_evidence_fields, "SEO metadata has no valid evidence")
        sector_impact_ids = field_refs(
            article.sector_impact_evidence_fields, "Sector impact has no valid evidence"
        )
        analysis_ids = field_refs(article.analysis_evidence_fields, "Analysis has no valid evidence")
        section_ids: list[list[UUID]] = []
        for section in article.sections:
            section_ids.append(field_refs(section.evidence_fields, "Article section has no valid evidence"))
        for development in article.key_developments:
            field_refs(development.evidence_fields, "Key development has no valid evidence")

        if article.industry_tags:
            findings.append(
                PersistedFinding(
                    "industry_mapping_unavailable",
                    "warning",
                    "Industry tags were withheld because the founder-approved industry mapping is not available; model suggestions were not treated as canonical.",
                )
            )
        if article.sector_confidence < 0.70:
            findings.append(
                PersistedFinding(
                    "low_sector_confidence",
                    "warning",
                    "Sector recommendation confidence is below the 0.70 editorial-review threshold.",
                )
            )

        factual_text = [
            article.headline,
            article.standfirst,
            article.opening,
            article.sector_impact,
            article.analysis,
            article.seo_title,
            article.meta_description,
            *(section.text for section in article.sections),
            *(claim.text for claim in article.claims),
            *(item.text for item in article.key_developments),
        ]
        numeric_tokens = {
            match.replace(",", "")
            for text in factual_text
            for match in re.findall(r"\d[\d,]*(?:\.\d+)?", text)
        }
        source_numbers = {
            match.replace(",", "")
            for match in re.findall(r"\d[\d,]*(?:\.\d+)?", normalized_source)
        }
        unsupported_numbers = sorted(numeric_tokens - source_numbers)
        if unsupported_numbers:
            findings.append(
                PersistedFinding(
                    "untraceable_numeric_claim",
                    "blocking",
                    "Numeric values appeared in the generated article but not in the stored RSS evidence: "
                    + ", ".join(unsupported_numbers[:10]),
                )
            )

        temporal_tokens = {
            value.lower()
            for text in factual_text
            for value in re.findall(
                r"\b(?:today|yesterday|tomorrow|this week|last week|next week|"
                r"Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday|"
                r"January|February|March|April|June|July|August|September|October|November|December)\b|"
                r"\bMay\s+\d{1,2}\b|\b\d{1,2}\s+May\b",
                text,
                flags=re.IGNORECASE,
            )
        }
        allowed_temporal = all_source_text.lower()
        if context.published_at is not None:
            allowed_temporal += " " + context.published_at.date().isoformat()
        untraceable_dates = sorted(value for value in temporal_tokens if value not in allowed_temporal)
        if untraceable_dates:
            findings.append(
                PersistedFinding(
                    "untraceable_date_reference",
                    "blocking",
                    "Generated temporal references were not present in RSS evidence or the persisted publication timestamp: "
                    + ", ".join(untraceable_dates[:10]),
                )
            )

        if context.country and set(article.country_tags) - {context.country}:
            findings.append(
                PersistedFinding(
                    "country_tag_not_in_source_metadata",
                    "warning",
                    "Model-suggested country tags were replaced with the registered source country.",
                )
            )

        article_text = "\n".join(factual_text)
        generated_urls = set(re.findall(r"https?://[^\s)\]>]+", article_text, flags=re.IGNORECASE))
        permitted_urls = {source_url} if source_url else set()
        if generated_urls - permitted_urls:
            findings.append(
                PersistedFinding(
                    "unverified_source_url",
                    "blocking",
                    "The model generated a URL that does not match the persisted RSS observation.",
                )
            )

        if article.risk_level in {"high", "critical"}:
            findings.append(
                PersistedFinding(
                    "high_risk_human_review",
                    "blocking",
                    "The generated article is marked high risk and requires prescribed human review.",
                )
            )
        if context.permission_status == "development_testing_only":
            findings.append(
                PersistedFinding(
                    "internal_development_only",
                    "blocking",
                    "This source is permitted only for local development testing; the draft is non-publishable.",
                )
            )
        if not context.processing_eligible:
            findings.append(
                PersistedFinding(
                    "rss_item_not_processing_eligible",
                    "blocking",
                    f"The retained RSS item is not eligible for normal automated processing (age status: {context.age_policy_status}); no eligibility field was changed.",
                )
            )
        if context.age_policy_status == "unknown" or not _has_timezone_aware_published_at(context):
            findings.append(
                PersistedFinding(
                    "publication_age_unknown",
                    "blocking",
                    "The RSS publication age is unknown; no publication date or timezone was inferred.",
                )
            )
        if context.duplicate_of_id is not None:
            findings.append(
                PersistedFinding(
                    "duplicate_observation_blocked",
                    "blocking",
                    "Duplicate observations cannot create a second article draft.",
                )
            )
        if not source_url:
            findings.append(
                PersistedFinding(
                    "source_url_unavailable",
                    "blocking",
                    "The persisted RSS observation has no valid HTTP(S) item URL for attribution.",
                )
            )
        if not all_source_text.strip():
            findings.append(PersistedFinding("source_evidence_empty", "blocking", "No RSS text evidence was retained."))

        findings.extend(
            PersistedFinding("missing_information", "warning", _clean_text(value))
            for value in article.missing_information
        )
        findings.extend(
            PersistedFinding("article_uncertainty", "warning", _clean_text(value))
            for value in article.uncertainties
        )
        findings.append(
            PersistedFinding(
                "event_corroboration_not_established",
                "warning",
                "This run uses one canonical RSS observation. It did not establish an existing reviewed event cluster or independent corroboration.",
            )
        )
        findings.append(
            PersistedFinding(
                "originality_not_independently_assessed",
                "warning",
                "The workflow did not compare this draft with a reviewed event corpus or prior articles; originality needs editorial review.",
            )
        )
        findings.append(
            PersistedFinding(
                "human_review_required",
                "blocking",
                "AI output has not been approved by a verified editor and cannot be published by this workflow.",
            )
        )
        findings.append(
            PersistedFinding(
                "publication_hold",
                "blocking",
                "Publication readiness is HOLD. Public visibility is false and no public article URL was created.",
            )
        )

        def citations(ids: list[UUID]) -> str:
            return " ".join(f"[RSS evidence {value}]" for value in ids)

        attribution = (
            "Official announcement"
            if context.source_type == "official_press_release_feed"
            else "Publisher reporting"
        )
        lines = [
            "> DEVELOPMENT PREVIEW — UNAPPROVED — PUBLICATION HOLD",
            "> Evidence basis: stored RSS headline and summary only. No article page was fetched.",
            "> Publication age: " + (context.published_at.isoformat() if context.published_at else "UNKNOWN"),
            "",
            f"# {_markdown_escape(article.headline)} {citations(headline_ids)}".rstrip(),
            "",
            f"*{_markdown_escape(article.standfirst)}* {citations(standfirst_ids)}".rstrip(),
            "",
            f"{_markdown_escape(article.opening)} {citations(opening_ids)}".rstrip(),
            "",
        ]
        for section, ids in zip(article.sections, section_ids, strict=True):
            lines.extend([f"## {_markdown_escape(section.heading)}", "", f"{_markdown_escape(section.text)} {citations(ids)}".rstrip(), ""])
        if article.key_developments:
            lines.extend(["## Key developments", ""])
            for development in article.key_developments:
                ids = [evidence_by_field[name].id for name in development.evidence_fields if name in evidence_by_field]
                lines.append(f"- {_markdown_escape(development.text)} {citations(ids)}".rstrip())
            lines.append("")
        lines.extend([
            "## Sector impact (analysis; unverified)",
            "",
            f"{_markdown_escape(article.sector_impact)} {citations(sector_impact_ids)}".rstrip(),
            "",
            "## Analysis (unverified; requires editor review)",
            "",
            f"{_markdown_escape(article.analysis)} {citations(analysis_ids)}".rstrip(),
            "",
            "## Provisional classification",
            "",
            f"- Primary sector: `{_markdown_escape(article.primary_sector)}` (provisional; confidence {article.sector_confidence:.2f})",
            "- Secondary sectors: " + (", ".join(f"`{_markdown_escape(value)}`" for value in article.secondary_sectors) or "none"),
            f"- Specialist profile: `{profile.profile_id}` v{profile.version}",
            "- Industry tags: withheld pending approved mapping",
            f"- Sector rationale: {_markdown_escape(article.sector_rationale)} {citations(sector_rationale_ids)}",
            f"- Source characterization: {attribution}; independent corroboration is not established.",
            "",
            "## Source attribution",
            "",
            f"- Publisher: {_markdown_escape(context.source_name)}",
            f"- RSS headline: {_markdown_escape(context.headline or 'not supplied')}",
            f"- Original RSS item: <{source_url}>" if source_url else "- Original RSS item URL: unavailable",
            f"- Publication timestamp: `{context.published_at.isoformat()}`" if context.published_at else "- Publication timestamp: UNKNOWN",
            f"- RSS observation ID: `{context.rss_item_id}`",
            "- Publication readiness: HOLD",
            "- Public visibility: false",
            "- Editorial state: unapproved; human review required",
            "",
            "## Search metadata (draft only)",
            "",
            f"- SEO title: {_markdown_escape(article.seo_title)}",
            f"- Meta description: {_markdown_escape(article.meta_description)}",
            f"- RSS evidence: {citations(seo_ids)}",
        ])
        markdown = "\n".join(lines) + "\n"

        hold_codes = {"blocking"}
        draft_status = "needs_review" if any(item.severity in hold_codes for item in findings) else "ready_for_review"
        final_status = "needs_review" if draft_status == "needs_review" else "ready_for_review"
        article_record = article.model_dump(mode="json")
        article_record["sources"] = [source_reference]
        article_record["taxonomy_version"] = TAXONOMY_VERSION
        article_record["sector_agent_profile"] = profile.profile_id
        article_record["sector_agent_profile_version"] = profile.version
        article_record["country_tags"] = [context.country] if context.country else []
        article_record["industry_tags"] = []
        article_record["publication_readiness"] = "HOLD"
        article_record["public_visibility"] = False
        article_record["public_url"] = None
        return {
            "status": final_status,
            "draft_status": draft_status,
            "title": _clean_text(article.headline),
            "markdown": markdown,
            "claims": persisted_claims,
            "findings": findings,
            "_workflow_step_results": [
                (
                    "rss_evidence_collection",
                    {"rss_item_id": str(context.rss_item_id)},
                    {
                        "loaded_from_persistence": True,
                        "evidence_ids": [str(item.id) for item in context.evidence],
                        "article_page_fetch": False,
                    },
                ),
                (
                    "duplicate_event_assessment",
                    {"rss_item_id": str(context.rss_item_id)},
                    {
                        "direct_duplicate": context.duplicate_of_id is not None,
                        "reviewed_event_cluster_check": "not_available_in_rss_only_context",
                        "auto_merge": False,
                    },
                ),
                (
                    "claim_evidence_assessment",
                    {"claim_count": len(article.claims)},
                    {
                        "claims": [
                            {"text": item.text, "evidence_fields": item.evidence_fields,
                             "attribution_kind": item.attribution_kind, "confidence": item.confidence}
                            for item in article.claims
                        ],
                        "semantic_verification": "advisory_model_output_only",
                    },
                ),
                (
                    "relevance_originality",
                    {"primary_sector": article.primary_sector},
                    {
                        "sector_impact": article.sector_impact,
                        "analysis": article.analysis,
                        "originality_assessment": "not_performed",
                    },
                ),
                (
                    "source_attribution",
                    {"source_count": 1, "source_url_is_persisted_item_url": bool(source_url)},
                    article_record,
                ),
                (
                    "deterministic_qa",
                    {"claim_count": len(article.claims), "source_evidence_fields": list(evidence_by_field)},
                    {"finding_count": len(findings), "blocking_findings": sum(x.severity == "blocking" for x in findings)},
                ),
                (
                    "editorial_preparation",
                    {"verified_human_reviewer": False},
                    {"draft_status": draft_status, "approval": "not_approved", "risk_level": article.risk_level},
                ),
                (
                    "publishing_preparation",
                    {"target": "internal_hold_only"},
                    None,
                ),
            ],
        }

    def _invalid_flow_result(self, detail: str) -> dict[str, Any]:
        reason = _clean_text(detail)
        finding = PersistedFinding("workflow_output_validation_failed", "blocking", reason)
        return {
            "status": "failed",
            "draft_status": "withheld",
            "title": None,
            "markdown": None,
            "claims": [],
            "findings": [finding],
            "error_code": "workflow_output_validation_failed",
            "error_detail": reason,
        }

    def _invalid_sector_output(self, code: str, detail: str) -> dict[str, Any]:
        reason = _clean_text(detail)
        return {
            "status": "failed",
            "draft_status": "withheld",
            "title": None,
            "markdown": None,
            "claims": [],
            "findings": [PersistedFinding(code, "blocking", reason)],
            "error_code": code,
            "error_detail": reason,
            "_workflow_step_results": [],
        }

    def _render_markdown(self, context, title, included, evidence_by_field) -> str:
        if context.source_type == "official_press_release_feed":
            source_label = "Official source statement; independent reporting is not established by this single RSS item."
        else:
            source_label = "Newsroom RSS reporting; independent corroboration is not established by this single RSS item."
        lines = ([f"# {_markdown_escape(title)}", ""] if title else [])
        lines.extend([
            "> Evidence basis: the stored RSS headline and summary only. No article page was fetched.",
            f"> Source characterization: {source_label}",
            "> Editorial status: AI-generated draft awaiting human review; the AI check is advisory and is not approval.",
        ])
        if context.permission_status == "development_testing_only":
            lines.append("> Use restriction: INTERNAL DEVELOPMENT ONLY; this draft is non-publishable.")
        if context.age_policy_status == "unknown" or not _has_timezone_aware_published_at(context):
            lines.append("> Publication age: UNKNOWN; no publication date or timezone was inferred.")
        if not context.processing_eligible:
            lines.append("> RSS item eligibility: not eligible for normal automated processing; no eligibility field was changed.")
        lines.extend(["", "## Brief", ""])
        for _, claim, _ in included:
            citation_ids = [
                str(evidence_by_field[field].id)
                for field in claim.evidence_fields
                if field in evidence_by_field
            ]
            citations = " ".join(f"[RSS evidence {value}]" for value in citation_ids)
            if context.source_type == "official_press_release_feed":
                attribution = (
                    "The official source stated"
                    if claim.attribution_kind == "official_statement"
                    else "The official source attributed"
                )
            else:
                attribution = (
                    "The newsroom reported"
                    if claim.attribution_kind == "newsroom_reporting"
                    else "The newsroom attributed"
                )
            lines.append(f"- {attribution}: {_markdown_escape(claim.text)} {citations}")
        lines.extend(["", "## Source trace", ""])
        lines.append(f"- Source: {_markdown_escape(context.source_name)} ({_markdown_escape(context.source_type)})")
        lines.append(f"- RSS observation ID: `{context.rss_item_id}`")
        if context.published_at is not None:
            lines.append(f"- RSS publication timestamp: `{context.published_at.isoformat()}`")
        lines.append(f"- Fetched timestamp: `{context.fetched_at.isoformat()}`")
        if _safe_http_url(context.item_url):
            lines.append(f"- RSS item URL: <{_safe_http_url(context.item_url)}>")
        for item in context.evidence:
            lines.append(f"- Evidence field `{item.field_name}`: `{item.id}` (SHA-256 `{item.value_sha256}`)")
        return "\n".join(lines) + "\n"

    @staticmethod
    def _log_finished(run_id: UUID, status: str, *, error_code: str | None = None) -> None:
        logger.info(
            "RSS evidence workflow finished",
            extra={"ai_run_id": str(run_id), "ai_run_status": status, "error_code": error_code},
        )


class MultiSourceFinanceWorkflowService:
    """Retired Finance-only multi-source workflow retained for historical tests and records.

    New multi-source generation belongs to ``newsroom.generation`` (workflow version 2.0.0).
    Rows written here keep the historical name and version ``1.0.0`` so they remain readable,
    but every limit, report and Studio gate treats them as historical, never as current newsroom runs.
    """

    RETIRED = True
    WORKFLOW_NAME = "confirmed_cluster_multisource_article"
    WORKFLOW_VERSION = "1.0.0"

    def __init__(
        self,
        repository,
        runner: WorkflowRunner,
        settings: Settings,
        authorizer: TrustedMultiSourceEligibilityAuthorizer,
    ) -> None:
        if not isinstance(authorizer, TrustedMultiSourceEligibilityAuthorizer):
            raise TypeError("Multi-source Finance generation requires the trusted repository/policy authorizer.")
        self._repository = repository
        self._runner = runner
        self._settings = settings
        self._authorizer = authorizer

    async def run(self, anchor_rss_item_id: UUID, *, sector_slug: str) -> WorkflowResult:
        if sector_slug != "finance-banking":
            raise MultiSourceSelectionError("This multi-source generation action is restricted to Finance and Banking.")
        profile = get_sector_agent_profile("finance-banking")

        # Repository retrieval is the authority for active confirmed membership and source policy.
        context = snapshot_multi_source_rss_context(
            await self._repository.load_multi_source_context(
                anchor_rss_item_id,
                self._settings,
                sector_slug=sector_slug,
            )
        )
        if (
            context.anchor_rss_item_id != anchor_rss_item_id
            or len(context.observations) < 2
            or context.story_cluster_id is None
            or not context.membership_references
        ):
            raise MultiSourceSelectionError("A confirmed Finance cluster with at least two eligible observations is required.")
        anchor = next(
            (item for item in context.observations if item.rss_item_id == anchor_rss_item_id),
            None,
        )
        if anchor is None:
            raise MultiSourceSelectionError("The selected anchor is outside the authorized observation context.")
        independence = self._repository.assess_publisher_independence(context.observations)
        if not independence.passed:
            raise MultiSourceSelectionError(
                "Publisher independence gate failed: "
                + ", ".join(independence.reasons)
            )
        resolution = resolve_sector_agent_profile(
            {"headline": anchor.headline or "", "summary": anchor.summary or ""},
            requested_sector_slug="finance-banking",
        )
        if resolution.status != "matched":
            raise MultiSourceSelectionError("Retained anchor evidence does not support the Finance and Banking desk.")

        grant = await self._authorizer.authorize(context)
        self._validate_authorization_grant(context, grant)
        run_id = await self._repository.start_multi_source_run(
            context,
            self._settings,
            requested_sector_slug="finance-banking",
            refuse_existing=True,
        )
        logger.info(
            "Finance multi-source RSS workflow started",
            extra={"ai_run_id": str(run_id), "rss_item_id": str(anchor_rss_item_id)},
        )

        try:
            await self._repository.start_step(
                run_id,
                "provider_preflight",
                {
                    "provider": "ollama_native_chat",
                    "model": self._settings.ai_model,
                    "automatic_download": False,
                    "cloud_fallback": False,
                    "browsing": False,
                    "sector_slug": profile.sector_slug,
                },
                self._settings,
            )
            preflight = await self._runner.preflight()
            await self._repository.complete_step(run_id, "provider_preflight", preflight)
        except Exception as error:
            code, detail = str(getattr(error, "code", type(error).__name__)), _safe_error(error)
            await self._fail_started_step(run_id, "provider_preflight", code, detail)
            await self._repository.fail_multi_source_run(run_id, code, detail)
            return WorkflowResult(run_id, "failed")

        hooks = _PersistingStepHooks(self._repository, run_id, self._settings)
        flow_started = False
        try:
            await self._repository.start_step(
                run_id,
                "flow_orchestration",
                {
                    "workflow": self.WORKFLOW_NAME,
                    "workflow_version": self.WORKFLOW_VERSION,
                    "anchor_rss_item_id": str(anchor_rss_item_id),
                    "story_cluster_id": str(context.story_cluster_id),
                    "selection_manifest_sha256": context.selection_manifest_sha256(),
                    "evidence_ids": [str(item.id) for item in context.evidence],
                    "sector_slug": profile.sector_slug,
                    "profile_id": profile.profile_id,
                },
                self._settings,
            )
            flow_started = True
            result = await self._runner.run_flow(context, hooks, profile)
            if not isinstance(result, FlowOutput) or not isinstance(
                result.article, MultiSourceArticleManufacturingOutput
            ):
                raise AIProviderError("invalid_multisource_output", "The Finance provider did not return the multi-source article contract.")
            article = result.article
            if len(article.claims) + len(article.key_developments) > profile.generation.max_claims:
                raise AIProviderError(
                    "profile_generation_limit_exceeded",
                    "Finance article exceeded the specialist profile's combined claim and key-development limit.",
                )
            model_evidence_ids = {item.id for item in context.evidence}
            _validate_multisource_claim_references(article, context, model_evidence_ids)
            article_payload = article.model_dump(mode="json", exclude_none=True)
            if re.search(r"(?:https?://|www\.)\S+", json.dumps(article_payload, ensure_ascii=False), re.IGNORECASE):
                raise AIProviderError(
                    "model_authored_url_rejected",
                    "The multi-source model output contained a URL; citation URLs are server controlled.",
                )
            if _has_unsupported_corroboration_claim(article_payload):
                raise AIProviderError(
                    "unsupported_source_independence_claim",
                    "The multi-source model output asserted source independence or corroboration that the workflow cannot establish.",
                )
            article_word_count = _validate_multisource_article_quality(article, profile)
            await self._repository.complete_step(
                run_id,
                "flow_orchestration",
                {
                    "article_completed": True,
                    "claim_count": len(article.claims) + len(article.key_developments),
                    "section_count": len(article.sections),
                    "article_word_count": article_word_count,
                    "target_word_range": list(profile.generation.target_word_range),
                    "observation_count": len(context.observations),
                    "distinct_publisher_count": independence.verified_organization_count,
                    "verified_publisher_organization_count": independence.verified_organization_count,
                    "evidence_reference_validation": "passed",
                    "publisher_independence": independence.snapshot(),
                    "editorial_approval": False,
                },
            )
            markdown = self._render_multisource_markdown(
                article, context, independence
            )
            claims = [
                PersistedClaim(
                    text=claim.text,
                    attribution_kind="inference",
                    evidence_status="uncertain",
                    evidence_ids=tuple(claim.evidence_ids),
                )
                for claim in (*article.claims, *article.key_developments)
            ]
            findings = [
                PersistedFinding(
                    "multi_source_human_review_required",
                    "blocking",
                    "This Finance draft is unapproved. Review every claim against its linked retained RSS evidence; publication remains on hold.",
                ),
                PersistedFinding(
                    "publisher_independence_verified",
                    "info",
                    (
                        f"{independence.verified_organization_count} distinct publisher "
                        "organizations have explicit verification references. This ownership "
                        "check is not proof that their reports were independently produced."
                    ),
                ),
            ]
            findings.extend(
                PersistedFinding("model_reported_uncertainty", "warning", _clean_text(value))
                for value in article.uncertainties
                if value.strip()
            )
            findings.extend(
                PersistedFinding("model_reported_missing_information", "warning", _clean_text(value))
                for value in article.missing_information
                if value.strip()
            )
            await self._repository.finish_multi_source_run(
                run_id,
                title=_clean_text(article.headline),
                markdown=markdown,
                claims=claims,
                findings=findings,
            )
        except Exception as error:
            code, detail = str(getattr(error, "code", type(error).__name__)), _safe_error(error)
            for name in sorted(hooks.started_steps - hooks.finished_steps):
                try:
                    await self._repository.fail_step(run_id, name, code, detail)
                    hooks.finished_steps.add(name)
                except Exception:
                    logger.exception("Could not persist interrupted multi-source AI step", extra={"ai_run_id": str(run_id), "step_name": name})
            if flow_started:
                try:
                    await self._repository.fail_step(run_id, "flow_orchestration", code, detail)
                except Exception:
                    logger.exception("Could not persist multi-source flow failure", extra={"ai_run_id": str(run_id)})
            await self._repository.fail_multi_source_run(run_id, code, detail)
            logger.info(
                "Finance multi-source RSS workflow failed",
                extra={"ai_run_id": str(run_id), "error_code": code},
            )
            return WorkflowResult(run_id, "failed")

        logger.info(
            "Finance multi-source RSS workflow finished",
            extra={"ai_run_id": str(run_id), "ai_run_status": "needs_review"},
        )
        return WorkflowResult(run_id, "needs_review")

    @staticmethod
    def _validate_authorization_grant(
        context: MultiSourceRSSContext,
        grant: MultiSourceAuthorizationGrant,
    ) -> None:
        expected = {(item.source_id, item.rss_item_id) for item in context.observations}
        if (
            type(grant) is not MultiSourceAuthorizationGrant
            or grant.manifest_sha256 != context.selection_manifest_sha256()
            or set(grant.authorized_observation_keys) != expected
            or len(grant.authorized_observation_keys) != len(expected)
        ):
            raise MultiSourceSelectionError("Repository/policy authorization did not approve this exact Finance evidence manifest.")

    async def _fail_started_step(self, run_id: UUID, name: str, code: str, detail: str) -> None:
        try:
            await self._repository.fail_step(run_id, name, code, detail)
        except Exception:
            logger.exception("Could not persist multi-source preflight failure", extra={"ai_run_id": str(run_id)})

    @staticmethod
    def _render_multisource_markdown(
        article: MultiSourceArticleManufacturingOutput,
        context: MultiSourceRSSContext,
        independence,
    ) -> str:
        lines = [
            f"# {_markdown_escape(article.headline)}",
            "",
            "> AI generated draft · UNAPPROVED · HUMAN REVIEW REQUIRED · PUBLICATION HOLD",
            (
                f"> Publisher independence gate passed: {independence.verified_organization_count} "
                "verified publisher organizations. This is not proof that their reports were "
                "independently produced."
            ),
            "",
            _markdown_escape(article.standfirst),
            "",
            _markdown_escape(article.opening),
        ]
        for section in article.sections:
            lines.extend(["", f"## {_markdown_escape(section.heading)}", "", _markdown_escape(section.text)])
        lines.extend(["", "## Sector context", "", _markdown_escape(article.sector_impact)])
        lines.extend(["", "## Analysis and limitations", "", _markdown_escape(article.analysis)])
        if article.uncertainties:
            lines.extend(["", "## Uncertainties", ""])
            lines.extend(f"- {_markdown_escape(item)}" for item in article.uncertainties)
        if article.missing_information:
            lines.extend(["", "## Information not available in the retained RSS evidence", ""])
            lines.extend(f"- {_markdown_escape(item)}" for item in article.missing_information)
        for heading, items in (
            ("Evidence linked claims", article.claims),
            ("Evidence linked key developments", article.key_developments),
        ):
            if not items:
                continue
            lines.extend(["", f"## {heading}", ""])
            for claim in items:
                citations = " ".join(f"[{evidence_id}]" for evidence_id in claim.evidence_ids)
                lines.append(f"- {_markdown_escape(claim.text)} {citations}")
        lines.extend(["", "## Server attached evidence references", ""])
        for evidence in context.evidence:
            label = (
                f"{evidence.publisher} · RSS {evidence.rss_item_id} · {evidence.field_name} · "
                f"evidence {evidence.id} · SHA-256 {evidence.value_sha256}"
            )
            if evidence.source_published_at is not None:
                label += f" · published {evidence.source_published_at.isoformat()}"
            url = _safe_http_url(evidence.source_url)
            if url:
                label += f" · <{url}>"
            lines.append(f"- {_markdown_escape(label)}")
        return "\n".join(lines) + "\n"


def _has_unsupported_corroboration_claim(article_payload: dict[str, Any]) -> bool:
    text = json.dumps(article_payload, ensure_ascii=False)
    patterns = (
        r"\b(?:sources?|publishers?)\s+(?:are|were)\s+independent\b",
        r"\b(?:is|are|was|were|has been|have been)\s+independently\s+(?:verified|confirmed|corroborated)\b",
        r"\bindependent\s+(?:sources?|publishers?)\b.{0,80}\b(?:corroborat\w*|confirm\w*|verif\w*|agree\w*)\b",
        r"\b(?:three|3|multiple|several)\s+(?:independent\s+)?(?:sources?|publishers?)\b.{0,80}\b(?:corroborat\w*|confirm\w*|verif\w*|agree\w*)\b",
        r"\bcorroborat\w*\b.{0,100}\b(?:three|3|multiple)\b.{0,30}\b(?:sources?|publishers?)\b",
        r"\b(?:three|3)[-\s]?(?:source|publisher)s?\b.{0,100}\b(?:corroborat\w*|independent\w*)\b",
    )
    return any(re.search(pattern, text, re.IGNORECASE | re.DOTALL) for pattern in patterns)


def _validate_multisource_article_quality(
    article: MultiSourceArticleManufacturingOutput,
    profile: SectorAgentProfile,
) -> int:
    """Apply deterministic completeness, profile, structure, and length checks."""

    required_text = [
        article.headline,
        article.standfirst,
        article.opening,
        article.sector_impact,
        article.analysis,
        article.primary_sector,
        article.sector_rationale,
        article.seo_title,
        article.meta_description,
        *(section.heading for section in article.sections),
        *(section.text for section in article.sections),
        *(claim.text for claim in article.claims),
        *(claim.text for claim in article.key_developments),
    ]
    if any(not isinstance(value, str) or not _clean_text(value) for value in required_text):
        raise AIProviderError(
            "incomplete_article_output",
            "The multi-source article contains an empty required article or claim field.",
        )
    if article.primary_sector != profile.sector_slug or article.secondary_sectors:
        raise AIProviderError(
            "article_sector_mismatch",
            "The multi-source article sector does not match the selected canonical specialist.",
        )
    if not article.sections or len(article.sections) > profile.generation.max_sections:
        raise AIProviderError(
            "article_section_limit_exceeded",
            "The multi-source article has no sections or exceeds the specialist section limit.",
        )
    claim_texts = [
        re.sub(r"\s+", " ", claim.text).strip().casefold()
        for claim in (*article.claims, *article.key_developments)
    ]
    if len(claim_texts) != len(set(claim_texts)):
        raise AIProviderError(
            "duplicate_article_claim",
            "The multi-source article repeats an identical evidence-linked claim.",
        )

    body = " ".join(
        [
            article.standfirst,
            article.opening,
            *(section.heading for section in article.sections),
            *(section.text for section in article.sections),
            article.sector_impact,
            article.analysis,
        ]
    )
    word_count = len(re.findall(r"\b[\w’'-]+\b", body))
    low, high = profile.generation.target_word_range
    if not low <= word_count <= high:
        raise AIProviderError(
            "article_word_count_out_of_range",
            f"The multi-source article body has {word_count} words; the {profile.sector_name} target is {low}-{high} words. No draft was saved.",
        )
    return word_count


def _clean_text(value: str) -> str:
    return re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", value).strip()[:2_000]


def _has_timezone_aware_published_at(context: RSSBriefContext) -> bool:
    value = context.published_at
    return value is not None and value.tzinfo is not None and value.utcoffset() is not None


def _markdown_escape(value: str) -> str:
    value = _clean_text(value).replace("\r", " ").replace("\n", " ")
    return re.sub(r"([\\`*_{}\[\]<>()#+.!|])", r"\\\1", value)


def _safe_http_url(value: str | None) -> str | None:
    if not value or any(character.isspace() for character in value):
        return None
    try:
        parsed = urlsplit(value)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password:
            return None
        _ = parsed.port
    except ValueError:
        return None
    return quote(value, safe=":/?#[]@!$&'*+,;=%-._~")
