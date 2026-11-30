from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone
from uuid import uuid4

import pytest

from india_global_news_api.ai.contracts import (
    ArticleClaim,
    EvidenceReferencedArticleClaim,
    MultiSourceRSSContext,
    ProposedClaim,
    RSSFieldEvidence,
    RSSBriefContext,
)
from pydantic import ValidationError


def _observation(publisher: str) -> RSSBriefContext:
    now = datetime.now(timezone.utc)
    return RSSBriefContext.build(
        rss_item_id=uuid4(),
        source_id=uuid4(),
        source_name=publisher,
        source_type="newsroom_rss",
        permission_status="development_testing_only",
        environment_scope="local",
        enabled=True,
        source_tags=("test",),
        language="en",
        country="IN",
        sector=None,
        category=None,
        headline=f"{publisher} reports a finance policy development",
        summary=(
            f"{publisher} reports that a finance policy development was announced, "
            "with further details retained in this distinct RSS observation."
        ),
        item_url=f"https://{publisher.casefold().replace(' ', '-')}.example.test/story",
        guid=f"fixture-{uuid4()}",
        age_policy_status="within_maximum_age",
        processing_eligible=True,
        published_at=now,
        fetched_at=now,
    )


def test_multisource_context_preserves_repeated_fields_as_distinct_evidence_records() -> None:
    first = _observation("Publisher One")
    second = _observation("Publisher Two")
    context = MultiSourceRSSContext(uuid4(), (first, second))

    records = context.evidence
    model_records = context.model_evidence_records(10_000)

    assert [item.field_name for item in records] == [
        "headline", "summary", "headline", "summary"
    ]
    assert [record.value for record in model_records] == [item.value for item in records]
    assert {item.publisher for item in records} == {"Publisher One", "Publisher Two"}
    assert len({item.id for item in records}) == 4
    assert tuple(item.id for item in context.evidence) == tuple(
        item.id for item in context.evidence
    )


def test_multisource_context_checks_evidence_identity_ownership_and_unique_ids() -> None:
    first = _observation("Publisher One")
    second = _observation("Publisher Two")
    context = MultiSourceRSSContext(uuid4(), (first, second))

    assert all(
        item.source_id == observation.source_id
        and item.rss_item_id == observation.rss_item_id
        for observation in context.observations
        for item in observation.evidence
    )
    assert len({item.id for item in context.evidence}) == len(context.evidence)

    wrong_owner_evidence = replace(first.evidence[0], source_id=second.source_id)
    wrong_owner_observation = replace(
        first,
        evidence=(wrong_owner_evidence, *first.evidence[1:]),
    )
    with pytest.raises(ValueError, match="ownership"):
        MultiSourceRSSContext(uuid4(), (wrong_owner_observation, second))

    duplicate_id_evidence = replace(second.evidence[0], id=first.evidence[0].id)
    duplicate_id_observation = replace(
        second,
        evidence=(duplicate_id_evidence, *second.evidence[1:]),
    )
    with pytest.raises(ValueError, match="unique"):
        MultiSourceRSSContext(uuid4(), (first, duplicate_id_observation))


def test_multisource_context_detaches_and_freezes_caller_owned_collections() -> None:
    first = _observation("Publisher One")
    second = _observation("Publisher Two")
    original_evidence = list(first.evidence)
    original_tags = ["test"]
    caller_observation = replace(
        first,
        evidence=original_evidence,
        source_tags=original_tags,
    )
    caller_observations = [caller_observation, second]
    context = MultiSourceRSSContext(uuid4(), caller_observations)
    original_ids = tuple(item.id for item in context.observations[0].evidence)

    original_evidence[0] = replace(original_evidence[0], value="caller mutation after construction")
    original_tags.append("mutated")
    caller_observations.clear()

    assert len(context.observations) == 2
    assert context.observations[0] is not caller_observation
    assert context.observations[0].source_tags == ("test",)
    assert tuple(item.id for item in context.observations[0].evidence) == original_ids
    assert context.observations[0].evidence[0].value == first.evidence[0].value
    assert isinstance(context.observations[0].evidence, tuple)


def test_multisource_context_rejects_incomplete_required_headline_or_summary() -> None:
    first = _observation("Publisher One")
    second = _observation("Publisher Two")
    incomplete = replace(first, summary=None)

    with pytest.raises(ValueError, match="summary"):
        MultiSourceRSSContext(uuid4(), (incomplete, second))


def test_multisource_model_evidence_records_mark_truncation_and_original_hash() -> None:
    context = MultiSourceRSSContext(
        uuid4(),
        (_observation("Publisher One"), _observation("Publisher Two")),
    )

    records = context.model_evidence_records(8)

    assert len(records) == 4
    assert len({record.evidence.id for record in records}) == 4
    assert all(record.truncated for record in records)
    assert all(
        record.original_value_sha256 == record.evidence.value_sha256
        for record in records
    )
    assert sum(len(record.value) for record in records) == 8
    with pytest.raises(ValueError, match="every required evidence record"):
        context.model_evidence_records(3)


def test_single_source_context_and_claim_contract_remain_backward_compatible() -> None:
    context = _observation("One Publisher")

    assert context.model_evidence(10_000) == {
        "headline": context.headline,
        "summary": context.summary,
    }
    assert all(item.source_id == context.source_id for item in context.evidence)
    assert all(item.rss_item_id == context.rss_item_id for item in context.evidence)
    legacy_claim = ArticleClaim(
        text="The reported policy decision is unchanged.",
        evidence_fields=["summary"],
        attribution_kind="official_statement",
        confidence=0.9,
    )
    assert not hasattr(legacy_claim, "evidence_ids")
    assert "evidence_ids" not in legacy_claim.model_dump()
    legacy_proposed_claim = ProposedClaim(
        text="The reported policy decision is unchanged.",
        evidence_fields=["summary"],
        attribution_kind="official_statement",
    )
    assert "evidence_ids" not in legacy_proposed_claim.model_dump()

    with pytest.raises(ValidationError):
        EvidenceReferencedArticleClaim(
            text="The reported policy decision is unchanged.",
            evidence_fields=["summary"],
            attribution_kind="inference",
            confidence=0.9,
        )
    exact_reference_claim = EvidenceReferencedArticleClaim(
        text="The reported policy decision is unchanged.",
        evidence_fields=["summary"],
        evidence_ids=[uuid4()],
        attribution_kind="inference",
        confidence=0.9,
    )
    assert len(exact_reference_claim.evidence_ids) == 1
    with pytest.raises(ValidationError):
        EvidenceReferencedArticleClaim(
            text="The reported policy decision is unchanged.",
            evidence_fields=["summary"],
            evidence_ids=[uuid4()],
            attribution_kind="official_statement",
            confidence=0.9,
        )


def test_rss_field_evidence_preserves_legacy_positional_argument_order() -> None:
    evidence_id = uuid4()
    published_at = datetime.now(timezone.utc)
    source_provider = "provider"
    publisher = "Publisher"
    source_url = "https://publisher.example.test/story"
    license_name = "test licence"
    retrieval_method = "rss"

    evidence = RSSFieldEvidence(
        evidence_id,
        "headline",
        "A retained headline",
        "sha256",
        source_provider,
        publisher,
        source_url,
        published_at,
        license_name,
        retrieval_method,
    )

    assert evidence.source_provider == source_provider
    assert evidence.publisher == publisher
    assert evidence.source_url == source_url
    assert evidence.source_published_at == published_at
    assert evidence.license == license_name
    assert evidence.retrieval_method == retrieval_method
    assert evidence.source_id is None
    assert evidence.rss_item_id is None
