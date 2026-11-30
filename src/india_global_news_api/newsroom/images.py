"""Image candidates from RSS media metadata. Rights are never assumed: everything starts as 'unknown'."""
from __future__ import annotations

from typing import Any
from urllib.parse import urlsplit

_IMAGE_EXT = (".jpg", ".jpeg", ".png", ".webp", ".gif", ".avif")


def safe_http_url(value: Any) -> str | None:
    if not isinstance(value, str) or len(value) > 2_000:
        return None
    try:
        parts = urlsplit(value.strip())
    except ValueError:
        return None
    if parts.scheme.lower() not in {"http", "https"} or not parts.hostname or parts.username or parts.password:
        return None
    return value.strip()


def _int(value: Any) -> int | None:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    return number if 0 < number < 20_000 else None


def extract_image_candidates(raw_payload: Any, *, item_url: str | None, publisher: str) -> list[dict[str, Any]]:
    """Return image references found in the retained feed entry (media:content, thumbnails, enclosures)."""
    if not isinstance(raw_payload, dict):
        return []
    found: list[dict[str, Any]] = []

    def add(url: Any, width: Any = None, height: Any = None) -> None:
        clean = safe_http_url(url)
        if clean and all(clean != f["image_url"] for f in found):
            found.append({
                "image_url": clean, "width": _int(width), "height": _int(height),
                "provider": f"rss-media:{publisher}"[:120], "attribution": publisher,
                "source_page_url": safe_http_url(item_url),
            })

    for entry in raw_payload.get("media_content") or []:
        if isinstance(entry, dict) and (
            str(entry.get("medium", "")).lower() == "image"
            or str(entry.get("type", "")).lower().startswith("image/")
            or str(entry.get("url", "")).lower().split("?")[0].endswith(_IMAGE_EXT)
        ):
            add(entry.get("url"), entry.get("width"), entry.get("height"))
    for entry in raw_payload.get("media_thumbnail") or []:
        if isinstance(entry, dict):
            add(entry.get("url"), entry.get("width"), entry.get("height"))
    for entry in list(raw_payload.get("enclosures") or []) + [
        link for link in raw_payload.get("links") or [] if isinstance(link, dict) and link.get("rel") == "enclosure"
    ]:
        if isinstance(entry, dict) and str(entry.get("type", "")).lower().startswith("image/"):
            add(entry.get("href") or entry.get("url"))
    return found
