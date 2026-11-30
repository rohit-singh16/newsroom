from india_global_news_api.newsroom.generation import _bound_evidence_text, render_markdown
from india_global_news_api.newsroom.qa import EvidenceItem
from india_global_news_api.newsroom.requalify import split_markdown


def test_single_source_markdown_has_non_corroboration_disclosure():
    rendered = render_markdown("A headline summary", "Article body [1].", coverage_mode="single_source")
    assert "Single-source reporting" in rendered
    assert "not independently corroborated" in rendered
    assert rendered.endswith("Article body.")


def test_limited_corroboration_markdown_has_disclosure():
    rendered = render_markdown("A headline summary", "Article body.", coverage_mode="limited_corroboration")
    assert "Limited corroboration" in rendered
    assert "default three independent publishers" in rendered


def test_multi_source_markdown_does_not_get_a_fallback_label():
    rendered = render_markdown("A headline summary", "Article body.", coverage_mode="multi_source")
    assert "Coverage note" not in rendered


def test_evidence_budget_truncates_summaries_without_losing_source_identity_or_headlines():
    evidence = [
        EvidenceItem(1, "rss-1", "Publisher One", "publisher-one", "https://one.example/story",
                     "First source headline", "A" * 500, "20 November 2026"),
        EvidenceItem(2, "rss-2", "Publisher Two", "publisher-two", "https://two.example/story",
                     "Second source headline", "B" * 500, "20 November 2026"),
    ]

    bounded = _bound_evidence_text(evidence, max_characters=100)

    assert sum(len(item.headline) + len(item.summary) for item in bounded) <= 100
    assert [item.headline for item in bounded] == [item.headline for item in evidence]
    assert [item.url for item in bounded] == [item.url for item in evidence]
    assert [item.publisher for item in bounded] == [item.publisher for item in evidence]
    assert all(0 < len(item.summary) < 500 for item in bounded)


def test_split_markdown_skips_local_demo_disclosure():
    rendered = render_markdown("Summary [1].", "First body paragraph [1].\n\nSecond body paragraph [2].", coverage_mode="local_demo")
    summary, body = split_markdown(rendered)
    assert summary == "Summary [1]."
    assert body == "First body paragraph.\n\nSecond body paragraph."


def test_split_markdown_skips_coverage_note_disclosure():
    rendered = render_markdown("Summary.", "Body one.\n\nBody two.", coverage_mode="single_source")
    summary, body = split_markdown(rendered)
    assert summary == "Summary."
    assert body == "Body one.\n\nBody two."
