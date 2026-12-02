"""Deterministic related-story matching between RSS observations (no LLM)."""
from __future__ import annotations

import math
import re
from dataclasses import dataclass, field

_STOP = frozenset(
    "a an the of to in on for and or but with at by from as is are was were be been it its this that these those "
    "has have had will would can could may might says say said after before over under into amid new more most "
    "than then also about up out off per not no yes how why what who when where which while news today latest "
    "report reports reported india indian".split()
)
_NUM = re.compile(
    r"(?:rs\.?|₹|\$|usd|inr|us\$)?\s?\d[\d,]*(?:\.\d+)?\s?(?:crore|cr|lakh|million|billion|bn|mn|trillion|%|percent|per cent)?",
    re.IGNORECASE,
)
_ENTITY = re.compile(r"\b(?:[A-Z][a-zA-Z&\.]{1,}|[A-Z]{2,})(?:\s+(?:[A-Z][a-zA-Z&\.]+|of|and))*")
_WORD = re.compile(r"[a-z0-9]+")


def _stem(token: str) -> str:
    for suffix in ("ing", "ed", "es", "s"):
        if len(token) > len(suffix) + 3 and token.endswith(suffix):
            return token[: -len(suffix)]
    return token


def tokens(text: str) -> set[str]:
    return {_stem(t) for t in _WORD.findall(text.lower()) if t not in _STOP and len(t) > 2 and not t.isdigit()}


def entities(text: str) -> set[str]:
    found = set()
    for match in _ENTITY.findall(text):
        # Do not merge a sentence-final name with the first capitalised word of
        # the next sentence ("... Grameen. The board ...").
        for segment in re.split(r"\.\s+", match):
            cleaned = " ".join(segment.split()).strip(" .").lower()
            if len(cleaned) > 2 and cleaned not in _STOP:
                found.add(cleaned)
                found.update(part for part in cleaned.split() if len(part) > 3 and part not in _STOP)
    return found


def numbers(text: str) -> set[str]:
    out = set()
    for raw in _NUM.findall(text):
        digits = re.sub(r"[^\d.]", "", raw.replace(",", ""))
        if not digits or digits in {".", ""}:
            continue
        unit = re.sub(r"[\d\s.,₹$]|rs|usd|inr|us", "", raw.lower())
        out.add(f"{float(digits):g}{'|' + unit if unit else ''}")
    return out


@dataclass(frozen=True)
class Signature:
    tokens: frozenset[str]
    entities: frozenset[str]
    numbers: frozenset[str]


def signature(headline: str | None, summary: str | None) -> Signature:
    text = f"{headline or ''}. {summary or ''}"
    return Signature(frozenset(tokens(text)), frozenset(entities(text)), frozenset(numbers(text)))


@dataclass(frozen=True)
class Match:
    score: float
    shared_entities: tuple[str, ...] = ()
    shared_numbers: tuple[str, ...] = ()
    conflicting_numbers: tuple[str, ...] = ()
    token_overlap: float = 0.0
    syndication_suspected: bool = False
    reasons: tuple[str, ...] = field(default_factory=tuple)

    @property
    def percent(self) -> int:
        return int(round(self.score * 100))


def compare(a: Signature, b: Signature) -> Match:
    if not a.tokens or not b.tokens:
        return Match(0.0, reasons=("no_comparable_text",))
    inter = len(a.tokens & b.tokens)
    cosine = inter / math.sqrt(len(a.tokens) * len(b.tokens))
    shared_e = tuple(sorted(a.entities & b.entities))
    shared_n = tuple(sorted(a.numbers & b.numbers))
    ent = len(shared_e) / min(len(a.entities), len(b.entities)) if a.entities and b.entities else 0.0
    num = len(shared_n) / min(len(a.numbers), len(b.numbers)) if a.numbers and b.numbers else 0.0
    # Same unit, different value => the two reports may disagree about a figure.
    units_a = {n.split("|")[1]: n for n in a.numbers if "|" in n}
    conflicts = tuple(sorted(
        f"{units_a[u]} vs {n}" for n in b.numbers if "|" in n
        for u in [n.split("|")[1]] if u in units_a and units_a[u] != n and n not in a.numbers
    ))
    reasons = []
    if not (shared_e or shared_n or cosine >= 0.6):
        return Match(0.0, shared_e, shared_n, conflicts, cosine, reasons=("no_shared_entity_or_number",))
    score = 0.5 * cosine + 0.35 * min(ent, 1.0) + 0.15 * num
    if shared_e:
        reasons.append("shared_entities")
    if shared_n:
        reasons.append("shared_numbers")
    if cosine >= 0.6:
        reasons.append("high_text_overlap")
    return Match(
        round(min(score, 1.0), 4), shared_e, shared_n, conflicts, round(cosine, 4),
        syndication_suspected=cosine >= 0.92 and len(a.tokens) >= 8, reasons=tuple(reasons),
    )
