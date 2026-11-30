from __future__ import annotations

from india_global_news_api.rss.sources import SOURCE_CANDIDATES_BY_CODE


def test_registered_feed_urls_match_only_the_user_supplied_candidates() -> None:
    expected = {
        "pib_press_releases": "https://www.pib.gov.in/RssMain.aspx?ModId=6&Lang=1&Regid=3&reg=3",
        "rbi_press_releases": "https://rbi.org.in/pressreleases_rss.xml",
        "indian_express_india": "https://indianexpress.com/section/india/feed/",
        "bbc_news": "https://feeds.bbci.co.uk/news/rss.xml",
        "guardian_india": "https://www.theguardian.com/world/india/rss",
    }

    assert {code: candidate.feed_url for code, candidate in SOURCE_CANDIDATES_BY_CODE.items()} == expected


def test_permission_and_enabled_states_match_the_requested_scope() -> None:
    pib = SOURCE_CANDIDATES_BY_CODE["pib_press_releases"]
    rbi = SOURCE_CANDIDATES_BY_CODE["rbi_press_releases"]
    assert pib.permission_status == rbi.permission_status == "development_testing_only"
    assert pib.enabled and rbi.enabled
    assert pib.environment_scope == rbi.environment_scope == "local"
    assert pib.sector_slugs == ("government-public-policy",)
    assert rbi.sector_slugs == ("finance-banking",)

    for code in ("indian_express_india", "bbc_news", "guardian_india"):
        source = SOURCE_CANDIDATES_BY_CODE[code]
        assert source.permission_status == "pending_license_review"
        assert source.enabled is False
        assert source.environment_scope == "none"
        assert source.sector_slugs == ()
