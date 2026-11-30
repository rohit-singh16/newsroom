"""Audited administrator operations: source permissions, publisher ownership verification."""
from __future__ import annotations

from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from india_global_news_api.db.models import NewsSource, PublisherOrganization, SourcePermissionEvent
from india_global_news_api.newsroom.audit import record_audit

PERMISSION_STATES = ("unknown", "pending_license_review", "development_testing_only", "approved", "restricted", "revoked")
SCOPES = ("none", "local", "any")
EXTRACTION_STATES = ("unknown", "pending_review", "approved", "denied")
OWNERSHIP_STATES = ("unverified", "likely", "verified")
ORG_TYPES = ("publisher", "trade_press", "government", "regulator", "aggregator", "association")


class AdminOperationError(ValueError):
    pass


def _reference(value: str | None) -> str:
    text = (value or "").strip()
    if len(text) < 8:
        raise AdminOperationError("An authorization reference of at least 8 characters is required.")
    return text[:1000]


async def set_source_permission(
    session: AsyncSession, source_id: UUID, *, actor: str, reference: str, reason: str | None = None,
    permission_status: str | None = None, enabled: bool | None = None, environment_scope: str | None = None,
    extraction_status: str | None = None, retention_status: str | None = None,
) -> dict[str, Any]:
    """Change a source's permission/enablement. Never implicit: needs actor, reference and leaves history."""
    reference = _reference(reference)
    source = await session.get(NewsSource, source_id, with_for_update=True)
    if source is None:
        raise LookupError("Source not found")
    before = {
        "permission_status": source.permission_status, "enabled": source.enabled,
        "environment_scope": source.environment_scope,
        "extraction": source.article_extraction_permission_status,
        "retention": source.article_text_retention_permission_status,
    }
    if permission_status is not None:
        if permission_status not in PERMISSION_STATES:
            raise AdminOperationError(f"permission_status must be one of {PERMISSION_STATES}")
        source.permission_status = permission_status
    if environment_scope is not None:
        if environment_scope not in SCOPES:
            raise AdminOperationError(f"environment_scope must be one of {SCOPES}")
        source.environment_scope = environment_scope
    if extraction_status is not None:
        if extraction_status not in EXTRACTION_STATES:
            raise AdminOperationError(f"extraction status must be one of {EXTRACTION_STATES}")
        source.article_extraction_permission_status = extraction_status
    if retention_status is not None:
        if retention_status not in EXTRACTION_STATES:
            raise AdminOperationError(f"retention status must be one of {EXTRACTION_STATES}")
        source.article_text_retention_permission_status = retention_status
    if enabled is not None:
        source.enabled = enabled
    if source.enabled and (source.permission_status in {"unknown", "pending_license_review", "restricted", "revoked"}
                           or source.environment_scope == "none"):
        raise AdminOperationError("A source cannot be enabled without a usable permission and environment scope.")
    after = {
        "permission_status": source.permission_status, "enabled": source.enabled,
        "environment_scope": source.environment_scope,
        "extraction": source.article_extraction_permission_status,
        "retention": source.article_text_retention_permission_status,
    }
    if before == after:
        return {"changed": False, **after}
    session.add(SourcePermissionEvent(
        source_id=source.id, actor=actor, change={"before": before, "after": after},
        authorization_reference=reference, reason=reason))
    record_audit(session, actor=actor, action="source.permission_changed", entity_type="news_source",
                 entity_id=str(source.id), detail={"before": before, "after": after, "reference": reference})
    return {"changed": True, **after}


async def set_publisher_ownership(
    session: AsyncSession, key: str, *, actor: str, reference: str, ownership_status: str,
    ownership_group: str | None = None, org_type: str | None = None, notes: str | None = None,
) -> dict[str, Any]:
    reference = _reference(reference)
    if ownership_status not in OWNERSHIP_STATES:
        raise AdminOperationError(f"ownership_status must be one of {OWNERSHIP_STATES}")
    org = await session.get(PublisherOrganization, key, with_for_update=True)
    if org is None:
        raise LookupError("Publisher organization not found")
    before = {"ownership_status": org.ownership_status, "ownership_group": org.ownership_group, "org_type": org.org_type}
    org.ownership_status = ownership_status
    if ownership_group is not None:
        org.ownership_group = ownership_group.strip() or None
    if org_type is not None:
        if org_type not in ORG_TYPES:
            raise AdminOperationError(f"org_type must be one of {ORG_TYPES}")
        org.org_type = org_type
    if notes is not None:
        org.independence_notes = notes
    if ownership_status == "verified":
        from datetime import datetime, timezone
        org.verified_by, org.verified_reference, org.verified_at = actor, reference, datetime.now(timezone.utc)
    after = {"ownership_status": org.ownership_status, "ownership_group": org.ownership_group, "org_type": org.org_type}
    record_audit(session, actor=actor, action="publisher.ownership_changed", entity_type="publisher_organization",
                 entity_id=key, detail={"before": before, "after": after, "reference": reference})
    return after
