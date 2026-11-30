from __future__ import annotations

from dataclasses import dataclass

import pytest

from india_global_news_api.ai.publisher_identity import (
    DEFAULT_PUBLISHER_INDEPENDENCE_REGISTRY,
    PublisherIndependenceRegistry,
    PublisherOrganization,
)


@dataclass(frozen=True)
class _Observation:
    feed_url: str


def _verified_registry(*domains: str) -> PublisherIndependenceRegistry:
    return PublisherIndependenceRegistry(
        PublisherOrganization(
            key=domain,
            display_name=domain,
            domains=(domain,),
            verification_status="verified",
            verification_reference="Test fixture: ownership reviewed.",
        )
        for domain in domains
    )


def test_default_registry_does_not_grant_verification_and_groups_times_subdomains() -> None:
    registry = DEFAULT_PUBLISHER_INDEPENDENCE_REGISTRY
    main = registry.organization_for_feed_url(
        "https://economictimes.indiatimes.com/markets/rssfeeds/1.cms"
    )
    bfsi = registry.organization_for_feed_url(
        "https://bfsi.economictimes.indiatimes.com/rss/recentstories"
    )
    assert main is not None and bfsi is not None
    assert main.key == bfsi.key == "economictimes.indiatimes.com"
    assert main.verification_status == "unverified"

    assessment = registry.assess(
        (
            _Observation("https://rbi.org.in/pressreleases_rss.xml"),
            _Observation("https://economictimes.indiatimes.com/rssfeeds/1.cms"),
            _Observation("https://bfsi.economictimes.indiatimes.com/rss/recentstories"),
        )
    )
    assert not assessment.passed
    assert assessment.verified_organization_count == 0
    assert assessment.reasons


def test_three_verified_distinct_organizations_pass_and_duplicate_feeds_count_once() -> None:
    registry = _verified_registry(
        "rbi.org.in",
        "economictimes.indiatimes.com",
        "finextra.com",
    )
    assessment = registry.assess(
        (
            _Observation("https://rbi.org.in/pressreleases_rss.xml"),
            _Observation("https://economictimes.indiatimes.com/rssfeeds/1.cms"),
            _Observation("https://bfsi.economictimes.indiatimes.com/rss/recentstories"),
            _Observation("https://www.finextra.com/rss/headlines.aspx"),
        )
    )
    assert assessment.passed
    assert assessment.verified_organization_count == 3
    assert assessment.snapshot()["verified_organization_count"] == 3


def test_two_verified_organizations_are_insufficient_even_with_three_feeds() -> None:
    registry = _verified_registry("rbi.org.in", "economictimes.indiatimes.com")
    assessment = registry.assess(
        (
            _Observation("https://rbi.org.in/pressreleases_rss.xml"),
            _Observation("https://economictimes.indiatimes.com/rssfeeds/1.cms"),
            _Observation("https://bfsi.economictimes.indiatimes.com/rss/recentstories"),
        )
    )
    assert not assessment.passed
    assert assessment.verified_organization_count == 2
    assert "verified_publisher_organizations_below_minimum:2<3" in assessment.reasons


def test_unverified_or_unknown_observations_block_the_gate() -> None:
    registry = _verified_registry(
        "rbi.org.in",
        "economictimes.indiatimes.com",
        "finextra.com",
    )
    assessment = registry.assess(
        (
            _Observation("https://rbi.org.in/pressreleases_rss.xml"),
            _Observation("https://economictimes.indiatimes.com/rssfeeds/1.cms"),
            _Observation("https://www.finextra.com/rss/headlines.aspx"),
            _Observation("https://unknown.example.test/rss.xml"),
        )
    )
    assert not assessment.passed
    assert assessment.verified_organization_count == 3
    assert "publisher_organization_unknown:unknown.example.test" in assessment.reasons


def test_verified_organization_requires_a_verification_reference() -> None:
    with pytest.raises(ValueError, match="verification reference"):
        PublisherOrganization(
            key="example.test",
            display_name="Example",
            domains=("example.test",),
            verification_status="verified",
        )
