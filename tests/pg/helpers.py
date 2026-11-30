"""Shared fixtures for PostgreSQL newsroom tests: a mock Ollama server and story seeding."""
from __future__ import annotations

import json
import threading
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from uuid import uuid4

from india_global_news_api.core.config import Settings
from india_global_news_api.db.models import (
    NewsSource, NewsSourceSector, PollRun, PublisherOrganization, RSSItem, Sector,
)

RESEARCH = """EVENT: Bajaj Finance's board approved a preferential issue of warrants worth Rs 5,799 crore to its promoter group.
FACTS:
- [1] Bajaj Finance said its board approved a preferential issue of warrants worth Rs 5,799 crore on 10 November 2026.
- [2] The non-banking lender plans to raise Rs 5,799 crore through warrants with promoter entities as subscribers.
- [3] Promoters will subscribe to the warrants totalling Rs 5,799 crore according to the exchange filing.
ENTITIES: Bajaj Finance, promoter group
NUMBERS: Rs 5,799 crore [1][2][3]
DATES: 10 November 2026 [1]
PUBLISHER_COMPARISON: All three outlets report the same amount; one gives the board approval date.
DISAGREEMENTS: none
MISSING: pricing of the warrants and conversion timing
CONFIDENCE: high
ANGLE: Promoter group warrant issue"""

GOOD_ARTICLE = """HEADLINE: Bajaj Finance board clears Rs 5,799 crore warrant issue for promoters
SUMMARY: Bajaj Finance plans to issue warrants worth Rs 5,799 crore to its promoter group, three outlets reported.
BODY:
Bajaj Finance has cleared a plan to issue warrants worth Rs 5,799 crore to its promoter group, according to Economic Times [1]. The company's board approved the preferential issue on 10 November 2026 [1].

The Hindu BusinessLine reported that the lender intends to raise the money through warrants, with promoter entities as the subscribers [2]. Mint added that the promoters will subscribe to the warrants in line with an exchange filing [3]. The lender will issue the warrants to promoter entities as part of the Rs 5,799 crore raise [2]."""

EDITOR_PASS = """VERDICT: PASS
UNSUPPORTED: none
CONTRADICTIONS: none
CORRECTIONS: none
HEADLINE_ACCURATE: YES
REASONING: Every sentence maps to the three reports."""


class MockOllama:
    """OpenAI-compatible endpoint standing in for Ollama on loopback (tests only)."""

    def __init__(self, mode: str = "good", models=("qwen3:4b-instruct",), research=None, article=None, editor=None):
        self.mode, self.models, self.calls = mode, list(models), []
        self.writer_calls = 0
        self.research_text, self.article_text, self.editor_text = research or RESEARCH, article or GOOD_ARTICLE, editor or EDITOR_PASS
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _send(self, payload):
                body = json.dumps(payload).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                self._send({"models": [{"name": m} for m in owner.models]})

            def do_POST(self):
                request = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))))
                system = " ".join(m["content"] for m in request["messages"] if m["role"] == "system")
                if "Research Analyst" in system:
                    agent, text = "research", owner.research_text
                elif "Staff Writer" in system:
                    agent = "writer"
                    owner.writer_calls += 1
                    text = owner.article_text
                    if owner.mode == "unsupported":
                        text += " Analysts expect the stock to gain 12 percent after the announcement."
                    if owner.mode == "bad_format":
                        text = "Sure! Here is a nice article about the warrants for you."
                    if owner.mode == "bad_revision":
                        text = ("Sure! Here is a nice article about the warrants for you."
                                if owner.writer_calls > 1 else
                                owner.article_text + " Analysts expect the stock to gain 12 percent after the announcement.")
                else:
                    agent = "editor"
                    text = owner.editor_text
                owner.calls.append(agent)
                self._send({"id": "x", "object": "chat.completion", "created": 1, "model": request["model"],
                            "choices": [{"index": 0, "message": {"role": "assistant", "content": text}, "finish_reason": "stop"}],
                            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}})

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def settings(self, **extra) -> Settings:
        return Settings(_env_file=None, app_env="local", ai_provider="ollama",
                        ai_fallback_provider="none",
                        ai_ollama_base_url=f"http://127.0.0.1:{self.port}",
                        ai_model="qwen3:4b-instruct", ai_model_timeout_seconds=60, **extra)

    def close(self):
        self.server.shutdown()


ORGS = [  # key, display name, headline, summary
    ("economictimes.example", "Economic Times",
     "Bajaj Finance board approves warrants worth Rs 5,799 crore for promoter group",
     "Bajaj Finance said its board approved a preferential issue of warrants worth Rs 5,799 crore to the promoter group on 10 November 2026."),
    ("hbl.example", "The Hindu BusinessLine",
     "Bajaj Finance proposes preferential warrant issue to promoters",
     "The non-banking lender plans to raise Rs 5,799 crore through warrants, with promoter entities as subscribers, the company said."),
    ("mint.example", "Mint",
     "Bajaj Finance warrant issue: what promoters will pay",
     "Promoters of Bajaj Finance will subscribe to warrants totalling Rs 5,799 crore, according to the exchange filing."),
    ("capitalpost.example", "Capital Post",
     "Bajaj Finance promoter warrants of Rs 5,799 crore draw attention",
     "Bajaj Finance promoter warrants worth Rs 5,799 crore were cleared by the board, the lender said."),
]


async def seed_story(factory, *, org_count=3, verified=True, sector="finance-banking", org_type="publisher",
                     ownership_group=None, spread_minutes=10):
    """Create sector, verified orgs, enabled local-dev sources and matching RSS items. Returns source ids."""
    now = datetime.now(timezone.utc)
    async with factory() as session:
        if await session.get(Sector, sector) is None:
            session.add(Sector(slug=sector, display_name="Banking & Financial Services", definition="x",
                               active=True, taxonomy_version="v2-directory", directory_code="IGS-08"))
            await session.flush()
        ids = []
        for n, (key, name, headline, summary) in enumerate(ORGS[:org_count]):
            session.add(PublisherOrganization(
                key=key, display_name=name, org_type=org_type, registrable_domain=key,
                ownership_group=ownership_group, ownership_status="verified" if verified else "unverified"))
            await session.flush()
            source = NewsSource(
                code=f"test_{key}", name=name, feed_url=f"https://{key}/feed", source_type="newsroom_rss",
                permission_status="development_testing_only", enabled=True, environment_scope="local",
                source_tags=[], health_status="healthy", publisher_key=key, feed_url_normalized=f"{key}/feed",
                maximum_article_age_days=7)
            session.add(source)
            await session.flush()
            session.add(NewsSourceSector(source_id=source.id, sector_slug=sector, mapping_status="reviewed",
                                         provenance="test", reviewed_by="test", reviewed_at=now))
            poll = PollRun(source_id=source.id, trigger="test", status="succeeded", feed_url=source.feed_url, started_at=now)
            session.add(poll)
            await session.flush()
            payload = {"media_thumbnail": [{"url": f"https://{key}/img.jpg", "width": "640", "height": "360"}]} if n == 0 else {}
            session.add(RSSItem(
                source_id=source.id, poll_run_id=poll.id, feed_url=source.feed_url, item_url=f"https://{key}/story",
                guid=f"{key}-1", headline=headline, summary=summary, published_at=now - timedelta(minutes=spread_minutes * (org_count - n)),
                fetched_at=now, raw_payload=payload, dedupe_keys=[f"{key}-1"], content_hash=uuid4().hex,
                normalized_text=headline.lower(), age_policy_status="within_maximum_age", processing_eligible=True))
            ids.append(source.id)
        await session.commit()
    return ids


AUTO_RESEARCH = """EVENT: Orion Motors launched the Nova EV with a claimed 480 km range at a starting price of Rs 15.99 lakh.
FACTS:
- [1] Orion Motors said it launched the Nova EV with a claimed range of 480 km on 12 November 2026.
- [2] The Nova EV is priced from Rs 15.99 lakh.
- [3] Orion Motors enters the electric hatchback segment with the Nova EV.
ENTITIES: Orion Motors, Nova EV
NUMBERS: 480 km [1], Rs 15.99 lakh [1][2]
DATES: 12 November 2026 [1]
PUBLISHER_COMPARISON: Three outlets agree on range and price.
DISAGREEMENTS: none
MISSING: battery capacity and charging time
CONFIDENCE: high
ANGLE: Electric hatchback launch"""

AUTO_ARTICLE = """HEADLINE: Orion Motors launches Nova EV with claimed 480 km range
SUMMARY: Orion Motors has launched the Nova EV with a claimed range of 480 km, three outlets reported.
BODY:
Orion Motors has introduced its Nova EV, which carries a claimed 480 km range, according to Auto Ledger [1]. Orion Motors said the Nova EV launch took place on 12 November 2026 [1].

Drive Courier reported that the Nova EV is priced from Rs 15.99 lakh [2]. Wheels Post said Orion Motors is now in the electric hatchback segment through the Nova EV, per the launch announcement [3]. The launch announcement said the Nova EV has a claimed range of 480 km and takes Orion Motors into the electric hatchback segment [3]."""

AUTO_TEXTS = [
    ("Auto Ledger", "Orion Motors launches Nova EV with 480 km claimed range",
     "Orion Motors said it launched the Nova EV with a claimed range of 480 km and a starting price of Rs 15.99 lakh on 12 November 2026."),
    ("Drive Courier", "Orion Motors Nova EV priced from Rs 15.99 lakh",
     "The carmaker priced the Nova EV from Rs 15.99 lakh and claims a range of 480 km, the company said."),
    ("Wheels Post", "Nova EV: Orion Motors enters electric hatchback segment",
     "Orion Motors enters the electric hatchback segment with the Nova EV, which has a claimed range of 480 km, according to the launch announcement."),
]
FINANCE_TEXTS = [(o[1], o[2], o[3]) for o in ORGS[:3]]
