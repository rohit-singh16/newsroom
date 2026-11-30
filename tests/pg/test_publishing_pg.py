from datetime import datetime, timezone
from uuid import uuid4

import pytest
from sqlalchemy import func, select

from india_global_news_api.db.models import (
    AIDraftVersion,
    AIWorkflowRun,
    PublishedArticle,
    PublishingAttempt,
)
from india_global_news_api.newsroom.publishing import (
    LocalDemoPublisher,
    LocalReaderPublisher,
    PublicationPackage,
)


async def _draft(pg_factory):
    now = datetime.now(timezone.utc)
    async with pg_factory() as session:
        run = AIWorkflowRun(
            workflow_name="confirmed_cluster_multisource_article",
            workflow_version="2.0.0",
            requested_sector_slug="finance-banking",
            status="needs_review",
            provider="ollama",
            model="qwen3:4b-instruct",
            provider_endpoint="http://127.0.0.1:11434",
            source_snapshot={},
            started_at=now,
            idempotency_key=f"publishing-test:{uuid4()}",
        )
        session.add(run)
        await session.flush()
        draft = AIDraftVersion(
            run_id=run.id,
            version=1,
            status="needs_review",
            title="RBI holds the policy rate",
            markdown="A verified article body.",
            created_at=now,
        )
        session.add(draft)
        await session.commit()
        return run.id, draft.id


def _package(draft_id) -> PublicationPackage:
    return PublicationPackage(
        draft_version_id=draft_id,
        revision_id=None,
        title="RBI holds the policy rate",
        markdown="A verified article body with attribution.",
        sector_slug="finance-banking",
        attribution=[
            {
                "publisher": "Reserve Bank of India",
                "headline": "Monetary policy statement",
                "url": "https://example.test/rbi",
            }
        ],
        publisher_identity="local-editor",
        base_url="http://127.0.0.1:8000",
        source_published_at=datetime(2026, 6, 1, tzinfo=timezone.utc),
    )


@pytest.mark.asyncio
async def test_local_reader_adapter_is_idempotent_and_preserves_metadata(pg_factory):
    _run_id, draft_id = await _draft(pg_factory)
    package = _package(draft_id)

    async with pg_factory() as session:
        first = await LocalReaderPublisher().publish(session, package)
        await session.commit()
    assert first.status == "published"
    assert first.receipt.startswith("reader-platform:")
    assert first.url.startswith("http://127.0.0.1:8000/articles/")
    assert first.publisher_identity == "local-editor"

    async with pg_factory() as session:
        second = await LocalReaderPublisher().publish(session, package)
        await session.commit()
    assert second.status == "already_published"
    assert second.publication_id == first.publication_id

    async with pg_factory() as session:
        assert await session.scalar(select(func.count()).select_from(PublishedArticle)) == 1
        assert await session.scalar(select(func.count()).select_from(PublishingAttempt)) == 1
        row = (await session.scalars(select(PublishedArticle))).one()
        assert row.destination == "reader_platform" and row.is_local_demo is False
        assert row.attribution == package.attribution
        assert row.source_published_at == package.source_published_at


@pytest.mark.asyncio
async def test_local_demo_adapter_preserves_demo_destination_and_identity(pg_factory):
    _run_id, draft_id = await _draft(pg_factory)
    package = _package(draft_id)

    async with pg_factory() as session:
        reader = await LocalReaderPublisher().publish(session, package)
        demo = await LocalDemoPublisher().publish(session, package)
        await session.commit()
    assert demo.publication_id != reader.publication_id
    assert demo.status == "published"

    async with pg_factory() as session:
        rows = (await session.scalars(select(PublishedArticle))).all()
        by_destination = {row.destination: row for row in rows}
        assert set(by_destination) == {"reader_platform", "local_demo"}
        assert by_destination["local_demo"].is_local_demo is True
        assert by_destination["local_demo"].publisher_identity == "India Global News (local demo)"
        assert by_destination["local_demo"].source_published_at == package.source_published_at
        assert by_destination["local_demo"].attribution == package.attribution
        assert await session.scalar(select(func.count()).select_from(PublishingAttempt)) == 2
