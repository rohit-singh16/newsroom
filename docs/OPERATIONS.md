# Operations runbook

This runbook covers the local Compose stack and a controlled staging deployment. It does not authorize destructive changes to an existing database. Never restore a backup over a live database.

## Local stack

1. Copy `.env.example` to `.env` and replace the local session secrets and database password.
2. Start PostgreSQL, NATS, migrations, the API and the worker:

```powershell
docker compose config
docker compose up -d --build
docker compose ps
```

3. Provision the editor password once (the prompt is hidden):

```powershell
docker compose exec api python scripts/bootstrap_local_editor.py
```

4. Check readiness and metrics:

```powershell
Invoke-RestMethod http://127.0.0.1:8000/health/ready
Invoke-RestMethod http://127.0.0.1:8000/health/metrics
```

Ollama stays on the host. Docker Desktop resolves `host.docker.internal`; the API and worker use that address only when `APP_ENV=local`. If the host is Linux, keep the `host-gateway` mapping in `docker-compose.yml`.

Data lives in the named volumes `igen-newsroom_postgres_data` and `igen-newsroom_nats_data`. Do not delete volumes unless the operator has explicitly decided to destroy local data.

## Backup and restore

Create a compressed logical backup (safe while the stack is running):

```powershell
docker compose exec -T postgres pg_dump -U newsops -d india_global_news -Fc > "igen_backup_$(Get-Date -Format yyyyMMdd_HHmm).dump"
```

Restore into a disposable database or after an approved outage, never into a live database by accident:

```powershell
docker compose exec -T postgres createdb -U newsops igen_restore_check
docker compose exec -T postgres pg_restore -U newsops -d igen_restore_check --clean --if-exists < .\igen_backup_YYYYMMDD_HHmm.dump
```

Validate the restored copy before any swap: `alembic current`, row counts, and `/health/ready` against a temporary API instance. Keep the backup outside the repository and apply the host's normal retention and access controls.

## Deployment

1. Back up the database and record the current application image digest.
2. Set explicit staging values: `APP_ENV=staging`, a non-local `DATABASE_URL`, a non-local `NATS_URL`, 32+ character session secrets, and `CORS_ALLOWED_ORIGINS` with exact browser origins. Secrets belong in the platform secret store, not Git or image layers.
3. Build and publish the image, then run migrations as a one-shot job:

```powershell
alembic -c alembic.ini upgrade head
alembic -c alembic.ini current
```

4. Start the API and worker, then verify `/health/live`, `/health/ready` and one Studio login before shifting traffic.
5. Staging and production use the PostgreSQL shared rate limiter automatically (`RATE_LIMIT_BACKEND=auto`). Local and test use the in-memory limiter.

Migrations are additive and are never run automatically at application startup. Revision `0014_shared_rate_limits` adds one table; earlier revisions remain the source of truth for the newsroom schema.

## Rollback

Prefer a forward fix. If the application must be rolled back, redeploy the previous image digest while keeping the database at its current revision; revision 0014 is additive and older application code ignores the new table.

Only if a schema rollback is explicitly approved and a verified backup exists:

```powershell
alembic -c alembic.ini downgrade 0013_newsroom_platform
```

Do not downgrade below `0013_newsroom_platform` as part of routine operations. After any rollback, re-run readiness checks and confirm that no editorial or publication records were lost.

## Observability

- Request logs are JSON with `request_id`, `method`, `path`, `status_code`, `duration_ms`, and `error_type` on failures.
- Every response carries `X-Request-ID` and `X-Response-Time-Ms`.
- `/health/metrics` reports per-process totals, status counts and latency aggregates. It never exposes paths or client identifiers. Aggregate it at the platform layer if a fleet-wide view is required.
- Authentication and Studio write requests are rate limited with `429` and `Retry-After`. The PostgreSQL backend fails over to the per-process window if the database is unavailable and logs `shared_rate_limit_unavailable`.

## Security notes

- The reader and Studio pages set their own CSP and `X-Robots-Tag`; the global middleware adds `nosniff`, `DENY` framing, a referrer policy, a permissions policy and HSTS when TLS is detected outside local/test.
- CORS is off unless `CORS_ALLOWED_ORIGINS` is explicit. Wildcards and origin paths are rejected.
- Never expose PostgreSQL, NATS or Ollama directly to the public internet. The Compose port bindings are loopback-only.
