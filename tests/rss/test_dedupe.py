from __future__ import annotations

from uuid import uuid4

from india_global_news_api.rss.dedupe import (
    ExistingItemIdentity,
    decide_dedupe,
    normalize_url,
    sha256_text,
)


def test_url_identity_removes_tracking_and_normalizes_host() -> None:
    assert normalize_url(
        "HTTPS://Example.org/story?id=7&utm_source=feed#paragraph"
    ) == "https://example.org/story?id=7"


def test_guid_url_and_content_signals_are_reported() -> None:
    existing_id = uuid4()
    candidates = [
        ExistingItemIdentity(
            id=existing_id,
            guid="guid-1",
            normalized_url="https://news.example/story/1",
            content_hash="unused",
            normalized_text="old text",
        )
    ]

    by_guid = decide_dedupe(
        guid="guid-1",
        item_url="https://different.example/story",
        headline="Different headline",
        summary="Different summary",
        candidates=candidates,
    )
    by_url = decide_dedupe(
        guid="guid-2",
        item_url="https://news.example/story/1?utm_medium=rss",
        headline="Different headline",
        summary="Different summary",
        candidates=candidates,
    )
    by_content = decide_dedupe(
        guid=None,
        item_url=None,
        headline="Same headline",
        summary="Same summary",
        candidates=[
            ExistingItemIdentity(
                id=existing_id,
                guid=None,
                normalized_url=None,
                content_hash=sha256_text("same headline same summary"),
                normalized_text="same headline same summary",
            )
        ],
    )

    assert by_guid.duplicate_of_id == existing_id
    assert by_guid.reasons == ("rss_guid",)
    assert by_url.duplicate_of_id == existing_id
    assert by_url.reasons == ("canonical_url",)
    assert by_content.duplicate_of_id == existing_id
    assert by_content.reasons == ("content_hash",)


def test_near_duplicate_text_is_detected_and_unmatched_item_is_new() -> None:
    existing_id = uuid4()
    original = "The central bank announced a policy update after its scheduled committee meeting. " * 3
    near_copy = original.replace("scheduled", "planned", 1)
    candidate = ExistingItemIdentity(
        id=existing_id,
        guid=None,
        normalized_url=None,
        content_hash="different-hash",
        normalized_text=original.casefold(),
    )

    near = decide_dedupe(
        guid=None,
        item_url=None,
        headline=None,
        summary=near_copy,
        candidates=[candidate],
        near_duplicate_threshold=0.95,
    )
    distinct = decide_dedupe(
        guid=None,
        item_url=None,
        headline="An unrelated local weather report",
        summary="Heavy rain is expected in several districts tomorrow.",
        candidates=[candidate],
        near_duplicate_threshold=0.95,
    )

    assert near.duplicate_of_id == existing_id
    assert near.reasons == ("near_duplicate_text",)
    assert distinct.duplicate_of_id is None
