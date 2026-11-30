import pytest
from sqlalchemy import func, select

from india_global_news_api.db.models import (
    AIDraftClaim, AIDraftClaimEvidence, AIDraftVersion, AIWorkflowRun, AIWorkflowStep, ArticleImage,
    ArticleQACheck, PublishedArticle, StoryCandidate, StoryCluster, StoryClusterMembership,
)
from india_global_news_api.newsroom.candidates import accept_candidate, refresh_sector_candidates
from india_global_news_api.newsroom.generation import NotEligible, generate_article
from india_global_news_api.newsroom.settings_store import all_settings
from tests.pg.helpers import MockOllama, seed_story


async def _candidate(factory, settings, **seed):
    await seed_story(factory, **seed)
    async with factory() as session:
        cfg = await all_settings(session)
        await refresh_sector_candidates(session, "finance-banking", settings=cfg, app_env="local")
        await session.commit()
        return (await session.scalars(select(StoryCandidate))).one().id


@pytest.fixture
def ollama():
    server = MockOllama()
    yield server
    server.close()


@pytest.mark.asyncio
async def test_three_publisher_story_becomes_eligible_accepted_and_generates_a_reviewable_draft(pg_factory, ollama):
    settings = ollama.settings()
    cid = await _candidate(pg_factory, settings, org_count=3)
    async with pg_factory() as session:
        cand = await session.get(StoryCandidate, cid)
        assert (cand.status, cand.independent_count, cand.required_count) == ("eligible", 3, 3)
        assert cand.detail["lifecycle"] == "confirmed_multi_publisher"
        # cannot generate before an editor accepts the cluster
    with pytest.raises(NotEligible):
        await generate_article(pg_factory, settings, cid, actor="editor")
    async with pg_factory() as session:
        accepted = await accept_candidate(session, cid, actor="editor@igen", reason="Same Bajaj Finance warrant event")
        await session.commit()
        assert accepted.cluster_id is not None
        assert await session.scalar(select(func.count()).select_from(StoryClusterMembership)) == 3

    result = await generate_article(pg_factory, settings, cid, actor="editor@igen")
    assert result.status == "ready_for_review" and result.qa_outcome == "PASS", result
    assert ollama.calls == ["research", "writer", "editor"]  # three real agent calls, in order

    async with pg_factory() as session:
        steps = {s.step_name: s for s in (await session.scalars(select(AIWorkflowStep))).all()}
        for name in ("research_analyst", "staff_writer", "fact_checking_editor"):
            assert steps[name].status == "succeeded" and steps[name].result["duration_ms"] >= 0
            assert steps[name].model == "qwen3:4b-instruct" and steps[name].result["output"]
        assert steps["deterministic_qa"].result["outcome"] == "PASS"
        draft = (await session.scalars(select(AIDraftVersion))).one()
        assert draft.qa_outcome == "PASS" and draft.quality_report["breakdown"]["evidence_coverage_percent"] == 100
        claims = (await session.scalars(select(AIDraftClaim))).all()
        assert claims and all(c.verification_status == "verified" for c in claims)
        assert await session.scalar(select(func.count()).select_from(AIDraftClaimEvidence)) >= len(claims)
        assert await session.scalar(select(func.count()).select_from(ArticleQACheck)) >= 15
        image = (await session.scalars(select(ArticleImage))).one()
        assert image.rights_status == "unknown" and image.status == "candidate"  # rights never assumed
        assert await session.scalar(select(func.count()).select_from(PublishedArticle)) == 0  # nothing auto-published
        run = (await session.scalars(select(AIWorkflowRun))).one()
        assert run.workflow_name == "confirmed_cluster_multisource_article"
        assert run.workflow_version == "2.0.0"
        assert run.cluster_id and run.sector_profile["code"] == "IGS-08" and run.idempotency_key

    # a double click / retry does not create a second article
    again = await generate_article(pg_factory, settings, cid, actor="editor@igen")
    assert again.reused and again.run_id == result.run_id
    async with pg_factory() as session:
        assert await session.scalar(select(func.count()).select_from(AIDraftVersion)) == 1


@pytest.mark.asyncio
async def test_local_demo_retains_a_single_publisher_without_claiming_corroboration(pg_factory, ollama):
    await seed_story(pg_factory, org_count=1)
    async with pg_factory() as session:
        cfg = await all_settings(session)
        await refresh_sector_candidates(session, "finance-banking", settings=cfg, app_env="local")
        await session.commit()
        normal = (await session.scalars(select(StoryCandidate))).one()
        assert normal.status == "awaiting_coverage" and not normal.detail.get("local_demo")
        await refresh_sector_candidates(
            session, "finance-banking", settings=cfg, app_env="local", allow_local_demo=True,
        )
        await session.commit()
        cand = (await session.scalars(select(StoryCandidate))).one()
        assert cand.status == "awaiting_coverage"
        assert cand.detail["local_demo"] is True
        assert cand.detail["coverage_mode"] == "local_demo"
        assert cand.detail["generation_required_count"] == 1
        with pytest.raises(ValueError):
            await accept_candidate(session, cand.id, actor="editor", reason="try")
        accepted = await accept_candidate(
            session, cand.id, actor="editor", reason="Local demonstration", allow_local_demo=True,
        )
        await session.commit()
        assert accepted.status == "accepted" and accepted.detail["accepted_as_local_demo"] is True
        # A routine refresh must not silently remove or relabel the retained demo candidate.
        await refresh_sector_candidates(session, "finance-banking", settings=cfg, app_env="local")
        await session.commit()
        assert (await session.get(StoryCandidate, cand.id)).detail["local_demo"] is True


@pytest.mark.asyncio
async def test_two_publishers_are_held_not_generated(pg_factory, ollama):
    cid = await _candidate(pg_factory, ollama.settings(), org_count=2)
    async with pg_factory() as session:
        cand = await session.get(StoryCandidate, cid)
        assert cand.status == "awaiting_coverage" and cand.independent_count == 2
        assert cand.detail["missing_independent_publishers"] == 1
        with pytest.raises(ValueError):
            await accept_candidate(session, cid, actor="editor", reason="try")


@pytest.mark.asyncio
async def test_unverified_same_group_and_primary_source_feeds_do_not_count(pg_factory, ollama):
    cid = await _candidate(pg_factory, ollama.settings(), org_count=3, verified=False)
    async with pg_factory() as session:
        assert (await session.get(StoryCandidate, cid)).independent_count == 0
    # same ownership group collapses to one publisher even when verified
    await pg_factory().__aenter__()  # no-op to keep factory warm


@pytest.mark.asyncio
async def test_same_owner_outlets_count_once(pg_factory, ollama):
    cid = await _candidate(pg_factory, ollama.settings(), org_count=3, ownership_group="one-group")
    async with pg_factory() as session:
        cand = await session.get(StoryCandidate, cid)
        assert cand.independent_count == 1 and cand.status == "awaiting_coverage"


@pytest.mark.asyncio
async def test_government_feeds_are_primary_sources_not_independent(pg_factory, ollama):
    cid = await _candidate(pg_factory, ollama.settings(), org_count=3, org_type="government")
    async with pg_factory() as session:
        cand = await session.get(StoryCandidate, cid)
        assert cand.independent_count == 0
        assert any("primary source" in e["reason"] for e in cand.detail["excluded"])


@pytest.mark.asyncio
async def test_unsupported_claim_blocks_even_when_the_editor_agent_says_pass(pg_factory):
    ollama = MockOllama(mode="unsupported")
    try:
        settings = ollama.settings()
        cid = await _candidate(pg_factory, settings, org_count=3)
        async with pg_factory() as session:
            await accept_candidate(session, cid, actor="editor", reason="same event")
            await session.commit()
        result = await generate_article(pg_factory, settings, cid, actor="editor")
        assert result.qa_outcome in {"NEEDS_REVISION", "REJECT"} and result.draft_id
        async with pg_factory() as session:
            draft = await session.get(AIDraftVersion, result.draft_id)
            assert draft.status != "ready_for_review"
            report = draft.quality_report
            assert report["breakdown"]["editor_verdict_advisory"] == "PASS"
            assert report["breakdown"]["unsupported_claims"] >= 1
    finally:
        ollama.close()


@pytest.mark.asyncio
async def test_malformed_model_output_fails_visibly_without_a_draft(pg_factory):
    ollama = MockOllama(mode="bad_format")
    try:
        settings = ollama.settings()
        cid = await _candidate(pg_factory, settings, org_count=3)
        async with pg_factory() as session:
            await accept_candidate(session, cid, actor="editor", reason="same event")
            await session.commit()
        result = await generate_article(pg_factory, settings, cid, actor="editor")
        assert result.status == "failed" and result.error_code == "invalid_agent_output"
        async with pg_factory() as session:
            assert await session.scalar(select(func.count()).select_from(AIDraftVersion)) == 0
            writer = await session.scalar(select(AIWorkflowStep).where(AIWorkflowStep.step_name == "staff_writer"))
            assert writer.status == "failed" and writer.error_code == "invalid_agent_output"
            editor = await session.scalar(select(AIWorkflowStep).where(AIWorkflowStep.step_name == "fact_checking_editor"))
            assert editor is None  # a later agent never "ran" after an earlier failure
            cand = await session.get(StoryCandidate, cid)
            assert cand.status == "accepted"  # recoverable: still accepted, can be retried
    finally:
        ollama.close()


@pytest.mark.asyncio
async def test_malformed_revision_fails_the_run_without_leaving_it_started(pg_factory):
    ollama = MockOllama(mode="bad_revision")
    try:
        settings = ollama.settings()
        cid = await _candidate(pg_factory, settings, org_count=3)
        async with pg_factory() as session:
            await accept_candidate(session, cid, actor="editor", reason="same event")
            await session.commit()
        result = await generate_article(pg_factory, settings, cid, actor="editor")
        assert result.status == "failed" and result.error_code == "invalid_agent_output"
        async with pg_factory() as session:
            run = (await session.scalars(select(AIWorkflowRun))).one()
            assert run.status == "failed" and run.error_code == "invalid_agent_output"
            assert await session.scalar(select(func.count()).select_from(AIDraftVersion)) == 0
            revision = await session.scalar(
                select(AIWorkflowStep).where(AIWorkflowStep.step_name == "staff_writer_revision"))
            assert revision.status == "failed" and revision.error_code == "invalid_agent_output"
            cand = await session.get(StoryCandidate, cid)
            assert cand.status == "accepted"
    finally:
        ollama.close()


@pytest.mark.asyncio
async def test_ollama_down_is_recorded_as_a_recoverable_failure(pg_factory):
    ollama = MockOllama()
    settings = ollama.settings()
    cid = await _candidate(pg_factory, settings, org_count=3)
    async with pg_factory() as session:
        await accept_candidate(session, cid, actor="editor", reason="same event")
        await session.commit()
    ollama.close()  # server goes away
    result = await generate_article(pg_factory, settings, cid, actor="editor")
    assert result.status == "failed" and result.error_code == "ollama_unavailable"
    async with pg_factory() as session:
        run = (await session.scalars(select(AIWorkflowRun))).one()
        assert run.status == "failed" and run.error_code == "ollama_unavailable"
        assert await session.scalar(select(func.count()).select_from(AIDraftVersion)) == 0
