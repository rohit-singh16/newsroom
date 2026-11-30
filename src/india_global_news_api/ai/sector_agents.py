from __future__ import annotations

import re
from dataclasses import dataclass
from types import MappingProxyType
from typing import Literal, Mapping

from india_global_news_api.taxonomy import PROVISIONAL_SECTORS

SECTOR_AGENT_REGISTRY_VERSION = "1.0.0"


@dataclass(frozen=True)
class SectorGenerationSettings:
    target_word_range: tuple[int, int]
    max_sections: int
    max_claims: int
    max_output_tokens: int
    temperature: float


@dataclass(frozen=True)
class SectorEvidenceRequirements:
    required_fields: tuple[str, ...]
    minimum_characters: int


@dataclass(frozen=True)
class SectorAgentProfile:
    profile_id: str
    version: str
    sector_slug: str
    sector_name: str
    editorial_instructions: str
    topic_boundaries: tuple[str, ...]
    classification_terms: tuple[str, ...]
    excluded_terms: tuple[str, ...]
    evidence_requirements: SectorEvidenceRequirements
    generation: SectorGenerationSettings


ResolutionStatus = Literal["matched", "no_match", "ambiguous", "evidence_mismatch"]


@dataclass(frozen=True)
class SectorProfileResolution:
    status: ResolutionStatus
    profile: SectorAgentProfile | None = None
    matched_evidence_fields: tuple[str, ...] = ()
    matched_terms: tuple[str, ...] = ()
    candidate_sector_slugs: tuple[str, ...] = ()


class UnknownSectorAgentProfile(ValueError):
    pass


_DEFAULT_EVIDENCE = SectorEvidenceRequirements(
    required_fields=("headline",),
    minimum_characters=80,
)


def _profile(
    sector_slug: str,
    sector_name: str,
    editorial_instructions: str,
    topic_boundaries: tuple[str, ...],
    classification_terms: tuple[str, ...],
    *,
    excluded_terms: tuple[str, ...] = (),
    generation: SectorGenerationSettings | None = None,
) -> SectorAgentProfile:
    return SectorAgentProfile(
        profile_id=f"{sector_slug}-specialist",
        version=SECTOR_AGENT_REGISTRY_VERSION,
        sector_slug=sector_slug,
        sector_name=sector_name,
        editorial_instructions=editorial_instructions,
        topic_boundaries=topic_boundaries,
        classification_terms=classification_terms,
        excluded_terms=excluded_terms,
        evidence_requirements=_DEFAULT_EVIDENCE,
        generation=generation
        or SectorGenerationSettings(
            target_word_range=(150, 220),
            max_sections=2,
            max_claims=4,
            max_output_tokens=1_024,
            temperature=0.2,
        ),
    )


_PROFILES = (
    _profile(
        "finance-banking",
        "Finance and Banking",
        "Report financial developments with careful attribution, clearly separating source statements from analysis. "
        "Do not provide personal financial advice or investment recommendations, and do not make unsupported "
        "forecasts or claims about market performance.",
        (
            "Include banking, financial services, monetary policy, and RBI or SEBI regulation.",
            "Include lending, deposits, and financial payment services and systems.",
            "Include capital markets, mutual funds, insurance, bonds, and IPOs.",
            "Exclude general business stories without a direct banking or financial-services connection.",
        ),
        (
            "bank", "banking", "commercial bank", "private bank", "public sector bank",
            "financial services", "non-banking financial company", "nbfc", "monetary policy",
            "reserve bank of india", "rbi", "securities and exchange board of india", "sebi",
            "lending", "loan", "bank deposit", "deposit rate", "digital payments",
            "payment system", "payment gateway", "capital market", "capital markets",
            "mutual fund", "insurance", "bond", "ipo", "initial public offering",
        ),
        generation=SectorGenerationSettings(
            target_word_range=(200, 300),
            max_sections=3,
            max_claims=6,
            max_output_tokens=1_536,
            temperature=0.2,
        ),
    ),
    _profile(
        "technology",
        "Technology",
        "Explain the reported technology product, infrastructure, company, or market development plainly. "
        "Separate the source's statements from analysis and avoid unsupported technical implications.",
        (
            "Include software, hardware, semiconductors, telecommunications, cybersecurity, and digital infrastructure.",
            "Exclude stories primarily about artificial intelligence; this registry has no AI specialist profile.",
        ),
        (
            "semiconductor", "chipmaker", "software", "cybersecurity", "telecommunications",
            "telecom", "data center", "cloud computing", "smartphone", "information technology",
            "it services", "digital infrastructure", "technology",
        ),
        excluded_terms=("artificial intelligence", "generative ai", "machine learning"),
    ),
    _profile(
        "sports",
        "Sports",
        "Cover the reported sporting event, competition, athlete, team, or administration. "
        "Do not infer results, standings, injuries, or causes absent from the source evidence.",
        (
            "Include competitive sports, teams, athletes, events, leagues, and sports administration.",
            "Exclude general fitness or entertainment stories without a competitive-sport connection.",
        ),
        (
            "cricket", "football", "hockey", "tennis", "badminton", "athletics", "tournament",
            "sports league", "match", "athlete", "team", "olympics", "sports", "sport",
        ),
    ),
    _profile(
        "education",
        "Education",
        "Explain the reported education policy, institution, learning, examination, or skills development. "
        "Do not infer student outcomes or policy effects not supported by the source.",
        (
            "Include schools, universities, colleges, examinations, curriculum, skills, and education policy.",
            "Exclude research or technology stories unless education is the central subject.",
        ),
        (
            "education", "school", "university", "college", "student", "curriculum", "examination",
            "entrance exam", "higher education", "vocational training", "scholarship",
        ),
    ),
    _profile(
        "pharmaceuticals-healthcare",
        "Pharmaceuticals and Healthcare",
        "Report healthcare and pharmaceutical developments with careful attribution. "
        "Do not provide medical advice, claim treatment efficacy, or imply regulatory approval beyond the evidence.",
        (
            "Include medicines, pharmaceutical businesses, clinical care, hospitals, public health, and health policy.",
            "Exclude general science stories without a clear medicine or healthcare connection.",
        ),
        (
            "pharmaceutical", "pharma", "medicine", "drug", "vaccine", "clinical trial", "hospital",
            "healthcare", "health care", "public health", "patient", "medical treatment", "health ministry",
        ),
    ),
    _profile(
        "automotive",
        "Automotive",
        "Cover the reported vehicle, manufacturer, supplier, or mobility-market development. "
        "Do not infer safety, performance, emissions, or sales claims beyond the source.",
        (
            "Include vehicles, automotive manufacturers and suppliers, vehicle launches, and mobility markets.",
            "Exclude transport or energy stories without a direct vehicle-industry connection.",
        ),
        (
            "automotive", "automaker", "automobile", "car manufacturer", "vehicle", "car launch",
            "electric vehicle", "ev maker", "motorcycle", "two-wheeler", "auto industry",
        ),
    ),
)

SECTOR_AGENT_PROFILES: Mapping[str, SectorAgentProfile] = MappingProxyType(
    {profile.sector_slug: profile for profile in _PROFILES}
)
_CANONICAL_SECTOR_SLUGS = {sector.slug for sector in PROVISIONAL_SECTORS}
if set(SECTOR_AGENT_PROFILES) - _CANONICAL_SECTOR_SLUGS:
    raise RuntimeError("Sector specialist registry contains a slug absent from the shared taxonomy.")


def get_sector_agent_profile(sector_slug: str) -> SectorAgentProfile:
    if not isinstance(sector_slug, str) or sector_slug not in SECTOR_AGENT_PROFILES:
        raise UnknownSectorAgentProfile(
            f"No specialist profile is registered for canonical sector slug {sector_slug!r}."
        )
    return SECTOR_AGENT_PROFILES[sector_slug]


def _contains_term(text: str, term: str) -> bool:
    expression = r"(?<!\w)" + r"\s+".join(re.escape(part) for part in term.split()) + r"(?!\w)"
    return re.search(expression, text, flags=re.IGNORECASE) is not None


def resolve_sector_agent_profile(
    evidence: Mapping[str, str],
    *,
    requested_sector_slug: str | None = None,
) -> SectorProfileResolution:
    """Resolve a desk using only retained headline/summary evidence, never source mappings."""

    if requested_sector_slug is not None:
        profile = get_sector_agent_profile(requested_sector_slug)
        matched_fields, matched_terms = _profile_matches(profile, evidence)
        if not matched_terms:
            return SectorProfileResolution(
                "evidence_mismatch",
                candidate_sector_slugs=(profile.sector_slug,),
            )
        return SectorProfileResolution(
            "matched",
            profile,
            matched_fields,
            matched_terms,
            (profile.sector_slug,),
        )

    matches: list[tuple[SectorAgentProfile, tuple[str, ...], tuple[str, ...]]] = []
    for profile in _PROFILES:
        fields, terms = _profile_matches(profile, evidence)
        if terms:
            matches.append((profile, fields, terms))
    if not matches:
        return SectorProfileResolution("no_match")

    highest_score = max(len(terms) for _, _, terms in matches)
    strongest = [match for match in matches if len(match[2]) == highest_score]
    if len(strongest) != 1:
        return SectorProfileResolution(
            "ambiguous",
            candidate_sector_slugs=tuple(sorted(item[0].sector_slug for item in strongest)),
        )
    profile, fields, terms = strongest[0]
    return SectorProfileResolution(
        "matched",
        profile,
        fields,
        terms,
        (profile.sector_slug,),
    )


def _profile_matches(
    profile: SectorAgentProfile,
    evidence: Mapping[str, str],
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    texts = {
        field: value.casefold()
        for field, value in evidence.items()
        if field in {"headline", "summary"} and isinstance(value, str) and value.strip()
    }
    if any(not texts.get(field) for field in profile.evidence_requirements.required_fields):
        return (), ()
    if sum(len(value) for value in texts.values()) < profile.evidence_requirements.minimum_characters:
        return (), ()
    combined = " ".join(texts.values())
    if any(_contains_term(combined, term) for term in profile.excluded_terms):
        return (), ()
    matches = tuple(
        term for term in profile.classification_terms if _contains_term(combined, term)
    )
    matched_fields = tuple(
        field
        for field, value in texts.items()
        if any(_contains_term(value, term) for term in matches)
    )
    return matched_fields, matches
