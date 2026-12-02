"""Deterministic article quality assurance. Every value is computed from the article and its evidence."""
from __future__ import annotations

import html
import re
from dataclasses import dataclass, field
from typing import Any

from india_global_news_api.newsroom.matching import entities, numbers, tokens
from india_global_news_api.newsroom.profiles import SectorProfile
from india_global_news_api.newsroom.relevance import assess_sector_relevance

MAX_COPIED_WORDS = 7  # PRD: never more than 7 words copied in a row from a source
PASS, NEEDS_REVISION, HOLD, REJECT = "PASS", "NEEDS_REVISION", "HOLD", "REJECT"
_RANK = {PASS: 0, NEEDS_REVISION: 1, HOLD: 2, REJECT: 3}

_TAG = re.compile(r"<[^>]+>")
_URL = re.compile(r"https?://[^\s)\]>\"']+", re.IGNORECASE)
_QUOTE = re.compile(r"[\"“]([^\"”]{12,})[\"”]")
_CITE = re.compile(r"\[(\d{1,2})\]")
_SENTENCE = re.compile(r"(?<=[.!?])\s+(?=[A-Z0-9\"“])")
_WORDS = re.compile(r"[\w’'-]+")
_YEAR = re.compile(r"\b(?:19|20)\d{2}\b")
_DATE = re.compile(
    r"\b(\d{1,2}\s+(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*(?:\s+\d{4})?|"
    r"(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\s+\d{1,2}(?:,?\s+\d{4})?)\b",
    re.IGNORECASE,
)
_MONTH = r"(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|jul(?:y)?|aug(?:ust)?|sep(?:tember)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)"
_PUBLICATION_YEAR_CONTEXT = re.compile(
    rf"(?:\b(?:in|during|throughout|since|as\s+of|by|for)\s+(?:{_MONTH}\s+)?|"
    rf"\b{_MONTH}\s+(?:\d{{1,2}},?\s*)?|\b\d{{1,2}}\s+{_MONTH}\s+)$",
    re.IGNORECASE,
)
_PUBLISHER_GENERALIZATION = re.compile(
    r"\b(?:all|both|several|multiple|many|various)\s+(?:the\s+)?"
    r"(?:publishers?|outlets?|news\s+organizations?)\b",
    re.IGNORECASE,
)
_PUBLISHER_COUNT = re.compile(
    r"\b(?P<count>\d+|one|two|three|four|five|six|seven|eight|nine|ten)\s+"
    r"(?P<independent>(?:(?:verified\s+)?independent)\s+)?"
    r"(?:publishers?|outlets?|news\s+organizations?)\b",
    re.IGNORECASE,
)
_COUNT_WORDS = {
    "one": 1, "two": 2, "three": 3, "four": 4, "five": 5,
    "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10,
}
_ATTRIBUTION = ("said", "according to", "reported", "announced", "stated", "told", "noted", "per ", "claimed")
_ATTRIBUTION_ONLY = re.compile(r"\b(?:reported|published|written|covered)\s+by\b", re.IGNORECASE)
_ENTITY_ALIASES = {
    "reserve bank of india": "rbi",
    "securities and exchange board of india": "sebi",
    "insurance regulatory and development authority of india": "irdai",
}
# Corporate/role vocabulary. A phrase made only of these words is a description,
# not a name, and should not fail the entity check (e.g. "Managing Director and
# Chief Executive Officer" when the evidence uses "MD and CEO").
_GENERIC_ENTITY_WORDS = frozenset(
    "a an and additional board ceo cfo chair chairman chairperson chief cmd coo cto company corporation "
    "deputy director ed executive finance financial founder general group head independent limited ltd "
    "manager managing md ministry non of officer president private pvt reserve senior services the vice".split()
)
# Connectors and function words do not make a proper-noun run original prose.
_COPY_CONNECTORS = frozenset(
    "a an the of to in on for and or but with at by from as is are was were be been it its this that "
    "these those has have had will would can could may might".split()
)


def _canonical_entity(value: str) -> str:
    cleaned = " ".join(value.strip(" .,;:").split()).lower()
    return _ENTITY_ALIASES.get(cleaned, cleaned)


def _unknown_entities(combined: str, ev_text: str, ev_entities: set[str], known_entities: set[str]) -> set[str]:
    ev_parts = {part for entity in ev_entities for part in entity.split()}
    evidence_tokens = tokens(ev_text)
    unknown: set[str] = set()
    for raw in entities(combined):
        entity = _canonical_entity(raw)
        if not entity:
            continue
        parts = entity.split()
        if all(part in _GENERIC_ENTITY_WORDS for part in parts):
            continue
        if len(parts) > 1 and all(
            part in _GENERIC_ENTITY_WORDS or part in _COPY_CONNECTORS or part in ev_parts
            or part in evidence_tokens or part in known_entities
            for part in parts
        ):
            continue
        if entity in _GENERIC_ENTITY_WORDS or entity in ev_entities or entity in known_entities:
            continue
        if entity in evidence_tokens:
            continue
        if " " not in entity and (entity in ev_parts or any(entity in known for known in ev_entities)):
            continue
        unknown.add(entity)
    return unknown


def longest_copied_prose_run(article: str, evidence: str) -> int:
    """Return the longest copied run that includes at least one original prose word.

    A run made only of proper nouns, numbers and connectors is a factual list
    (bank names, people, places) and cannot be paraphrased away. Genuine copied
    sentences always contain ordinary lowercase prose and remain detectable.
    """
    a = [(m.group(0), m.group(0)[:1].isupper()) for m in re.finditer(r"[\w’'-]+", article)]
    b = [(m.group(0), m.group(0)[:1].isupper()) for m in re.finditer(r"[\w’'-]+", evidence)]
    best = 0
    previous = [0] * (len(b) + 1)
    for i, (a_word, _a_cap) in enumerate(a):
        current = [0] * (len(b) + 1)
        for j, (b_word, _b_cap) in enumerate(b, start=1):
            if a_word.lower() != b_word.lower():
                continue
            current[j] = previous[j - 1] + 1
            if current[j] <= best:
                continue
            run = a[i - current[j] + 1:i + 1]
            if any(not capital and not word.isdigit() and word.lower() not in _COPY_CONNECTORS
                   for word, capital in run):
                best = current[j]
        previous = current
    return best


@dataclass
class EvidenceItem:
    index: int  # 1-based citation number
    rss_item_id: str
    publisher: str
    publisher_key: str | None
    url: str | None
    headline: str
    summary: str
    published_text: str = ""

    @property
    def text(self) -> str:
        return f"{self.headline}. {self.summary}"


@dataclass
class ArticleInput:
    headline: str
    summary: str
    body: str
    editor_verdict: str | None = None  # advisory only; can worsen, never improve, the outcome


@dataclass
class QACheck:
    name: str
    status: str  # pass | warn | fail | not_applicable
    blocking: bool = False
    metric: dict[str, Any] = field(default_factory=dict)
    detail: str = ""
    forces: str | None = None  # outcome this failure forces (NEEDS_REVISION default)


@dataclass
class ClaimResult:
    ordinal: int
    text: str
    cited: list[int]
    supported_by: list[int]
    status: str  # verified | unsupported | contradicted
    detail: dict[str, Any]


@dataclass
class QAReport:
    outcome: str
    checks: list[QACheck]
    claims: list[ClaimResult]
    breakdown: dict[str, Any]

    def as_json(self) -> dict[str, Any]:
        return {
            "outcome": self.outcome,
            "breakdown": self.breakdown,
            "checks": [c.__dict__ for c in self.checks],
            "claims": [c.__dict__ for c in self.claims],
        }


def _norm(text: str) -> str:
    return " ".join(_WORDS.findall(html.unescape(text).lower()))


def _publication_year_numbers(text: str, evidence: list[EvidenceItem]) -> set[str]:
    """Return year tokens supported as publication/calendar dates, not monetary figures."""
    years = {
        year
        for item in evidence
        for year in _YEAR.findall(f"{item.text} {item.published_text}")
    }
    supported_date_years: set[str] = set()
    for match in _YEAR.finditer(text):
        year = match.group(0)
        if year not in years:
            continue
        before = text[max(0, match.start() - 48):match.start()]
        after = text[match.end():match.end() + 32]
        if re.search(r"(?:rs\.?|₹|\$|usd|inr)\s*$", before, re.IGNORECASE):
            continue
        if re.match(r"\s*(?:crore|cr|lakh|million|billion|bn|mn|trillion|%|percent|per\s+cent)\b", after, re.IGNORECASE):
            continue
        if _PUBLICATION_YEAR_CONTEXT.search(before):
            supported_date_years.add(year)
    return supported_date_years


def _article_numbers(text: str, evidence: list[EvidenceItem]) -> set[str]:
    supported_years = _publication_year_numbers(text, evidence)
    if not supported_years:
        return numbers(text)
    without_calendar_years = _YEAR.sub(
        lambda match: " " if match.group(0) in supported_years else match.group(0), text
    )
    return numbers(without_calendar_years)


def split_sentences(markdown: str) -> list[str]:
    sentences: list[str] = []
    for paragraph in re.split(r"\n\s*\n", markdown.strip()):
        paragraph = re.sub(r"^#{1,6}\s+.*$", "", paragraph, flags=re.MULTILINE).strip()
        if not paragraph:
            continue
        for sentence in _SENTENCE.split(" ".join(paragraph.split())):
            if len(_WORDS.findall(sentence)) >= 4:
                sentences.append(sentence.strip())
    return sentences


def longest_common_run(a_words: list[str], b_words: list[str]) -> int:
    best = 0
    previous = [0] * (len(b_words) + 1)
    for a in a_words:
        current = [0] * (len(b_words) + 1)
        for j, b in enumerate(b_words, start=1):
            if a == b:
                current[j] = previous[j - 1] + 1
                best = max(best, current[j])
        previous = current
    return best


def verify_claims(body: str, evidence: list[EvidenceItem]) -> list[ClaimResult]:
    """Link each sentence to the evidence that supports it; support is computed, not claimed by the model."""
    results: list[ClaimResult] = []
    ev_tokens = {e.index: tokens(e.text) for e in evidence}
    ev_numbers = {e.index: numbers(e.text) for e in evidence}
    # Naming the reporting publisher is attribution, so publisher names count as known entities.
    ev_entities = {e.index: entities(e.text) | entities(e.publisher) for e in evidence}
    ordinal = 0
    publisher_labels = {e.publisher for e in evidence if e.publisher}
    for sentence in split_sentences(body):
        cited = [int(n) for n in _CITE.findall(sentence)]
        clean = _CITE.sub("", sentence)
        ordinal += 1
        s_tokens, s_numbers = tokens(clean), _article_numbers(clean, evidence)
        s_entities = {e for e in entities(clean) if e not in {"the", "according"}}
        attribution_only = False
        support: list[int] = []
        contradicted: list[str] = []
        for e in evidence:
            overlap = len(s_tokens & ev_tokens[e.index]) / len(s_tokens) if s_tokens else 0.0
            numbers_ok = s_numbers <= ev_numbers[e.index] if s_numbers else True
            ent_ok = (len(s_entities & ev_entities[e.index]) / len(s_entities)) >= 0.5 if s_entities else True
            if overlap >= 0.5 and numbers_ok and ent_ok:
                support.append(e.index)
            units_e = {n.split("|")[1] for n in ev_numbers[e.index] if "|" in n}
            for n in s_numbers - ev_numbers[e.index]:
                if "|" in n and n.split("|")[1] in units_e:
                    contradicted.append(f"{n} vs evidence {sorted(x for x in ev_numbers[e.index] if x.endswith(n.split('|')[1]))}")
        if contradicted and not support:
            status = "contradicted"
        elif support:
            status = "verified"
        else:
            status = "unsupported"
        if status == "unsupported" and _ATTRIBUTION_ONLY.search(clean):
            named = [label for label in publisher_labels if _norm(label.split(" - ")[0]) in _norm(clean)]
            evidence_entities = {item for values in ev_entities.values() for item in values}
            publisher_tokens = {part for label in publisher_labels for part in _norm(label).split()}
            if named and not _unknown_entities(
                clean, " ".join(e.text for e in evidence), evidence_entities, publisher_tokens
            ):
                support = sorted({e.index for e in evidence if e.publisher in named})
                status = "verified"
                attribution_only = True
        generalized_publishers = bool(_PUBLISHER_GENERALIZATION.search(clean))
        supporting_publishers = {e.publisher for e in evidence if e.index in support and e.publisher}
        if generalized_publishers and (len(publisher_labels) < 2 or not publisher_labels <= supporting_publishers):
            status = "unsupported"
            support = []
        results.append(
            ClaimResult(ordinal, clean.strip(), cited, support, status,
                        {"contradictions": contradicted[:3], "numbers": sorted(s_numbers),
                         "bad_citations": [c for c in cited if c not in ev_tokens],
                         "publisher_generalization": generalized_publishers,
                         "attribution_only": attribution_only,
                         "supporting_publishers": sorted(supporting_publishers)})
        )
    return results


def run_qa(
    article: ArticleInput,
    evidence: list[EvidenceItem],
    profile: SectorProfile,
    *,
    independent_count: int,
    required_publishers: int,
    conflicts: list[str] | None = None,
    existing_texts: list[str] | None = None,
    image: dict[str, Any] | None = None,
    coverage_mode: str = "multi_source",
) -> QAReport:
    checks: list[QACheck] = []
    body_text = _CITE.sub("", article.body)
    headline_text = _CITE.sub("", article.headline)
    summary_text = _CITE.sub("", article.summary)
    combined = f"{headline_text}\n{summary_text}\n{body_text}"
    ev_text = " ".join(e.text for e in evidence)
    ev_numbers = numbers(ev_text)
    ev_entities = entities(ev_text) | {x for e in evidence for x in entities(e.publisher)}
    known_entities = {x.lower() for x in profile.entities + profile.regulators}
    claims = verify_claims(article.body, evidence)

    def add(name, status, *, blocking=False, metric=None, detail="", forces=None):
        checks.append(QACheck(name, status, blocking and status == "fail", metric or {}, detail, forces))

    # required fields / structure
    missing = [n for n, v in (("headline", article.headline), ("summary", article.summary), ("body", article.body)) if not v.strip()]
    add("required_fields", "fail" if missing else "pass", blocking=True, metric={"missing": missing},
        detail=f"Missing: {', '.join(missing)}" if missing else "")
    words = len(_WORDS.findall(body_text))
    paragraphs = len([p for p in re.split(r"\n\s*\n", article.body.strip()) if p.strip()])
    add("article_structure", "fail" if words < 80 or paragraphs < 2 else ("warn" if words > 700 else "pass"),
        blocking=True, metric={"words": words, "paragraphs": paragraphs, "summary_chars": len(article.summary)},
        detail="Need at least 80 words in 2+ paragraphs." if words < 80 or paragraphs < 2 else "")
    add("headline_quality", "fail" if not 20 <= len(article.headline) <= 140 else "pass", blocking=True,
        metric={"chars": len(article.headline)})

    # publisher diversity
    evidence_publishers = sorted({e.publisher for e in evidence if e.publisher})
    publisher_count_errors = []
    verified_independent_count = 0 if coverage_mode == "local_demo" else independent_count
    for match in _PUBLISHER_COUNT.finditer(combined):
        raw_count = match.group("count").lower()
        claimed_count = int(raw_count) if raw_count.isdigit() else _COUNT_WORDS[raw_count]
        actual_count = verified_independent_count if match.group("independent") else len(evidence_publishers)
        if claimed_count != actual_count:
            label = "verified independent publishers" if match.group("independent") else "distinct named publishers"
            publisher_count_errors.append(
                f"Claimed {claimed_count} {label}; evidence supports {actual_count}."
            )
    add("publisher_count_accuracy", "fail" if publisher_count_errors else "pass", blocking=True,
        metric={"named_publishers": evidence_publishers, "named_publisher_count": len(evidence_publishers),
                "verified_independent_count": verified_independent_count, "mismatches": publisher_count_errors[:5]},
        detail="; ".join(publisher_count_errors[:3]))
    ok = independent_count >= required_publishers and independent_count >= 1
    if coverage_mode == "local_demo":
        add("independent_publishers", "pass" if ok else "warn", blocking=False,
            metric={"independent": independent_count, "required_for_this_draft": required_publishers,
                    "policy_default": 3, "coverage_mode": coverage_mode,
                    "evidence_publishers": evidence_publishers},
            detail="" if ok else "Local demonstration: evidence is not counted as independent corroboration.")
        add("coverage_disclosure", "warn", blocking=False,
            metric={"coverage_mode": coverage_mode, "independent_publishers": independent_count,
                    "evidence_publishers": evidence_publishers},
            detail=(f"Local demonstration using {len(evidence_publishers)} retained RSS publisher feed(s); "
                    "publisher ownership is not verified."))
    else:
        add("independent_publishers", "pass" if ok else "fail", blocking=True, forces=None if ok else HOLD,
            metric={"independent": independent_count, "required_for_this_draft": required_publishers,
                    "policy_default": 3, "coverage_mode": coverage_mode},
            detail="" if ok else (f"{independent_count} of {required_publishers} required independent publishers."
                                   if independent_count else "No eligible independent publisher evidence is available."))
        if coverage_mode in {"single_source", "limited_corroboration"}:
            add("coverage_disclosure", "warn", blocking=False,
                metric={"coverage_mode": coverage_mode, "independent_publishers": independent_count},
                detail=("Single-source reporting: not independently corroborated." if coverage_mode == "single_source"
                        else "Limited corroboration: fewer than the default three independent publishers."))

    # evidence coverage and claims
    verified = [c for c in claims if c.status == "verified"]
    unsupported = [c for c in claims if c.status == "unsupported"]
    contradicted = [c for c in claims if c.status == "contradicted"]
    coverage = round(100 * len(verified) / len(claims)) if claims else 0
    add("evidence_coverage", "pass" if claims and not unsupported and not contradicted else "fail", blocking=True,
        metric={"coverage_percent": coverage, "claims": len(claims), "unsupported": len(unsupported),
                "contradicted": len(contradicted)},
        detail="; ".join(f"[{c.ordinal}] {c.text[:90]}" for c in (unsupported + contradicted)[:5]))
    if contradicted:
        checks[-1].forces = REJECT
    if not claims:
        checks[-1].forces = HOLD

    # numbers / dates / entities
    invented = sorted(_article_numbers(combined, evidence) - ev_numbers)
    add("numerical_verification", "fail" if invented else "pass", blocking=True, metric={"unsupported_numbers": invented},
        detail=f"Numbers not in the evidence: {invented[:6]}" if invented else "")
    ev_years = set(_YEAR.findall(ev_text)) | set(_YEAR.findall(" ".join(e.published_text for e in evidence)))
    bad_years = sorted(set(_YEAR.findall(combined)) - ev_years)
    ev_norm = _norm(ev_text + " " + " ".join(e.published_text for e in evidence))
    bad_dates = sorted({d for d in (m.group(0) for m in _DATE.finditer(combined)) if _norm(d) not in ev_norm})
    add("date_consistency", "fail" if bad_years or bad_dates else "pass", blocking=True,
        metric={"unsupported_years": bad_years, "unsupported_dates": bad_dates})
    unknown_entities = sorted(_unknown_entities(combined, ev_text, ev_entities, known_entities))
    add("entity_consistency", "fail" if len(unknown_entities) > 3 else ("warn" if unknown_entities else "pass"),
        blocking=True, metric={"unsupported_entities": unknown_entities[:10]},
        detail=f"Names not found in evidence: {unknown_entities[:6]}" if unknown_entities else "")

    # quotations
    ev_norm_text = _norm(ev_text)
    bad_quotes = [q for q in _QUOTE.findall(combined) if _norm(q) not in ev_norm_text]
    add("quotation_accuracy", "fail" if bad_quotes else "pass", blocking=True, forces=REJECT if bad_quotes else None,
        metric={"unsupported_quotes": bad_quotes[:3]}, detail="Quotation not found verbatim in evidence." if bad_quotes else "")

    # attribution and URLs
    mentioned = {e.publisher for e in evidence if e.publisher and _norm(e.publisher.split(" - ")[0]) in _norm(combined)}
    need = min(2, len({e.publisher for e in evidence}))
    add("source_attribution", "pass" if len(mentioned) >= need else "fail", blocking=True,
        metric={"publishers_named": sorted(mentioned), "needed": need})
    allowed_urls = {e.url for e in evidence if e.url}
    foreign = sorted(set(_URL.findall(combined)) - allowed_urls)
    add("source_urls_valid", "fail" if foreign else "pass", blocking=True, forces=REJECT if foreign else None,
        metric={"unrecognised_urls": foreign[:5]}, detail="URL not present in the evidence." if foreign else "")
    bad_cites = sorted({b for c in claims for b in c.detail["bad_citations"]})
    add("citation_integrity", "fail" if bad_cites else "pass", blocking=True, metric={"invalid_citations": bad_cites})

    # originality: copied prose matters, not unavoidable lists of proper nouns
    longest = max((longest_copied_prose_run(body_text, e.text) for e in evidence), default=0)
    add("copied_wording", "fail" if longest > MAX_COPIED_WORDS else "pass", blocking=True,
        metric={"longest_copied_run_words": longest, "limit": MAX_COPIED_WORDS})
    dup = None
    new_tokens = tokens(f"{article.headline} {body_text}")
    for old in existing_texts or []:
        old_tokens = tokens(old)
        if new_tokens and old_tokens and len(new_tokens & old_tokens) / len(new_tokens | old_tokens) >= 0.8:
            dup = old[:80]
            break
    add("duplicate_content", "fail" if dup else "pass", blocking=True, metric={"similar_to": dup})

    # safety / markup
    unsafe = bool(_TAG.search(article.body) or _TAG.search(article.headline) or "javascript:" in combined.lower())
    add("unsafe_markup", "fail" if unsafe else "pass", blocking=True, forces=REJECT if unsafe else None)

    # headline accuracy
    h_bad = sorted(_article_numbers(headline_text, evidence) - ev_numbers)
    h_flags = [p for p in profile.forbidden_phrases if p in headline_text.lower()]
    add("headline_accuracy", "fail" if h_bad or h_flags else "pass", blocking=True,
        metric={"unsupported_numbers": h_bad, "flagged_phrases": h_flags})

    # sector compliance (profile rules)
    flagged = [p for p in profile.forbidden_phrases if p in combined.lower()]
    needs_attr = []
    if profile.family == "health":
        for s in split_sentences(body_text):
            if any(t in s.lower() for t in profile.attribution_terms) and not any(a in s.lower() for a in _ATTRIBUTION):
                needs_attr.append(s[:80])
    add("sector_compliance", "fail" if flagged or needs_attr else "pass", blocking=True,
        metric={"profile": profile.code, "version": profile.version, "flagged_phrases": flagged,
                "unattributed_sentences": needs_attr[:3]})

    # sector relevance: the article must be about the selected specialist sector, not a broad
    # market or finance story that happened to mention a sector term.
    relevance = assess_sector_relevance(article.headline, article.summary, body_text, profile)
    add("sector_relevance", "pass" if relevance.matched else "fail", blocking=True,
        metric=relevance.metric(), detail=relevance.reason)

    # contradictions between publishers must be reported
    if conflicts:
        mentions_dispute = any(w in combined.lower() for w in ("however", "differ", "while", "whereas", "another report", "disagree"))
        add("contradiction_handling", "pass" if mentions_dispute else "fail", blocking=True, metric={"conflicts": conflicts[:5]},
            detail="" if mentions_dispute else "Publishers disagree on a figure but the article does not report the disagreement.")
    else:
        add("contradiction_handling", "not_applicable")

    # readability (heuristic, not a grammar proof)
    sentences = split_sentences(body_text)
    avg = sum(len(_WORDS.findall(s)) for s in sentences) / len(sentences) if sentences else 0
    repeated = len(sentences) - len({_norm(s) for s in sentences})
    add("readability", "warn" if avg > 32 or repeated else "pass", blocking=False,
        metric={"avg_sentence_words": round(avg, 1), "repeated_sentences": repeated})

    # image provenance
    if image is None:
        add("image_provenance", "not_applicable", metric={"has_image": False}, detail="No image selected.")
    else:
        verified_rights = image.get("rights_status") not in (None, "unknown") and bool(image.get("attribution"))
        add("image_provenance", "pass" if verified_rights else "fail", blocking=True,
            metric={"rights_status": image.get("rights_status"), "provider": image.get("provider")},
            detail="" if verified_rights else "Selected image has unknown rights or no attribution.")

    # outcome (model verdicts may only make it worse)
    outcome = PASS
    for c in checks:
        if c.status == "fail" and c.blocking:
            forced = c.forces or NEEDS_REVISION
            if _RANK[forced] > _RANK[outcome]:
                outcome = forced
    verdict = (article.editor_verdict or "").upper().replace(" ", "_")
    if verdict in _RANK and _RANK[verdict] > _RANK[outcome]:
        outcome = verdict
    breakdown = {
        "evidence_coverage_percent": coverage,
        "unsupported_claims": len(unsupported) + len(contradicted),
        "numerical_verification": next(c.status for c in checks if c.name == "numerical_verification").upper(),
        "publisher_diversity": next(c.status for c in checks if c.name == "independent_publishers").upper(),
        "headline_accuracy": next(c.status for c in checks if c.name == "headline_accuracy").upper(),
        "sector_compliance": next(c.status for c in checks if c.name == "sector_compliance").upper(),
        "sector_relevance": next(c.status for c in checks if c.name == "sector_relevance").upper(),
        "originality": next(c.status for c in checks if c.name == "copied_wording").upper(),
        "image_verification": next(c.status for c in checks if c.name == "image_provenance").upper(),
        "editor_verdict_advisory": article.editor_verdict,
    }
    return QAReport(outcome, checks, claims, breakdown)
