from __future__ import annotations

from datetime import datetime, timezone

import pytest

from india_global_news_api.rss.parser import FeedParseError, parse_rss


def test_parses_rss_fields_and_preserves_raw_entry() -> None:
    # Synthetic parser fixture only; this is never registered or presented as live news.
    body = b"""<?xml version="1.0" encoding="UTF-8"?>
    <rss version="2.0"><channel><title>Example feed</title><item>
      <guid>release-42</guid>
      <title>Actual supplied headline</title>
      <link>https://publisher.example/story/42</link>
      <pubDate>Mon, 26 Oct 2026 09:30:00 GMT</pubDate>
      <description>&lt;p&gt;A short source summary.&lt;/p&gt;</description>
    </item></channel></rss>"""

    result = parse_rss(body, summary_limit=100)

    assert result.status == "success"
    assert result.parser_version
    assert len(result.items) == 1
    item = result.items[0]
    assert item.guid == "release-42"
    assert item.headline == "Actual supplied headline"
    assert item.item_url == "https://publisher.example/story/42"
    assert item.published_at == datetime(2026, 10, 26, 9, 30, tzinfo=timezone.utc)
    assert item.summary == "A short source summary."
    assert item.raw_payload["id"] == "release-42"


def test_valid_empty_feed_is_not_reported_as_parse_failure() -> None:
    result = parse_rss(b"<rss version='2.0'><channel><title>Empty</title></channel></rss>")

    assert result.status == "empty"
    assert result.items == ()
    assert result.warning_code is None


def test_malformed_feed_fails_without_inventing_an_item() -> None:
    with pytest.raises(FeedParseError) as error:
        parse_rss(b"not an RSS or Atom document")

    assert error.value.code == "malformed_feed"
    assert "headline" not in error.value.details


def test_missing_publication_timestamp_stays_unknown() -> None:
    result = parse_rss(
        b"<rss version='2.0'><channel><item><title>Undated</title></item></channel></rss>"
    )

    assert result.items[0].published_at is None
