from india_global_news_api.newsroom.publishers import (
    OrgView, build_org_spec, evaluate_independence, publisher_key_for,
)


def test_subdomains_of_one_masthead_share_a_key_and_mastheads_share_a_group():
    assert publisher_key_for("https://infra.economictimes.indiatimes.com")[0] == "economictimes.indiatimes.com"
    assert publisher_key_for("https://auto.economictimes.indiatimes.com")[0] == "economictimes.indiatimes.com"
    assert publisher_key_for("https://timesofindia.indiatimes.com")[0] == "timesofindia.indiatimes.com"
    et = build_org_spec("https://economictimes.indiatimes.com", {"publisher"}, "Economic Times - Markets")
    toi = build_org_spec("https://timesofindia.indiatimes.com", {"publisher"}, "Times of India")
    assert et.ownership_group == toi.ownership_group == "times-group"
    assert et.ownership_status == "likely"  # never 'verified' automatically


def _org(key, org_type="publisher", group=None, status="verified"):
    return OrgView(key, org_type, group, status)


def test_independence_counts_groups_not_feeds():
    result = evaluate_independence(
        [_org("a.com"), _org("b.com"), _org("et", group="times"), _org("toi", group="times"), _org("c.com")],
        required=3, require_verified=True,
    )
    assert result.independent_count == 4 and result.meets_requirement
    assert set(result.qualifying_groups) == {"a.com", "b.com", "times", "c.com"}


def test_unverified_government_aggregator_and_unknown_do_not_count():
    result = evaluate_independence(
        [_org("a.com"), _org("b.com", status="unverified"), _org("rbi.org.in", "regulator"),
         _org("agg.com", "aggregator"), None],
        required=3, require_verified=True,
    )
    assert result.independent_count == 1 and not result.meets_requirement
    reasons = " | ".join(e["reason"] for e in result.excluded)
    assert "ownership not verified" in reasons and "primary source" in reasons
    assert "aggregators never count" in reasons and "no publisher organization" in reasons


def test_threshold_is_configurable_and_verified_requirement_can_be_relaxed():
    orgs = [_org("a.com", status="unverified"), _org("b.com", status="unverified")]
    assert not evaluate_independence(orgs, required=2, require_verified=True).meets_requirement
    assert evaluate_independence(orgs, required=2, require_verified=False).meets_requirement
