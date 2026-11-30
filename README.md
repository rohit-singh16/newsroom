# India Global News AI NewsOps Demonstrator

Documentation for a founder and engineering-team demonstrator that proves a real, traceable news workflow can run end to end. The demonstrator is intended to show real ingestion, processing, agent executions, evidence, errors, jobs, review, and publishing integration. Decorative cards or fabricated agent activity do not satisfy the goal.

## Current status

**Current status (2026-11-01):** The RBI Qwen run remains failed/withheld after its single 420-second timeout and was not retried. The public reader and persisted reader authentication/preferences are implemented; the real PostgreSQL signup 500 was traced to an undersized adult-status column and fixed in forward migration `0008_editor_auth`. Studio now supports a password-backed local editor session and explicit editor 18+ declaration; its one-time password bootstrap is documented below. Queue draft generation invokes the existing CrewAI/Ollama workflow only for observations that pass strict source, age, processing, duplicate, and evidence gates; all current observations remain ineligible or already attempted, so no model request ran in this continuation. The public site has zero published articles and no publisher adapter. Production-approved feeds, canonical founder taxonomy, and approved MCP adapters remain unavailable. See [Implementation status](docs/IMPLEMENTATION_STATUS.md) for live counts, startup instructions, and blockers.

The founder's News Agent for RSS Mapping PDF is the source for the broader RSS requirements, but the PDF itself is not in this workspace. Its example.com feed URLs are placeholders, and no founder-approved production inventory has been supplied. The PIB and RBI URLs supplied for this phase are local-development test candidates only; the Indian Express, BBC News, and Guardian candidates are disabled pending licensing review. None is configured as a production-approved source.

**On-demand generation status (2026-11-02):** An authenticated Generate News Now path is implemented with GDELT metadata-only discovery and permission-checked openFDA/PMC evidence for Pharmaceuticals & Healthcare. OGD is inert pending a dataset-specific rights review; PIB remains disabled, and the other sectors do not yet have complete provider coverage. The additive persistence migration is authored but unapplied. No live provider request, model run, or database migration was performed for this increment. See [Implementation status](docs/IMPLEMENTATION_STATUS.md) for verified scope and limitations.

## Product modules

1. **Source registry and feed operations** — approved mapped RSS feeds, source metadata, polling schedule, maximum article age, health, and operator controls.
2. **Ingestion and raw evidence** — feedparser-based polling, retained raw RSS feed/item evidence, fetch/extraction outcomes, provenance, and source traceability.
3. **Article extraction and normalization** — Trafilatura-first extraction with optional approved fallbacks, canonical URLs, normalized content, language detection, and extraction quality signals.
4. **Identity, deduplication, and story clustering** — GUID, canonical/normalized URL, content hash, and near-duplicate detection; configurable N-day event merge window (seven-day default); separate judgments for same event, related events, and distinct events.
5. **Taxonomy and entity enrichment** — sector, category, subcategory, tags, geography, entities, and versioned taxonomy assignments with evidence and confidence.
6. **AI workflow orchestration** — bounded CrewAI workflows using Qwen through a configurable Ollama/provider adapter; explicit inputs, outputs, tool calls, versions, costs/latency where available, and errors.
7. **Evidence and editorial policy** — claim-to-source evidence, independent corroboration, attribution, conflict/uncertainty handling, sensitive-content flags, and mandatory human review.
8. **Draft and article assembly** — source-grounded clean Markdown, metadata, source coverage, evidence references, and event timeline.
9. **Review and publication integration** — verified reviewer identity and permissions, backend publication gate, idempotent publishing, receipts, retries, reconciliation, and correction/unpublish support.
10. **Jobs, operations, and observability** — dedicated scheduling/job APIs, durable PostgreSQL job records, NATS JetStream work transport, structured logs, health, failure recovery, and audit history.
11. **Demonstrator console** — temporary internal React/Next.js surface for real runs and evidence until the UI/UX team's final frontend is integrated.
12. **Platform security and scale** — least privilege, safe URL fetching, secret/privacy controls, workload separation, indexes, caching, rate limits, backup/restore, and load/security validation.

## Documentation map

- [Article extraction implementation](docs/ARTICLE_EXTRACTION_IMPLEMENTATION.md) — Stage 3 extraction permissions, bounded page fetching, attempt persistence, migration, explicit runtime command, and verification limits.
- [Product requirements](docs/PRODUCT_REQUIREMENTS.md) — scope, module requirements, provenance, and non-goals.
- [Demo scope](docs/DEMO_SCOPE.md) — one complete vertical slice, local services, run script, evidence bundle, negative cases, and exit criteria.
- [Technical architecture](docs/TECHNICAL_ARCHITECTURE.md) — proposed services, data flow, contracts, security, reliability, and scaling.
- [AI agents and MCP](docs/AI_AGENTS_AND_MCP.md) — bounded agent roles, provider adapter, tool allowlists, and execution records.
- [Reliable news and editorial policy](docs/RELIABLE_NEWS_AND_EDITORIAL_POLICY.md) — source reliability, evidence, attribution, copyright, safety, and review.
- [Implementation roadmap](docs/IMPLEMENTATION_ROADMAP.md) — staged path from traceable ingestion to an integrated demonstrator and production readiness.
- [Acceptance criteria](docs/ACCEPTANCE_CRITERIA.md) — observable proof required for the demonstrator.
- [Decision log](docs/DECISION_LOG.md) — current proposals, guardrails, and unresolved choices.
- [Implementation status](docs/IMPLEMENTATION_STATUS.md) — verified phase status, evidence IDs, blockers, and next commands.

## RSS ingestion implementation notes

See [RSS ingestion implementation](docs/RSS_INGESTION_IMPLEMENTATION.md) for the Stage 2 candidate registry, permission states, explicit local commands, data records, safety controls, and known limitations.

See [RSS source discovery catalogue](docs/SOURCE_DISCOVERY_CATALOGUE.md) for publisher discovery references. These are not registered feed URLs and remain subject to technical and licensing review.

## Requirement labels

The documentation distinguishes (1) **Founder PDF requirements** explicitly attributed to the News Agent for RSS Mapping PDF (the PDF is absent here; `example.com` entries are placeholders and the real approved feed inventory is not supplied), (2) the **later-agreed product-planning architecture target** of WordPress/MySQL or MariaDB on Server 1 and FastAPI/PostgreSQL/workers/AI on Server 2, (3) **NewsOps audit observations** reported in the supplied project brief but unverified at runtime, (4) **recommended improvements**, and (5) **unresolved decisions** requiring product, editorial, or engineering ownership.

## Immediate demonstrator outcome

The full immediate demonstrator remains the vertical slice in [Demo scope](docs/DEMO_SCOPE.md), including production-approved RSS ingestion, evidence, review, MCP, and a publisher receipt. The authorized RBI run timed out and remains failed/withheld; no article was produced and it must not be described as a successful generation. The Editorial Studio and reader routes are implemented, including persisted editing/review audit, local editor sign-in, reader signup/login, per-reader preferences, and a fail-closed generation action. No publisher adapter, production source, canonical taxonomy, or approved MCP integration is available, so public article count remains zero and no fabricated story is shown.

## Current implementation boundary

Stage 2 provides explicit local source registration and polling. Stage 3 provides separate permission-gated article extraction and review-gated cluster decisions. The AI workflow starts from a persisted RSS UUID, reads the stored headline and summary only, runs a genuine CrewAI Flow with one native Ollama structured request, and persists the run, evidence pointers, draft, claims, steps, and QA. It does not fetch article pages, download models, fall back to cloud, approve drafts, or publish. The Studio generation endpoint additionally requires a timezone-aware item date explicitly within policy, `processing_eligible=true`, canonical status, local enabled source permission, sufficient stored RSS evidence, and no previous run; it does not retry failed observations from the Studio.

Migration `0007_editorial_reader_platform` added the reader and editorial records. Migration `0008_editor_auth` corrected the adult-status column width that caused signup HTTP 500 and added an editor password verifier. The actual PostgreSQL signup/login journey was exercised in a rollback-only transaction; no reader account was left in the database. The local editor password has not been provisioned by the agent; the owner sets it once using the secure bootstrap command below. A successful live Qwen article and publisher receipt remain absent. The reader sector list is provisional and does not implement the founder-approved taxonomy.

For an existing local Stage 2 database already at revision 0002, the later operator actions for this slice are:

~~~powershell
alembic -c alembic.ini upgrade 0003_story_identity_and_events
python -m india_global_news_api.rss_cli backfill-article-identities --batch-size 500
~~~

These commands were documented but not run. They require the explicitly configured local loopback database and `APP_ENV=local`; the backfill performs no network requests.

## Run the foundation locally

These are manual commands. Compose is not started by the application, and migrations are never run at startup. Revision 0001 is the empty foundation baseline; revision 0002 adds the RSS source and polling schema.

```powershell
py -3.13 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
python -m pip install -e ".[dev]"
if (-not (Test-Path .env)) { Copy-Item .env.example .env }
docker compose config
python -m pytest tests/test_config.py tests/test_health.py tests/rss
docker compose up -d postgres
alembic -c alembic.ini upgrade head
python -m uvicorn india_global_news_api.main:app --reload
```

Compose validation, container startup, migration, source registration, live polling, and API launch are separate explicit operator actions. NATS is provisioned for future job transport; the current durable worker uses PostgreSQL jobs. To run the first actual local feed test after the installation and PostgreSQL setup above, run:

~~~powershell
python -m india_global_news_api.rss_cli register-candidates
python -m india_global_news_api.rss_cli poll --source-code pib_press_releases --confirm-live-fetch
~~~

The same command can be run with rbi_press_releases. These are real outbound requests and persist real results or failures. The Indian Express, BBC News, and Guardian sources remain disabled and permission-gated. Do not use production credentials in the local setup.

## Full local stack with Compose

`docker-compose.yml` starts PostgreSQL, NATS, a one-shot migration, the API and the newsroom worker. Ollama remains a host process. Copy `.env.example` to `.env`, replace the local placeholders, then:

```powershell
docker compose config
docker compose up -d --build
docker compose ps
docker compose exec api python scripts/bootstrap_local_editor.py
Invoke-RestMethod http://127.0.0.1:8000/health/ready
Invoke-RestMethod http://127.0.0.1:8000/health/metrics
```

Local and test environments use the in-process rate limiter; staging and production default to the shared PostgreSQL limiter. See `docs/OPERATIONS.md` for backup, restore, deployment and rollback procedures, and `docs/IMPLEMENTATION_STATUS.md` for verified status.

## Local AI runtime verification

One explicitly confirmed run was made against stored RBI observation `67767a97-8f87-40ab-ae60-8735e1707159` using `qwen3:4b-instruct`. PostgreSQL was at revision `0006_rss_ai_brief_workflows`; the source remained `development_testing_only`, age remained unknown, and processing eligibility remained false. CrewAI reached its article-manufacturing step, but Ollama did not return structured output within the configured 420-second read timeout. Run `188cdb40-ca65-4fc7-bd58-f971be5a9520` finished as `failed` after 437.8 seconds, with a persisted `withheld` draft, evidence pointers, workflow steps, and a blocking failure finding. No article body was produced, no article page was fetched, and this observation was not retried. Future defaults now allow up to 480 seconds and 768 output tokens with a shorter 150–220 word brief prompt; that change has not been live-verified.

The command below is for a later bounded run on a permitted existing observation. Do not run it again for the RBI record based solely on this verification report.

```powershell
ollama list
$env:AI_MODEL = "qwen3:4b-instruct" # set this to an exact Qwen tag already installed locally
$env:AI_RUNTIME_STARTUP_TIMEOUT_SECONDS = "120" # bounded CrewAI runtime initialization
$env:AI_MODEL_TIMEOUT_SECONDS = "480" # bounded per-step timeout for local CPU inference
$env:AI_MAX_TOKENS = "768" # bounded structured response size
$RSS_ITEM_UUID = Read-Host "Paste the UUID of an existing rss_items row"
python -m india_global_news_api.rss_cli draft-brief --rss-item-id $RSS_ITEM_UUID --confirm-local-model
```

If the Ollama service is not already running, start it in a separate terminal with `ollama serve` before running the smoke-test command.

For a gated end-to-end smoke of the current newsroom pipeline, use an already eligible candidate. The command verifies Ollama/model availability, runs one bounded generation with the configured limits, prints latency, QA outcome, claim/evidence counts, and confirms that nothing was approved or published:

```powershell
python -m india_global_news_api.newsroom check-ollama
$CANDIDATE_ID = Read-Host "Paste the UUID of an eligible story candidate"
python -m india_global_news_api.newsroom smoke-generation --candidate-id $CANDIDATE_ID --confirm-live-model
```

Use a real UUID from an existing `rss_items` row only after confirming it has a timezone-aware publication timestamp explicitly within age policy, `processing_eligible=true`, canonical observation status, permitted local source state, and enough stored RSS evidence. The command requires `APP_ENV=local`, a loopback PostgreSQL URL, and `--confirm-local-model`. If the configured model is missing, the run records failure and does not download it or use a cloud fallback. The flow checks the installed tag through `/api/tags`, makes one structured request to `/api/chat` with `think:false`, JSON-schema output and bounded tokens, then persists the draft and findings. If CrewAI initialization or Ollama inference fails, the run is recorded failed/withheld and no automatic retry, download, or cloud fallback occurs. Do not use the failed RBI observation again. The direct AI run is not an RSS poll and never fetches an article page.

## Local Editorial Studio and reader app

The Studio signs in with a local editor password; its UI does not ask for API tokens. Keep `EDITORIAL_SESSION_SECRET`, `READER_SESSION_SECRET`, and all legacy API tokens in the ignored `.env`; values are never returned to the browser. Configure `EDITORIAL_EDITOR_IDENTITY` in `.env` if it is not already set. The editor account is not created automatically and no adult declaration is assumed.

Apply migrations and start the API from PowerShell:

```powershell
.\.venv\Scripts\python.exe -m alembic -c alembic.ini upgrade head
.\.venv\Scripts\python.exe -m uvicorn india_global_news_api.main:app --host 127.0.0.1 --port 8000
```

For first editor use, from the project root run `.\.venv\Scripts\python.exe scripts\bootstrap_local_editor.py`; choose and confirm the password in its secure prompts. The command stores a salted PBKDF2 verifier and does not record the adult declaration. Open `http://127.0.0.1:8000/studio`, enter that password, then explicitly check the 18+ declaration. Reader URLs are `/`, `/signup`, `/login`, `/feed`, `/sectors`, `/profile/preferences`, and `/articles/{slug}`. Reader signup requires an 18+ self-declaration and uses a separate signed HttpOnly session. The sector taxonomy is provisional. Public article count is zero; draft/held records remain private and only genuinely published records are eligible for public routes. Do not treat the blocked RBI draft or isolated test fixtures as news.
