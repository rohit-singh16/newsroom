from __future__ import annotations

import calendar
import html
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from time import struct_time
from typing import Any

import feedparser


TAG_PATTERN = re.compile(r"<[^>]+>")
SPACE_PATTERN = re.compile(r"\s+")


class FeedParseError(ValueError):
    def __init__(self, code: str, message: str, *, details: dict[str, Any] | None = None):
        super().__init__(message)
        self.code = code
        self.details = details or {}


def _json_safe(value: Any) -> Any:
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc).isoformat()
    if isinstance(value, struct_time):
        try:
            return datetime.fromtimestamp(calendar.timegm(value), tz=timezone.utc).isoformat()
        except (OverflowError, OSError, ValueError):
            return list(value)
    if isinstance(value, dict):
        return {str(key): _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return str(value)


def _plain_text(value: Any, limit: int) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = SPACE_PATTERN.sub(" ", TAG_PATTERN.sub(" ", html.unescape(value))).strip()
    return cleaned[:limit] if cleaned else None


def _published_at(entry: Any) -> datetime | None:
    parsed = entry.get("published_parsed")
    if isinstance(parsed, struct_time):
        try:
            return datetime.fromtimestamp(calendar.timegm(parsed), tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None

    raw_published = entry.get("published")
    if not isinstance(raw_published, str) or not raw_published.strip():
        return None
    try:
        published_at = parsedate_to_datetime(raw_published)
    except (TypeError, ValueError, OverflowError):
        return None
    # The RSS age policy already normalizes timezone-naive timestamps to UTC.
    # Keep that established convention when a feed supplies a parseable date
    # string but omits its timezone, as the RBI Press Releases feed does.
    if published_at.tzinfo is None:
        published_at = published_at.replace(tzinfo=timezone.utc)
    return published_at.astimezone(timezone.utc)


@dataclass(frozen=True, slots=True)
class ParsedRSSItem:
    guid: str | None
    headline: str | None
    item_url: str | None
    published_at: datetime | None
    summary: str | None
    raw_payload: dict[str, Any]


@dataclass(frozen=True, slots=True)
class FeedParseResult:
    items: tuple[ParsedRSSItem, ...]
    status: str
    parser_version: str | None
    warning_code: str | None = None
    warning_details: dict[str, Any] | None = None


def parse_rss(content: bytes, *, summary_limit: int = 1_200) -> FeedParseResult:
    """Parse one already-bounded RSS/Atom response without fetching linked pages."""

    parsed = feedparser.parse(content)
    version = parsed.get("version") or None
    raw_entries = parsed.get("entries") or []
    if not version and not raw_entries:
        exception = parsed.get("bozo_exception")
        raise FeedParseError(
            "malformed_feed",
            "Response is not a recognized RSS or Atom feed.",
            details={"parser_error_type": type(exception).__name__ if exception else "unknown"},
        )

    items = tuple(
        ParsedRSSItem(
            guid=(str(entry.get("id")).strip() or None) if entry.get("id") is not None else None,
            headline=_plain_text(entry.get("title"), 1_000),
            item_url=(str(entry.get("link")).strip() or None) if entry.get("link") is not None else None,
            published_at=_published_at(entry),
            summary=_plain_text(entry.get("summary") or entry.get("description"), summary_limit),
            raw_payload=_json_safe(dict(entry)),
        )
        for entry in raw_entries
    )

    if parsed.get("bozo"):
        return FeedParseResult(
            items=items,
            status="partial" if items else "failed",
            parser_version=version,
            warning_code="malformed_feed",
            warning_details={
                "parser_error_type": type(parsed.get("bozo_exception")).__name__
            },
        )
    return FeedParseResult(
        items=items,
        status="success" if items else "empty",
        parser_version=version,
    )
