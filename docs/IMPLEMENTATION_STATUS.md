# Implementation status

Last updated: 2026-11-20

## Architecture

- FastAPI application: `src/india_global_news_api/main.py`.
- PostgreSQL via async SQLAlchemy; Alembic is the only schema authority.
- Durable newsroom worker and scheduler: `python -m india_global_news_api.newsroom`.
- Authoritative generation: `newsroom/generation.py`, workflow `confirmed_cluster_multisource_article` version `2.0.0`.
- Retired Finance-only pipeline: `ai/workflow.py`; historical rows keep version `1.0.0` and are excluded from current run counts and gates. Its old HTTP generation route returns 410.
- Sector rooms expose the authoritative production Generate Now action for every profiled sector. It refreshes current candidates, enforces at least three verified independent publishers, and queues a durable job. Local demo generation is a separate local-only path.
- Legacy topic/GDELT and single-observation generation endpoints return 410 and direct editors to the sector-room workflow.
- Editorial Studio and reader platform are server-rendered static assets served by the API; there is no frontend build step.
- Local Ollama/Qwen is the only AI provider. No cloud fallback exists.
- Publisher boundary: `newsroom/publishing.py`. The only active destination is the in-app reader platform; local demo behaviour is preserved by `LocalDemoPublisher`. No external publisher adapter is configured.

## Database and migrations

- Alembic head: `0014_shared_rate_limits` (adds `rate_limit_windows`).
- Previous head: `0013_newsroom_platform`.
- Migrations are additive; application startup never migrates.
- Isolated PostgreSQL tests run `alembic upgrade head` against `igen_pgtest` only on `127.0.0.1`, refusing the development database port `55433`.
- The local Compose stack runs migrations as a one-shot service before API and worker start.

## Implemented and verified

- Multi-source generation gating: at least three verified independent publisher organizations by default; ownership-based independence; permission and rights gates separate from RSS discovery.
- On-demand generation only; no automatic approval or publication. Editorial approval is mandatory and edits call deterministic re-QA.
- Claim-level evidence, attribution, AI disclosure, image attribution and correction metadata are preserved; publication adapters carry attribution and publisher identity unchanged.
- Reader publication and local demo publication now go through `LocalReaderPublisher`/`LocalDemoPublisher`, with duplicate suppression per draft and destination.
- Publisher adapter contract, safe unconfigured default, recording adapter, bounded retry helper and mocked success/failure/retry tests.
- Shared PostgreSQL rate limiter for multi-worker staging/production, with memory fallback for local/test and failover logging.
- Request metrics, response timing headers, security headers, explicit CORS allow-list, structured error responses with request IDs.
- Editor bootstrap script, Compose stack, environment template and operations runbook.
- Gated live Ollama smoke command: `newsroom smoke-generation --candidate-id ... --confirm-live-model`. It never approves or publishes.

## Test status

Baseline verified on 2026-11-18:

- Full non-PostgreSQL suite: `255 passed` (84 seconds).
- Full isolated PostgreSQL suite (including the repaired legacy workflow tests): `39 passed` (186 seconds).
- Repaired legacy PostgreSQL workflow tests: `12 passed`.
- Existing PostgreSQL HTTP acceptance test: `1 passed` (about 69 seconds).
- Publisher adapter PostgreSQL tests: `2 passed`.
- Shared rate-limit PostgreSQL tests: `2 passed`.
- Editor bootstrap PostgreSQL tests: `2 passed` (create, refuse repeat, reset, non-local refusal).
- Publisher adapter unit tests: `8 passed`.
- Live-smoke guard tests: `2 passed`.
- Config, health and observability tests: `17 passed`.
- `compileall` over `src`, `tests` and `scripts`: clean.
- Migration check: test database reports `0014_shared_rate_limits (head)`.
- Health smoke: `/health/live` alive, `/health/ready` ready, aggregate metrics present, security and timing headers present.
- Docker image: rebuilt successfully; application import, source-directory JSON, and the editor bootstrap command verified inside the image.
- Compose file: validated with `docker compose config --quiet`.
- Full Compose stack: PostgreSQL, NATS, one-shot migrations, API and worker started; `/health/live` and `/health/ready` passed from the API container; the verification stack was then stopped.
- Ollama connectivity: reachable; `qwen3:4b-instruct` installed and selected for all three agents.

Focused remediation validation on 2026-11-20:

- Production source-gate, worker failure/retry, candidate relevance, workflow identity, RSS metrics, and Studio route tests: 27 passed.
- Full non-PostgreSQL suite: 273 passed in 95 seconds (`tests/pg` and `tests/ai/test_multisource_pg.py` excluded).
- Focused remediation fixtures used isolated in-memory SQLite databases and mocked poll/model results; they did not poll feeds or send model inference.
- PostgreSQL integration tests were not rerun because `IGEN_PG_TEST_URL` was not explicitly configured; their setup correctly refuses to fall back to the application database.
- Assessment-only runtime source and publisher permission records were not changed. No live candidate generation was performed because no sector currently meets the production source gate.

Not verified in this environment:

- A full live Qwen generation through the smoke command (deliberately gated; it requires an eligible stored candidate and a real bounded inference run).
- External publisher delivery, because no API credentials, documentation or authorized destination exist.

## Known limitations

- External publishing is intentionally not implemented. The `/publish` handoff records a blocked attempt; `publish-reader` and `publish-local-demo` are the only working destinations.
- Shared rate limiting is fixed-window, not sliding-window. It is atomic across processes but permits a boundary burst.
- `/health/metrics` is per process. Aggregate it at the deployment layer for fleet totals.
- The live model smoke test relies on an existing eligible candidate and can take several minutes on local CPU inference.
- At the current assessment snapshot, all 60 canonical sectors have zero approved feeds and zero verified publisher groups, so there is no production-eligible story to generate.
- The source-directory JSON is baked into the container image; update and rebuild when the directory workbook changes.

## Local setup

```powershell
py -3.13 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -e ".[dev]"
if (-not (Test-Path .env)) { Copy-Item .env.example .env }
docker compose config
docker compose up -d --build
.\.venv\Scripts\python.exe -m alembic -c alembic.ini upgrade head
.\.venv\Scripts\python.exe -m uvicorn india_global_news_api.main:app --host 127.0.0.1 --port 8000
```

When API and worker run on the host instead of Compose, use the host `DATABASE_URL` and start Ollama with `ollama serve`. Provision the editor with `scripts/bootstrap_local_editor.py`, then open `http://127.0.0.1:8000/studio`.

## Remaining production-readiness work

1. Run the gated live Ollama smoke test on an eligible candidate and record latency, QA outcome and failure details.
2. Configure a real external publisher only after credentials, API documentation and an authorized destination exist.
3. Add platform-level log/metric aggregation and alerting if a fleet-wide view is required.
4. Add real staging TLS termination and verify HSTS through the proxy.
5. Maintain sector taxonomy review and source permission audits as editorial operations.
