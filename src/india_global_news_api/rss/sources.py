from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class SourceCandidate:
    code: str
    name: str
    feed_url: str
    source_type: str
    terms_url: str
    permission_status: str
    permission_notes: str
    enabled: bool
    environment_scope: str
    source_tags: tuple[str, ...]
    language: str
    country: str
    sector_slugs: tuple[str, ...]
    category: str
    polling_interval_minutes: int | None
    maximum_article_age_days: int | None
    reliability_tier: str
    article_extraction_permission_status: str = "unknown"
    article_text_retention_permission_status: str = "unknown"


# These are the user-supplied live-feed candidates. They are not the missing
# founder-approved inventory, and none is marked as production-approved.
SOURCE_CANDIDATES: tuple[SourceCandidate, ...] = (
    SourceCandidate(
        code="pib_press_releases",
        name="Press Information Bureau — English Press Releases",
        feed_url="https://www.pib.gov.in/RssMain.aspx?ModId=6&Lang=1&Regid=3&reg=3",
        source_type="official_press_release_feed",
        terms_url="https://www.pib.gov.in/ContentPage.aspx?lang=2&menuid=20&reg=48",
        permission_status="development_testing_only",
        permission_notes=(
            "User-authorized local feed-ingestion testing only. PIB copyright policy "
            "requires prominent source acknowledgement and excludes third-party material. "
            "No external publication or broader commercial reuse is authorized here."
        ),
        enabled=True,
        environment_scope="local",
        source_tags=("government", "press-release"),
        language="en",
        country="IN",
        sector_slugs=("government-public-policy",),
        category="press_release",
        polling_interval_minutes=None,
        maximum_article_age_days=None,
        reliability_tier=None,
    ),
    SourceCandidate(
        code="rbi_press_releases",
        name="Reserve Bank of India — Press Releases",
        feed_url="https://rbi.org.in/pressreleases_rss.xml",
        source_type="official_press_release_feed",
        terms_url="https://www.rbi.org.in/Commonman/English/Currency/Scripts/Disclaimer.aspx",
        permission_status="development_testing_only",
        permission_notes=(
            "User-authorized local feed-ingestion testing only. The linked RBI disclaimer "
            "does not establish RSS or commercial reuse rights; rights review is required "
            "before broader use. No external publication is authorized here."
        ),
        enabled=True,
        environment_scope="local",
        source_tags=("government", "central-bank", "press-release"),
        language="en",
        country="IN",
        sector_slugs=("finance-banking",),
        category="press_release",
        polling_interval_minutes=None,
        maximum_article_age_days=None,
        reliability_tier=None,
    ),
    SourceCandidate(
        code="indian_express_india",
        name="The Indian Express — India",
        feed_url="https://indianexpress.com/section/india/feed/",
        source_type="newsroom_rss",
        terms_url="https://indianexpress.com/rss/",
        permission_status="pending_license_review",
        permission_notes=(
            "Disabled pending written permission and review of RSS/commercial-use terms."
        ),
        enabled=False,
        environment_scope="none",
        source_tags=("newsroom", "india"),
        language="en",
        country="IN",
        sector_slugs=(),
        category="india",
        polling_interval_minutes=None,
        maximum_article_age_days=None,
        reliability_tier=None,
    ),
    SourceCandidate(
        code="bbc_news",
        name="BBC News",
        feed_url="https://feeds.bbci.co.uk/news/rss.xml",
        source_type="newsroom_rss",
        terms_url=(
            "https://downloads.bbc.co.uk/usingthebbc/"
            "bbc_terms_of_use_31March2022english.pdf"
        ),
        permission_status="pending_license_review",
        permission_notes=(
            "Disabled pending permission for business use and review of applicable feed "
            "and metadata terms."
        ),
        enabled=False,
        environment_scope="none",
        source_tags=("newsroom", "world"),
        language="en",
        country="GB",
        sector_slugs=(),
        category="world",
        polling_interval_minutes=None,
        maximum_article_age_days=None,
        reliability_tier=None,
    ),
    SourceCandidate(
        code="guardian_india",
        name="The Guardian — India",
        feed_url="https://www.theguardian.com/world/india/rss",
        source_type="newsroom_rss",
        terms_url="https://www.theguardian.com/help/terms-of-service",
        permission_status="pending_license_review",
        permission_notes=(
            "Disabled pending written permission and review of restrictions on automated, "
            "AI-related, and commercial use."
        ),
        enabled=False,
        environment_scope="none",
        source_tags=("newsroom", "india"),
        language="en",
        country="GB",
        sector_slugs=(),
        category="india",
        polling_interval_minutes=None,
        maximum_article_age_days=None,
        reliability_tier=None,
    ),
)

SOURCE_CANDIDATES_BY_CODE = {source.code: source for source in SOURCE_CANDIDATES}
