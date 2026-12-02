from india_global_news_api.newsroom.profiles import get_profile
from india_global_news_api.newsroom.qa import ArticleInput, EvidenceItem, run_qa

EVIDENCE = [
    EvidenceItem(1, "a", "Economic Times", "et", "https://et.example/1",
                 "Bajaj Finance board approves warrants worth Rs 5,799 crore for promoter group",
                 "Bajaj Finance said its board approved a preferential issue of warrants worth Rs 5,799 crore to the promoter group on 10 November 2026."),
    EvidenceItem(2, "b", "The Hindu BusinessLine", "hbl", "https://hbl.example/2",
                 "Bajaj Finance proposes preferential warrant issue to promoters",
                 "The non-banking lender plans to raise Rs 5,799 crore through warrants, with promoter entities as subscribers, the company said."),
    EvidenceItem(3, "c", "Mint", "mint", "https://mint.example/3",
                 "Bajaj Finance warrant issue: what promoters will pay",
                 "Promoters of Bajaj Finance will subscribe to warrants totalling Rs 5,799 crore, according to the exchange filing."),
]
GOOD_BODY = (
    "Bajaj Finance has cleared a plan to issue warrants worth Rs 5,799 crore to its promoter group, "
    "according to Economic Times [1]. The company's board approved the preferential issue on 10 November 2026 [1].\n\n"
    "The Hindu BusinessLine reported that the lender intends to raise the money through warrants, with promoter entities "
    "as the subscribers [2]. Mint added that the promoters will subscribe to the warrants in line with an exchange filing [3]. "
    "The lender will issue the warrants to promoter entities as part of the Rs 5,799 crore raise [2]."
)
GOOD = ArticleInput("Bajaj Finance board clears Rs 5,799 crore warrant issue for promoters",
                    "Bajaj Finance plans to issue warrants worth Rs 5,799 crore to its promoter group, three outlets reported.",
                    GOOD_BODY, "PASS")


def _run(article=GOOD, independent=3, **kw):
    return run_qa(article, EVIDENCE, get_profile("finance-banking"), independent_count=independent,
                  required_publishers=3, **kw)


def test_clean_article_passes_with_real_breakdown():
    report = _run()
    failed = [(c.name, c.detail) for c in report.checks if c.status == "fail"]
    assert report.outcome == "PASS", failed
    assert report.breakdown["evidence_coverage_percent"] == 100
    assert report.breakdown["unsupported_claims"] == 0
    assert all(c.status == "verified" for c in report.claims)


def test_citation_markers_in_headline_and_summary_are_not_counted_as_numbers():
    cited = ArticleInput(GOOD.headline + " [1]", GOOD.summary + " [2]", GOOD_BODY, "PASS")
    report = _run(cited)
    failed = [(c.name, c.detail) for c in report.checks if c.status == "fail"]
    assert report.outcome == "PASS", failed
    checks = {c.name: c for c in report.checks}
    assert checks["numerical_verification"].metric["unsupported_numbers"] == []
    assert checks["headline_accuracy"].status == "pass"
    assert checks["headline_accuracy"].metric["unsupported_numbers"] == []


def test_invented_number_and_unsupported_claim_block_publication():
    bad = ArticleInput(GOOD.headline, GOOD.summary,
        GOOD_BODY + "\n\nAnalysts expect the stock to gain 12 percent after the announcement.", "PASS")
    report = _run(bad)
    names = {c.name for c in report.checks if c.status == "fail"}
    assert {"numerical_verification", "evidence_coverage"} <= names
    assert report.outcome in {"NEEDS_REVISION", "REJECT", "HOLD"} and report.outcome != "PASS"
    assert report.breakdown["unsupported_claims"] >= 1


def test_model_pass_verdict_cannot_rescue_a_bad_article():
    bad = ArticleInput(GOOD.headline, GOOD.summary, "Short text with no evidence." , "PASS")
    assert _run(bad).outcome != "PASS"


def test_model_reject_verdict_can_only_worsen():
    worse = ArticleInput(GOOD.headline, GOOD.summary, GOOD_BODY, "REJECT")
    assert _run(worse).outcome == "REJECT"


def test_insufficient_independent_publishers_forces_hold():
    report = _run(independent=2)
    assert report.outcome == "HOLD"
    assert next(c for c in report.checks if c.name == "independent_publishers").detail.startswith("2 of 3")


def test_fabricated_quote_and_foreign_url_are_rejected():
    bad = ArticleInput(GOOD.headline, GOOD.summary,
        GOOD_BODY + ' The chairman said "this is the biggest deal in our history by far" (https://fake.example/x).', "PASS")
    report = _run(bad)
    assert report.outcome == "REJECT"
    names = {c.name for c in report.checks if c.status == "fail"}
    assert {"quotation_accuracy", "source_urls_valid"} <= names


def test_copied_wording_over_seven_words_fails():
    copied = ArticleInput(GOOD.headline, GOOD.summary,
        "Bajaj Finance said its board approved a preferential issue of warrants worth Rs 5,799 crore to the promoter group "
        "according to Economic Times. The Hindu BusinessLine and Mint also reported on the issue of warrants today.\n\nMore context follows here "
        "in a second paragraph that restates what the three outlets said without adding any new facts or figures at all.", "PASS")
    report = _run(copied)
    assert next(c for c in report.checks if c.name == "copied_wording").status == "fail"


BANK_EVIDENCE = [
    EvidenceItem(1, "a", "Hindu BusinessLine - Money & Banking", "hbl", "https://example.invalid/1",
                 "Karnataka Bank appoints Udaya Kumar Hebbar as MD and CEO",
                 "Hebbar brings over four decades of banking experience, having held senior roles at Corporation Bank, "
                 "ICICI Bank, Barclays India and CreditAccess Grameen", ""),
    EvidenceItem(2, "b", "ET BFSI - Latest Stories", "et", "https://example.invalid/2",
                 "Karnataka Bank appoints Udaya Kumar Hebbar as MD & CEO",
                 "The Board has appointed the former CreditAccess Grameen chief as Additional Director for three years, "
                 "following RBI approval dated November 16.", ""),
]
BANK_BODY = (
    "Karnataka Bank announced that Udaya Kumar Hebbar will take over as Managing Director and Chief Executive Officer, "
    "highlighting his more than four decades of experience at institutions including Corporation Bank, ICICI Bank, "
    "Barclays India and CreditAccess Grameen [1]. The bank's board also named Hebbar as an Additional Director for a "
    "three-year term, a move that received approval from the Reserve Bank of India on November 16 [2].\n\n"
    "The appointment follows the board's decision to appoint him as an Additional Director for three years and the "
    "regulator's approval of the leadership change, the bank said [2]."
)


def test_role_titles_and_regulator_expansions_are_not_unsupported_names():
    report = run_qa(ArticleInput("Karnataka Bank names Udaya Kumar Hebbar as MD and CEO",
                                 "Karnataka Bank appointed Udaya Kumar Hebbar as its Managing Director and CEO.",
                                 BANK_BODY, "PASS"),
                    BANK_EVIDENCE, get_profile("finance-banking"), independent_count=2,
                    required_publishers=1, coverage_mode="local_demo")
    check = next(c for c in report.checks if c.name == "entity_consistency")
    assert check.status == "pass", check.metric


def test_proper_noun_lists_are_not_treated_as_copied_prose():
    report = run_qa(ArticleInput("Karnataka Bank names Udaya Kumar Hebbar as MD and CEO",
                                 "Karnataka Bank appointed Udaya Kumar Hebbar as its Managing Director and CEO.",
                                 BANK_BODY, "PASS"),
                    BANK_EVIDENCE, get_profile("finance-banking"), independent_count=2,
                    required_publishers=1, coverage_mode="local_demo")
    check = next(c for c in report.checks if c.name == "copied_wording")
    assert check.status == "pass", check.metric


def test_attribution_to_known_publishers_is_verified_from_provenance():
    body = BANK_BODY + "\n\nThis leadership change was reported by both Hindu BusinessLine and ET BFSI."
    report = run_qa(ArticleInput("Karnataka Bank names Udaya Kumar Hebbar as MD and CEO",
                                 "Karnataka Bank appointed Udaya Kumar Hebbar as its Managing Director and CEO.",
                                 body, "PASS"),
                    BANK_EVIDENCE, get_profile("finance-banking"), independent_count=2,
                    required_publishers=1, coverage_mode="local_demo")
    attribution = next(c for c in report.claims if c.text.startswith("This leadership change"))
    assert attribution.status == "verified"
    assert attribution.detail["attribution_only"] is True


def test_attribution_to_an_unknown_publisher_remains_unsupported():
    body = BANK_BODY + "\n\nThis leadership change was reported by Reuters."
    report = run_qa(ArticleInput("Karnataka Bank names Udaya Kumar Hebbar as MD and CEO",
                                 "Karnataka Bank appointed Udaya Kumar Hebbar as its Managing Director and CEO.",
                                 body, "PASS"),
                    BANK_EVIDENCE, get_profile("finance-banking"), independent_count=2,
                    required_publishers=1, coverage_mode="local_demo")
    attribution = next(c for c in report.claims if c.text.startswith("This leadership change"))
    assert attribution.status == "unsupported"


def test_html_is_unsafe_and_sector_rules_flag_investment_advice():
    html = ArticleInput(GOOD.headline, GOOD.summary, GOOD_BODY + "\n\n<script>alert(1)</script>", "PASS")
    assert _run(html).outcome == "REJECT"
    advice = ArticleInput(GOOD.headline, GOOD.summary, GOOD_BODY + "\n\nThe stock now has a buy rating according to Mint [3].", "PASS")
    assert next(c for c in _run(advice).checks if c.name == "sector_compliance").status == "fail"


def test_unreported_disagreement_is_flagged():
    report = _run(conflicts=["5799|crore vs 5000|crore"])
    assert next(c for c in report.checks if c.name == "contradiction_handling").status == "fail"


def test_single_source_is_explicitly_not_corroborated():
    report = run_qa(GOOD, EVIDENCE[:1], get_profile("finance-banking"),
                    independent_count=1, required_publishers=1, coverage_mode="single_source")
    assert next(c for c in report.checks if c.name == "independent_publishers").status == "pass"
    disclosure = next(c for c in report.checks if c.name == "coverage_disclosure")
    assert disclosure.status == "warn"
    assert "not independently corroborated" in disclosure.detail.lower()


def test_two_publisher_coverage_is_disclosed_as_limited():
    report = run_qa(GOOD, EVIDENCE[:2], get_profile("finance-banking"),
                    independent_count=2, required_publishers=2, coverage_mode="limited_corroboration")
    assert next(c for c in report.checks if c.name == "independent_publishers").status == "pass"
    disclosure = next(c for c in report.checks if c.name == "coverage_disclosure")
    assert disclosure.status == "warn"
    assert "fewer than the default three" in disclosure.detail.lower()


def test_local_demo_never_claims_independent_corroboration():
    report = run_qa(GOOD, EVIDENCE, get_profile("finance-banking"),
                    independent_count=1, required_publishers=3, coverage_mode="local_demo")
    independence = next(c for c in report.checks if c.name == "independent_publishers")
    assert independence.status == "warn" and independence.blocking is False
    disclosure = next(c for c in report.checks if c.name == "coverage_disclosure")
    assert disclosure.status == "warn"
    assert "local demonstration" in disclosure.detail.lower()
    assert report.outcome == "PASS"


TECH_EVIDENCE = [
    EvidenceItem(1, "t1", "Economic Times", "et", "https://et.example/t1",
                 "Infosys launches cybersecurity platform for enterprises",
                 "Infosys said its new cybersecurity platform helps enterprise customers detect threats in cloud environments."),
    EvidenceItem(2, "t2", "Mint", "mint", "https://mint.example/t2",
                 "Infosys expands cloud security offerings",
                 "The software services company said the platform is available to enterprise customers."),
    EvidenceItem(3, "t3", "The Hindu BusinessLine", "hbl", "https://hbl.example/t3",
                 "Infosys adds enterprise cybersecurity tools",
                 "Infosys announced the cybersecurity platform on 12 November 2026."),
]
TECH_ARTICLE = ArticleInput(
    "Infosys launches cybersecurity platform for enterprises",
    "Infosys has launched a cybersecurity platform for enterprise cloud customers, three outlets reported.",
    (
        "Infosys has launched a cybersecurity platform for enterprise customers, according to Economic Times [1]. "
        "The software services company said the platform helps detect threats in cloud environments [1].\n\n"
        "Mint reported that the offering is available to enterprise customers [2]. The Hindu BusinessLine said "
        "Infosys announced the platform on 12 November 2026 [3]."
    ),
    "PASS",
)


def _tech_relevance(article: ArticleInput):
    return next(
        c for c in run_qa(
            article, TECH_EVIDENCE, get_profile("technology"),
            independent_count=3, required_publishers=3,
        ).checks
        if c.name == "sector_relevance"
    )


def test_sector_relevance_keeps_a_genuine_technology_story_and_finance_story():
    assert _tech_relevance(TECH_ARTICLE).status == "pass"
    finance = next(c for c in _run().checks if c.name == "sector_relevance")
    assert finance.status == "pass"


def test_sector_relevance_rejects_a_market_wrap_for_technology():
    market = ArticleInput(
        "Sensex slumps 500 points, Nifty below 25,250 amid profit booking",
        "Information technology stocks were among the losers as the benchmark indices fell.",
        (
            "The Sensex fell 500 points and the Nifty closed below 25,250, according to Mint [1]. "
            "Infosys and TCS shares declined as technology stocks weakened [2].\n\n"
            "Market participants booked profits after a recent rally [3]."
        ),
        "PASS",
    )
    check = _tech_relevance(market)
    assert check.status == "fail" and check.blocking is True
    assert "market/index" in check.detail.lower()


def test_sector_relevance_rejects_technology_led_lending_for_technology():
    lending = ArticleInput(
        "India Ratings upgrades Kissht's lending arm to IND A",
        "The rating action follows a technology-led lending model.",
        (
            "India Ratings upgraded the lending arm of Kissht, according to The Hindu BusinessLine [1]. "
            "The rating reflects the lender's technology-led underwriting model [1].\n\n"
            "The agency also considered the company's funding profile [2]."
        ),
        "PASS",
    )
    check = _tech_relevance(lending)
    assert check.status == "fail" and check.blocking is True
    assert "headline or summary" in check.detail.lower()


def test_sector_relevance_rejects_banking_software_glitch_stories_for_technology():
    stories = (
        (
            "JPMorgan Chase software glitch delays transactions, may affect other banks",
            "A software glitch at JPMorgan Chase delayed transactions and affected online banking "
            "customers at several US banks, according to reports.",
        ),
        (
            "What to know about the online banking delays affecting major US banks",
            "Customers at major US banks faced online banking delays after a software glitch at "
            "JPMorgan Chase, the reports said.",
        ),
    )
    for headline, summary in stories:
        article = ArticleInput(
            headline,
            summary,
            (
                f"{summary} The reports describe customer impact and bank operations [1].\n\n"
                "They do not name a vendor, product or platform as the story's subject [2]."
            ),
            "PASS",
        )
        check = _tech_relevance(article)
        assert check.status == "fail" and check.blocking is True
        assert "finance/banking incident" in check.detail.lower()
