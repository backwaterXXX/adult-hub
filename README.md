# Adult Hub

**Adult Hub** turns Telegram channels into a searchable video library for gay adult content. Browse titles, performers, and artwork in the web admin panel or use the companion Android and desktop players.

Videos stay on Telegram and stream on demand. Adult Hub stores the catalog, Telegram source references, metadata, and artwork locally. The web admin panel lets you add sources, monitor indexing, organize performers, review duplicates, and manage background tasks.

> **Responsible use.** Adult Hub is intended for adults and for content you are legally allowed to access and organize. It indexes links from sources you configure. You are responsible for complying with their terms of service and applicable laws.

## Companion Players

- **[Adult Hub Player](https://github.com/backwaterXXX/adult-hub-player)** — native Android app for phones and Android TV.
- **[Adult Hub Desktop](https://github.com/backwaterXXX/adult-hub-desktop)** — desktop player for Windows and Linux.

## How It Works

1. Adult Hub indexes your configured Telegram channels and stores catalog metadata and source references in PostgreSQL.
2. The catalog API and the companion players list the library with titles and performer information.
3. Choose a video to stream it from Telegram through the resolver to your TV, phone, or browser.

```
PHASE 1: Library Indexing (Background)
──────────────────────────────────────────────────────────────────────────────────
  ┌───────────────────┐    1. Periodic crawl     ┌──────────────┐
  │ Telegram Channels │ ───────────────────────► │ Sync Service │
  └───────────────────┘                          └──────┬───────┘
                                                        │ 2. Stores catalog,
                                                        │    source links + thumbnails
                                                        ▼
                                                 ┌────────────────────────┐
                                                 │ PostgreSQL catalog      │
                                                 └────────────────────────┘

PHASE 2: On-Demand Playback (Real-time)
──────────────────────────────────────────────────────────────────────────────────
  ┌────────────────────────┐   3. Presses Play   ┌─────────────────┐
  │  PostgreSQL catalog    │ ──────────────────► │ Playback Client │ (TV/phone/web)
  └────────────────────────┘   (stream URL)      └────┬───────▲────┘
                                                      │       │
                                 4. HTTP GET request  │       │ 6. HTTP 206 Stream
                                    (with Range)      │       │    (Partial Content)
                                                      ▼       │
  ┌────────────────────────┐ 5. On-demand stream ┌────────────┴─────┐
  │    Telegram Servers    │ ◄─────────────────► │ Resolver Service │
  └────────────────────────┘      (MTProto)      └──────────────────┘
```

## Quick Start

The fastest way to install Adult Hub is using prebuilt container images with Docker Compose. This path requires no Git repository clone, compiler, or local image builds.

> **Prebuilt Image Availability**: Official container images (`ghcr.io/backwaterxxx/adult-hub-resolver` and `ghcr.io/backwaterxxx/adult-hub-sync`) are published automatically to the GitHub Container Registry as part of tagged releases.

### Prerequisites

- **Docker** with the **Compose v2** plugin (`docker compose`) and a running Docker daemon.
- **Telegram API credentials**: obtain your API ID and API Hash from [my.telegram.org](https://my.telegram.org), under *API development tools*.
- Access to your Telegram account to receive the login code, plus your 2FA password if enabled.

### Installation

1. Download and extract the standalone release bundle:

```sh
mkdir adult-hub && cd adult-hub
curl -sSL https://github.com/backwaterXXX/adult-hub/releases/latest/download/adult-hub-standalone.tar.gz | tar -xz
```

2. Create your `.env` configuration file:

```sh
cp .env.example .env
```

Edit `.env` to configure your passwords, tokens, and Telegram API credentials (`TELEGRAM_API_ID` and `TELEGRAM_API_HASH`).

> [!NOTE]
> `config.yaml` is optional. You can add and manage Telegram channels directly in the web Admin panel, or copy `cp config.example.yaml config.yaml` if you prefer static file configuration. For advanced overrides, see [CONFIGURATION.md](CONFIGURATION.md).

3. Pull published images, authenticate Telegram interactively, and start the stack:

```sh
docker compose pull
docker compose run --rm telegram-auth
docker compose up -d
```

`telegram-auth` prompts for your phone number, code, and optional 2FA password, and writes an authorized session token to `./data/telegram.session`. Startup automatically applies database migrations and brings up PostgreSQL, Resolver, and Sync services (with automated backups managed directly through the sync worker).

To access the stack from other devices on your local network (LAN), set `RESOLVER_BIND_IP` to your host's LAN IP and set `RESOLVER_PUBLIC_URL=http://<YOUR_LAN_IP>:8090` in `.env`.

### Alternative: Automated Source Installer

If you are developing locally, working from a Git checkout, or installing before prebuilt images are published for your commit, use the interactive source installer:

```sh
git clone https://github.com/backwaterXXX/adult-hub.git
cd adult-hub
make setup
```

The installer verifies prerequisites, prompts for binding modes, generates credentials, and builds images from source (`make setup --source-build`). See [INSTALL.md](INSTALL.md) for full options.

### First Steps

1. Open the **Admin URL** ([http://127.0.0.1:8090/admin/](http://127.0.0.1:8090/admin/) or your configured LAN address). If you configured `ADMIN_ACCESS_TOKEN`, sign in as `admin` with that token as the password.
2. In **Sources**, add your first Telegram channel, for example `@channel_name`.
3. Open **Library** once the first sync finishes to confirm the catalog, or pair one of the companion players with the client API.

Playback devices must be able to reach the resolver address.

To update prebuilt standalone services and apply migrations:

```sh
docker compose pull
docker compose up -d
```

See [INSTALL.md](INSTALL.md) for installation options, existing PostgreSQL infrastructure, updates, backups, reverse proxies, and troubleshooting.

## Admin v2 (`/admin/`)

The Admin interface is available at `/admin/` (and `/admin/v2/`). The `/admin/classic/` URL and all former Admin V1 API routes return 404.

- **Home:** overview of the library and current activity.
- **Library:** search videos, inspect availability, edit metadata with previews, review duplicates and metadata suggestions, and restore quarantined items.
- **Sources:** manage Telegram channels, check access, inspect sync history, and request synchronization. Channels can be managed here without maintaining a static `config.yaml`.
- **Organize and Performers:** organize collections and review performer matches and duplicate suggestions. Hiding items retains their metadata, history, and undo; quarantine does not delete Telegram media.
- **Tasks:** follow queued work and inspect results after reloads or worker restarts.
- **System:** inspect service status, manage database backups, and request maintenance.
- **Schedules:** review, enable, disable, and edit automation.

Management actions require a matching Origin. Set `ADMIN_ACCESS_TOKEN` to also require a token on the panel and management API. Keep the panel on a trusted network or configure access through a reverse proxy as described in [INSTALL.md](INSTALL.md). For detailed configuration hierarchy and advanced overrides, see [CONFIGURATION.md](CONFIGURATION.md).

## Architecture

- **Resolver (`resolver/`):** serves the Admin UI, management API, artwork, and on-demand Telegram streams.
- **Sync (`sync/`):** indexes channels, maintains PostgreSQL records and artwork, schedules verified PostgreSQL snapshots, and processes background work.
- **Shared code (`common/`):** configuration validation, database access, the squashed schema baseline, durable task queue, and client authentication.
- **PostgreSQL:** stores the catalog and task queue.

Telegram is the only media source provider. The standalone installer creates the initial source configuration; use the Admin panel to add channels. Provider IDs and media filenames remain stable across metadata updates.

## Development & Testing

From the repository root:

```sh
make install-dev
make lint
make test
```

`make test` requires `TEST_DATABASE_URL` pointing to a separate disposable PostgreSQL database, supplied through the shell or repository `.env`. It runs the full Python test profile, browser contracts, Admin JavaScript syntax checks, and the proxy-origin contract. Never use the production database for tests. Backup restore tests additionally require a separate `BACKUP_RESTORE_DATABASE_URL` with permission to create and drop their disposable database.

Runtime dependencies are pinned in `resolver/requirements.lock` and `sync/requirements.lock`; `requirements-dev.lock` adds the test and lint tools. After changing dependency inputs, run `make lock` with `uv` installed and include the updated lockfiles.

### Isolated Resolver Development

```sh
make dev
make dev-logs
make dev-down
```

`make dev` starts a source-reloading resolver at `http://127.0.0.1:18090` with a disposable PostgreSQL database and runs migrations before startup. It uses `config.example.yaml` and does not use production configuration, media, Telegram sessions, or runtime data. Database, `/data`, and `/cache` state are ephemeral.

Run individual checks with `make python-test`, `make ui-contracts`, `make js-check`, or `make proxy-origin`. Use `make help` for all targets.

### Releases

`VERSION` defines the application version reported by the resolver and sync service. `make deploy` uses that value for image tags and the OCI version label. Keep release tags (`vX.Y.Z`), `VERSION`, source commits, and resolver/sync images aligned for deployment and rollback. Deploy compatible resolver and sync builds together.

0.6.0 replaced the numbered migration chain with a single schema baseline: `schema_migrations` holds one row, and a database created by 0.5.x upgrades without work. Databases older than that are refused instead of upgraded in place, so restore a dump or rebuild — see the upgrade note in [INSTALL.md](INSTALL.md).

0.8.2 keeps the 0.8.0 features and adds three schema migrations (0048, which allows a
`catalog-automation` row in `system_schedules`; 0049, which adds the scheduled
face-analysis queue, the settings row, its audit tables and the proposal undo trail; and
0050, which adds the `auto_gate` verdict columns to the face-decision row).
The work prepared as 0.8.1 after 0.8.0 was never published on its own; it ships here,
so an upgrade from 0.8.0 applies 0048, 0049 and 0050 in one migrator pass and there is no
separate 0.8.1 step.

Carried in from that work:

- performer portraits are chosen from a local, displayable file even when a row with an
  external image URL exists for the same name, and `photo_count`, "Only with photos" and
  "Most photos" now count the pictures the profile actually shows;
- the catalog audit separates "no artwork" from "entries that cannot be shown", a stale
  `has_photo` flag and an unresolved identity conflict, without raising severity;
- catalog automation reviews the waiting proposals in batched queries and records which
  owner runs it: the `library-sync` stage (default) or the independent schedule, which a
  busy slot retries after about two minutes instead of losing the interval;
- the Admin schedule panel names the owner and reports "nothing runs it" as a problem.

New in 0.8.2, default OFF:

- a scheduled `phash-generation` run can extract frames and hand them to a separate face
  analysis queue (`ADULT_HUB_BIOMETRIC_ENABLED`, `PHASH_FACE_SHADOW_ENABLED`,
  `PHASH_SCHEDULE_FACE_ANALYSIS_ENABLED`, `PHASH_FACE_ANALYSIS_QUEUE`). With those flags
  off the run is the 0.8.0 pHash and nothing else: no frames, no queue row, no model.
- SHADOW only measures: it keeps the decision row (level, reason, score, frame counters)
  and one verdict code per film - would a write have happened, and why not - and writes
  no crop, no proposal, no name, no candidate id and no cast list. No flag widens that;
  a database switch in the panel and the environment flags resolve to one effective
  setting that sync, the worker and the panel all report.
- the queue survives a crash: a row claimed by a worker that never finished is returned to
  the queue after `FACE_ANALYSIS_RECOVERY_HOURS` while its frames exist, and closed as
  `failed`/`frames_missing` when they do not. Cleanup only touches directories this
  application created under `PHASH_ML_FRAMES_DIR`, and a scheduled run never finishes an
  operator's own `queued` or `processing` pHash job for them.
- the Admin panel gains the settings page, queue and job counters, the decision history and
  the undo of an automatic assignment, with every value behind `ADMIN_ACCESS_TOKEN`.

Automatic cast assignment stays blocked. It needs `FACE_CAST_AUTO_MODE=auto`, the separate
`FACE_CAST_AUTO_APPLY_ENABLED` write switch, a verified performer and material opt-in, an
accepted confirmation from a trusted reviewer, and a margin over the runner-up gallery; the
release also closes the confirmation, conflict, rejection and undo gaps found in the audit of
the unpublished 0.8.1 face work. Do not enable it until recognition quality has been measured
on real material — a SHADOW pilot is the only supported way to measure it.

Measured timings quoted for this release come from synthetic databases; the figures are not a
workload guarantee.

0.8.3 adds one schema migration (0051, which records backup verification and restore-test
history) and the smallest thing that makes a backup trustworthy: a way to prove the newest
archive can still be restored. A 0.8.2 database upgrades in place in one migrator pass; a
database rolled back to 0.8.2 keeps working because the older code never reads the new
objects.

- the panel separates four facts about one file — archive present, recorded checksum matches,
  file verified listable, restore of exactly this version passed — and an older success can no
  longer hide a problem with the newest copy;
- `backup_restore_test` restores the newest archive into a brand-new disposable database on a
  separate cluster (`BACKUP_RESTORE_DATABASE_URL`), checks catalog rows, relations, sequences
  and a write inside a transaction, then drops it again. The primary database, the primary
  cluster, a superuser role and an existing database of the same name are refused before
  anything is created; with no target configured the panel says the test cannot run instead of
  reporting success;
- archive publication writes the dump and its `.sha256` sidecar as one pair: a failure on
  either link rolls the new file back and keeps the previous archive under its own name;
- the `backup-restore-test` schedule ships **disabled** (`0 6 * * 0`, Sundays 06:00
  Europe/Warsaw). Enabling it is an operator decision;
- the migrator no longer rewrites a history it cannot explain: a database stamped by a newer
  release is reported as `NEWER SCHEMA` and `apply` refuses before touching a row, an object or
  a value. Leftovers of the pre-0.6.0 chain and renamed steps are still dropped, because
  re-running those steps is what the squash relies on. `INSTALL.md` separates the app rollback
  to 0.8.2 (compatible schema, nothing lost) from emergency recovery from a dump (data written
  after the dump is gone).

`INSTALL.md` now states what a database snapshot does not contain (roles, media, configuration
and secrets) and which container runs migrations, backups and the restore test.

0.8.4 adds no schema migration and no new table: the database stays where 0.8.3 left it (0051),
so an upgrade is a version change and a rollback is the same in reverse. What it changes is the
order in which Telegram transfers may compete, because a queue that answers "first come, first
served" hands the link to whichever background job asked first:

- the playback lease is taken before the file-size lookup and the first block, not after the
  first chunk, so starting and seeking are protected from the first byte;
- while a lease is active, background readers yield: worker loops sleep in two-second steps,
  direct HTTP reads get an immediate `425` with `Retry-After` and `X-Adult-Hub-Deferred:
  playback` instead of a slow `502`, and a deferred durable job returns to the queue without
  spending an attempt;
- inside the stream manager viewer demand precedes viewer prefetch, viewer work precedes
  background work, a waiting demand block may preempt a running prefetch, and background
  streaming is capped at `global_workers - 2` (never below one) so it cannot hold every slot;
- the lease is the file `/data/cache/active-telegram-playbacks.json`: 90 s TTL renewed every
  15 s, 5 s grace after the last stream, and a 30 s fail-closed window when the ledger cannot be
  read, after which background resumes instead of stalling forever;
- backup, restore and local maintenance actions are deliberately not deferred — a backup that
  waits for a viewer is a backup that never runs;
- every switch is a variable (`PLAYBACK_PRIORITY_ENABLED` and its companions, see
  `CONFIGURATION.md`), and `PLAYBACK_PRIORITY_ENABLED=false` returns both containers to the
  0.8.3 behaviour without a migration.

Update `resolver` and `sync` together. A new resolver with an old sync works, but an old
resolver with a new sync does not: the sync marks its reads as background and then defers to
the lease it created for itself. See `INSTALL.md` for the deployment and rollback order.

Measured on a synthetic trace (one 512 KiB block fetch at 0.7 MB/s per stream, 256 MiB cache),
not on a real link and not on a TCL set: the read-ahead setting, not this release, decides how
much traffic is prefetched. At 64 MiB a three-minute SD session fetched 98 MiB for 34 MiB
actually watched and a single seek raised it to 162 MiB; at 16 MiB the same sessions fetched
50 MiB and 66 MiB, and a 15 s source outage at 1 MB/s was still bridged without a stall. The
priority path did not change viewer latency on that trace, so its value needs measuring on the
real link during a pilot; treat it as a safety mechanism, not as a speed-up.

0.8.5 adds one schema migration (`0052_legacy_proposal_policy`) and no new table. Both legacy
suggestion queues gain a fourth state, `deferred`, plus the audit columns that record who deferred
a row, with which reason, in which batch and when. The step is additive and idempotent: no row is
rewritten, `0001`–`0051` are unchanged, and a 0.8.4 database upgraded in place ends up byte-for-
byte identical to a fresh 0.8.5 schema.

What changes for the operator:

- **`deferred` is not a decision.** An ordinary optional suggestion that policy leaves in history
  keeps its row, its reason and its audit trail instead of pretending to be a human rejection. A
  manual decision on a deferred row is refused as a conflict rather than silently overwriting the
  policy record, and a repeated policy pass does not grow the archive. Trusted sources, retry
  errors and unrecognised rows stay `pending` for automation, which is why they are counted
  outside the panel (`tools/catalog_automation.py --policy-summary`) now that the Admin V2
  suggestion screens are gone.
- **A reversible, audited stop for catalog automation.** `tools/catalog_automation.py
  --stop/--status/--resume` blocks the catalog schedule, the library-sync fallback stage, rule
  decisions, automatic cast-spelling corrections and the legacy policy pass, and nothing else:
  playback, watch progress, favourites, backups, Telegram and the manual tools keep working. It
  writes one `meta` row with a history, never rewrites rule switches, schedule rows or stage
  switches, and fails closed (exit 3) on an unreadable record.
- **Face recognition stays out of this release.** The scheduled analysis and the automatic cast
  assignment remain off by default and are not part of the panel; nothing in 0.8.5 turns them on.

Upgrade order is stricter than 0.8.4's, and the reverse is not symmetric: after `0052` the 0.8.4
migrator and sync refuse the database, while the 0.8.4 resolver still reports a green readiness
probe without understanding `deferred`. `make deploy` now enforces the order itself: it stops
every writer (`sync`, `resolver`, `resolver-standby`) and verifies they stopped, reads the schema
with the new image, refuses a newer or unreadable history, applies `0052` only when the schema is
behind (`CONFIRM_SCHEMA_UPGRADE=1` is the explicit backup acknowledgement), verifies the result
and only then starts the containers — checking that each one runs the image id it just built.
`docker-compose.yml` no longer falls back to a `dev` tag, and the standalone compose files name
the release instead of `0.6.12`. Roll forward inside 0.8.5 rather than to 0.8.4 — `INSTALL.md`
has the procedure, the `restore_db.py --skip-migrations` caveat and the stop-switch commands,
which now run from the images themselves (`tools/catalog_automation.py`,
`tools/face_cast_control.py`, `tools/apply_approved_cast.py`, `tools/undo_performer_merge.py`).

0.8.6 adds no migration: the database stays where 0.8.5 left it (`0052`), `0001`–`0052` are
unchanged, and an upgrade is a version and image change. What it adds is the server side of the
three things the companion players ask for, all of it additive:

- **Client pHash on the v1 surface.** `POST /api/v1/video-phash/generate`, `GET
  /api/v1/video-phash/jobs/{job_id}` and `GET /api/v1/video-phash/thumbnail?video_id=…`
  authenticate with the client session (`Authorization: Bearer`), not with `ADMIN_ACCESS_TOKEN`,
  and are gated by
  `PHASH_UPLOAD_ENABLED` like the admin route they mirror. The surface is deliberately not tied
  to the Desktop API flag: it is a client operation, not part of the catalog slice. The old
  `/admin/api/v2/video-phash/*` paths still answer for the players already installed; exactly
  those method/path pairs skip the admin-token middleware and everything else under
  `/admin/api/v2/` stays behind it. A job is keyed by the film and re-checks that the caller can
  still see it, so two clients asking for the same film share one task instead of racing.
- **A job that is not ready says so.** A queued job carries `deferred` and `retry_after_seconds`
  when the resolver will not have an answer soon. The client has its own budget (fifteen minutes,
  a bounded number of polls) and that budget bounds only what the client does — the resolver keeps
  working, and a thumbnail computed later is still written by the server. Stopping the observation
  is not a failure and not a cancellation, and no client is asked to re-send a POST whose result
  was ambiguous.
- **Partial playback quality reports.** `metrics_version: 2` lets a client send only the counters
  it actually measured. Two fields may be honestly absent — `first_frame_ms` and
  `seek_resume_avg_ms` — and are stored as `NULL`, never as zero. Every other counter is
  `NOT NULL DEFAULT 0` in `resolver_playback_quality_events` (migration `0034`), so a v2 report that
  leaves one out is refused with the field named rather than stored as a fabricated zero; storing
  "not measured" for those columns needs a migration this release does not take. Nothing in the
  code aggregates that table yet (it has a writer and a retention prune); any future report must
  use `NULL`-skipping `AVG`/`COUNT` instead of `COALESCE(col, 0)`. Version 1 is unchanged: an
  absent counter still falls back to the column default, which is what installed clients rely on.

`/api/v1/version` now also advertises `capabilities.video_phash`,
`capabilities.playback_quality_metrics_version` and `endpoints.video_phash`, so a player confirms
support before it uses either surface; against an older server it sees no such capability and
keeps to version 1 reports and the legacy pHash path. Update `resolver` and `sync` together as
usual. Rolling the images back to 0.8.5 is schema-safe — both releases are `0052` — with one
asymmetry to know about: the 0.8.5 validator ignores `metrics_version` and fills absent counters
with zero, so a newer client's partial report is accepted there as a zero instead of being
refused. `INSTALL.md` has the 0.8.6 upgrade and rollback note.

This release changes no playback setting: the 16 MiB read-ahead and the playback-priority
switches are as 0.8.5 left them, the face-analysis and automatic cast flags stay off by default,
and no measurement here claims smoother playback on a real link or a real set — the quality
counters are what a client measured, not a verdict on the stream.

0.8.7 adds no migration: the database stays at `0052`, `0001`–`0052` are unchanged, and an
upgrade is a version and image change. It fixes seek cancellation in the resolver's Telegram
proxy: a client that abandons a stream before the first block arrives now has its pending
provider download cancelled instead of holding a queue slot until the first block completes,
and a download job that loses its last consumer is dropped instead of fetching bytes nobody
will read. No API endpoint, request or response shape changes, and no playback setting
(read-ahead, priority switches, buffer sizes) changes. Rolling back to 0.8.6 is schema-safe
with one asymmetry: 0.8.6 does not cancel a pending first-block download on early disconnect.
`INSTALL.md` has the 0.8.7 upgrade and rollback note.

0.8.8 adds no migration: the database stays at `0052`, `0001`–`0052` are unchanged, and an
upgrade is a version and image change. It adds process-local, ID-free transfer diagnostics to
the resolver — a single periodic logger emitting bounded JSON lines with cumulative and
per-window counters for provider payload, client bytes, cache hits, dropped bytes, and block
completions, split by playback/background role. Consumer-idle measurement reports maximum
yield gaps and provider bytes fetched while consumers were idle, with explicit measurement
modes. No API endpoint, request or response shape changes, and no playback setting changes.
The logger can be disabled with `TRANSFER_METRICS_LOG_ENABLED=false`. Rolling back to 0.8.7
is schema-safe; the only asymmetry is that 0.8.7 does not emit the diagnostics lines.
`INSTALL.md` has the 0.8.8 upgrade and rollback note.

0.8.9 adds no migration: the database stays at `0052`, `0001`–`0052` are unchanged, and an
upgrade is a version and image change. It fixes two defects found in 0.8.8 production logs:
the sequential streaming path held a `ContextVar` token across an asyncio task boundary,
causing `ValueError: Token was created in a different Context` that masked real provider
errors; and confirmed client disconnects were logged as ASGI error tracebacks instead of
expected behavior. The provider-attempt token is now scoped to a single fetch step, confirmed
disconnects are classified as 499 (before headers) or clean stream termination (mid-response),
and generator/lease cleanup is deterministic in `finally` blocks. No API endpoint, request or
response shape changes, and no playback setting changes. Rolling back to 0.8.8 is schema-safe;
0.8.8 restores the noisy disconnect logging and the ContextVar defect. `INSTALL.md` has the
0.8.9 upgrade and rollback note.

0.8.10 adds no migration: the database stays at `0052`, `0001`–`0052` are unchanged, and an
upgrade is a version and image change. It adds adaptive background throttling (`AdaptiveResourceGovernor`
with cgroup v2 CPU/memory sampling), closes withdrawn-channel bypasses across background `HEAD`/GET
probes, `/variants`, `/api/thumb`, and catalog republication (`425 source_unavailable`), preserves
sync cursors on transient denials, and prevents shared-queue starvation. Optimization can be disabled
via `BACKGROUND_RESOURCE_OPTIMIZATION_ENABLED=false` or `sync.background_resource_optimization_enabled: false`.
Rolling back to 0.8.9 is schema-safe. `INSTALL.md` has the 0.8.10 upgrade and rollback note.

0.8.11 adds no migration: the database stays at `0052`, `0001`–`0052` are unchanged, and an
upgrade is a version and image change. It enhances multi-account Telegram routing and telemetry:
per-account metrics now track active playback vs background leases, MTProto metadata/history
operation latency, and cumulative/latest `FloodWait` durations; task scheduling considers channel
access tier, active workload/playback priority, latency tier, and recent throughput while strictly
honoring `FloodWait` and per-account limits; and metadata/history operations fail over cleanly to an
alternate eligible account on shared channels without interrupting synchronization or causing cursor
gaps. Rolling back to 0.8.10 is schema-safe. `INSTALL.md` has the 0.8.11 upgrade and rollback note.
