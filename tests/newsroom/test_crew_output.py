import json

import httpx

from india_global_news_api.newsroom import crew
from india_global_news_api.newsroom.generation import _diagnostic_agent_error, _error_code
from india_global_news_api.newsroom.profiles import get_profile
from india_global_news_api.newsroom.qa import EvidenceItem


def _evidence():
    return [EvidenceItem(
        index=1,
        rss_item_id="rss-1",
        publisher="Example Finance",
        publisher_key="example.com",
        url="https://example.com/story/1",
        headline="Bank considers overseas borrowing",
        summary="The lender is weighing a borrowing of up to USD 175 million.",
        published_text="20 November 2026",
    )]


def test_evidence_block_includes_rss_source_metadata():
    block = crew.evidence_block(_evidence())

    assert "Publisher: Example Finance" in block
    assert "Headline: Bank considers overseas borrowing" in block
    assert "Summary: The lender is weighing a borrowing of up to USD 175 million." in block
    assert "Source URL: https://example.com/story/1" in block
    assert "Published: 20 November 2026" in block


def test_article_parser_accepts_json_inside_fence_and_surrounding_text():
    raw = "Here is the result:\n```json\n" + json.dumps({
        "headline": "Bank weighs overseas borrowing",
        "summary": "The lender is considering a funding option.",
        "body": ["The bank is weighing a borrowing. [1]", "It has not made a final decision. [1]"],
    }) + "\n```\nDone."

    parsed = crew.parse_article(raw)

    assert parsed["headline"] == "Bank weighs overseas borrowing"
    assert parsed["summary"] == "The lender is considering a funding option."
    assert parsed["body"] == "The bank is weighing a borrowing. [1]\n\nIt has not made a final decision. [1]"


def test_article_parser_strips_trailing_citations_from_headline():
    raw = (
        "HEADLINE: Bank weighs overseas borrowing [1].\n"
        "SUMMARY: The lender is considering a funding option [1].\n"
        "BODY:\nThe bank is weighing a borrowing. [1]\n\nIt has not made a final decision. [1]"
    )

    parsed = crew.parse_article(raw)

    assert parsed["headline"] == "Bank weighs overseas borrowing"
    assert parsed["summary"] == "The lender is considering a funding option [1]."
    assert parsed["body"].endswith("final decision. [1]")


def test_research_parser_accepts_structured_source_facts():
    raw = "```json\n" + json.dumps({
        "event": "The lender is considering an overseas borrowing.",
        "facts": [{"source": 1, "fact": "The amount could reach USD 175 million."}],
        "entities": ["Bank of Maharashtra"],
    }) + "\n```"

    parsed = crew.parse_research(raw)

    assert parsed["event"].startswith("The lender")
    assert "[1]" in parsed["facts"]
    assert "USD 175 million" in parsed["facts"]


def test_editor_parser_accepts_json_and_normalizes_verdict():
    parsed = crew.parse_editor(json.dumps({
        "verdict": "NEEDS_REVISION",
        "unsupported": ["A claim without a source."],
        "contradictions": "none",
        "corrections": "Remove the unsupported claim.",
        "headline_accurate": "YES",
        "reasoning": "One statement needs evidence.",
    }))

    assert parsed["verdict"] == "NEEDS_REVISION"
    assert parsed["unsupported_lines"] == ["A claim without a source."]


def test_writer_uses_one_format_only_repair_for_unparseable_output(monkeypatch):
    outputs = [
        "I could not follow the requested article schema.",
        "```json\n" + json.dumps({
            "headline": "Bank weighs overseas borrowing",
            "summary": "The lender is considering a funding option.",
            "body": "The bank is weighing a borrowing. [1]\n\nIt has not made a final decision. [1]",
        }) + "\n```",
    ]
    prompts = []

    def kickoff(**kwargs):
        prompts.append(kwargs["description"])
        return outputs.pop(0)

    monkeypatch.setattr(crew, "_kickoff", kickoff)
    result = crew.run_writer(
        _evidence(),
        {"event": "The bank is weighing a borrowing.", "facts": "[1] Amount up to USD 175 million."},
        get_profile("finance-banking"),
        settings=object(),
        model="qwen3:4b-instruct",
        llm=object(),
    )

    assert result.parsed["headline"] == "Bank weighs overseas borrowing"
    assert result.inference_calls == 2
    assert result.initial_parse_error
    assert result.initial_output == "I could not follow the requested article schema."
    assert "formatting repair only" in prompts[1]
    assert "Do not add, infer" in prompts[1]
    assert len(prompts) == 2


def test_ollama_http_error_detail_is_actionable_and_sanitized():
    request = httpx.Request("POST", "http://ollama.local/api/chat")
    response = httpx.Response(500, json={"error": "model load failed; token=secret-value"}, request=request)
    error = httpx.HTTPStatusError("Server error '500 Internal Server Error'", request=request, response=response)

    detail = _diagnostic_agent_error(error)

    assert _error_code(error) == "ollama_server_error"
    assert "model load failed" in detail
    assert "token=[redacted]" in detail
    assert "secret-value" not in detail
