from datetime import datetime, timezone
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from fastapi import HTTPException

from india_global_news_api.core.config import Settings
from india_global_news_api.db.base import Base
from india_global_news_api.db.models import AppSetting, JobRun, Sector
from india_global_news_api.newsroom import settings_store
from india_global_news_api.newsroom.generation import check_eligibility
from india_global_news_api.api.routes import newsroom


class _RecentRunCounter:
    async def scalar(self, _query):
        return 0


def _candidate(*, status: str, independent: int, local_demo: bool = False):
    return SimpleNamespace(
        id=uuid4(), sector_slug="technology", headline="Technology platform update",
        status=status, breaking=False, item_count=3, organization_count=independent,
        independent_count=independent, required_count=3, cluster_id=None,
        detail={"local_demo": local_demo, "generation_required_count": 1 if local_demo else 3,
                "excluded": [{"publisher_key": "example.org", "reason": "ownership not verified by an administrator"}]},
        last_seen_at=datetime.now(timezone.utc),
    )


@pytest.mark.asyncio
async def test_generation_preflight_cannot_use_a_lower_recorded_or_configured_threshold():
    candidate = SimpleNamespace(
        status="accepted", cluster_id=uuid4(), detail={"generation_required_count": 1},
        independent_count=2, required_count=3,
    )
    reasons = await check_eligibility(
        _RecentRunCounter(), candidate,
        {"min_independent_publishers": 2, "max_generations_per_hour": 10},
        "local", revision=1,
    )
    assert any("2 of 3 required verified independent publishers" in reason for reason in reasons)


def test_publisher_threshold_setting_rejects_values_below_three():
    assert settings_store.SPECS["min_independent_publishers"].minimum == 3
    with pytest.raises(settings_store.SettingError):
        settings_store._coerce("min_independent_publishers", 2)
    assert settings_store._coerce("min_independent_publishers", 3) == 3


def test_one_usable_observation_allows_awaiting_coverage_local_demo_without_changing_production_gate():
    local_demo_candidate = _candidate(status="awaiting_coverage", independent=1, local_demo=True)
    usable_observation = [{"usable": True, "duplicate": False, "blockers": []}]

    assert newsroom._candidate_generation_blockers(
        local_demo_candidate,
        usable_observation,
        local_demo_enabled=True,
        production_minimum=3,
    ) == []

    production_candidate = _candidate(status="awaiting_coverage", independent=1, local_demo=False)
    production_blockers = newsroom._candidate_generation_blockers(
        production_candidate,
        usable_observation,
        local_demo_enabled=True,
        production_minimum=3,
    )
    assert any("Candidate coverage status is awaiting_coverage" in reason for reason in production_blockers)
    assert any("at least 3 verified independent publishers" in reason for reason in production_blockers)


@pytest.mark.asyncio
async def test_local_demo_generation_is_unavailable_outside_local_environment():
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(
        settings=SimpleNamespace(app_env="staging", local_demo_enabled=True),
    )))
    with pytest.raises(HTTPException) as error:
        await newsroom.generate_sector_local_demo(request, "technology", None)
    assert error.value.status_code == 404


@pytest.mark.asyncio
async def test_sector_generate_queues_only_a_current_three_publisher_candidate(monkeypatch):
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as session:
        session.add(Sector(
            slug="technology", display_name="Technology", definition="Technology news.",
            active=True, taxonomy_version="test",
        ))
        await session.commit()

    eligible = _candidate(status="eligible", independent=3)

    async def refresh(_session, sector_slug, **_kwargs):
        assert sector_slug == "technology"
        return [eligible]

    async def accept(_session, candidate_id, *, actor, reason, allow_local_demo):
        assert candidate_id == eligible.id
        assert actor == "editor@example.test"
        assert allow_local_demo is False
        eligible.status = "accepted"
        eligible.cluster_id = uuid4()
        return eligible

    monkeypatch.setattr(newsroom, "refresh_sector_candidates", refresh)
    monkeypatch.setattr(newsroom, "accept_candidate", accept)
    request = SimpleNamespace(
        state=SimpleNamespace(),
        app=SimpleNamespace(state=SimpleNamespace(
            session_factory=factory,
            settings=Settings(_env_file=None, editorial_editor_identity="editor@example.test", local_demo_enabled=False),
        )),
    )

    result = await newsroom.generate_sector_news(request, "technology", None)
    assert result["local_demo"] is False
    assert result["candidate_id"] == str(eligible.id)
    assert result["revision"] == 1
    async with factory() as session:
        job = await session.get(JobRun, UUID(result["job_id"]))
        assert job is not None and job.job_type == "generate_article" and job.status == "queued"
        assert job.payload["candidate_id"] == str(eligible.id)
        assert job.payload["actor"] == "editor@example.test"
        assert await session.scalar(select(func.count()).select_from(AppSetting)) == 0
    await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("local_demo", [False, True])
async def test_sector_generate_refuses_unverified_or_local_demo_candidates(monkeypatch, local_demo):
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as session:
        session.add(Sector(
            slug="technology", display_name="Technology", definition="Technology news.",
            active=True, taxonomy_version="test",
        ))
        await session.commit()
    blocked = _candidate(status="awaiting_coverage" if not local_demo else "eligible", independent=0 if not local_demo else 3,
                         local_demo=local_demo)

    async def refresh(_session, _sector_slug, **_kwargs):
        return [blocked]

    monkeypatch.setattr(newsroom, "refresh_sector_candidates", refresh)
    request = SimpleNamespace(
        state=SimpleNamespace(),
        app=SimpleNamespace(state=SimpleNamespace(
            session_factory=factory,
            settings=Settings(_env_file=None, local_demo_enabled=False),
        )),
    )

    with pytest.raises(HTTPException) as error:
        await newsroom.generate_sector_news(request, "technology", None)
    assert error.value.status_code == 409
    detail = error.value.detail
    assert "No production-eligible story" in detail["message"]
    if not local_demo:
        assert any("0 of 3" in blocker for blocker in detail["blockers"])
    async with factory() as session:
        assert await session.scalar(select(func.count()).select_from(JobRun)) == 0
    await engine.dispose()
