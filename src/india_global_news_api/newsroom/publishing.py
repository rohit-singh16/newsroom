"""Publisher destination boundary.

The current product destination is the in-app reader platform. Editorial approval
and the reader publication gates remain authoritative. This module keeps the
destination handoff separate from generation and review so an explicitly
configured external adapter can be added later without changing the workflow.
No external publisher is implemented, and the default adapter refuses handoff.
"""
from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Protocol
from uuid import UUID, uuid4

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from india_global_news_api.db.models import PublishedArticle, PublishingAttempt


class PublisherError(RuntimeError):
    """Base error for a failed destination handoff."""

    retryable = False


class PublisherUnavailable(PublisherError):
    """No authorized external publisher or destination is configured."""


@dataclass(frozen=True, slots=True)
class PublicationPackage:
    draft_version_id: UUID
    revision_id: UUID | None
    title: str
    markdown: str
    sector_slug: str
    attribution: list[dict[str, Any]]
    publisher_identity: str
    base_url: str
    source_published_at: datetime | None = None
    published_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class PublicationRecord:
    publication_id: UUID
    status: str
    receipt: str
    url: str
    published_at: datetime
    publisher_identity: str
    sector_slug: str
    source_published_at: datetime | None

    @classmethod
    def from_row(cls, row: PublishedArticle, *, status: str = "published") -> PublicationRecord:
        return cls(
            publication_id=row.id,
            status=status,
            receipt=row.receipt,
            url=row.canonical_url,
            published_at=row.published_at,
            publisher_identity=row.publisher_identity,
            sector_slug=row.sector_slug,
            source_published_at=row.source_published_at,
        )


class PublisherAdapter(Protocol):
    destination: str
    available: bool

    def status(self) -> dict[str, Any]: ...

    async def publish(
        self, session: AsyncSession, package: PublicationPackage
    ) -> PublicationRecord: ...


@dataclass(slots=True)
class UnconfiguredPublisher:
    """Default external adapter: records that no destination exists."""

    reason: str = (
        "No external publisher adapter or destination is configured. "
        "The local reader platform is the only current publication destination."
    )
    destination: str = "unconfigured"
    available: bool = False

    def status(self) -> dict[str, Any]:
        return {
            "destination": self.destination,
            "available": self.available,
            "reason": self.reason,
            "current_destination": "local_reader",
        }

    async def publish(
        self, session: AsyncSession, package: PublicationPackage
    ) -> PublicationRecord:
        raise PublisherUnavailable(self.reason)


@dataclass(slots=True)
class RecordingPublisher:
    """Non-network adapter for tests and dry runs; records packages in memory."""

    destination: str = "recording"
    available: bool = True
    calls: list[PublicationPackage] = field(default_factory=list)

    def status(self) -> dict[str, Any]:
        return {
            "destination": self.destination,
            "available": self.available,
            "reason": "Test/dry-run adapter; no network handoff is performed.",
            "current_destination": "local_reader",
        }

    async def publish(
        self, session: AsyncSession, package: PublicationPackage
    ) -> PublicationRecord:
        self.calls.append(package)
        now = package.published_at or datetime.now(timezone.utc)
        identifier = uuid4()
        return PublicationRecord(
            publication_id=identifier,
            status="published",
            receipt=f"recording:{identifier}",
            url="",
            published_at=now,
            publisher_identity=package.publisher_identity,
            sector_slug=package.sector_slug,
            source_published_at=package.source_published_at,
        )


@dataclass(slots=True)
class LocalReaderPublisher:
    """Persist a publication to the in-app reader platform.

    Duplicate handoff for the same draft and destination returns the existing
    publication instead of writing a second row. Callers own the transaction and
    must commit only after the appropriate editorial gates have passed.
    """

    destination: str = "reader_platform"
    available: bool = True
    is_local_demo: bool = False
    receipt_prefix: str = "reader-platform"
    slug_prefix_max_length: int = 170
    slug_fallback: str = "article"
    slug_suffix_template: str = "-{article_hex16}"
    identity_override: str | None = None
    result_detail: str = (
        "Published to the India Global News Reader Platform by an authenticated editor."
    )

    def status(self) -> dict[str, Any]:
        return {
            "destination": self.destination,
            "available": self.available,
            "reason": "In-app reader destination; editorial gates are enforced by the API.",
            "current_destination": "local_reader",
        }

    async def publish(
        self, session: AsyncSession, package: PublicationPackage
    ) -> PublicationRecord:
        existing = await session.scalar(
            select(PublishedArticle).where(
                PublishedArticle.draft_version_id == package.draft_version_id,
                PublishedArticle.destination == self.destination,
            )
        )
        if existing is not None:
            return PublicationRecord.from_row(existing, status="already_published")

        identifier = uuid4()
        published_at = package.published_at or datetime.now(timezone.utc)
        slug_prefix = re.sub(r"[^a-z0-9]+", "-", package.title.lower()).strip("-")
        slug_prefix = slug_prefix[: self.slug_prefix_max_length].strip("-")
        slug = (
            (slug_prefix or self.slug_fallback)
            + self.slug_suffix_template.format(
                article_hex16=identifier.hex[:16],
                draft_hex12=package.draft_version_id.hex[:12],
            )
        )
        canonical_url = f"{package.base_url.rstrip('/')}/articles/{slug}"
        receipt = f"{self.receipt_prefix}:{identifier}"
        publisher_identity = self.identity_override or package.publisher_identity

        article = PublishedArticle(
            id=identifier,
            draft_version_id=package.draft_version_id,
            revision_id=package.revision_id,
            slug=slug,
            headline=package.title,
            markdown=package.markdown,
            sector_slug=package.sector_slug,
            attribution=package.attribution,
            publisher_identity=publisher_identity,
            destination=self.destination,
            receipt=receipt,
            canonical_url=canonical_url,
            publication_status="published",
            published_at=published_at,
            source_published_at=package.source_published_at,
            is_local_demo=self.is_local_demo,
            updated_at=published_at,
        )
        session.add(article)
        session.add(
            PublishingAttempt(
                draft_version_id=package.draft_version_id,
                revision_id=package.revision_id,
                destination=self.destination,
                status="published",
                result_detail=self.result_detail,
                receipt=receipt,
                article_url=canonical_url,
                created_at=published_at,
            )
        )
        await session.flush()
        return PublicationRecord.from_row(article)


class LocalDemoPublisher(LocalReaderPublisher):
    """Preserves the existing local RBI demo publication behavior."""

    def __init__(self) -> None:
        super().__init__(
            destination="local_demo",
            is_local_demo=True,
            receipt_prefix="local-demo",
            slug_prefix_max_length=180,
            slug_fallback="rbi-article",
            slug_suffix_template="-local-demo-{draft_hex12}",
            identity_override="India Global News (local demo)",
            result_detail=(
                "Published to the local reader application by an explicit editor action. "
                "Normal production review and publication gates remain unchanged."
            ),
        )


async def publish_with_retry(
    adapter: PublisherAdapter,
    session: AsyncSession,
    package: PublicationPackage,
    *,
    attempts: int = 3,
    base_delay_seconds: float = 0.0,
) -> PublicationRecord:
    """Bounded, idempotent retry for transient adapter failures only."""

    if attempts < 1:
        raise ValueError("attempts must be at least 1")
    for attempt in range(1, attempts + 1):
        try:
            return await adapter.publish(session, package)
        except PublisherError as error:
            if not error.retryable or attempt == attempts:
                raise
            if base_delay_seconds:
                await asyncio.sleep(base_delay_seconds * (2 ** (attempt - 1)))
    raise AssertionError("unreachable")


def get_publisher_adapter(name: str = "none") -> PublisherAdapter:
    """Return the configured external adapter; only the safe default exists today."""

    if name.strip().lower() in {"", "none", "unconfigured"}:
        return UnconfiguredPublisher()
    raise ValueError(f"Unknown publisher adapter: {name!r}")


def publisher_status(name: str = "none") -> dict[str, Any]:
    return get_publisher_adapter(name).status()
