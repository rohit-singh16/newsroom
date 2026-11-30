from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from enum import StrEnum
from uuid import UUID, uuid4

from sqlalchemy.ext.asyncio import AsyncSession

from india_global_news_api.core.config import Settings
from india_global_news_api.db.models import EventRelationAssessment, EventRelationEvidence, RSSItem
from india_global_news_api.rss.dedupe import normalize_url

DEFAULT_MERGE_WINDOW_DAYS = 7
ALLOWED_EVIDENCE_FIELDS = frozenset({"headline", "summary", "published_at", "item_url", "guid"})


class ObservationComparison(StrEnum):
    SAME_RSS_ITEM = "same_rss_item"
    SAME_ARTICLE_CANDIDATE = "same_article_candidate"
    EVENT_REVIEW_REQUIRED = "event_review_required"
    OUTSIDE_MERGE_WINDOW = "outside_merge_window"


class ProposedRelationship(StrEnum):
    SAME_EVENT = "same_event"
    RELATED_EVENT = "related_event"
    DISTINCT_EVENT = "distinct_event"
    UNCERTAIN = "uncertain"


@dataclass(frozen=True, slots=True)
class EvidenceReference:
    rss_item_id: UUID
    field_name: str


@dataclass(frozen=True, slots=True)
class ObservationComparisonResult:
    outcome: ObservationComparison
    reason_codes: tuple[str, ...]
    merge_window_days: int
    window_status: str


def _utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def compare_observations(
    left: RSSItem,
    right: RSSItem,
    *,
    merge_window_days: int = DEFAULT_MERGE_WINDOW_DAYS,
) -> ObservationComparisonResult:
    """Apply identity exclusions and candidate-window checks, never infer event truth."""

    if merge_window_days < 1:
        raise ValueError("merge_window_days must be at least one day.")
    if not isinstance(left.id, UUID) or not isinstance(right.id, UUID):
        raise ValueError("Both RSS observations must have stable UUIDs before comparison.")
    if left.id == right.id:
        return ObservationComparisonResult(
            ObservationComparison.SAME_RSS_ITEM,
            ("same_observation_id",),
            merge_window_days,
            "unknown",
        )

    left_root = left.duplicate_of_id or left.id
    right_root = right.duplicate_of_id or right.id
    same_feed_guid = (
        left.source_id == right.source_id
        and left.guid is not None
        and right.guid is not None
        and bool(left.guid.strip())
        and bool(right.guid.strip())
        and left.guid.strip() == right.guid.strip()
    )
    same_source_content = (
        left.source_id == right.source_id
        and left.content_hash is not None
        and right.content_hash is not None
        and left.content_hash == right.content_hash
    )
    if left_root == right_root or same_feed_guid or same_source_content:
        if left_root == right_root:
            reason = "duplicate_lineage"
        elif same_feed_guid:
            reason = "same_source_rss_guid"
        else:
            reason = "same_source_content_hash"
        return ObservationComparisonResult(
            ObservationComparison.SAME_RSS_ITEM,
            (reason,),
            merge_window_days,
            "unknown",
        )

    left_url = normalize_url(left.item_url)
    right_url = normalize_url(right.item_url)
    if left_url is not None and left_url == right_url:
        return ObservationComparisonResult(
            ObservationComparison.SAME_ARTICLE_CANDIDATE,
            ("normalized_rss_url_match", "not_event_identity"),
            merge_window_days,
            "unknown",
        )

    if left.published_at is None or right.published_at is None:
        return ObservationComparisonResult(
            ObservationComparison.EVENT_REVIEW_REQUIRED,
            ("publication_time_missing", "event_identity_requires_review"),
            merge_window_days,
            "unknown",
        )
    delta = abs((_utc(left.published_at) - _utc(right.published_at)).total_seconds())
    if delta > merge_window_days * 24 * 60 * 60:
        return ObservationComparisonResult(
            ObservationComparison.OUTSIDE_MERGE_WINDOW,
            ("outside_merge_window", "not_proof_of_distinct_events"),
            merge_window_days,
            "outside_window",
        )
    return ObservationComparisonResult(
        ObservationComparison.EVENT_REVIEW_REQUIRED,
        ("within_merge_window", "event_identity_requires_review"),
        merge_window_days,
        "within_window",
    )


def _ordered_ids(left_id: UUID, right_id: UUID) -> tuple[UUID, UUID]:
    return (left_id, right_id) if left_id.int < right_id.int else (right_id, left_id)


def build_event_relation_assessment(
    left: RSSItem,
    right: RSSItem,
    *,
    proposed_relationship: ProposedRelationship | str | None = None,
    rationale: str | None = None,
    evidence: tuple[EvidenceReference, ...] = (),
    merge_window_days: int = DEFAULT_MERGE_WINDOW_DAYS,
    method_version: str = "rss-event-review-v1",
) -> EventRelationAssessment:
    """Build a review-required pair assessment with field pointers to RSS evidence.

    Same-item and same-URL identities are handled separately and cannot be
    promoted into event relations by this function. No assessment auto-merges
    a cluster or leaves ``needs_review``.
    """

    comparison = compare_observations(left, right, merge_window_days=merge_window_days)
    if comparison.outcome in {
        ObservationComparison.SAME_RSS_ITEM,
        ObservationComparison.SAME_ARTICLE_CANDIDATE,
    }:
        raise ValueError(
            "RSS item/article identity matches are not event-relation assessments."
        )
    if not method_version.strip():
        raise ValueError("method_version must be non-empty.")

    relationship = (
        ProposedRelationship(proposed_relationship)
        if proposed_relationship is not None
        else ProposedRelationship.UNCERTAIN
    )
    item_ids = {left.id, right.id}
    items_by_id = {left.id: left, right.id: right}
    unique_evidence: dict[tuple[UUID, str], EvidenceReference] = {}
    unavailable_evidence = False
    for reference in evidence:
        if reference.rss_item_id not in item_ids:
            raise ValueError("Evidence must reference one of the compared RSS observations.")
        if reference.field_name not in ALLOWED_EVIDENCE_FIELDS:
            raise ValueError(f"Unsupported RSS evidence field: {reference.field_name!r}.")
        evidence_value = getattr(items_by_id[reference.rss_item_id], reference.field_name)
        if evidence_value is None or (
            isinstance(evidence_value, str) and not evidence_value.strip()
        ):
            unavailable_evidence = True
            continue
        unique_evidence[(reference.rss_item_id, reference.field_name)] = reference

    referenced_items = {reference.rss_item_id for reference in unique_evidence.values()}
    has_both_sides = referenced_items == item_ids
    reason_codes = list(comparison.reason_codes)
    clean_rationale = (rationale or "").strip()
    if relationship != ProposedRelationship.UNCERTAIN and (
        not has_both_sides or not clean_rationale or unavailable_evidence
    ):
        relationship = ProposedRelationship.UNCERTAIN
        reason_codes.append("insufficient_evidence_for_proposed_relation")
        if unavailable_evidence:
            reason_codes.append("evidence_field_unavailable")
        clean_rationale = clean_rationale or "Evidence does not support a resolved event relation."
    elif relationship == ProposedRelationship.UNCERTAIN:
        reason_codes.append("uncertainty_requires_human_review")
        clean_rationale = clean_rationale or "Event relationship is uncertain and requires review."
    else:
        reason_codes.append("proposed_relation_requires_human_review")

    left_id, right_id = _ordered_ids(left.id, right.id)
    assessment = EventRelationAssessment(
        id=uuid4(),
        left_rss_item_id=left_id,
        right_rss_item_id=right_id,
        proposed_relationship=relationship.value,
        review_status="needs_review",
        window_status=comparison.window_status,
        merge_window_days=merge_window_days,
        rationale=clean_rationale,
        reason_codes=list(dict.fromkeys(reason_codes)),
        method_version=method_version.strip(),
        evidence=[],
    )
    assessment.evidence = [
        EventRelationEvidence(
            id=uuid4(),
            rss_item_id=reference.rss_item_id,
            field_name=reference.field_name,
            assessment=assessment,
        )
        for reference in unique_evidence.values()
    ]
    return assessment


def build_configured_event_relation_assessment(
    left: RSSItem,
    right: RSSItem,
    *,
    settings: Settings,
    proposed_relationship: ProposedRelationship | str | None = None,
    rationale: str | None = None,
    evidence: tuple[EvidenceReference, ...] = (),
    method_version: str = "rss-event-review-v1",
) -> EventRelationAssessment:
    return build_event_relation_assessment(
        left,
        right,
        proposed_relationship=proposed_relationship,
        rationale=rationale,
        evidence=evidence,
        merge_window_days=settings.story_merge_window_days,
        method_version=method_version,
    )


def add_event_relation_assessment(
    session: AsyncSession,
    left: RSSItem,
    right: RSSItem,
    *,
    proposed_relationship: ProposedRelationship | str | None = None,
    rationale: str | None = None,
    evidence: tuple[EvidenceReference, ...] = (),
    merge_window_days: int = DEFAULT_MERGE_WINDOW_DAYS,
    method_version: str = "rss-event-review-v1",
) -> EventRelationAssessment:
    """Stage an assessment in the caller's transaction without committing it."""

    assessment = build_event_relation_assessment(
        left,
        right,
        proposed_relationship=proposed_relationship,
        rationale=rationale,
        evidence=evidence,
        merge_window_days=merge_window_days,
        method_version=method_version,
    )
    session.add(assessment)
    return assessment
