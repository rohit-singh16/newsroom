from __future__ import annotations

import json
import logging
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from india_global_news_api.core.config import Settings
from india_global_news_api.db.models import (
    ArticleIdentity,
    ArticleIdentityObservation,
    PollRun,
    RSSItem,
    SourceError,
)
from india_global_news_api.rss.fetch import FetchResult
from india_global_news_api.rss.service import _poll_registered_source


def _feed_bytes() -> bytes:
    now = datetime.now(timezone.utc)
    recent_date = format_datetime(now - timedelta(days=1))
    stale_date = format_datetime(now - timedelta(days=30))
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel><title>Test feed</title>
  <item><guid>test-item-stale</guid><title>Older policy announcement</title>
    <link>https://news.example.org/policy/older</link>
    <pubDate>{stale_date}</pubDate><description>Distinct older report.</description>
  </item>
  <item><guid>test-item-recent</guid><title>Recent market update</title>
    <link>https://news.example.org/markets/recent</link>
    <pubDate>{recent_date}</pubDate><description>Distinct recent report.</description>
  </item>
</channel></rss>""".encode("utf-8")


class _MemorySession:
    """Small isolated persistence double for the service's async session calls."""

    def __init__(self, source) -> None:
        self.source = source
        self.added: list[object] = []
        self.runs: list[PollRun] = []
        self.observations: list[RSSItem] = []
        self.canonical_items: list[RSSItem] = []
        self.identity_store = None

    async def get(self, model, row_id):
        assert model is not None
        assert row_id == self.source.id
        return self.source

    async def scalar(self, statement):
        assert statement is not None
        return self.source

    async def scalars(self, statement):
        assert statement is not None
        return list(self.canonical_items)

    def add(self, row) -> None:
        self.added.append(row)
        if isinstance(row, RSSItem):
            self.observations.append(row)
            if row.duplicate_of_id is None:
                self.canonical_items.insert(0, row)
        elif isinstance(row, PollRun):
            self.runs.append(row)

    async def commit(self) -> None:
        return None

    def begin_nested(self):
        return _MemoryNestedTransaction(self)


class _MemoryNestedTransaction:
    def __init__(self, session: _MemorySession) -> None:
        self.session = session

    async def __aenter__(self):
        self.added_count = len(self.session.added)
        self.observation_count = len(self.session.observations)
        self.canonical_items = list(self.session.canonical_items)
        if self.session.identity_store is not None:
            self.identities = dict(self.session.identity_store.identities)
            self.links = dict(self.session.identity_store.links)
        return self

    async def __aexit__(self, exc_type, exc, traceback):
        if exc_type is not None:
            del self.session.added[self.added_count :]
            del self.session.observations[self.observation_count :]
            self.session.canonical_items[:] = self.canonical_items
            if self.session.identity_store is not None:
                self.session.identity_store.identities.clear()
                self.session.identity_store.identities.update(self.identities)
                self.session.identity_store.links.clear()
                self.session.identity_store.links.update(self.links)
        return False


class _MemoryIdentityStore:
    def __init__(self) -> None:
        self.identities: dict[str, ArticleIdentity] = {}
        self.links: dict[object, ArticleIdentityObservation] = {}

    async def find_observation_link(self, rss_item_id):
        return self.links.get(rss_item_id)

    async def find_identity(self, normalized_rss_url):
        return self.identities.get(normalized_rss_url)

    async def get_or_create_identity(self, identity):
        existing = self.identities.get(identity.normalized_rss_url)
        if existing is not None:
            return existing, False
        self.identities[identity.normalized_rss_url] = identity
        return identity, True

    async def add_observation_link(self, link):
        existing = self.links.get(link.rss_item_id)
        if existing is not None:
            return existing, False
        self.links[link.rss_item_id] = link
        return link, True

    async def list_unlinked_observations(self, *, after_fetched_at, after_id, limit):
        raise NotImplementedError


def _source():
    return SimpleNamespace(
        id=uuid4(),
        feed_url="https://news.example.org/feed.xml",
        enabled=True,
        permission_status="development_testing_only",
        environment_scope="local",
        health_status="unknown",
        last_poll_at=None,
        last_successful_poll_at=None,
        last_error_summary=None,
        etag=None,
        last_modified=None,
        maximum_article_age_days=7,
    )


@pytest.mark.asyncio
async def test_first_and_repeat_polls_report_observations_and_canonical_insertions(
    caplog: pytest.LogCaptureFixture,
) -> None:
    source = _source()
    session = _MemorySession(source)
    identity_store = _MemoryIdentityStore()
    session.identity_store = identity_store
    feed_content = _feed_bytes()
    fetcher = SimpleNamespace(
        fetch=AsyncMock(
            return_value=FetchResult(
                status="body",
                http_status=200,
                content=feed_content,
                content_type="application/rss+xml",
                etag=None,
                last_modified=None,
                final_url=source.feed_url,
            )
        )
    )
    settings = Settings(_env_file=None, app_env="local")
    caplog.set_level(logging.INFO, logger="india_global_news_api.rss.poll")

    first = await _poll_registered_source(
        session,
        source_id=source.id,
        settings=settings,
        fetcher=fetcher,
        identity_store=identity_store,
    )

    assert first.parsed_item_count == 2
    assert first.stored_item_count == 2  # Legacy name remains an observation count.
    assert first.stored_observation_count == 2
    assert first.new_unique_item_count == 2
    assert first.duplicate_item_count == 0
    assert first.stale_item_count == 1
    first_observations = list(session.observations)
    assert len(first_observations) == 2
    assert all(item.poll_run_id == first.poll_run_id for item in first_observations)
    assert all(item.duplicate_of_id is None for item in first_observations)
    assert {item.age_policy_status for item in first_observations} == {
        "stale",
        "within_maximum_age",
    }
    assert len(identity_store.identities) == 2
    assert len(identity_store.links) == 2
    assert all(
        identity_store.links[item.id].match_method == "identity_origin"
        and identity_store.links[item.id].matched_to_rss_item_id is None
        for item in first_observations
    )

    second = await _poll_registered_source(
        session,
        source_id=source.id,
        settings=settings,
        fetcher=fetcher,
        identity_store=identity_store,
    )

    assert second.parsed_item_count == 2
    assert second.stored_item_count == 2
    assert second.stored_observation_count == 2
    assert second.new_unique_item_count == 0
    assert second.duplicate_item_count == 2
    assert second.stale_item_count == 1
    assert len(session.observations) == 4
    repeated_observations = session.observations[2:]
    assert all(item.poll_run_id == second.poll_run_id for item in repeated_observations)
    assert all(item.duplicate_of_id is not None for item in repeated_observations)
    assert {item.duplicate_of_id for item in repeated_observations} == {
        item.id for item in first_observations
    }
    assert len(session.canonical_items) == 2
    assert all(item.duplicate_of_id is None for item in session.canonical_items)
    assert len(session.runs) == 2
    assert len(identity_store.identities) == 2
    assert len(identity_store.links) == 4
    for repeated in repeated_observations:
        identity_link = identity_store.links[repeated.id]
        assert identity_link.match_method == "normalized_rss_url"
        assert identity_link.matched_to_rss_item_id == repeated.duplicate_of_id
    assert session.runs[0].stored_item_count == first.stored_observation_count == 2
    assert session.runs[1].stored_item_count == second.stored_observation_count == 2
    assert session.runs[0].duplicate_item_count == 0
    assert session.runs[1].duplicate_item_count == 2

    completion_logs = [
        record for record in caplog.records if record.name == "india_global_news_api.rss.poll"
        and record.msg == "rss_poll_completed"
    ]
    assert len(completion_logs) == 2
    assert (
        completion_logs[0].stored_item_count,
        completion_logs[0].stored_observation_count,
        completion_logs[0].new_unique_item_count,
        completion_logs[0].duplicate_item_count,
        completion_logs[0].stale_item_count,
    ) == (2, 2, 2, 0, 1)
    assert (
        completion_logs[1].stored_item_count,
        completion_logs[1].stored_observation_count,
        completion_logs[1].new_unique_item_count,
        completion_logs[1].duplicate_item_count,
        completion_logs[1].stale_item_count,
    ) == (2, 2, 0, 2, 1)

    # The CLI serializes PollSummary with dataclasses.asdict; ensure its JSON
    # carries both explicit counters and the legacy field.
    cli_json = json.loads(json.dumps(asdict(second), default=str))
    assert cli_json["stored_item_count"] == 2
    assert cli_json["stored_observation_count"] == 2
    assert cli_json["new_unique_item_count"] == 0

    # Staleness overlaps identity classification; observations split into
    # canonical insertions and duplicate matches without subtractive math.
    assert first.stored_observation_count == (
        first.new_unique_item_count + first.duplicate_item_count
    )
    assert second.stored_observation_count == (
        second.new_unique_item_count + second.duplicate_item_count
    )
    assert first.new_unique_item_count >= 0 and second.new_unique_item_count >= 0


@pytest.mark.asyncio
async def test_missing_item_url_keeps_rss_observation_and_source_provenance() -> None:
    source = _source()
    session = _MemorySession(source)
    identity_store = _MemoryIdentityStore()
    session.identity_store = identity_store
    feed_content = b"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel><title>Test feed</title>
  <item><guid isPermaLink="false">no-link-item</guid><title>Entry without an article URL</title>
    <description>Raw RSS evidence remains available.</description>
  </item>
</channel></rss>"""
    fetcher = SimpleNamespace(
        fetch=AsyncMock(
            return_value=FetchResult(
                status="body",
                http_status=200,
                content=feed_content,
                content_type="application/rss+xml",
                etag=None,
                last_modified=None,
                final_url=source.feed_url,
            )
        )
    )

    result = await _poll_registered_source(
        session,
        source_id=source.id,
        settings=Settings(_env_file=None, app_env="local"),
        fetcher=fetcher,
        identity_store=identity_store,
    )

    assert result.status == "success"
    assert result.stored_observation_count == 1
    observation = session.observations[0]
    assert observation.source_id == source.id
    assert observation.feed_url == source.feed_url
    assert observation.item_url is None
    assert observation.guid == "no-link-item"
    assert observation.raw_payload
    assert identity_store.identities == {}
    assert identity_store.links == {}


@pytest.mark.asyncio
async def test_identity_link_failure_rolls_back_poll_observations_and_identities() -> None:
    class FailingStore(_MemoryIdentityStore):
        async def add_observation_link(self, link):
            if len(self.links) == 1:
                raise RuntimeError("isolated test failure")
            return await super().add_observation_link(link)

    source = _source()
    session = _MemorySession(source)
    identity_store = FailingStore()
    session.identity_store = identity_store
    fetcher = SimpleNamespace(
        fetch=AsyncMock(
            return_value=FetchResult(
                status="body",
                http_status=200,
                content=_feed_bytes(),
                content_type="application/rss+xml",
                etag=None,
                last_modified=None,
                final_url=source.feed_url,
            )
        )
    )

    result = await _poll_registered_source(
        session,
        source_id=source.id,
        settings=Settings(_env_file=None, app_env="local"),
        fetcher=fetcher,
        identity_store=identity_store,
    )

    assert result.status == "failed"
    assert result.error_summary and "rolled back" in result.error_summary
    assert result.parsed_item_count == 2
    assert result.stored_observation_count == 0
    assert result.new_unique_item_count == 0
    assert session.observations == []
    assert session.canonical_items == []
    assert identity_store.identities == {}
    assert identity_store.links == {}
    assert session.runs[-1].status == "failed"
    assert source.health_status == "degraded"
    errors = [row for row in session.added if isinstance(row, SourceError)]
    assert len(errors) == 1
    assert errors[0].error_code == "article_identity_link_failed"
