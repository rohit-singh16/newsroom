from __future__ import annotations

import hashlib
import html
import ipaddress
import re
import unicodedata
from dataclasses import dataclass
from difflib import SequenceMatcher
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from uuid import UUID

TRACKING_PARAMETERS = {"fbclid", "gclid", "mc_cid", "mc_eid"}
TRACKING_PREFIXES = ("utm_",)
TAG_PATTERN = re.compile(r"<[^>]+>")
SPACE_PATTERN = re.compile(r"\s+")
HOST_LABEL_PATTERN = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\Z")


def normalize_text(value: str | None) -> str:
    if not value:
        return ""
    without_markup = TAG_PATTERN.sub(" ", html.unescape(value))
    return SPACE_PATTERN.sub(" ", unicodedata.normalize("NFKC", without_markup)).strip().casefold()


def normalize_url(value: str | None) -> str | None:
    """Canonicalize an RSS-provided URL for identity only; never fetch it here."""

    if not value:
        return None
    try:
        raw_url = value.strip()
        if not raw_url or any(character.isspace() or ord(character) < 32 for character in raw_url):
            return None
        parsed = urlsplit(raw_url)
        if parsed.scheme.casefold() not in {"http", "https"} or not parsed.hostname:
            return None
        if parsed.username is not None or parsed.password is not None or "\\" in parsed.netloc:
            return None
        hostname = parsed.hostname.encode("idna").decode("ascii").casefold().rstrip(".")
        if not hostname:
            return None
        if ":" in hostname:
            ipaddress.IPv6Address(hostname)
            hostname = f"[{hostname}]"
        else:
            labels = hostname.split(".")
            if any(
                len(label) > 63 or not HOST_LABEL_PATTERN.fullmatch(label)
                for label in labels
            ):
                return None
            if len(hostname) > 253:
                return None
        port = parsed.port
        netloc = hostname if port is None or (parsed.scheme.casefold(), port) in {
            ("http", 80),
            ("https", 443),
        } else f"{hostname}:{port}"
        retained = []
        for key, val in parse_qsl(parsed.query, keep_blank_values=True):
            lowered = key.casefold()
            if lowered in TRACKING_PARAMETERS or lowered.startswith(TRACKING_PREFIXES):
                continue
            retained.append((key, val))
        query = urlencode(retained, doseq=True)
        path = parsed.path or "/"
        return urlunsplit((parsed.scheme.casefold(), netloc, path, query, ""))
    except (UnicodeError, ValueError):
        return None


def sha256_text(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


@dataclass(frozen=True, slots=True)
class ExistingItemIdentity:
    id: UUID
    guid: str | None
    normalized_url: str | None
    content_hash: str | None
    normalized_text: str | None


@dataclass(frozen=True, slots=True)
class DedupeDecision:
    duplicate_of_id: UUID | None
    reasons: tuple[str, ...]
    keys: tuple[str, ...]
    content_hash: str | None
    normalized_text: str | None


def decide_dedupe(
    *,
    guid: str | None,
    item_url: str | None,
    headline: str | None,
    summary: str | None,
    candidates: list[ExistingItemIdentity],
    near_duplicate_threshold: float = 0.96,
    near_duplicate_candidate_limit: int = 100,
) -> DedupeDecision:
    normalized_guid = guid.strip() if guid and guid.strip() else None
    normalized_url = normalize_url(item_url)
    normalized = normalize_text(f"{headline or ''} {summary or ''}") or None
    content_hash = sha256_text(normalized) if normalized else None

    keys: list[str] = []
    if normalized_guid:
        keys.append(f"guid:{sha256_text(normalized_guid)}")
    if normalized_url:
        keys.append(f"url:{sha256_text(normalized_url)}")
    if content_hash:
        keys.append(f"content:{content_hash}")

    for candidate in candidates:
        matched: list[str] = []
        if normalized_guid and candidate.guid and normalized_guid == candidate.guid.strip():
            matched.append("rss_guid")
        if normalized_url and candidate.normalized_url == normalized_url:
            matched.append("canonical_url")
        if content_hash and candidate.content_hash == content_hash:
            matched.append("content_hash")
        if matched:
            return DedupeDecision(
                duplicate_of_id=candidate.id,
                reasons=tuple(matched),
                keys=tuple(keys),
                content_hash=content_hash,
                normalized_text=normalized,
            )

    if normalized:
        for candidate in candidates[:near_duplicate_candidate_limit]:
            if (
                candidate.normalized_text
                and min(len(normalized), len(candidate.normalized_text)) >= 80
                and abs(len(normalized) - len(candidate.normalized_text))
                <= max(len(normalized), len(candidate.normalized_text)) * 0.08
                and SequenceMatcher(None, normalized, candidate.normalized_text).ratio()
                >= near_duplicate_threshold
            ):
                return DedupeDecision(
                    duplicate_of_id=candidate.id,
                    reasons=("near_duplicate_text",),
                    keys=tuple(keys),
                    content_hash=content_hash,
                    normalized_text=normalized,
                )

    return DedupeDecision(
        duplicate_of_id=None,
        reasons=(),
        keys=tuple(keys),
        content_hash=content_hash,
        normalized_text=normalized,
    )
