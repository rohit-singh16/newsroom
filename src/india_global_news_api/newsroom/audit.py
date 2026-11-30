from __future__ import annotations

from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from india_global_news_api.db.models import AuditEvent


def record_audit(
    session: AsyncSession,
    *,
    actor: str,
    action: str,
    entity_type: str,
    entity_id: str | None = None,
    detail: dict[str, Any] | None = None,
) -> AuditEvent:
    """Queue an append-only audit row in the caller's transaction (caller commits)."""
    event = AuditEvent(
        actor=actor[:250],
        action=action[:120],
        entity_type=entity_type[:80],
        entity_id=entity_id[:200] if entity_id else None,
        detail=detail or {},
    )
    session.add(event)
    return event
