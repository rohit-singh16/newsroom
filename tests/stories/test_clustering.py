from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest

from india_global_news_api.core.config import Settings
from india_global_news_api.stories.clustering import (
    EvidenceReference,
    ObservationComparison,
    ProposedRelationship,
    add_event_relation_assessment,
    build_configured_event_relation_assessment,
    build_event_relation_assessment,
    compare_observations,
)


def _item(
    *,
    item_url: str | None = None,
    published_at: datetime | None = datetime(2026, 10, 27, tzinfo=timezone.utc),
    source_id=None,
    guid: str | None = None,
    content_hash: str | None = None,
    duplicate_of_id=None,
    headline: str | None = "test fixture heading",
    summary: str | None = "test fixture summary",
):
    return SimpleNamespace(
        id=uuid4(),
        source_id=source_id or uuid4(),
        guid=guid,
        content_hash=content_hash,
        duplicate_of_id=duplicate_of_id,
        item_url=item_url,
        published_at=published_at,
        headline=headline,
        summary=summary,
    )


def _complete_evidence(left, right):
    return (
        EvidenceReference(left.id, "headline"),
        EvidenceReference(right.id, "headline"),
    )


def test_same_observation_and_duplicate_lineage_are_not_event_clusters() -> None:
    canonical = _item(item_url="https://publisher.example/item/1")
    duplicate = _item(
        item_url="https://publisher.example/item/1?utm_medium=rss",
        source_id=canonical.source_id,
        guid=canonical.guid,
        duplicate_of_id=canonical.id,
    )

    result = compare_observations(canonical, duplicate)

    assert result.outcome == ObservationComparison.SAME_RSS_ITEM
    assert result.reason_codes == ("duplicate_lineage",)
    with pytest.raises(ValueError, match="not event-relation"):
        build_event_relation_assessment(canonical, duplicate)


def test_same_source_content_hash_is_an_identity_match_not_an_event_relation() -> None:
    source_id = uuid4()
    left = _item(
        item_url="https://publisher.example/a",
        source_id=source_id,
        content_hash="same-hash",
    )
    right = _item(
        item_url="https://publisher.example/b",
        source_id=source_id,
        content_hash="same-hash",
    )

    result = compare_observations(left, right)

    assert result.outcome == ObservationComparison.SAME_RSS_ITEM
    assert result.reason_codes == ("same_source_content_hash",)


def test_same_normalized_url_is_an_article_identity_candidate_not_same_event() -> None:
    first = _item(item_url="https://publisher.example/story?id=8&utm_source=rss")
    second = _item(item_url="https://publisher.example/story?id=8")

    result = compare_observations(first, second)

    assert result.outcome == ObservationComparison.SAME_ARTICLE_CANDIDATE
    assert "not_event_identity" in result.reason_codes
    with pytest.raises(ValueError, match="not event-relation"):
        build_event_relation_assessment(
            first,
            second,
            proposed_relationship=ProposedRelationship.SAME_EVENT,
            rationale="Test-only proposal.",
            evidence=_complete_evidence(first, second),
        )


@pytest.mark.parametrize(
    "relationship",
    [ProposedRelationship.SAME_EVENT, ProposedRelationship.RELATED_EVENT, ProposedRelationship.DISTINCT_EVENT],
)
def test_explicit_event_proposals_keep_review_gate_and_source_field_traceability(relationship) -> None:
    left = _item(item_url="https://publisher.example/report/a")
    right = _item(
        item_url="https://publisher.example/report/b",
        published_at=left.published_at + timedelta(days=2),
    )

    assessment = build_event_relation_assessment(
        left,
        right,
        proposed_relationship=relationship,
        rationale="Test-only proposal; cited RSS fields must be reviewed.",
        evidence=_complete_evidence(left, right),
    )

    assert assessment.proposed_relationship == relationship.value
    assert assessment.review_status == "needs_review"
    assert assessment.window_status == "within_window"
    assert assessment.merge_window_days == 7
    assert len(assessment.evidence) == 2
    assert {e.rss_item_id for e in assessment.evidence} == {left.id, right.id}
    assert {e.field_name for e in assessment.evidence} == {"headline"}
    assert assessment.left_rss_item_id != assessment.right_rss_item_id


def test_ambiguous_or_incomplete_evidence_defaults_to_uncertain_review() -> None:
    left = _item(item_url="https://publisher.example/a")
    right = _item(item_url="https://publisher.example/b")

    ambiguous = build_event_relation_assessment(left, right)
    incomplete = build_event_relation_assessment(
        left,
        right,
        proposed_relationship=ProposedRelationship.SAME_EVENT,
        rationale="Test-only unsupported proposal.",
        evidence=(EvidenceReference(left.id, "headline"),),
    )

    assert ambiguous.proposed_relationship == "uncertain"
    assert ambiguous.review_status == "needs_review"
    assert "event_identity_requires_review" in ambiguous.reason_codes
    assert incomplete.proposed_relationship == "uncertain"
    assert incomplete.review_status == "needs_review"
    assert "insufficient_evidence_for_proposed_relation" in incomplete.reason_codes


def test_missing_or_old_timestamps_do_not_become_distinct_event_claims() -> None:
    recent = _item(item_url="https://publisher.example/a")
    unknown = _item(item_url="https://publisher.example/b", published_at=None)
    old = _item(
        item_url="https://publisher.example/c",
        published_at=recent.published_at - timedelta(days=10),
    )

    missing_time = compare_observations(recent, unknown)
    outside = compare_observations(recent, old)
    assessment = build_event_relation_assessment(recent, old)

    assert missing_time.outcome == ObservationComparison.EVENT_REVIEW_REQUIRED
    assert missing_time.window_status == "unknown"
    assert outside.outcome == ObservationComparison.OUTSIDE_MERGE_WINDOW
    assert "not_proof_of_distinct_events" in outside.reason_codes
    assert assessment.proposed_relationship == "uncertain"
    assert assessment.review_status == "needs_review"
    assert assessment.window_status == "outside_window"


def test_evidence_must_reference_compared_items_and_available_fields() -> None:
    left = _item(item_url="https://publisher.example/a")
    right = _item(item_url="https://publisher.example/b")

    with pytest.raises(ValueError, match="one of the compared"):
        build_event_relation_assessment(
            left,
            right,
            evidence=(EvidenceReference(uuid4(), "headline"),),
        )
    with pytest.raises(ValueError, match="Unsupported RSS evidence field"):
        build_event_relation_assessment(
            left,
            right,
            evidence=(EvidenceReference(left.id, "raw_payload"),),
        )


def test_assessment_is_added_to_callers_transaction_without_auto_commit() -> None:
    left = _item(item_url="https://publisher.example/a")
    right = _item(item_url="https://publisher.example/b")

    class MemorySession:
        def __init__(self):
            self.added = []
            self.committed = False

        def add(self, row):
            self.added.append(row)

    session = MemorySession()
    assessment = add_event_relation_assessment(
        session,
        left,
        right,
        proposed_relationship=ProposedRelationship.RELATED_EVENT,
        rationale="Test-only proposal with source field references.",
        evidence=_complete_evidence(left, right),
    )

    assert session.added == [assessment]
    assert assessment.review_status == "needs_review"
    assert session.committed is False


def test_merge_window_is_configurable_and_defaults_to_seven_days() -> None:
    defaults = Settings(_env_file=None, app_env="local")
    configured = Settings(_env_file=None, app_env="local", story_merge_window_days=4)
    left = _item(item_url="https://publisher.example/a")
    right = _item(
        item_url="https://publisher.example/b",
        published_at=left.published_at + timedelta(days=5),
    )

    assert defaults.story_merge_window_days == 7
    assert configured.story_merge_window_days == 4
    assessment = build_configured_event_relation_assessment(
        left,
        right,
        settings=configured,
        proposed_relationship=ProposedRelationship.RELATED_EVENT,
        rationale="Test-only proposal with both RSS references.",
        evidence=_complete_evidence(left, right),
    )
    assert assessment.merge_window_days == 4
    assert assessment.window_status == "outside_window"
