from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest

from india_global_news_api.core.config import Settings
from india_global_news_api.extraction.content import fingerprint_extracted_text
from india_global_news_api.extraction.fetch import ArticlePageFetchResult, ArticlePageFetcher
from india_global_news_api.extraction.service import extract_rss_observation_article

FIXED_FETCH_TIME = datetime(2026, 10, 28, 10, 30, tzinfo=timezone.utc)


class MemoryExtractionStore:
    def __init__(self, context):
        self.context = context
        self.attempts = {}

    async def get_context(self, rss_item_id):
        if self.context.observation.id != rss_item_id:
            return None
        return self.context

    async def create_attempt(self, attempt):
        self.attempts[attempt.id] = replace(attempt)

    async def update_attempt(self, attempt):
        self.attempts[attempt.id] = replace(attempt)


class FakeArticleExtractor:
    name = "test-extractor"
    version = "test-1"

    def __init__(self, text="A test article headline.\nThe body is test fixture content."):
        self.text = text

    def extract(self, page: bytes):
        assert b"<html" in page.lower()
        return self.text


def context(
    *,
    url="https://publisher.example/story/1",
    extraction_permission="approved",
    retention_permission="approved",
    source_permission="development_testing_only",
    enabled=True,
    identity_present=True,
):
    observation_id = uuid4()
    identity = (
        SimpleNamespace(id=uuid4(), normalized_rss_url=url) if identity_present else None
    )
    source = SimpleNamespace(
        id=uuid4(),
        enabled=enabled,
        permission_status=source_permission,
        environment_scope="local" if source_permission == "development_testing_only" else "any",
        article_extraction_permission_status=extraction_permission,
        article_text_retention_permission_status=retention_permission,
    )
    observation = SimpleNamespace(
        id=observation_id,
        source_id=source.id,
        item_url=url,
        raw_payload={"title": "Original retained RSS title"},
    )
    return SimpleNamespace(observation=observation, source=source, identity=identity)


def settings(**overrides):
    return Settings(_env_file=None, app_env="local", **overrides)


def successful_fetcher():
    class Fetcher:
        async def fetch(self, url):
            assert url == "https://publisher.example/story/1"
            return ArticlePageFetchResult(
                http_status=200,
                content=b"<html><body>Test fixture page.</body></html>",
                content_type="text/html",
                final_url=url,
                fetched_at=FIXED_FETCH_TIME,
            )

    return Fetcher()


@pytest.mark.asyncio
async def test_success_persists_text_fingerprint_and_both_lineage_references():
    ctx = context()
    store = MemoryExtractionStore(ctx)

    result = await extract_rss_observation_article(
        store,
        rss_item_id=ctx.observation.id,
        settings=settings(),
        fetcher=successful_fetcher(),
        extractor=FakeArticleExtractor(),
    )

    persisted = store.attempts[result.attempt_id]
    assert result.status == "succeeded"
    assert result.rss_item_id == ctx.observation.id
    assert result.article_identity_id == ctx.identity.id
    assert result.fetched_at == FIXED_FETCH_TIME
    assert result.http_status == 200
    assert result.text_retained is True
    assert persisted.extracted_text == "A test article headline.\nThe body is test fixture content."
    assert result.text_fingerprint == fingerprint_extracted_text(persisted.extracted_text)
    assert ctx.observation.raw_payload == {"title": "Original retained RSS title"}


@pytest.mark.asyncio
async def test_unknown_retention_permission_discards_text_and_fingerprint():
    ctx = context(retention_permission="unknown")
    store = MemoryExtractionStore(ctx)

    result = await extract_rss_observation_article(
        store,
        rss_item_id=ctx.observation.id,
        settings=settings(),
        fetcher=successful_fetcher(),
        extractor=FakeArticleExtractor(),
    )

    persisted = store.attempts[result.attempt_id]
    assert result.status == "succeeded"
    assert result.text_retained is False
    assert persisted.extracted_text is None
    assert persisted.text_fingerprint is None
    assert persisted.text_retention_permission_status == "unknown"
    assert persisted.article_extraction_permission_status == "approved"


@pytest.mark.asyncio
async def test_local_candidate_permission_alone_does_not_authorize_page_fetch():
    ctx = context(extraction_permission="unknown")
    store = MemoryExtractionStore(ctx)

    class ForbiddenFetcher:
        async def fetch(self, url):
            pytest.fail("Permission-denied source must not fetch a page.")

    result = await extract_rss_observation_article(
        store,
        rss_item_id=ctx.observation.id,
        settings=settings(),
        fetcher=ForbiddenFetcher(),
        extractor=FakeArticleExtractor(),
    )

    persisted = store.attempts[result.attempt_id]
    assert result.status == "blocked"
    assert result.failure_code == "article_extraction_permission_not_approved"
    assert persisted.fetched_at is None
    assert persisted.http_status is None
    assert persisted.article_extraction_permission_status == "unknown"


@pytest.mark.asyncio
@pytest.mark.parametrize("text", [None, " \r\n "])
async def test_empty_or_malformed_extraction_is_persisted_as_failure(text):
    ctx = context()
    store = MemoryExtractionStore(ctx)

    result = await extract_rss_observation_article(
        store,
        rss_item_id=ctx.observation.id,
        settings=settings(),
        fetcher=successful_fetcher(),
        extractor=FakeArticleExtractor(text),
    )

    persisted = store.attempts[result.attempt_id]
    assert result.status == "failed"
    assert result.failure_code == "empty_extraction"
    assert persisted.failure_detail == "The page contained no extractable article text."
    assert persisted.fetched_at == FIXED_FETCH_TIME
    assert persisted.extracted_text is None


@pytest.mark.asyncio
@pytest.mark.parametrize("page", [b"", b"<html><body><broken"])
async def test_empty_or_malformed_page_body_persists_no_text(page: bytes):
    ctx = context()
    store = MemoryExtractionStore(ctx)

    class PageFetcher:
        async def fetch(self, url):
            return ArticlePageFetchResult(
                http_status=200,
                content=page,
                content_type="text/html",
                final_url=url,
                fetched_at=FIXED_FETCH_TIME,
            )

    class NoTextExtractor:
        name = "test-extractor"
        version = "test-1"

        def extract(self, content):
            return None

    result = await extract_rss_observation_article(
        store,
        rss_item_id=ctx.observation.id,
        settings=settings(),
        fetcher=PageFetcher(),
        extractor=NoTextExtractor(),
    )

    persisted = store.attempts[result.attempt_id]
    assert result.status == "failed"
    assert result.failure_code == "empty_extraction"
    assert persisted.extracted_text is None
    assert persisted.text_fingerprint is None


@pytest.mark.asyncio
async def test_missing_identity_records_failure_without_fetching_or_losing_observation():
    ctx = context(identity_present=False)
    store = MemoryExtractionStore(ctx)

    class ForbiddenFetcher:
        async def fetch(self, url):
            pytest.fail("Observation without identity must not fetch a page.")

    result = await extract_rss_observation_article(
        store,
        rss_item_id=ctx.observation.id,
        settings=settings(),
        fetcher=ForbiddenFetcher(),
        extractor=FakeArticleExtractor(),
    )

    assert result.status == "failed"
    assert result.article_identity_id is None
    assert result.failure_code == "article_identity_missing"
    assert ctx.observation.raw_payload == {"title": "Original retained RSS title"}


@pytest.mark.asyncio
async def test_unsafe_identity_url_failure_is_persisted_without_http_request():
    ctx = context(url="http://127.0.0.1/private")
    store = MemoryExtractionStore(ctx)
    requests = []

    async def handler(request: httpx.Request):
        requests.append(request)
        return httpx.Response(200, headers={"content-type": "text/html"}, content=b"x", request=request)

    fetcher = ArticlePageFetcher(
        settings(), resolver=lambda host, port: _public_resolver(host, port),
        transport=httpx.MockTransport(handler),
    )

    result = await extract_rss_observation_article(
        store,
        rss_item_id=ctx.observation.id,
        settings=settings(),
        fetcher=fetcher,
        extractor=FakeArticleExtractor(),
    )

    persisted = store.attempts[result.attempt_id]
    assert result.status == "failed"
    assert result.failure_code == "unsafe_destination"
    assert persisted.fetched_at is None
    assert requests == []


async def _public_resolver(host, port):
    return ["8.8.8.8"]


@pytest.mark.asyncio
async def test_fetch_failure_is_persisted_with_accurate_failure_metadata():
    ctx = context()
    store = MemoryExtractionStore(ctx)

    class FailedFetcher:
        async def fetch(self, url):
            from india_global_news_api.extraction.fetch import ArticlePageFetchError

            raise ArticlePageFetchError(
                "fetch_timeout", "Article request timed out.", retryable=True
            )

    result = await extract_rss_observation_article(
        store,
        rss_item_id=ctx.observation.id,
        settings=settings(),
        fetcher=FailedFetcher(),
        extractor=FakeArticleExtractor(),
    )

    persisted = store.attempts[result.attempt_id]
    assert result.status == "failed"
    assert persisted.failure_code == "fetch_timeout"
    assert persisted.failure_detail == "Article request timed out."
    assert persisted.fetched_at is None
    assert persisted.text_fingerprint is None


def test_text_fingerprint_is_stable_across_unicode_and_whitespace_normalization():
    assert fingerprint_extracted_text("Cafe\u0301  report\r\nSecond line") == fingerprint_extracted_text(
        "Café report\nSecond   line"
    )
