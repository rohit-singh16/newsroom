"""HTTP-level acceptance run on PostgreSQL: directory -> permissions -> polling -> story -> cluster ->
three agents -> QA -> edit -> approve -> publish -> reader. Ollama is a mock endpoint; the agents are real CrewAI."""
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime

import httpx
import pytest
from sqlalchemy import func, select

from india_global_news_api.api.routes.studio import _editor_password_hash
from india_global_news_api.core.config import Settings
from india_global_news_api.db.models import (
    AIDraftVersion, EditorialEditorProfile, NewsSource, NewsSourceSector, PublishedArticle,
)
from india_global_news_api.main import create_app
from india_global_news_api.newsroom.directory_sync import sync_directory
from india_global_news_api.newsroom.settings_store import set_setting
from india_global_news_api.newsroom.worker import Worker
from india_global_news_api.rss.fetch import FetchResult
from tests.pg.helpers import AUTO_ARTICLE, AUTO_RESEARCH, AUTO_TEXTS, FINANCE_TEXTS, MockOllama


class Fetcher:
    def __init__(self, texts):
        self.texts, self.calls = texts, []

    async def fetch(self, feed_url, *, etag=None, last_modified=None):
        self.calls.append(feed_url)
        headline, summary = self.texts[feed_url]
        stamp = format_datetime(datetime.now(timezone.utc) - timedelta(minutes=20))
        xml = (f'<?xml version="1.0"?><rss version="2.0" xmlns:media="http://search.yahoo.com/mrss/"><channel><title>t</title><item>'
               f"<title>{headline}</title><link>{feed_url}/story</link><guid>{feed_url}-g1</guid><description>{summary}</description>"
               f'<pubDate>{stamp}</pubDate><media:thumbnail url="https://img.example/{abs(hash(feed_url)) % 9999}.jpg" width="640" height="360"/></item></channel></rss>').encode()
        return FetchResult("body", 200, xml, "application/rss+xml", None, None, feed_url)


async def _image_ok(url):
    return True, "ok"


async def _pick_sources(factory, sector, names):
    async with factory() as s:
        rows = (await s.execute(
            select(NewsSource).join(NewsSourceSector, NewsSourceSector.source_id == NewsSource.id)
            .where(NewsSourceSector.sector_slug == sector, NewsSource.source_kind.in_(("publisher", "trade-press")))
            .order_by(NewsSource.code))).scalars().all()
        chosen, seen = [], set()
        for src in rows:
            if src.publisher_key not in seen:
                seen.add(src.publisher_key)
                chosen.append(src)
            if len(chosen) == len(names):
                break
        for src, name in zip(chosen, names):
            src.name = name
        await s.commit()
        return [(src.id, src.feed_url, src.publisher_key) for src in chosen]


async def _run_sector(editor, csrf, factory, worker, fetcher_texts, sector, names, mock_label):
    chosen = await _pick_sources(factory, sector, names)
    texts = {}
    for (sid, url, key), (_, headline, summary) in zip(chosen, fetcher_texts):
        texts[url] = (headline, summary)
        grant = await editor.post(f"/api/v1/studio/newsroom/sources/{sid}/permission", headers={"X-CSRF-Token": csrf}, json={
            "permission_status": "approved", "environment_scope": "local", "enabled": True,
            "reference": f"ACCEPTANCE-{mock_label}-source-permission", "reason": "acceptance run, local only"})
        assert grant.status_code == 200, grant.text
        own = await editor.post(f"/api/v1/studio/newsroom/publishers/{key}/ownership", headers={"X-CSRF-Token": csrf}, json={
            "ownership_status": "verified", "reference": f"ACCEPTANCE-{mock_label}-ownership-check"})
        assert own.status_code == 200, own.text
    worker.fetcher_factory = lambda: Fetcher(texts)
    for sid, url, key in chosen:
        queued = await editor.post("/api/v1/studio/newsroom/poll", headers={"X-CSRF-Token": csrf}, json={"source_id": str(sid), "sector_slug": sector})
        assert queued.status_code == 202
    while await worker.run_once():
        pass
    return chosen


@pytest.mark.asyncio
async def test_full_newsroom_acceptance_two_sectors_over_http(pg_factory):
    finance_mock = MockOllama()
    auto_mock = MockOllama(research=AUTO_RESEARCH, article=AUTO_ARTICLE)
    try:
        async with pg_factory() as s:
            await sync_directory(s)
            # This acceptance run exercises the manual accept -> generate -> publish path.
            await set_setting(s, "auto_generate_eligible_stories", False, actor="acceptance-test")
            s.add(EditorialEditorProfile(identity="acceptance-editor", role="editor", password_hash=_editor_password_hash("accept-editor-password"),
                                         adult_eligibility_status="self_declared_18_or_older", adult_declaration_at=datetime.now(timezone.utc),
                                         created_at=datetime.now(timezone.utc)))
            await s.commit()
        settings = Settings(_env_file=None, app_env="local", editorial_editor_identity="acceptance-editor",
                            editorial_session_secret="acceptance-session-secret-with-32-bytes!", reader_session_secret="r" * 40,
                            ai_ollama_base_url=f"http://127.0.0.1:{finance_mock.port}", ai_model="qwen3:4b-instruct")
        app = create_app(settings)
        app.state.session_factory = pg_factory
        app.state.reader_publish_locks = {}
        app.state.image_checker = _image_ok
        worker = Worker(pg_factory, settings, worker_id="acceptance-worker")
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as editor, \
                httpx.AsyncClient(transport=transport, base_url="http://testserver") as reader, \
                httpx.AsyncClient(transport=transport, base_url="http://testserver") as other_reader, \
                httpx.AsyncClient(transport=transport, base_url="http://testserver") as anon:
            login = await editor.post("/api/v1/studio/auth/login", json={"password": "accept-editor-password"})
            assert login.status_code == 200
            csrf = login.json()["csrf_token"]
            H = {"X-CSRF-Token": csrf}

            # 1-3: all 60 sectors, feeds assigned, permissions conservative by default
            sectors = (await editor.get("/api/v1/studio/newsroom/sectors")).json()["sectors"]
            assert len(sectors) == 60
            finance = next(x for x in sectors if x["slug"] == "finance-banking")
            assert finance["feeds"] >= 10 and finance["enabled_feeds"] == 0
            overview = (await editor.get("/api/v1/studio/newsroom/overview")).json()
            assert overview["sources_total"] == 557 and overview["sources_enabled"] == 0

            # 4-7: polling brings in observations; a three-publisher story appears in the Finance room
            await _run_sector(editor, csrf, pg_factory, worker, FINANCE_TEXTS, "finance-banking",
                              ["Economic Times", "The Hindu BusinessLine", "Mint"], "finance")
            room = (await editor.get("/api/v1/studio/newsroom/sectors/finance-banking/room")).json()
            assert len(room["incoming"]) == 3 and room["requirement"]["min_independent_publishers"] == 3
            story = next(c for c in room["candidates"] if c["items"] == 3)
            assert story["status"] == "eligible" and story["independent"] == 3

            # generation is refused before the editor accepts the cluster; double click does not duplicate
            assert (await editor.post(f"/api/v1/studio/newsroom/candidates/{story['id']}/generate", headers=H, json={})).status_code == 409
            accepted = await editor.post(f"/api/v1/studio/newsroom/candidates/{story['id']}/accept", headers=H, json={"reason": "Same Bajaj Finance warrant announcement"})
            assert accepted.status_code == 200 and accepted.json()["status"] == "accepted"
            first = await editor.post(f"/api/v1/studio/newsroom/candidates/{story['id']}/generate", headers=H, json={})
            again = await editor.post(f"/api/v1/studio/newsroom/candidates/{story['id']}/generate", headers=H, json={})
            assert first.status_code == 202 and again.status_code == 202 and first.json()["job_id"] == again.json()["job_id"]

            # 8-10: the three agents run through the worker; every agent has real, separate records
            while await worker.run_once():
                pass
            assert finance_mock.calls == ["research", "writer", "editor"]
            runs = (await editor.get("/api/v1/studio/newsroom/runs?sector_slug=finance-banking")).json()["runs"]
            assert len(runs) == 1 and runs[0]["status"] == "ready_for_review"
            detail = (await editor.get(f"/api/v1/studio/newsroom/runs/{runs[0]['id']}")).json()
            core_agents = detail["agents"][:3]
            assert [a["status"] for a in core_agents] == ["SUCCEEDED"] * 3
            assert all(a["output"] and a["model"] == "qwen3:4b-instruct" and a["duration_ms"] is not None for a in core_agents)
            assert [a["status"] for a in detail["agents"][3:]] == ["NOT STARTED"] * 2
            assert detail["sector_profile"]["code"] == "IGS-08" and detail["independence"]["independent"] == 3
            assert detail["qa_source"] == "latest_draft" and detail["qa"]["outcome"] == "PASS"

            # 11-13: claims verified against evidence, quality breakdown computed, image candidates carry no assumed rights
            draft_id = runs[0]["draft_id"]
            review = (await editor.get(f"/api/v1/studio/newsroom/drafts/{draft_id}")).json()
            assert review["qa_outcome"] == "PASS" and review["breakdown"]["evidence_coverage_percent"] == 100
            assert review["claims"] and all(c["status"] == "verified" and c["evidence"] for c in review["claims"])
            assert any("explicit human approval" in b.lower() for b in review["publish_blockers"])
            candidate_image = review["images"][0]
            assert candidate_image["rights_status"] == "unknown"
            # an unknown-rights image cannot be selected without recording the basis
            assert (await editor.post(f"/api/v1/studio/newsroom/images/{candidate_image['id']}/select", headers=H, json={"rights_status": "licensed", "rights_reference": "short"})).status_code == 422
            selected = await editor.post(f"/api/v1/studio/newsroom/images/{candidate_image['id']}/select", headers=H, json={
                "rights_status": "publisher_permitted", "rights_reference": "Publisher syndication terms, ref ACCEPT-1", "attribution": "Economic Times"})
            assert selected.status_code == 200 and selected.json()["qa_outcome"] == "PASS"

            # 14: the editor edits; deterministic QA is re-run on the new text
            bad = await editor.put(f"/api/v1/studio/articles/{draft_id}", headers=H, json={
                "title": review["headline"], "markdown": review["markdown"] + "\n\nAnalysts expect the stock to gain 12 percent.", "change_note": "test unsupported edit"})
            assert bad.status_code == 200
            blocked = (await editor.get(f"/api/v1/studio/newsroom/drafts/{draft_id}")).json()
            assert blocked["qa_outcome"] in {"NEEDS_REVISION", "REJECT"} and blocked["approval_blockers"]
            rejected_approval = await editor.post(f"/api/v1/studio/articles/{draft_id}/review", headers=H, json={"decision": "approve", "rationale": "should be refused"})
            assert rejected_approval.status_code == 409
            fixed = await editor.put(f"/api/v1/studio/articles/{draft_id}", headers=H, json={
                "title": review["headline"], "markdown": review["markdown"], "change_note": "removed unsupported sentence"})
            assert fixed.status_code == 200
            ok = (await editor.get(f"/api/v1/studio/newsroom/drafts/{draft_id}")).json()
            assert ok["qa_outcome"] == "PASS" and not ok["approval_blockers"] and len(ok["revisions"]) == 3

            # unapproved drafts never reach readers
            assert (await anon.get("/api/v1/public/articles")).json()["total"] == 0

            # 15: explicit approval, then explicit publish
            approve = await editor.post(f"/api/v1/studio/articles/{draft_id}/review", headers=H, json={"decision": "approve", "rationale": "Checked all three source reports."})
            assert approve.status_code == 200, approve.text
            publish = await editor.post(f"/api/v1/studio/articles/{draft_id}/publish-reader", headers=H)
            assert publish.status_code == 200, publish.text
            slug = publish.json()["slug"] if "slug" in publish.json() else (await anon.get("/api/v1/public/articles")).json()["articles"][0]["slug"]
            published_overview = (await editor.get("/api/v1/studio/newsroom/overview")).json()
            assert published_overview["drafts_awaiting_review"] == 0
            assert published_overview["articles_published_total"] == 1
            assert published_overview["sectors_total"] == len(sectors)
            finance_row = next(x for x in (await editor.get("/api/v1/studio/newsroom/sectors")).json()["sectors"] if x["slug"] == "finance-banking")
            assert finance_row["drafts_for_review"] == 0 and finance_row["published"] == 1

            # 16-18: reader selects Finance and sees the article with sources, image and AI-assisted label
            signup = await reader.post("/api/v1/reader/signup", json={"email": "finance.reader@example.org", "password": "a-long-reader-password", "adult_declaration": True})
            assert signup.status_code in (200, 201), signup.text
            rcsrf = signup.json().get("csrf_token") or (await reader.post("/api/v1/reader/login", json={"email": "finance.reader@example.org", "password": "a-long-reader-password"})).json()["csrf_token"]
            prefs = await reader.put("/api/v1/reader/preferences", headers={"X-CSRF-Token": rcsrf}, json={"sector_slugs": ["finance-banking", "technology", "automotive-electric-vehicles"]})
            assert prefs.status_code == 200, prefs.text
            feed = (await reader.get("/api/v1/reader/feed")).json()["articles"]
            assert [a["slug"] for a in feed] == [slug]
            card = feed[0]
            assert card["ai_assisted"] is True and card["summary"] and card["image"]["attribution"] == "Economic Times"
            article = (await anon.get(f"/api/v1/public/articles/{slug}")).json()
            assert len(article["attribution"]) >= 3 and article["image"]["url"].startswith("https://")
            page = await anon.get(f"/articles/{slug}")
            assert page.status_code == 200 and "AI-ASSISTED ARTICLE" in page.text and "Image: Economic Times" in page.text
            by_sector = lambda sl: anon.get("/api/v1/public/articles", params={"sector": sl})
            assert (await by_sector("finance-banking")).json()["total"] == 1 and (await by_sector("technology")).json()["total"] == 0

            # a reader who did not choose Finance does not get it
            await other_reader.post("/api/v1/reader/signup", json={"email": "tech.reader@example.org", "password": "a-long-reader-password", "adult_declaration": True})
            login2 = await other_reader.post("/api/v1/reader/login", json={"email": "tech.reader@example.org", "password": "a-long-reader-password"})
            await other_reader.put("/api/v1/reader/preferences", headers={"X-CSRF-Token": login2.json()["csrf_token"]}, json={"sector_slugs": ["technology"]})
            assert (await other_reader.get("/api/v1/reader/feed")).json()["articles"] == []

            # 19: repeat in another sector with different agents' content
            finance_mock.close()
            app.state.settings = settings.model_copy(update={"ai_ollama_base_url": f"http://127.0.0.1:{auto_mock.port}"})
            worker.settings = app.state.settings
            await _run_sector(editor, csrf, pg_factory, worker, AUTO_TEXTS, "automotive-electric-vehicles",
                              ["Auto Ledger", "Drive Courier", "Wheels Post"], "auto")
            auto_room = (await editor.get("/api/v1/studio/newsroom/sectors/automotive-electric-vehicles/room")).json()
            auto_story = next(c for c in auto_room["candidates"] if c["items"] == 3)
            assert auto_story["status"] == "eligible"
            assert (await editor.post(f"/api/v1/studio/newsroom/candidates/{auto_story['id']}/accept", headers=H, json={"reason": "Same Nova EV launch"})).status_code == 200
            assert (await editor.post(f"/api/v1/studio/newsroom/candidates/{auto_story['id']}/generate", headers=H, json={})).status_code == 202
            while await worker.run_once():
                pass
            auto_draft = (await editor.get("/api/v1/studio/newsroom/drafts?sector_slug=automotive-electric-vehicles")).json()["drafts"][0]
            assert auto_draft["qa_outcome"] == "PASS", auto_draft
            assert (await editor.post(f"/api/v1/studio/articles/{auto_draft['id']}/review", headers=H, json={"decision": "approve", "rationale": "Checked the three reports."})).status_code == 200
            assert (await editor.post(f"/api/v1/studio/articles/{auto_draft['id']}/publish-reader", headers=H)).status_code == 200
            assert (await by_sector("automotive-electric-vehicles")).json()["total"] == 1 and (await by_sector("finance-banking")).json()["total"] == 1
            both = (await reader.get("/api/v1/reader/feed")).json()["articles"]
            assert {a["sector_slug"] for a in both} == {"finance-banking", "automotive-electric-vehicles"}

            # no duplicate articles from re-polled duplicates; nothing auto-published beyond the two approved ones
            async with pg_factory() as s:
                assert await s.scalar(select(func.count()).select_from(PublishedArticle)) == 2
                assert await s.scalar(select(func.count()).select_from(AIDraftVersion)) == 2
            final_overview = (await editor.get("/api/v1/studio/newsroom/overview")).json()
            assert final_overview["articles_approved"] == 2
            assert final_overview["articles_published_total"] == 2
            assert final_overview["drafts_awaiting_review"] == 0
    finally:
        finance_mock.close()
        auto_mock.close()
