from datetime import datetime, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from india_global_news_api.db.base import Base
from india_global_news_api.db.models import AIWorkflowRun
from india_global_news_api.newsroom.generation import check_eligibility
from india_global_news_api.newsroom.workflow_identity import (
    CURRENT_WORKFLOW_NAME,
    CURRENT_WORKFLOW_VERSION,
    HISTORICAL_MULTISOURCE_NAME,
    HISTORICAL_MULTISOURCE_VERSION,
    is_current_generation_run,
    is_historical_multisource_run,
    is_multisource_run,
)


def _run(name: str, version: str) -> SimpleNamespace:
    return SimpleNamespace(workflow_name=name, workflow_version=version)


def test_current_and_historical_workflow_identities_cannot_be_confused() -> None:
    current = _run(CURRENT_WORKFLOW_NAME, CURRENT_WORKFLOW_VERSION)
    historical = _run(HISTORICAL_MULTISOURCE_NAME, HISTORICAL_MULTISOURCE_VERSION)

    assert is_current_generation_run(current) is True
    assert is_historical_multisource_run(current) is False
    assert is_multisource_run(current) is True

    assert is_current_generation_run(historical) is False
    assert is_historical_multisource_run(historical) is True
    assert is_multisource_run(historical) is True

    assert is_current_generation_run(_run(CURRENT_WORKFLOW_NAME, "9.9.9")) is False
    assert is_multisource_run(_run(CURRENT_WORKFLOW_NAME, "9.9.9")) is False
    assert is_multisource_run(_run("legacy_confirmed_cluster_multisource_article", "1.0.0")) is False
    assert is_multisource_run(None) is False


@pytest.mark.asyncio
async def test_generation_cap_counts_only_the_authoritative_newsroom_version() -> None:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        await connection.run_sync(
            lambda sync: Base.metadata.create_all(
                sync, tables=[Base.metadata.tables["ai_workflow_runs"]]
            )
        )
    factory = async_sessionmaker(engine, expire_on_commit=False)
    now = datetime.now(timezone.utc)
    candidate = SimpleNamespace(
        status="accepted",
        cluster_id=uuid4(),
        required_count=3,
        independent_count=3,
        detail={},
    )
    cfg = {"max_generations_per_hour": 1}

    def stored_run(name: str, version: str) -> AIWorkflowRun:
        return AIWorkflowRun(
            id=uuid4(),
            workflow_name=name,
            workflow_version=version,
            status="ready_for_review",
            provider="ollama",
            model="qwen3:4b-instruct",
            provider_endpoint="http://127.0.0.1:11434",
            source_snapshot={},
            started_at=now,
        )

    try:
        async with factory() as session:
            session.add(stored_run(HISTORICAL_MULTISOURCE_NAME, HISTORICAL_MULTISOURCE_VERSION))
            await session.commit()
        async with factory() as session:
            reasons = await check_eligibility(session, candidate, cfg, "local", revision=1)
        assert "Hourly generation cap reached." not in reasons

        async with factory() as session:
            session.add(stored_run(CURRENT_WORKFLOW_NAME, CURRENT_WORKFLOW_VERSION))
            await session.commit()
        async with factory() as session:
            reasons = await check_eligibility(session, candidate, cfg, "local", revision=1)
        assert "Hourly generation cap reached." in reasons
    finally:
        await engine.dispose()
