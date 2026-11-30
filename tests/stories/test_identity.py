from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest

from india_global_news_api.db.models import ArticleIdentity, ArticleIdentityObservation
from india_global_news_api.stories.identity import (
    backfill_rss_observation_identities,
    link_rss_observation,
)


class MemoryIdentityStore:
    """Test-only identity store; no database or source data is used."""

    def __init__(self) -> None:
        self.identities: dict[str, ArticleIdentity] = {}
        self.links: dict[object, ArticleIdentityObservation] = {}
        self.observations = []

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
        items = [item for item in self.observations if item.id not in self.links]
        if after_fetched_at is not None and after_id is not None:
            items = [
                item
                for item in items
                if (item.fetched_at, item.id.int) > (after_fetched_at, after_id.int)
            ]
        return sorted(items, key=lambda item: (item.fetched_at, item.id.int))[:limit]


def _observation(*, item_url: str | None, source_id=None, fetched_at=None):
    return SimpleNamespace(
        id=uuid4(),
        source_id=source_id or uuid4(),
        item_url=item_url,
        fetched_at=fetched_at or datetime(2026, 10, 28, tzinfo=timezone.utc),
    )


@pytest.mark.asyncio
async def test_normalized_url_links_distinct_rss_observations_without_collapsing_them() -> None:
    store = MemoryIdentityStore()
    first_item = _observation(
        item_url="https://publisher.example/story/42?utm_source=feed",
        source_id=uuid4(),
    )
    second_item = _observation(
        item_url="https://publisher.example/story/42",
        source_id=uuid4(),
    )

    first = await link_rss_observation(
        store,
        first_item,
        now=datetime(2026, 10, 28, tzinfo=timezone.utc),
    )
    second = await link_rss_observation(
        store,
        second_item,
        now=datetime(2026, 10, 28, tzinfo=timezone.utc),
    )

    assert first.status == "linked"
    assert first.match_method == "identity_origin"
    assert first.matched_to_rss_item_id is None
    assert second.status == "linked"
    assert second.match_method == "normalized_rss_url"
    assert second.article_identity_id == first.article_identity_id
    assert second.matched_to_rss_item_id == first_item.id
    assert first.rss_item_id != second.rss_item_id
    assert len(store.links) == 2

    repeat = await link_rss_observation(store, second_item)
    assert repeat.status == "already_linked"
    assert repeat.article_identity_id == first.article_identity_id
    assert len(store.links) == 2


@pytest.mark.asyncio
async def test_missing_or_unsafe_item_url_is_left_unlinked() -> None:
    store = MemoryIdentityStore()
    item = _observation(item_url="javascript:alert(1)")

    result = await link_rss_observation(store, item)

    assert result.status == "unlinked_invalid_url"
    assert result.article_identity_id is None
    assert store.identities == {}
    assert store.links == {}


@pytest.mark.asyncio
async def test_backfill_links_existing_observations_once_and_skips_missing_urls() -> None:
    store = MemoryIdentityStore()
    first = _observation(
        item_url="https://publisher.example/story/1?utm_source=rss",
        fetched_at=datetime(2026, 10, 26, tzinfo=timezone.utc),
    )
    repeated = _observation(
        item_url="https://publisher.example/story/1",
        fetched_at=datetime(2026, 10, 27, tzinfo=timezone.utc),
    )
    no_url = _observation(item_url=None, fetched_at=datetime(2026, 10, 28, tzinfo=timezone.utc))
    invalid_url = _observation(
        item_url="https://bad host/story",
        fetched_at=datetime(2026, 10, 29, tzinfo=timezone.utc),
    )
    store.observations = [first, repeated, no_url, invalid_url]

    initial = await backfill_rss_observation_identities(store, batch_size=2)
    rerun = await backfill_rss_observation_identities(store, batch_size=2)

    assert initial.scanned_observation_count == 4
    assert initial.linked_observation_count == 2
    assert initial.skipped_missing_url_count == 1
    assert initial.skipped_invalid_url_count == 1
    assert initial.already_linked_count == 0
    assert rerun.scanned_observation_count == 2
    assert rerun.linked_observation_count == 0
    assert rerun.skipped_missing_url_count == 1
    assert rerun.skipped_invalid_url_count == 1
    assert rerun.already_linked_count == 0
    assert len(store.identities) == 1
    assert len(store.links) == 2
    origin_links = [link for link in store.links.values() if link.match_method == "identity_origin"]
    subsequent_links = [
        link for link in store.links.values() if link.match_method == "normalized_rss_url"
    ]
    assert len(origin_links) == 1
    assert len(subsequent_links) == 1
    assert origin_links[0].rss_item_id == first.id
    assert subsequent_links[0].matched_to_rss_item_id == origin_links[0].rss_item_id


@pytest.mark.asyncio
async def test_backfill_rejects_non_positive_batch_size() -> None:
    with pytest.raises(ValueError, match="batch_size must be at least one"):
        await backfill_rss_observation_identities(MemoryIdentityStore(), batch_size=0)
