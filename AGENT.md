# Agent notes

The core is Telegram-only: Telegram support, an HTTP resolver, and a shared PostgreSQL catalog. `synced_files` registers poster artwork only; playback sources live in `video_sources`.

- `common/config_loader.py` is the only configuration loader. Both images install `common` into `site-packages`. Code that needs the raw base YAML (before managed overrides) calls `read_base_config()` from that module and must not open `config.yaml` itself.
- `resolver/providers/__init__.py` registers Telegram only.
- `sync/sync.py` runs the Telegram flow only.
- Retention may affect only registered, enabled sources synchronized successfully in the current run. Automatic upkeep (orphan sweep, retention) additionally refuses a pass that would remove more than a quarter of a source's entries, so a missing or replaced media volume cannot delete the catalog; explicit operator purges are not limited that way. The guard is per source identity: each Telegram channel (with `-100` aliases normalized) is measured separately, never the whole provider. Preserve historical IDs, the database schema, and media filenames.
- A restart must not cut a sync mid-channel or mid-stage: `sync/sync_shutdown.py` turns the child's SIGTERM into a stop request that orchestration honours between Telegram channels and before each enrichment or backfill stage (every one re-selects its work, so a skipped stage only waits for the next pass). The runner waits `sync.shutdown_grace_seconds` for that drain and the `sync` service's compose `stop_grace_period` must stay larger; a child still running when the window expires is forced, and the daemon log names the signal. A pass stopped this way records `interrupted` in the sync history and leaves any durable sync job for the next start to requeue.
- A `daily_at` slot that elapsed while the daemon was down is treated as owed: unless the history already holds a successful scheduled pass that started after it, the next start runs one immediately whatever `run_on_startup` says. A daemon with no successful scheduled pass to compare against just waits for its slot.
- Admin UI and management APIs are V2 only. `resolver/admin.py` serves the V2 page at `/admin/` and `/admin/v2/`; retired V1 UI/API routes and `/admin/classic/` must not be reintroduced. Keep shared resolver/catalog APIs and the client pHash integration under V2 routes. V2 feature routers live in `admin_v2_*.py`; data and access helpers live in `admin_data.py`, `admin_services.py`, and `admin_security.py`.
- The Admin panel and management API accept an optional `ADMIN_ACCESS_TOKEN`. An unset or blank access token preserves passwordless access. With a configured token, the UI accepts HTTP Basic credentials for `admin` and the API also accepts a Bearer token. Keep `ENABLE_ADMIN`, `PUBLIC_DOMAIN`/`ADMIN_PUBLIC` blocking, and `Origin` CSRF checks intact.
- Run migration tests against a disposable PostgreSQL test database (`TEST_DATABASE_URL`) and copies of media files. `config.yaml`, `.env`, sessions, the database, and runtime data are local.
- The schema is one squashed baseline since 0.6.0: `common/migrations/schema_baseline.sql` (plus its `duplicate-reconcile` seed row), applied as version `1` by `m0001_baseline.py`, followed by numbered migrations from `m0002` onwards (`schema_migrations` holds one row per applied version); the historical chain modules are gone. A database whose tables carry no `0001_baseline` row is refused by the runner instead of being upgraded in place. A new schema change is a numbered migration appended to `MIGRATIONS` plus the same end-state added to `schema_baseline.sql`; `tests/test_migrations.py` fails if the baseline stops matching the managed tables.
- `VERSION` is the only place a release number is recorded. `make deploy` exports it as `APP_VERSION` for image tags and the OCI label, and `common/app_version.py` reads `VERSION` itself, so neither `.env` nor `.env.example` pins the version and a release bump touches `VERSION` alone.
- A release uses `make deploy`, which exports `APP_VERSION`, builds resolver and sync once before restarting services, and then starts resolver and sync with `--no-build`. A bare `docker compose build` without `APP_VERSION` tags images `:dev`. Do not restart sync alone for a release: its dependency chain can recreate the resolver while a sync is still running.
- `docs/` is tracked in git. It is excluded from Docker build contexts by `.dockerignore`. `plans/` is local-only and ignored by `.gitignore`; do not track it.
- Public tests: `python3 -m unittest discover -s tests`.
- A standard clone must build both images and run Telegram.

## Context management (Haiku 5.5)

- Before starting each new task, check how much context is in use.
- If context usage exceeds 10%, compact the conversation before proceeding.
- When compacting, preserve the current task, decisions, modified files, and next steps.
- Keep context below 100,000 tokens whenever possible.
- Avoid unnecessary tool output (use targeted greps and line ranges, not whole files) and repeated file reads. Reuse what has already been read in the session.
