"""Deterministic sector-relevance checks used by generation QA and legacy preflight guards.

The profile's own topics, entities, regulators and terminology are the primary signals. A very
small family vocabulary catches ordinary wording (for example "bank" or "software") without
treating a single incidental mention as a sector story.
"""
from __future__ import annotations

import html
import re
from dataclasses import dataclass

from india_global_news_api.newsroom.profiles import SectorProfile

_WORDS = re.compile(r"[\w’'-]+")
_MARKET_HEADLINE = (
    "sensex", "nifty", "stock market", "stock markets", "share market", "market wrap",
    "benchmarks", "bourses", "indices", "profit booking", "stocks", "shares", "equities",
)
_FAMILY_SIGNALS: dict[str, tuple[str, ...]] = {
    "finance": (
        "bank", "banking", "finance", "financial", "lender", "lending", "loan", "credit",
        "insurance", "market", "stock", "stocks", "shares", "equity", "bond", "yield",
        "mutual fund", "nbfc", "ipo", "crore", "lakh", "warrant", "warrants", "promoter",
        "promoters", "rbi", "sebi", "sensex", "nifty", "bse", "nse", "deposit", "deposits",
        "interest rate", "repo rate",
    ),
    "tech": (
        "software", "cloud", "cybersecurity", "cyber", "semiconductor", "chip", "chips",
        "ai", "artificial intelligence", "machine learning", "telecom", "smartphone",
        "data centre", "data center", "electronics", "computer", "computing", "network",
        "networks", "robotics", "automation",
    ),
    "education": (
        "education", "university", "universities", "school", "schools", "college",
        "colleges", "student", "students", "curriculum", "exam", "exams", "teacher",
        "teachers", "skilling", "edtech",
    ),
}
_TECH_SUBJECT_PHRASES = (
    "technology company", "technology companies", "technology firm", "technology firms",
    "technology sector", "technology industry", "technology platform", "technology product",
    "technology infrastructure", "technology services", "tech company", "tech companies",
    "tech firm", "tech firms", "tech sector", "tech industry", "tech startup", "tech startups",
    "software company", "software companies", "software firm", "software firms",
    "software startup", "software startups", "software platform", "software product",
    "software development", "software engineering", "software security", "software update",
    "software release", "software services", "it company", "it companies", "it firm",
    "it firms", "it services", "it sector", "it industry", "it services company",
    "information technology company", "information technology services",
    "digital public infrastructure", "digital infrastructure", "digital platform",
    "digital service", "digital services", "enterprise technology", "tech policy",
    "cloud computing", "cybersecurity", "cyber security", "semiconductor",
    "semiconductor company", "chipmaker", "artificial intelligence", "machine learning",
    "generative ai", "ai model", "ai platform", "ai system", "ai company", "ai startup",
    "ai chip", "data centre", "data center", "telecom", "smartphone", "electronics",
    "robotics", "computing", "cloud",
)
_TECH_ACTORS = (
    "meity", "nasscom", "infosys", "tcs", "wipro", "hcl", "tech mahindra", "microsoft",
    "google", "alphabet", "amazon", "aws", "apple", "meta", "nvidia", "intel", "amd",
    "qualcomm", "samsung", "reliance jio", "jio", "airtel", "openai", "anthropic",
    "oracle", "sap", "salesforce", "adobe", "ibm", "dell", "lenovo", "cisco", "vmware",
    "broadcom", "tsmc", "foxconn", "google cloud", "microsoft azure",
)
_TECH_GENERIC_TOPICS = frozenset({"software", "technology"})
_TECH_INCIDENT = re.compile(
    r"\b(?:"
    r"(?:software|technical|technology|tech|system|systems|computer|network|it)\s+"
    r"(?:glitch(?:es)?|outage(?:s)?|failure(?:s)?|disruption(?:s)?|snag(?:s)?)"
    r"|(?:online|mobile|internet|banking)\s+(?:banking\s+)?(?:outage(?:s)?|delays?)"
    r"|(?:software|technology|tech)[ -]related\s+(?:outage(?:s)?|disruption(?:s)?)"
    r")\b",
    re.IGNORECASE,
)
_NEGATED_SECURITY = re.compile(
    r"\b(?:no|not|without|denied|ruled out|free of)\s+(?:\w+\s+){0,3}"
    r"(?:cyberattack|cyber attack|ransomware|data breach|hack(?:ing)?)\b",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class SectorRelevance:
    matched: bool
    reason: str
    profile_code: str
    headline_terms: tuple[str, ...]
    summary_terms: tuple[str, ...]
    body_terms: tuple[str, ...]
    market_headline: bool

    def metric(self) -> dict[str, object]:
        return {
            "profile": self.profile_code,
            "matched": self.matched,
            "headline_terms": list(self.headline_terms),
            "summary_terms": list(self.summary_terms),
            "body_terms": list(self.body_terms),
            "market_headline": self.market_headline,
            "reason": self.reason,
        }


def _norm(value: str) -> str:
    return " ".join(_WORDS.findall(html.unescape(value or "").lower()))


def _terms(value: str, phrases: tuple[str, ...]) -> tuple[str, ...]:
    text = _norm(value)
    if not text:
        return ()
    found: list[str] = []
    for phrase in phrases:
        needle = _norm(phrase)
        if not needle:
            continue
        if re.search(rf"(?<![\w]){re.escape(needle)}(?![\w])", text) and needle not in found:
            found.append(needle)
    return tuple(sorted(found))


def _tech_subject_terms(value: str, profile: SectorProfile) -> tuple[str, ...]:
    cleaned = _NEGATED_SECURITY.sub(" ", html.unescape(value or ""))
    profile_phrases = tuple(
        phrase
        for phrase in profile.topics + profile.entities + profile.regulators + profile.terminology
        if _norm(phrase) not in _TECH_GENERIC_TOPICS
    )
    phrases = tuple(dict.fromkeys(_TECH_SUBJECT_PHRASES + _TECH_ACTORS + profile_phrases))
    return _terms(cleaned, phrases)


def assess_sector_relevance(
    headline: str, summary: str, body: str, profile: SectorProfile
) -> SectorRelevance:
    """Return a conservative, explainable decision for a single sector profile.

    A story passes when a profile or family term appears in the headline/summary. If the
    headline and summary are silent, the body must contain at least two distinct signals.
    Technology additionally requires a subject phrase in the headline/summary, so a finance
    incident that merely mentions software cannot pass. A non-finance market wrap cannot
    pass without a sector signal in its own headline.
    """
    profile_phrases = profile.topics + profile.entities + profile.regulators + profile.terminology
    phrases = tuple(dict.fromkeys(profile_phrases + _FAMILY_SIGNALS.get(profile.family, ())))
    headline_terms = _terms(headline, phrases)
    summary_terms = _terms(summary, phrases)
    body_terms = _terms(body, phrases)
    market_headline = bool(_terms(headline, _MARKET_HEADLINE))
    subject_text = f"{headline} {summary} {body}"
    tech_headline_terms = _tech_subject_terms(headline, profile) if profile.family == "tech" else ()
    tech_headline_summary_terms = (
        _tech_subject_terms(f"{headline} {summary}", profile) if profile.family == "tech" else ()
    )
    finance_terms = (
        _terms(subject_text, _FAMILY_SIGNALS["finance"]) if profile.family == "tech" else ()
    )
    tech_incident = bool(_TECH_INCIDENT.search(_norm(subject_text))) if profile.family == "tech" else False

    if market_headline and profile.family != "finance" and (
        not headline_terms or (profile.family == "tech" and not tech_headline_terms)
    ):
        reason = (
            f"Headline is a generic market/index story with no {profile.name} subject; "
            "an incidental body mention is not sufficient."
        )
        return SectorRelevance(False, reason, profile.code, headline_terms, summary_terms, body_terms, True)

    if profile.family == "tech" and not tech_headline_summary_terms:
        if finance_terms and tech_incident:
            reason = (
                "The story is a finance/banking incident; technology appears only as an "
                "incident modifier, not as the subject of the headline or summary."
            )
        elif tech_incident:
            reason = (
                "Technology is mentioned only as an incident modifier; no Technology subject "
                "appears in the headline or summary."
            )
        else:
            reason = (
                "No Technology subject appears in the headline or summary; a generic or "
                "incidental technology term is not sufficient."
            )
        return SectorRelevance(False, reason, profile.code, headline_terms, summary_terms, body_terms, market_headline)

    if headline_terms or summary_terms:
        return SectorRelevance(
            True,
            f"Headline/summary signal(s): {', '.join(headline_terms or summary_terms)}.",
            profile.code, headline_terms, summary_terms, body_terms, market_headline,
        )

    if len(body_terms) >= 2:
        return SectorRelevance(
            True,
            f"Body supports the sector with {len(body_terms)} distinct signal(s).",
            profile.code, headline_terms, summary_terms, body_terms, market_headline,
        )

    reason = (
        f"No {profile.name} signal appears in the headline or summary"
        + (f"; the body has only one incidental signal ({body_terms[0]})." if body_terms else ".")
    )
    return SectorRelevance(False, reason, profile.code, headline_terms, summary_terms, body_terms, market_headline)
