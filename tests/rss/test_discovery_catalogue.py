from india_global_news_api.rss.discovery import SOURCE_DISCOVERY_CATALOGUE


def test_discovery_catalogue_records_references_without_creating_pollable_feeds() -> None:
    assert len(SOURCE_DISCOVERY_CATALOGUE) >= 15
    assert all(item.direct_feed_url is None for item in SOURCE_DISCOVERY_CATALOGUE)
    assert all(item.rights_state == "PENDING_LICENSE_REVIEW" for item in SOURCE_DISCOVERY_CATALOGUE)
    assert {item.category for item in SOURCE_DISCOVERY_CATALOGUE} >= {
        "import_export_trade",
        "technology_cybersecurity",
        "healthcare_medicine_pharmaceuticals",
        "agriculture_food",
        "environment_climate",
        "sports_cricket",
    }


def test_supplied_discovery_directories_are_kept_as_references_only() -> None:
    by_code = {item.code: item for item in SOURCE_DISCOVERY_CATALOGUE}
    assert by_code["wto_news"].discovery_reference == "https://www.wto.org/english/res_e/webcas_e/rss_e.htm"
    assert by_code["noaa_updates"].discovery_reference == "https://www.noaa.gov/rss-feeds"
    assert by_code["fda_medwatch"].direct_feed_url is None
