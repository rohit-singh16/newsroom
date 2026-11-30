from __future__ import annotations

from types import SimpleNamespace
from uuid import uuid4
from unittest.mock import AsyncMock, Mock

import pytest

from india_global_news_api.core.config import Settings
from india_global_news_api.rss.policy import authorize_article_extraction, authorize_source_poll
from india_global_news_api.rss.service import _poll_registered_source
from india_global_news_api.rss.sources import SOURCE_CANDIDATES


def test_local_development_candidate_is_permitted_only_in_local_environment() -> None:
    source = SimpleNamespace(
        enabled=True,
        permission_status="development_testing_only",
        environment_scope="local",
    )
    assert authorize_source_poll(source, "local").allowed
    assert authorize_source_poll(source, "production").reason == "live_poll_requires_local_environment"


def test_license_pending_or_disabled_source_is_gated() -> None:
    pending = SimpleNamespace(
        enabled=False,
        permission_status="pending_license_review",
        environment_scope="none",
    )
    decision = authorize_source_poll(pending, "local")
    assert not decision.allowed
    assert decision.reason == "source_disabled"
    for source in SOURCE_CANDIDATES:
        if source.permission_status == "pending_license_review":
            assert source.enabled is False
            assert source.environment_scope == "none"


def test_article_extraction_requires_its_own_explicit_permission_and_environment() -> None:
    candidate = SimpleNamespace(
        enabled=True,
        permission_status="development_testing_only",
        environment_scope="local",
        article_extraction_permission_status="unknown",
    )
    assert not authorize_article_extraction(candidate, "local").allowed

    candidate.article_extraction_permission_status = "approved"
    assert authorize_article_extraction(candidate, "local").allowed
    assert (
        authorize_article_extraction(candidate, "production").reason
        == "development_candidate_requires_local_scope"
    )

    licensed_but_pending_source = SimpleNamespace(
        enabled=True,
        permission_status="pending_license_review",
        environment_scope="any",
        article_extraction_permission_status="approved",
    )
    assert (
        authorize_article_extraction(licensed_but_pending_source, "local").reason
        == "source_permission_not_approved"
    )


def test_all_registered_candidates_default_to_no_article_extraction_or_text_retention():
    assert all(
        candidate.article_extraction_permission_status == "unknown"
        and candidate.article_text_retention_permission_status == "unknown"
        for candidate in SOURCE_CANDIDATES
    )


@pytest.mark.asyncio
async def test_blocked_source_is_persisted_without_calling_fetcher() -> None:
    source = SimpleNamespace(
        id=uuid4(),
        feed_url="https://feeds.example.org/rss.xml",
        enabled=False,
        permission_status="pending_license_review",
        environment_scope="none",
        health_status="unknown",
        last_poll_at=None,
        last_error_summary=None,
    )
    session = SimpleNamespace(
        get=AsyncMock(return_value=source),
        scalar=AsyncMock(return_value=source),
        add=Mock(),
        commit=AsyncMock(),
    )
    fetcher = SimpleNamespace(fetch=AsyncMock())

    result = await _poll_registered_source(
        session,
        source_id=source.id,
        settings=Settings(_env_file=None, app_env="local"),
        fetcher=fetcher,
    )

    assert result.status == "blocked"
    fetcher.fetch.assert_not_awaited()
    assert session.add.call_count == 2  # poll run plus source-error record
    assert source.health_status == "blocked"
