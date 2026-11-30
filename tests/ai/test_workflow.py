from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from typing import Any
from uuid import UUID, uuid4

import pytest

from india_global_news_api.ai.contracts import (
    ArticleClaim,
    ArticleManufacturingOutput,
    ArticleSection,
    DraftWriting,
    EvidenceAnalysis,
    EvidenceEditorialCheck,
    FlowOutput,
    ProposedClaim,
    RSSBriefContext,
)
from india_global_news_api.ai.persistence import PersistedClaim, PersistedFinding
from india_global_news_api.ai.sector_agents import SectorAgentProfile
from india_global_news_api.ai.workflow import AIWorkflowService
from india_global_news_api.core.config import Settings


def _context(
    *,
    headline: str | None = "Technology company announces a software development",
    summary: str | None = (
        "The technology company said its software platform will add a new security feature. "
        "This test fixture describes a software development."
    ),
    permission_status: str = "approved",
    environment_scope: str = "local",
    enabled: bool = True,
    source_type: str = "official_press_release_feed",
    age_policy_status: str = "within_maximum_age",
    processing_eligible: bool = True,
    duplicate_of_id: UUID | None = None,
    sector: str | None = "sports",
    publication_timestamp: datetime | None = datetime(
        2026, 10, 28, 9, 30, tzinfo=timezone.utc
    ),
) -> RSSBriefContext:
    return RSSBriefContext.build(
        rss_item_id=UUID("11111111-1111-4111-8111-111111111111"),
        source_id=UUID("22222222-2222-4222-8222-222222222222"),
        source_name="Local official test source",
        source_type=source_type,
        permission_status=permission_status,
        environment_scope=environment_scope,
        enabled=enabled,
        source_tags=("official", "economy"),
        language="en",
        country="IN",
        sector=sector,
        category="Sports",
        headline=headline,
        summary=summary,
        item_url="https://news.example.test/item/1",
        guid="stored-guid-1",
        duplicate_of_id=duplicate_of_id,
        age_policy_status=age_policy_status,
        processing_eligible=processing_eligible,
        published_at=publication_timestamp,
        fetched_at=datetime(2026, 10, 28, 10, 0, tzinfo=timezone.utc),
    )


class MemoryRepository:
    """Test-only repository double; it is not a persisted or live model execution."""

    def __init__(self, context: RSSBriefContext) -> None:
        self.context = context
        self.run_id = UUID("33333333-3333-4333-8333-333333333333")
        self.calls: list[tuple[str, str]] = []
        self.steps: dict[str, dict[str, Any]] = {}
        self.finished: dict[str, Any] | None = None

    async def load_context(self, rss_item_id: UUID) -> RSSBriefContext:
        assert rss_item_id == self.context.rss_item_id
        self.calls.append(("load_context", ""))
        return self.context

    async def find_completed_article_run(self, rss_item_id: UUID) -> UUID | None:
        assert rss_item_id == self.context.rss_item_id
        if self.finished and self.finished.get("markdown"):
            return self.run_id
        return None

    async def start_run(self, context, settings) -> UUID:
        self.calls.append(("start_run", "started"))
        return self.run_id

    async def start_step(self, run_id, name, input_reference, settings) -> None:
        assert run_id == self.run_id
        self.calls.append(("start_step", name))
        self.steps[name] = {"status": "started", "input": input_reference}

    async def complete_step(self, run_id, name, result) -> None:
        self.calls.append(("complete_step", name))
        self.steps[name].update(status="succeeded", result=result)

    async def skip_step(self, run_id, name, reason, settings) -> None:
        self.calls.append(("skip_step", name))
        assert name not in self.steps
        self.steps[name] = {"status": "skipped", "reason": reason}

    async def fail_step(self, run_id, name, code, detail) -> None:
        self.calls.append(("fail_step", name))
        if name not in self.steps:
            raise RuntimeError(f"cannot fail unstarted step {name}")
        self.steps[name].update(status="failed", error_code=code, error_detail=detail)

    async def finish_run(self, run_id, **values) -> None:
        self.calls.append(("finish_run", values["status"]))
        self.finished = values


class MockFlowRunner:
    """Injectable workflow stub used only to test persistence and state transitions."""

    def __init__(self, output: FlowOutput | None = None, *, preflight_error=None, flow_error=None) -> None:
        self.output = output
        self.preflight_error = preflight_error
        self.flow_error = flow_error
        self.calls: list[str] = []
        self.profiles: list[SectorAgentProfile] = []

    async def preflight(self) -> dict[str, Any]:
        self.calls.append("preflight")
        if self.preflight_error:
            raise self.preflight_error
        return {"provider": "ollama", "model": "qwen3:4b-instruct", "installed": True}

    async def run_flow(self, context, hooks, profile) -> FlowOutput:
        self.calls.append("flow")
        self.profiles.append(profile)
        analysis = self.output.analysis if self.output else EvidenceAnalysis(
            useful_for_brief=False, rationale="The stored RSS item does not contain enough useful information."
        )
        await hooks.started(
            "evidence_analysis",
            {"rss_item_id": str(context.rss_item_id), "evidence_ids": [str(x.id) for x in context.evidence]},
        )
        await hooks.succeeded("evidence_analysis", analysis.model_dump(mode="json"))
        if self.flow_error:
            await hooks.started("draft_writing", {"evidence_fields": ["summary"]})
            raise self.flow_error
        if not analysis.useful_for_brief:
            await hooks.skipped("draft_writing", "insufficient_evidence")
            await hooks.skipped("evidence_editorial_check", "insufficient_evidence")
            return FlowOutput(analysis=analysis, writing=None, editorial_check=None)

        writing = self.output.writing
        check = self.output.editorial_check
        assert writing and check
        await hooks.started("draft_writing", {"evidence_fields": ["summary"]})
        await hooks.succeeded("draft_writing", writing.model_dump(mode="json"))
        await hooks.started("evidence_editorial_check", {"claim_count": len(writing.claims)})
        await hooks.succeeded("evidence_editorial_check", check.model_dump(mode="json"))
        return self.output


def _useful_output(context: RSSBriefContext, *, claim_field: str = "summary") -> FlowOutput:
    attribution_kind = (
        "official_statement"
        if context.source_type == "official_press_release_feed"
        else "newsroom_reporting"
    )
    analysis_claim = ProposedClaim(
        text="The Reserve Bank said it would hold the benchmark rate steady.",
        evidence_fields=[claim_field],
        attribution_kind=attribution_kind,
    )
    writing_claim = ProposedClaim(
        text="The Reserve Bank of India said it would leave the benchmark rate unchanged.",
        evidence_fields=[claim_field],
        attribution_kind=attribution_kind,
    )
    return FlowOutput(
        analysis=EvidenceAnalysis(
            useful_for_brief=True,
            rationale="The stored summary contains a specific, attributed policy statement.",
            claims=[analysis_claim],
            limitations=[],
        ),
        writing=DraftWriting(claims=[writing_claim]),
        editorial_check=EvidenceEditorialCheck(
            checks=[
                {
                    "claim_index": 0,
                    "status": "supported",
                    "rationale": "The summary directly states that the benchmark rate would remain unchanged.",
                }
            ],
            overall_rationale="The only draft claim is attributed and linked to the supplied summary.",
        ),
    )


@pytest.mark.asyncio
async def test_mocked_flow_persists_source_lineage_steps_and_review_only_draft() -> None:
    context = _context()
    repository = MemoryRepository(context)
    runner = MockFlowRunner(_useful_output(context))
    result = await AIWorkflowService(repository, runner, Settings(_env_file=None)).run(
        context.rss_item_id
    )

    assert result.run_id == repository.run_id
    assert result.status == "ready_for_review"
    assert repository.calls.index(("start_run", "started")) < repository.calls.index(
        ("start_step", "provider_preflight")
    )
    assert repository.steps["evidence_analysis"]["status"] == "succeeded"
    assert repository.steps["draft_writing"]["status"] == "succeeded"
    assert repository.steps["evidence_editorial_check"]["status"] == "succeeded"
    assert repository.steps["flow_orchestration"]["status"] == "succeeded"
    assert repository.finished is not None
    assert repository.finished["status"] == "ready_for_review"
    assert repository.finished["draft_status"] == "ready_for_review"
    assert repository.finished["claims"][0].evidence_ids == (context.evidence[1].id,)
    markdown = repository.finished["markdown"]
    assert "stored RSS headline and summary only" in markdown
    assert "Official source statement" in markdown
    assert "awaiting human review" in markdown
    assert "RSS evidence" in markdown
    assert result.status not in {"approved", "published"}
    assert not hasattr(AIWorkflowService, "publish")
    # MockFlowRunner is a unit-test double. It does not call CrewAI, Ollama, or PostgreSQL.


@pytest.mark.asyncio
async def test_repeat_request_reuses_reviewable_draft_without_another_model_run() -> None:
    context = _context()
    repository = MemoryRepository(context)
    first_runner = MockFlowRunner(_useful_output(context))
    first = await AIWorkflowService(repository, first_runner, Settings(_env_file=None)).run(
        context.rss_item_id
    )
    second_runner = MockFlowRunner(_useful_output(context))
    second = await AIWorkflowService(repository, second_runner, Settings(_env_file=None)).run(
        context.rss_item_id
    )

    assert first.status == "ready_for_review"
    assert second.status == "already_generated"
    assert second.run_id == first.run_id
    assert second_runner.calls == []
    assert sum(call == ("start_run", "started") for call in repository.calls) == 1


@pytest.mark.asyncio
async def test_insufficient_stored_evidence_skips_provider_and_all_model_steps() -> None:
    context = _context(headline="Short", summary=None)
    repository = MemoryRepository(context)
    runner = MockFlowRunner()
    result = await AIWorkflowService(repository, runner, Settings(_env_file=None)).run(
        context.rss_item_id
    )

    assert result.status == "insufficient_evidence"
    assert runner.calls == []
    assert repository.finished["status"] == "insufficient_evidence"
    assert repository.finished["markdown"] is None
    assert repository.steps["rss_evidence_collection"]["status"] == "skipped"
    assert repository.steps["article_manufacturing"]["status"] == "skipped"


@pytest.mark.asyncio
async def test_source_permission_gate_blocks_model_without_changing_source_metadata() -> None:
    context = _context(permission_status="pending_license_review", enabled=False)
    repository = MemoryRepository(context)
    runner = MockFlowRunner()
    result = await AIWorkflowService(repository, runner, Settings(_env_file=None)).run(
        context.rss_item_id
    )

    assert result.status == "blocked"
    assert runner.calls == []
    assert repository.finished["draft_status"] == "withheld"
    assert repository.finished["claims"] == []
    assert context.permission_status == "pending_license_review"
    assert context.enabled is False


@pytest.mark.asyncio
async def test_age_unknown_development_observation_is_blocked_before_provider_call() -> None:
    context = _context(
        permission_status="development_testing_only",
        age_policy_status="unknown",
        processing_eligible=False,
        publication_timestamp=None,
    )
    repository = MemoryRepository(context)
    runner = MockFlowRunner(_useful_output(context))
    result = await AIWorkflowService(repository, runner, Settings(_env_file=None)).run(context.rss_item_id)

    assert result.status == "blocked"
    assert runner.calls == []
    finding_codes = {item.code for item in repository.finished["findings"]}
    assert finding_codes == {"source_policy_blocked"}
    assert repository.finished["markdown"] is None
    assert repository.finished["draft_status"] == "withheld"


@pytest.mark.asyncio
async def test_compact_article_is_persisted_with_resolved_rss_citation_and_publication_hold() -> None:
    context = _context(
        permission_status="development_testing_only",
        age_policy_status="within_maximum_age",
        processing_eligible=True,
    )
    article = ArticleManufacturingOutput(
        headline="Technology company announces a software security feature",
        headline_evidence_fields=["headline"],
        standfirst="The official source says the software platform will add a security feature.",
        standfirst_evidence_fields=["summary"],
        opening="The technology company said its software platform will add a new security feature.",
        opening_evidence_fields=["summary"],
        sections=[ArticleSection(
            heading="What the stored summary says",
            text="The source summary describes a new software security feature.",
            evidence_fields=["summary"],
        )],
        key_developments=[],
        sector_impact="The announcement concerns a software platform and its security feature.",
        sector_impact_evidence_fields=["summary"],
        analysis="This preliminary interpretation is limited to one official RSS observation.",
        analysis_evidence_fields=["summary"],
        primary_sector="technology",
        secondary_sectors=[],
        sector_confidence=0.84,
        sector_rationale="The stored headline and summary describe a software security feature.",
        sector_rationale_evidence_fields=["summary"],
        country_tags=["IN"],
        industry_tags=[],
        claims=[ArticleClaim(
            text="The software platform will add a security feature.",
            evidence_fields=["summary"],
            attribution_kind="official_statement",
            confidence=0.92,
        )],
        missing_information=["The stored RSS observation has no publication timestamp."],
        uncertainties=["The observation does not establish independent corroboration."],
        risk_level="low",
        seo_title="Technology company announces software security feature",
        meta_description="An official technology source says its software platform will add a security feature.",
        seo_evidence_fields=["summary"],
    )
    base = _useful_output(context)
    output = FlowOutput(base.analysis, base.writing, base.editorial_check, article=article)
    repository = MemoryRepository(context)
    result = await AIWorkflowService(
        repository,
        MockFlowRunner(output),
        Settings(_env_file=None),
    ).run(context.rss_item_id)

    assert result.status == "needs_review"
    assert repository.steps["taxonomy_classification"]["result"]["sector_slug"] == "technology"
    assert "technology-specialist" in repository.finished["markdown"]
    assert repository.steps["flow_orchestration"]["input"]["sector_slug"] == "technology"
    assert repository.finished["draft_status"] == "needs_review"
    assert repository.finished["title"] == article.headline
    assert "DEVELOPMENT PREVIEW — UNAPPROVED — PUBLICATION HOLD" in repository.finished["markdown"]
    assert "Publication readiness: HOLD" in repository.finished["markdown"]
    assert "Public visibility: false" in repository.finished["markdown"]
    assert "Original RSS item: <https://news.example.test/item/1>" in repository.finished["markdown"]
    assert repository.finished["claims"][0].evidence_ids == (context.evidence[1].id,)
    assert repository.finished["claims"][0].evidence_status == "uncertain"
    finding_codes = {item.code for item in repository.finished["findings"]}
    assert {"internal_development_only", "publication_hold"} <= finding_codes
    assert {"source_attribution", "deterministic_qa", "editorial_preparation"} <= set(repository.steps)
    assert repository.steps["publishing_preparation"]["status"] == "skipped"


@pytest.mark.asyncio
async def test_duplicate_observation_is_blocked_before_provider_use() -> None:
    context = _context(duplicate_of_id=UUID("44444444-4444-4444-8444-444444444444"))
    repository = MemoryRepository(context)
    runner = MockFlowRunner()
    result = await AIWorkflowService(repository, runner, Settings(_env_file=None)).run(
        context.rss_item_id
    )

    assert result.status == "blocked"
    assert runner.calls == []


@pytest.mark.asyncio
async def test_provider_failure_is_persisted_before_any_agent_step() -> None:
    context = _context()
    repository = MemoryRepository(context)
    runner = MockFlowRunner(preflight_error=RuntimeError("local Ollama is unavailable"))
    result = await AIWorkflowService(repository, runner, Settings(_env_file=None)).run(
        context.rss_item_id
    )

    assert result.status == "failed"
    assert repository.steps["provider_preflight"]["status"] == "failed"
    assert repository.steps["rss_evidence_collection"]["status"] == "skipped"
    assert repository.finished["draft_status"] == "withheld"
    assert repository.finished["markdown"] is None
    assert "run_state=failed" in repository.finished["error_detail"]
    assert "duration_ms=" in repository.finished["error_detail"]
    assert "model=qwen3:4b-instruct" in repository.finished["error_detail"]
    assert "draft_produced=false" in repository.finished["error_detail"]
    assert runner.calls == ["preflight"]


@pytest.mark.asyncio
async def test_model_timeout_persists_failed_steps_and_never_returns_success() -> None:
    context = _context()
    repository = MemoryRepository(context)
    runner = MockFlowRunner(_useful_output(context), flow_error=asyncio.TimeoutError("bounded timeout"))
    result = await AIWorkflowService(repository, runner, Settings(_env_file=None)).run(
        context.rss_item_id
    )

    assert result.status == "failed"
    assert repository.steps["evidence_analysis"]["status"] == "succeeded"
    assert repository.steps["draft_writing"]["status"] == "failed"
    assert repository.steps["publishing_preparation"]["status"] == "skipped"
    assert repository.steps["flow_orchestration"]["status"] == "failed"
    assert repository.finished["draft_status"] == "withheld"
    assert repository.finished["status"] == "failed"
    assert repository.finished["markdown"] is None


@pytest.mark.asyncio
async def test_bad_claim_evidence_reference_is_not_rendered_as_supported() -> None:
    context = _context(
        headline="Technology company announces a detailed software security update after an extended review",
        summary=None,
    )
    output = _useful_output(context, claim_field="summary")
    repository = MemoryRepository(context)
    result = await AIWorkflowService(repository, MockFlowRunner(output), Settings(_env_file=None)).run(
        context.rss_item_id
    )
    assert result.status == "insufficient_evidence"
    assert repository.finished["claims"][0].evidence_status == "unsupported"
    assert repository.finished["claims"][0].evidence_ids == ()
    assert any(item.code == "invalid_evidence_reference" for item in repository.finished["findings"])


@pytest.mark.asyncio
async def test_writer_reference_drift_becomes_review_finding_and_is_not_included() -> None:
    context = _context()
    output = _useful_output(context)
    writing = DraftWriting(
        claims=[
            ProposedClaim(
                text="An additional claim not proposed by analysis.",
                evidence_fields=["headline"],
                attribution_kind="official_statement",
            )
        ]
    )
    output = FlowOutput(output.analysis, writing, output.editorial_check)
    repository = MemoryRepository(context)
    result = await AIWorkflowService(repository, MockFlowRunner(output), Settings(_env_file=None)).run(
        context.rss_item_id
    )

    assert result.status == "insufficient_evidence"
    assert repository.finished["claims"][0].evidence_status == "unsupported"
    assert repository.finished["markdown"] is None
    assert any(item.code == "writer_evidence_drift" for item in repository.finished["findings"])


@pytest.mark.asyncio
async def test_source_and_evidence_ids_flow_into_persisted_step_references() -> None:
    context = _context(source_type="newsroom_rss")
    repository = MemoryRepository(context)
    await AIWorkflowService(repository, MockFlowRunner(_useful_output(context)), Settings(_env_file=None)).run(
        context.rss_item_id
    )

    assert repository.steps["flow_orchestration"]["input"]["rss_item_id"] == str(context.rss_item_id)
    assert repository.steps["flow_orchestration"]["input"]["evidence_ids"] == [
        str(item.id) for item in context.evidence
    ]
    assert "Newsroom RSS reporting" in repository.finished["markdown"]
    assert repository.finished["claims"][0].attribution_kind == "newsroom_reporting"


@pytest.mark.asyncio
async def test_model_analysis_can_stop_with_insufficient_evidence_without_writing() -> None:
    context = _context()
    output = FlowOutput(
        analysis=EvidenceAnalysis(
            useful_for_brief=False,
            rationale="The available RSS text is only a brief notice and cannot support a useful brief.",
            limitations=["No supporting detail is present in the stored summary."],
        ),
        writing=None,
        editorial_check=None,
    )
    repository = MemoryRepository(context)
    runner = MockFlowRunner(output)
    result = await AIWorkflowService(repository, runner, Settings(_env_file=None)).run(
        context.rss_item_id
    )

    assert result.status == "insufficient_evidence"
    assert repository.steps["evidence_analysis"]["status"] == "succeeded"
    assert repository.steps["draft_writing"]["status"] == "skipped"
    assert repository.steps["evidence_editorial_check"]["status"] == "skipped"
    assert repository.finished["markdown"] is None


@pytest.mark.asyncio
async def test_editorial_check_shape_failure_withholds_draft() -> None:
    context = _context()
    output = _useful_output(context)
    output = FlowOutput(
        output.analysis,
        output.writing,
        EvidenceEditorialCheck(checks=[], overall_rationale="The checker returned no per-claim result."),
    )
    repository = MemoryRepository(context)
    result = await AIWorkflowService(repository, MockFlowRunner(output), Settings(_env_file=None)).run(
        context.rss_item_id
    )

    assert result.status == "failed"
    assert repository.finished["draft_status"] == "withheld"
    assert repository.finished["markdown"] is None
    assert repository.finished["error_code"] == "workflow_output_validation_failed"


@pytest.mark.asyncio
async def test_uncertain_claim_is_excluded_and_defaults_to_review() -> None:
    context = _context()
    output = _useful_output(context)
    uncertain_check = EvidenceEditorialCheck(
        checks=[
            {
                "claim_index": 0,
                "status": "uncertain",
                "rationale": "The short RSS text does not resolve the claim clearly.",
            }
        ],
        overall_rationale="The claim needs human review.",
    )
    repository = MemoryRepository(context)
    result = await AIWorkflowService(
        repository,
        MockFlowRunner(FlowOutput(output.analysis, output.writing, uncertain_check)),
        Settings(_env_file=None),
    ).run(context.rss_item_id)

    assert result.status == "insufficient_evidence"
    assert repository.finished["claims"][0].evidence_status == "uncertain"
    assert repository.finished["markdown"] is None
    assert any(item.code == "claim_uncertain" for item in repository.finished["findings"])


@pytest.mark.asyncio
async def test_summary_only_draft_does_not_invent_a_headline() -> None:
    context = _context(headline=None)
    repository = MemoryRepository(context)
    runner = MockFlowRunner(_useful_output(context))
    result = await AIWorkflowService(
        repository,
        runner,
        Settings(_env_file=None),
    ).run(context.rss_item_id)

    assert result.status == "sector_profile_unresolved"
    assert runner.calls == []
    assert repository.finished["title"] is None
    assert repository.finished["markdown"] is None


@pytest.mark.asyncio
async def test_source_sector_mapping_cannot_select_a_specialist_without_story_evidence() -> None:
    context = _context(
        headline="The public agency released its annual report",
        summary="The agency published a report about recent administrative activities and plans.",
        sector="technology",
    )
    repository = MemoryRepository(context)
    runner = MockFlowRunner()

    result = await AIWorkflowService(repository, runner, Settings(_env_file=None)).run(
        context.rss_item_id
    )

    assert result.status == "sector_profile_unresolved"
    assert runner.calls == []
    assert repository.steps["taxonomy_classification"]["result"]["status"] == "no_match"


@pytest.mark.asyncio
async def test_explicit_sector_context_must_match_story_evidence_before_provider_use() -> None:
    context = _context()
    repository = MemoryRepository(context)
    runner = MockFlowRunner()

    result = await AIWorkflowService(
        repository,
        runner,
        Settings(_env_file=None),
    ).run(context.rss_item_id, requested_sector_slug="sports")

    assert result.status == "sector_profile_unresolved"
    assert runner.calls == []
    assert repository.steps["taxonomy_classification"]["result"]["status"] == "evidence_mismatch"
    assert repository.finished["status"] == "insufficient_evidence"
    assert repository.finished["draft_status"] == "withheld"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("model_sector", "secondary_sectors", "finding_code"),
    [
        ("sports", [], "sector_agent_output_mismatch"),
        ("technology", ["sports"], "sector_agent_isolation_violation"),
    ],
)
async def test_model_cannot_move_a_draft_out_of_its_evidence_resolved_sector(
    model_sector: str,
    secondary_sectors: list[str],
    finding_code: str,
) -> None:
    context = _context()
    base = _useful_output(context)
    article = ArticleManufacturingOutput(
        headline="Technology company announces a software security feature",
        headline_evidence_fields=["headline"],
        standfirst="The official source says the software platform will add a security feature.",
        standfirst_evidence_fields=["summary"],
        opening="The technology company said its software platform will add a new security feature.",
        opening_evidence_fields=["summary"],
        sections=[
            ArticleSection(
                heading="The reported change",
                text="The source summary describes a new software security feature.",
                evidence_fields=["summary"],
            )
        ],
        sector_impact="The announcement concerns a software platform and its security feature.",
        sector_impact_evidence_fields=["summary"],
        analysis="This interpretation is limited to one retained RSS observation.",
        analysis_evidence_fields=["summary"],
        primary_sector=model_sector,
        secondary_sectors=secondary_sectors,
        sector_confidence=0.9,
        sector_rationale="The retained story contains evidence of a software security feature.",
        sector_rationale_evidence_fields=["summary"],
        claims=[
            ArticleClaim(
                text="The software platform will add a security feature.",
                evidence_fields=["summary"],
                attribution_kind="official_statement",
                confidence=0.9,
            )
        ],
        risk_level="low",
        seo_title="Technology company announces software security feature",
        meta_description="An official technology source says the software platform will add a security feature.",
        seo_evidence_fields=["summary"],
    )
    repository = MemoryRepository(context)
    result = await AIWorkflowService(
        repository,
        MockFlowRunner(FlowOutput(base.analysis, base.writing, base.editorial_check, article)),
        Settings(_env_file=None),
    ).run(context.rss_item_id)

    assert result.status == "failed"
    assert repository.finished["draft_status"] == "withheld"
    assert repository.finished["markdown"] is None
    assert any(
        item.code == finding_code
        and item.severity == "blocking"
        for item in repository.finished["findings"]
    )


@pytest.mark.asyncio
async def test_official_source_cannot_be_relabelled_as_newsroom_reporting() -> None:
    context = _context()
    output = _useful_output(context)
    wrong_attribution = ProposedClaim(
        text=output.writing.claims[0].text,
        evidence_fields=output.writing.claims[0].evidence_fields,
        attribution_kind="newsroom_reporting",
    )
    altered = FlowOutput(
        EvidenceAnalysis(
            useful_for_brief=True,
            rationale=output.analysis.rationale,
            claims=[wrong_attribution],
        ),
        DraftWriting(claims=[wrong_attribution]),
        output.editorial_check,
    )
    repository = MemoryRepository(context)
    result = await AIWorkflowService(repository, MockFlowRunner(altered), Settings(_env_file=None)).run(
        context.rss_item_id
    )

    assert result.status == "insufficient_evidence"
    assert repository.finished["markdown"] is None
    assert any(item.code == "source_attribution_mismatch" for item in repository.finished["findings"])
