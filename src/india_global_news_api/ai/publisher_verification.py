"""Persisted, auditable publisher ownership verification.

The canonical source directory defines which publisher organizations exist. This
module stores only explicit operator verification decisions and rebuilds the
fail-closed independence registry from those decisions on every run.
"""

from __future__ import annotations

from dataclasses import replace
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from india_global_news_api.ai.publisher_identity import (
    DEFAULT_PUBLISHER_INDEPENDENCE_REGISTRY,
    PublisherIndependenceRegistry,
    PublisherOrganization,
)
from india_global_news_api.db.models import (
    PublisherVerification,
    PublisherVerificationAudit,
    utc_now,
)

_VERIFICATION_STATUSES = frozenset({"verified", "unverified", "rejected"})


class PublisherVerificationError(ValueError):
    """An invalid or unsafe publisher verification change was requested."""


def canonical_publisher_organizations() -> tuple[PublisherOrganization, ...]:
    return DEFAULT_PUBLISHER_INDEPENDENCE_REGISTRY.organizations


def _canonical_by_key() -> dict[str, PublisherOrganization]:
    return {organization.key: organization for organization in canonical_publisher_organizations()}


def _registry_from_rows(rows: list[PublisherVerification]) -> PublisherIndependenceRegistry:
    canonical = _canonical_by_key()
    overrides = {
        row.organization_key: row
        for row in rows
        if row.organization_key in canonical
    }
    organizations = []
    for key, organization in canonical.items():
        override = overrides.get(key)
        if override is None:
            organizations.append(organization)
            continue
        organizations.append(
            replace(
                organization,
                display_name=override.display_name or organization.display_name,
                verification_status=override.verification_status,
                verification_reference=override.verification_reference,
            )
        )
    return PublisherIndependenceRegistry(organizations)


async def load_publisher_independence_registry(
    session_factory: async_sessionmaker[AsyncSession],
) -> PublisherIndependenceRegistry:
    async with session_factory() as session:
        rows = list((await session.scalars(select(PublisherVerification))).all())
    return _registry_from_rows(rows)


async def list_publisher_verifications(
    session: AsyncSession,
) -> list[dict[str, Any]]:
    canonical = _canonical_by_key()
    rows = {
        row.organization_key: row
        for row in (await session.scalars(select(PublisherVerification))).all()
        if row.organization_key in canonical
    }
    payload: list[dict[str, Any]] = []
    for key in sorted(canonical):
        organization = canonical[key]
        row = rows.get(key)
        payload.append(
            {
                "organization_key": key,
                "display_name": row.display_name if row is not None else organization.display_name,
                "domains": list(organization.domains),
                "verification_status": (
                    row.verification_status if row is not None else "unverified"
                ),
                "verification_reference": (
                    row.verification_reference if row is not None else None
                ),
                "verified_at": row.verified_at.isoformat() if row and row.verified_at else None,
                "verified_by": row.verified_by if row is not None else None,
                "updated_at": row.updated_at.isoformat() if row and row.updated_at else None,
            }
        )
    return payload


async def update_publisher_verification(
    session: AsyncSession,
    *,
    organization_key: str,
    verification_status: str,
    verification_reference: str | None,
    reason: str,
    actor_reference: str,
) -> PublisherVerification:
    canonical = _canonical_by_key()
    organization = canonical.get(organization_key)
    if organization is None:
        raise PublisherVerificationError("Unknown canonical publisher organization.")
    if verification_status not in _VERIFICATION_STATUSES:
        raise PublisherVerificationError("Unsupported publisher verification status.")
    reference = (verification_reference or "").strip() or None
    if verification_status == "verified" and reference is None:
        raise PublisherVerificationError(
            "A verified publisher organization requires an explicit verification reference."
        )
    clean_reason = (reason or "").strip()
    if len(clean_reason) < 5:
        raise PublisherVerificationError(
            "A publisher verification change requires a reviewer-facing reason."
        )
    actor = (actor_reference or "").strip()
    if not actor:
        raise PublisherVerificationError("A publisher verification change requires an actor.")

    row = await session.scalar(
        select(PublisherVerification).where(
            PublisherVerification.organization_key == organization_key
        )
    )
    previous_status = row.verification_status if row is not None else None
    now = utc_now()
    if row is None:
        row = PublisherVerification(
            organization_key=organization_key,
            display_name=organization.display_name,
            domains=list(organization.domains),
            verification_status=verification_status,
            verification_reference=reference,
            verified_at=now if verification_status == "verified" else None,
            verified_by=actor if verification_status == "verified" else None,
            created_at=now,
            updated_at=now,
        )
        session.add(row)
    else:
        row.display_name = organization.display_name
        row.domains = list(organization.domains)
        row.verification_status = verification_status
        row.verification_reference = reference
        row.verified_at = now if verification_status == "verified" else None
        row.verified_by = actor if verification_status == "verified" else None
        row.updated_at = now
    await session.flush()
    session.add(
        PublisherVerificationAudit(
            organization_key=organization_key,
            previous_status=previous_status,
            new_status=verification_status,
            verification_reference=reference,
            actor_reference=actor[:200],
            reason=clean_reason[:2_000],
            created_at=now,
        )
    )
    await session.commit()
    await session.refresh(row)
    return row
