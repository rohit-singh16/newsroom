from __future__ import annotations

import pytest

from india_global_news_api.ai.sector_agents import (
    SECTOR_AGENT_PROFILES,
    UnknownSectorAgentProfile,
    get_sector_agent_profile,
    resolve_sector_agent_profile,
)
from india_global_news_api.taxonomy import PROVISIONAL_SECTORS


@pytest.mark.parametrize(
    ("sector_slug", "headline", "summary"),
    [
        (
            "finance-banking",
            "RBI sets monetary policy as banks adjust lending and deposit rates",
            "The Reserve Bank of India described its monetary policy decision, while banking officials discussed lending, deposits, and financial services.",
        ),
        (
            "technology",
            "Technology company announces a software update",
            "The technology company said its software platform will add a new security feature.",
        ),
        (
            "sports",
            "Cricket team names its squad for the tournament",
            "The team announced its cricket squad ahead of the upcoming tournament.",
        ),
        (
            "education",
            "University announces changes to its entrance examination",
            "The university said the entrance examination will use a revised curriculum.",
        ),
        (
            "pharmaceuticals-healthcare",
            "Hospital reports a new public health programme",
            "The healthcare provider described its new patient care and public health programme.",
        ),
        (
            "automotive",
            "Automaker announces an electric vehicle launch",
            "The vehicle manufacturer announced an electric vehicle for the automotive market.",
        ),
    ],
)
def test_registry_resolves_each_specialist_from_retained_story_evidence(
    sector_slug: str,
    headline: str,
    summary: str,
) -> None:
    resolution = resolve_sector_agent_profile(
        {"headline": headline, "summary": summary}
    )

    assert resolution.status == "matched"
    assert resolution.profile is get_sector_agent_profile(sector_slug)
    assert resolution.matched_evidence_fields
    assert resolution.matched_terms


def test_registry_contains_only_existing_canonical_taxonomy_slugs() -> None:
    canonical_slugs = {sector.slug for sector in PROVISIONAL_SECTORS}

    assert set(SECTOR_AGENT_PROFILES) == {
        "finance-banking",
        "technology",
        "sports",
        "education",
        "pharmaceuticals-healthcare",
        "automotive",
    }
    assert set(SECTOR_AGENT_PROFILES) <= canonical_slugs
    assert get_sector_agent_profile("finance-banking").sector_name == "Finance and Banking"


def test_finance_profile_uses_requested_generation_settings() -> None:
    generation = get_sector_agent_profile("finance-banking").generation

    assert generation.target_word_range == (200, 300)
    assert generation.max_sections == 3
    assert generation.max_claims == 6
    assert generation.max_output_tokens == 1_536
    assert generation.temperature == 0.2


def test_source_sector_metadata_is_not_part_of_profile_resolution() -> None:
    resolution = resolve_sector_agent_profile(
        {
            "headline": "The public agency released its annual report",
            "summary": "The agency published a report about recent administrative activities and plans.",
        }
    )

    assert resolution.status == "no_match"
    assert resolution.profile is None


def test_requested_profile_requires_supporting_story_evidence() -> None:
    resolution = resolve_sector_agent_profile(
        {
            "headline": "The company released its annual report",
            "summary": "The company provided an update about several administrative activities and plans.",
        },
        requested_sector_slug="technology",
    )

    assert resolution.status == "evidence_mismatch"
    assert resolution.profile is None


def test_profile_evidence_requirements_reject_missing_or_too_short_headline() -> None:
    missing_headline = resolve_sector_agent_profile(
        {
            "summary": (
                "The technology company said its software platform will add a new security feature "
                "after a detailed review."
            )
        },
        requested_sector_slug="technology",
    )
    short_evidence = resolve_sector_agent_profile(
        {"headline": "Technology software"},
        requested_sector_slug="technology",
    )

    assert missing_headline.status == "evidence_mismatch"
    assert short_evidence.status == "evidence_mismatch"


@pytest.mark.parametrize(
    "sector_slug", ["artificial-intelligence", "Technology", "", None]
)
def test_invalid_or_unregistered_sector_slug_is_rejected(sector_slug: str | None) -> None:
    with pytest.raises(UnknownSectorAgentProfile):
        get_sector_agent_profile(sector_slug)


def test_overlapping_evidence_does_not_choose_a_specialist_arbitrarily() -> None:
    resolution = resolve_sector_agent_profile(
        {
            "headline": "Semiconductor company sponsors a cricket event",
            "summary": (
                "The announcement describes a partnership and includes several operational details "
                "without identifying the event outcome or providing any additional classification signals."
            ),
        }
    )

    assert resolution.status == "ambiguous"
    assert set(resolution.candidate_sector_slugs) == {"technology", "sports"}
