# IGEN Newsroom integration status

## Workspace safety
- This is an isolated working copy assembled from the supplied original project baseline and Claude newsroom patch.
- The original Windows project directory and its database have not been modified.
- No production or local database migration has been executed.

## Integrated structural changes
- Preserved the original publisher-verification models and original studio router.
- Added the newsroom router separately.
- Kept the Alembic chain linear: `0011_perm_provider_evidence` -> `0012_publisher_verification` -> `0013_newsroom_platform`.
- Added the newsroom API/service modules and browser assets from the supplied Claude patch.
- Added explicit coverage modes: `multi_source`, `limited_corroboration`, and `single_source`.
- Candidate creation retains a single eligible observation; generation eligibility uses the recorded effective evidence count while retaining the policy default of three publishers.
- QA marks fallback coverage with a non-blocking disclosure check.
- Saved draft Markdown now visibly labels single-source and limited-corroboration articles. The standard multi-source article receives no fallback label.

## Checks run in this container
- `python -m compileall -q src tests`: passed.
- `python -m alembic -c alembic.ini heads`: one head, `0013_newsroom_platform`.
- `PYTHONPATH=src pytest -q tests/newsroom`: 20 passed.
- Broader attempted test run: 39 passed, 2 failed, 16 errors. The failures/errors are test-environment dependency blockers (`aiosqlite` absent); API route collection is additionally blocked by `feedparser` absent. No network access was available to install these dependencies.

## Not yet verified
- PostgreSQL migrations against a real disposable database.
- Database-backed candidate acceptance, draft generation persistence, editor approval, publication, and reader visibility as one complete HTTP flow.
- Real Ollama/Qwen generation and timeout/retry behaviour.
- Live RSS source polling and per-feed rights/permission classification.
- Windows startup and browser UI behaviour.

## Important operating constraints
- New source records remain disabled and permission-unknown until an editor records the appropriate permission and scope.
- RSS availability is not itself a licence for AI processing or republication.
- Human editorial approval and explicit publication remain required.
- Do not run migrations against the existing user database until a backup and disposable-database migration test are completed.
