# IGEN Newsroom: operations guide (build of 2026-11-14)

This guide covers what was added to turn the existing platform into the sector newsroom: 60 canonical sectors,
independent-publisher rules, durable polling, three CrewAI agents on local Qwen, deterministic QA, editor review and the
sector-based reader. Everything extends the existing FastAPI app, tables and Studio; there is no second application.

## 1. What exists now

| Area | What it does | Where |
|---|---|---|
| Directory onboarding | Loads the canonical 60 sectors, 566 URLs (557 after collapsing 9 near-duplicate URLs) and all 853 sector-feed assignments. Shared feeds are one source with several sector mappings. Google News backups are never onboarded. New sources are **disabled, permission `unknown`, scope `none`**. | `newsroom/directory_sync.py` |
| Publisher organizations | Every feed belongs to a publisher organization. Subdomains of one masthead share a key; ownership groups collapse further; **nothing counts as independent until an administrator verifies ownership**. | `newsroom/publishers.py`, Studio > Source directory |
| Independence rule | Default **3** verified independent publishers (admin setting). Government/regulator/association feeds are primary sources, aggregators never count, suspected syndication collapses to one. | `evaluate_independence` |
| Durable jobs | PostgreSQL job table with leases, retries/backoff, dedupe and crash recovery. Scheduler enqueues polls only; **generation is never triggered by new RSS items**. | `newsroom/jobs.py`, `worker.py` |
| Story queue | Related observations from different publishers are grouped (headline/summary/entity/number matching, conflicting figures flagged). An editor accepts a story, which records a real cluster through the existing cluster service. | `newsroom/matching.py`, `candidates.py` |
| 60 sector profiles | One agent framework, 60 profiles (topics, entities, regulators, terminology, claim rules, editorial rules, forbidden phrases). The profile used is stored on each run. | `newsroom/profiles.py` |
| Three agents | Research Analyst, Staff Writer, Fact-Checking Copy Editor (real CrewAI agents through Ollama's OpenAI-compatible endpoint on loopback). Each agent's input reference, output, model, duration, attempts and errors are stored separately. Per-agent models: `AI_MODEL_RESEARCH`, `AI_MODEL_WRITER`, `AI_MODEL_EDITOR`. | `newsroom/crew.py`, `generation.py` |
| Deterministic QA | Computed checks (not model opinions): publisher diversity, claim-to-evidence support, numbers, dates, entities, quotations, URLs, copied wording (max 7 words in a row), duplicates, markup, headline accuracy, sector rules, disagreement handling, readability, image provenance. Outcomes PASS / NEEDS_REVISION / HOLD / REJECT; the editor agent's verdict can only make the outcome worse. | `newsroom/qa.py` |
| Human review | Existing approve/publish flow, generalised to all sectors. Publishing needs QA PASS, verified claims, current-revision human approval, an `approved` source permission whose scope matches the environment, and an explicit publish action. Editing re-runs QA. | `studio.py` (gates), `newsroom/requalify.py` |
| Images | Candidates come from RSS media metadata with rights `unknown`. An editor must record the rights basis and reference; the link is checked (public address, image content type) before use. Only selected images with recorded rights reach readers. | `newsroom/images.py`, newsroom API |
| Reader | 60 searchable sectors, preferences for up to 60, personalised feed, AI-assisted label, summaries, image with attribution, source list, related stories, dark mode. Local-demo records are hidden unless `LOCAL_DEMO_ENABLED=true`. | `reader.py`, `reader.js` |
| Studio | New sections 05-09: Newsroom desk (60 sector rooms), Draft review, Agent monitor, Source directory & permissions, Operations & audit. | `web/assets/newsroom.js` |
| Security | Rate limiting on logins and Studio writes, append-only audit events, audited permission and ownership changes (reference required), CSRF on all mutations (existing), SSRF-safe feed fetcher (existing). | `core/ratelimit.py`, `audit.py` |

## 2. Upgrading your database (do these in order; nothing here runs automatically)

Migration `0012_newsroom_platform` is additive. It adds tables (`app_settings`, `publisher_organizations`,
`source_permission_events`, `audit_events`, `job_runs`, `story_candidates`, `story_candidate_items`, `article_qa_checks`,
`article_images`) and nullable columns on `sectors`, `news_sources`, `ai_workflow_runs`, `ai_draft_versions`,
`ai_draft_claims`; it widens one CHECK constraint (a strict superset). No row is changed except
`news_sources.feed_url_normalized`, which is backfilled. Revision id is 23 characters (limit 32).

IMPORTANT: `alembic` reads `DATABASE_URL` from `.env`, which points at the DEVELOPMENT database (port 55433). Always set
`$env:DATABASE_URL` explicitly when you mean the test database.

```powershell
cd D:\IndiaGlobalNewsPlatform
# 1. Read-only: where are you, and what SQL would run?
.\.venv\Scripts\python.exe -m alembic current
.\.venv\Scripts\python.exe -m alembic upgrade --sql 0011_perm_provider_evidence:0012_newsroom_platform

# 2. Backup the dev database (container name from your setup)
New-Item -ItemType Directory -Force backups | Out-Null
docker exec india-global-news-local-postgres-1 pg_dump -U newsops -Fc india_global_news > backups\before_0012.dump

# 3. Apply to the ISOLATED test database first
$env:DATABASE_URL = "postgresql+asyncpg://<user>:<password>@127.0.0.1:55434/igen_pgtest"
.\.venv\Scripts\python.exe -m alembic upgrade head
Remove-Item Env:DATABASE_URL

# 4. After you are satisfied, apply to dev (uses .env)
.\.venv\Scripts\python.exe -m alembic upgrade head
```
Rollback: `alembic downgrade 0011_perm_provider_evidence` drops only the objects 0012 created (their rows are lost); the
`pg_dump` backup is the real safety net. The test suite exercises upgrade, downgrade and re-upgrade.

## 3. Running the tests

```powershell
.\.venv\Scripts\python.exe -m pytest tests --ignore=tests\pg        # SQLite/mocked suite
$env:IGEN_PG_TEST_URL = "postgresql+asyncpg://<user>:<password>@127.0.0.1:55434/igen_pgtest"
.\.venv\Scripts\python.exe -m pytest tests\pg                       # PostgreSQL integration + acceptance
```
`tests/pg/conftest.py` refuses any URL that is not `127.0.0.1` + database `igen_pgtest`, refuses port 55433, builds the
schema with Alembic (never `create_all`) and truncates tables only inside `igen_pgtest`. Without `IGEN_PG_TEST_URL` the
PostgreSQL tests are skipped. The PostgreSQL tests use a mock Ollama endpoint; use section 6 for real Qwen.

## 4. First run

```powershell
# .env additions (optional per-agent models; defaults to AI_MODEL)
# AI_MODEL_RESEARCH=qwen3:4b-instruct
# AI_MODEL_WRITER=qwen3:4b-instruct-32k
# AI_MODEL_EDITOR=qwen3:4b-instruct

.\.venv\Scripts\python.exe -m india_global_news_api.newsroom sync-directory --actor "you@igen"
# optional, after you decide the sector mapping: hides the 8 provisional sectors that have no canonical code (rows kept)
# .\.venv\Scripts\python.exe -m india_global_news_api.newsroom sync-directory --actor "you@igen" --retire-provisional --reason "..."
.\.venv\Scripts\python.exe -m india_global_news_api.newsroom check-ollama

# terminal 1: API (Studio and reader)
.\.venv\Scripts\python.exe -m uvicorn india_global_news_api.main:app --reload
# terminal 2: worker + scheduler
.\.venv\Scripts\python.exe -m india_global_news_api.newsroom run
```
In the Studio (http://127.0.0.1:8000/studio):
1. **Source directory & permissions**: choose a sector, then for each feed you may legitimately use, set permission with an
   authorization reference. `development_testing_only` allows local polling/AI; publication additionally needs
   `approved` with scope `local` or `any` (a local-only approval never publishes outside a local environment).
   Unknown permission is never treated as permission.
2. In the same screen, **verify publisher ownership** (and ownership group where outlets share an owner). Until then no outlet
   counts toward the three-publisher rule. Candidate groups were pre-filled as "likely" from general knowledge; they are
   NOT verified.
3. **Newsroom desk**: open a sector room. Polls run on the schedule (default every 30 min per source, change in
   Operations > settings) or use "Poll now". Stories appear in the room with their publisher count.
4. Inspect a story, **Accept cluster**, then **Generate article**. Watch the **Agent monitor**.
5. **Draft review**: read the QA breakdown, claim/evidence mapping, images; edit if needed; **Approve**; then
   **Publish to reader** (confirmation required). Readers see it under its sector.

## 5. Behaviour you should know

- A story with fewer than the required verified independent publishers stays in the room as "awaiting coverage"; the
  missing count is shown. The threshold is an admin setting (PRD default 3); it is never lowered silently.
- Model failures (Ollama down, model missing, bad format, timeout) create a visible failed run and a retryable job;
  nothing is published and no agent is shown as run unless it ran. Malformed output is retried once, then fails.
- If the worker dies mid-job, the lease expires and another worker resumes the job (tested).
- Re-polled items are stored as duplicate observations and never produce a second story or article; generation uses an
  idempotency key per story revision.
- Rate limits: 30 auth attempts/minute and 240 Studio writes/minute per client (`RATE_LIMIT_AUTH_PER_MINUTE`,
  `RATE_LIMIT_WRITE_PER_MINUTE`, 0 disables).
- The Studio remains a local-only, single configured-editor workspace (existing design). Multi-user roles are not enforced.

## 6. Verifying with real Qwen (not done in this build; needs your machine)

```powershell
.\.venv\Scripts\python.exe -m india_global_news_api.newsroom benchmark-models --models qwen3:4b-instruct-32k qwen3:4b-instruct qwen2.5:3b-instruct qwen3:4b
```
It runs the three real agents and the QA engine on a fixed Finance evidence set per installed model (never downloads) and
prints per-agent duration, format success and QA outcome. Choose per-agent models from that output. Expect small models to
fail QA sometimes: that is the gate working.

## 7. Known limits of this build

- Not verified against a real Ollama/Qwen or live feeds here; all agent tests use a mock OpenAI-compatible endpoint with the real
  CrewAI agents. Quality of real Qwen output is unmeasured.
- No image download/optimisation/thumbnail generation and no AI illustration generation; image links are checked and rights recorded.
- Story matching is deterministic (tokens, entities, numbers), not embedding-based.
- Syndication is only detected as near-identical text; wire copy with rewritten text is not detectable.
- Ownership groups beyond the domain key are unverified until you verify them.
- The reader and Studio JavaScript pass syntax checks and API-level tests; they were not exercised in a real browser.
- Scheduled polling is per-process; run one scheduler.
