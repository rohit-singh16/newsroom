"""Benchmark a configured provider on a fixed evidence set: speed, format compliance and QA outcome.

Never downloads models. The same real agents and deterministic QA used in production are run, so
the numbers reflect what each provider can actually do in this newsroom."""
from __future__ import annotations

import time
from typing import Any

from india_global_news_api.newsroom import crew, providers
from india_global_news_api.newsroom.profiles import get_profile
from india_global_news_api.newsroom.qa import ArticleInput, EvidenceItem, run_qa

BENCH_EVIDENCE = [
    EvidenceItem(1, "b1", "Economic Times", "et", "https://example.invalid/1",
                 "Bajaj Finance board approves warrants worth Rs 5,799 crore for promoter group",
                 "Bajaj Finance said its board approved a preferential issue of warrants worth Rs 5,799 crore to the promoter group on 10 November 2026.",
                 "10 November 2026"),
    EvidenceItem(2, "b2", "The Hindu BusinessLine", "hbl", "https://example.invalid/2",
                 "Bajaj Finance proposes preferential warrant issue to promoters",
                 "The non-banking lender plans to raise Rs 5,799 crore through warrants, with promoter entities as subscribers, the company said.",
                 "10 November 2026"),
    EvidenceItem(3, "b3", "Mint", "mint", "https://example.invalid/3",
                 "Bajaj Finance warrant issue: what promoters will pay",
                 "Promoters of Bajaj Finance will subscribe to warrants totalling Rs 5,799 crore, according to the exchange filing.",
                 "10 November 2026"),
]


def benchmark_model(settings, model: str, provider: str | None = None) -> dict[str, Any]:
    profile = get_profile("finance-banking")
    provider = provider or settings.ai_provider
    row: dict[str, Any] = {
        "provider": provider, "model": model, "agents": {}, "qa_outcome": None, "error": None
    }
    started = time.time()
    try:
        # Construction is inside the guarded block so a missing key or a
        # disabled fallback is reported instead of crashing the CLI.
        llm = crew.build_llm(settings, model, provider)
        research = crew.run_research(BENCH_EVIDENCE, profile, settings, model, llm=llm)
        row["agents"]["research_analyst"] = {"ms": research.duration_ms, "format_ok": True}
        writer = crew.run_writer(BENCH_EVIDENCE, research.parsed, profile, settings, model, llm=llm)
        row["agents"]["staff_writer"] = {"ms": writer.duration_ms, "format_ok": True}
        editor = crew.run_editor(BENCH_EVIDENCE, writer.parsed, profile, settings, model, llm=llm)
        row["agents"]["fact_checking_editor"] = {"ms": editor.duration_ms, "format_ok": True, "verdict": editor.parsed["verdict"]}
        art = writer.parsed
        report = run_qa(ArticleInput(art["headline"], art["summary"], art["body"], editor.parsed["verdict"]),
                        BENCH_EVIDENCE, profile, independent_count=3, required_publishers=3)
        row["qa_outcome"] = report.outcome
        row["failed_checks"] = [c.name for c in report.checks if c.status == "fail"]
        row["evidence_coverage_percent"] = report.breakdown["evidence_coverage_percent"]
    except crew.AgentOutputError as error:
        row["error"] = providers.redact_secrets(f"format: {error}", settings)
    except Exception as error:  # noqa: BLE001
        row["error"] = providers.redact_secrets(f"{type(error).__name__}: {error}", settings)
    row["total_seconds"] = round(time.time() - started, 1)
    return row
