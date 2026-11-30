"""Re-run deterministic QA against the editor's current text (after edits or image changes)."""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from india_global_news_api.db.models import (
    AIDraftClaim, AIDraftClaimEvidence, AIDraftVersion, AIWorkflowEvidence, AIWorkflowRun, ArticleImage,
    ArticleQACheck, EditorialArticleRevision,
)
from india_global_news_api.newsroom.audit import record_audit
from india_global_news_api.newsroom.generation import DRAFT_STATUS, RUN_STATUS, WORKFLOW_NAME
from india_global_news_api.newsroom.profiles import get_profile
from india_global_news_api.newsroom.qa import ArticleInput, EvidenceItem, QAReport, run_qa

_SPLIT = "\n\n"
_DISCLOSURE_PREFIXES = ("**Coverage note:**", "**Local demo:**")


def split_markdown(markdown: str) -> tuple[str, str]:
    """The stored markdown is 'disclosure, summary paragraph, body' or 'summary, body'."""
    parts = [part.strip() for part in markdown.strip().split(_SPLIT) if part.strip()]
    if parts and parts[0].startswith(_DISCLOSURE_PREFIXES):
        parts = parts[1:]
    if not parts:
        return "", ""
    return parts[0], _SPLIT.join(parts[1:]).strip()


def evidence_from_snapshot(run: AIWorkflowRun) -> list[EvidenceItem]:
    return [EvidenceItem(**e) for e in (run.source_snapshot or {}).get("evidence", [])]


async def selected_image(session: AsyncSession, draft_id: UUID) -> dict[str, Any] | None:
    image = await session.scalar(
        select(ArticleImage).where(ArticleImage.draft_version_id == draft_id, ArticleImage.status == "selected")
    )
    if image is None:
        return None
    return {"rights_status": image.rights_status, "attribution": image.attribution, "provider": image.provider}


async def requalify_draft(session: AsyncSession, draft: AIDraftVersion, *, actor: str, reason: str) -> QAReport | None:
    """Recompute QA for the latest revision; returns None for non-cluster (legacy) drafts."""
    run = await session.get(AIWorkflowRun, draft.run_id)
    if run is None or run.workflow_name != WORKFLOW_NAME or not run.source_snapshot:
        return None
    revision = await session.scalar(
        select(EditorialArticleRevision).where(EditorialArticleRevision.draft_version_id == draft.id)
        .order_by(EditorialArticleRevision.revision_number.desc()).limit(1)
    )
    if revision is None:
        return None
    summary, body = split_markdown(revision.markdown)
    snapshot = run.source_snapshot
    profile = get_profile(run.requested_sector_slug)
    report = run_qa(
        ArticleInput(revision.title, summary, body, editor_verdict=None),
        evidence_from_snapshot(run), profile,
        independent_count=int(snapshot.get("independent_publishers", 0)),
        required_publishers=int(snapshot.get("required_publishers", 3)),
        image=await selected_image(session, draft.id),
        coverage_mode=str(snapshot.get("coverage_mode", "multi_source")),
    )
    now = datetime.now(timezone.utc)
    number = revision.revision_number
    draft.qa_outcome, draft.quality_report = report.outcome, {**report.as_json(), "revision": number}
    draft.status, run.status = DRAFT_STATUS[report.outcome], RUN_STATUS[report.outcome]
    for check in report.checks:
        session.add(ArticleQACheck(
            draft_version_id=draft.id, check_name=check.name, status=check.status, blocking=check.blocking,
            metric={**check.metric, "revision": number}, detail=check.detail, created_at=now))
    evidence_rows = {
        (str(r.rss_item_id), r.field_name): r.id for r in (await session.scalars(
            select(AIWorkflowEvidence).where(AIWorkflowEvidence.run_id == run.id))).all()
    }
    evidence = evidence_from_snapshot(run)
    for claim in report.claims:
        row = AIDraftClaim(
            draft_version_id=draft.id, ordinal=number * 1000 + claim.ordinal, claim_text=claim.text[:2000],
            attribution_kind="publisher_attributed", evidence_status=claim.status, verification_status=claim.status,
            verification_detail={**claim.detail, "revision": number, "supported_by": claim.supported_by})
        session.add(row)
        await session.flush()
        for index in claim.supported_by:
            for field_name in ("headline", "summary"):
                evid = evidence_rows.get((evidence[index - 1].rss_item_id, field_name))
                if evid:
                    session.add(AIDraftClaimEvidence(claim_id=row.id, evidence_id=evid))
    record_audit(session, actor=actor, action="draft.requalified", entity_type="ai_draft_version",
                 entity_id=str(draft.id), detail={"outcome": report.outcome, "revision": number, "reason": reason})
    return report


def latest_revision_claims(claims: list[AIDraftClaim]) -> list[AIDraftClaim]:
    """Claims from the newest QA revision only (earlier ones are superseded history)."""
    def rev(claim: AIDraftClaim) -> int:
        detail = claim.verification_detail or {}
        return int(detail.get("revision", 0)) if isinstance(detail, dict) else 0
    if not claims:
        return claims
    newest = max(rev(c) for c in claims)
    return [c for c in claims if rev(c) == newest]
