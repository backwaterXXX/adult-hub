# Adult Hub Advanced Configuration Reference

This guide details advanced operational parameters, tuning options, deployment architectures, precedence rules, and migration paths for Adult Hub.

For standard installations, only the common variables in `.env.example` are required. All parameters listed below have battle-tested production defaults built into code.

---

## 1. Configuration Precedence & Architecture

Adult Hub reads configuration from multiple layers, prioritizing operator runtime actions over static files:

```
┌─────────────────────────────────────────────────────────────┐
│ 1. Admin UI / JSON Overlay (admin-source-overrides.json)     │ <- Highest priority for sources
├─────────────────────────────────────────────────────────────┤
│ 2. Process Environment Variables (.env / docker-compose)     │ <- Highest priority for infra & secrets
├─────────────────────────────────────────────────────────────┤
│ 3. Database System Tables (system_schedules)                │ <- Priority for task schedules
├─────────────────────────────────────────────────────────────┤
│ 4. config.yaml (Checked-in / Mounted YAML, now optional)    │ <- Base static configuration
├─────────────────────────────────────────────────────────────┤
│ 5. Built-in Code Defaults (common/config.py)                 │ <- Sane fallback values
└─────────────────────────────────────────────────────────────┘
```

### Precedence Guarantees:
1. **Dynamic Sources Win**: When a Telegram channel is added, edited, or removed via the Admin panel, the change is written to `/data/admin-source-overrides.json`. This override always takes precedence over any channel in `config.yaml`.
2. **Startup Safety**: Container startup **never overwrites** Admin UI values.
3. **Optional `config.yaml`**: `config.yaml` is completely optional. If absent, Adult Hub boots with default sync schedules and sources loaded directly from the Admin overlay.
4. **Environment Scoping**: Secrets (`DATABASE_URL`, `ADMIN_WRITE_TOKEN`, `TELEGRAM_API_HASH`, etc.) are scoped to the specific container that requires them.

---

## 2. Advanced Configuration Knobs

Configure these settings in `.env` or Compose only when tuning specific performance characteristics. A `.env` value reaches a container only if `docker-compose.yml` passes that variable through; otherwise the container uses the code default.

### 2.1 Concurrency & Cache Tuning

| Variable | Default | Description |
| :--- | :--- | :--- |
| `RESOLVER_CONCURRENCY_LIMIT` | `10` | Maximum simultaneous upstream video stream resolutions. |
| `CACHE_TTL_SECONDS` | `1500` | Resolver LRU cache TTL for stream URLs (25 minutes). |
| `MAX_CACHE_ENTRIES` | `2000` | Maximum entries cached in resolver memory before eviction. |

### 2.2 Telegram Stream & Transfer Tuning

| Variable | Default | Description |
| :--- | :--- | :--- |
| `TELEGRAM_PARALLEL_STREAM_ENABLED` | `false` | Enable multi-worker parallel chunk streaming for playback. |
| `TELEGRAM_DOWNLOAD_WORKERS` | `3` | Parallel chunk download workers per stream when parallel mode is active. |
| `TELEGRAM_DOWNLOAD_GLOBAL_WORKERS` | `6` | Global ceiling on concurrent Telegram download workers. |
| `TELEGRAM_DOWNLOAD_BLOCK_BYTES` | `524288` | Byte size of chunk downloads from Telegram MTProto (512 KB). |
| `TELEGRAM_DOWNLOAD_BLOCK_TIMEOUT_SECONDS` | `300` | Deadline for one chunk block download; a stalled block fails instead of hanging the stream (minimum 5). |
| `TELEGRAM_READ_AHEAD_BYTES` | `33554432` | Read-ahead buffer size for progressive streaming (32 MB). |
| `TELEGRAM_STREAM_CACHE_BYTES` | `134217728`| In-memory ring buffer size for active streams (128 MB). |
| `TELEGRAM_STREAM_CACHE_TTL_SECONDS`| `120` | Cache lifetime for idle playback stream chunks (seconds). |
| `TELEGRAM_SESSION_PATH` | `/data/telegram.session` | MTProto session database path. |
| `TELEGRAM_SIGNATURE_CHANNEL` | `""` | Telegram handle used in video captions to detect cast lists. |

### 2.3 Fingerprinting & Video pHash Budgets

| Variable | Default | Description |
| :--- | :--- | :--- |
| `TELEGRAM_FINGERPRINTS_ENABLED` | `true` | Enable automated OSHASH and pHash fingerprinting for metadata matching. |
| `TELEGRAM_FINGERPRINT_BACKFILL_PER_RUN` | `200` | Maximum videos matched via existing fingerprints (OSHASH/pHash) per sync run. Videos with neither fingerprint are skipped until one exists; the `phash-generation` schedule creates pHashes. |
| `TELEGRAM_OSHASH_BACKFILL_PER_RUN` | `500` | Maximum unhashed videos probed with OSHASH per sync run. |
| `TELEGRAM_PHASH_BATCH_SIZE` | `20` | Number of unhashed videos to compute visual pHash for per pHash generation batch run (e.g. 10, 20, 100). |
| `TELEGRAM_PHASH_ENABLED` | `true` | Match by cached visual pHash when OSHASH yields no duration match. |
| `TELEGRAM_PHASH_BYTE_BUDGET` | `268435456` | Byte limit for remote sample extraction when computing pHash (256 MB). |
| `TELEGRAM_PHASH_TIMEOUT_SECONDS` | `1200` | Timeout per pHash calculation task (20 minutes). |
| `PLAYBACK_PRIORITY_ENABLED` | `true` | While a playback lease is active, yield background pHash/thumbnail/OSHASH/prewarm transfers and keep viewer demand ahead of prefetch; `false` disables the priority path without a migration. |
| `PLAYBACK_PRIORITY_POLL_SECONDS` | `0.5` | Base polling interval for background clients waiting for the last viewer to finish (backs off to 2 s). |
| `PLAYBACK_PRIORITY_WORKER_POLL_SECONDS` | `2` | Worker sleep while a viewer is active; the queue performs no DB probes during that wait. |
| `TELEGRAM_PLAYBACK_LEASE_SECONDS` | `90` | Active playback lease TTL, renewed by heartbeat. |
| `TELEGRAM_PLAYBACK_GRACE_SECONDS` | `5` | Short protection kept after a stream ends so a seek/next Range has no unprotected gap. |
| `TELEGRAM_PLAYBACK_ERROR_GRACE_SECONDS` | `30` | Bounded fail-closed window when the shared lease file/lock is unreadable; afterwards background resumes. |
| `PHASH_BLOCK_TIMEOUT_SECONDS` | `60` | How long one pHash range block may stall before it is retried (clamped to 10–300). A deep seek can queue behind the fingerprint limiter or a playback read. |
| `PHASH_BLOCK_ATTEMPTS` | `3` | Attempts per range block before the job fails (clamped to 1–5). Only stalled or dropped connections are retried; a wrong range still fails at once. |
| `PHASH_RANGE_WINDOW_BYTES` | unset | Optional fixed cap on the bytes one `206` response may carry when FFmpeg seeks for a pHash frame (clamped to 1–64 MiB). Leave it unset: each response is then sized to the media around its start (four seconds of the film's average bitrate, 2–24 MiB), and a frame FFmpeg cannot finish inside that window is read again with a wider one, up to a response that runs to EOF. Set it only to diagnose a misbehaving client, since a cap that is too small makes FFmpeg report "Stream ends prematurely" and never ask for the rest. |
| `PHASH_RANGE_CACHE_MAX_BYTES` | unset | Aggregate cap on the bytes the range cache under `PHASH_RANGE_CACHE_DIR` holds in total. Unset, `0` or a broken value leaves the old behaviour: entries only expire with age. Above the cap the least recently used range blocks are dropped down to 90% of it; the blocks a running transfer holds are never chosen, so an active stream keeps its bytes and only new fetches stop when the surplus is entirely pinned. |
| `BACKGROUND_DISK_MIN_FREE_BYTES` | unset | Hard floor on **free space**: while any watched filesystem reports less than this, no *new* background unit starts and no batch is granted (pHash, face, thumbnails, artwork, metadata backfills, sync stages, the visual duplicate queue, resolver background slots, `batch_size`). From 0.8.36 the same reading also holds the three places that wrote without ever asking for a batch: the artwork derivative prewarm sweep inside the sync daemon, the scheduled `backup_create` dump and the scheduled `backup_restore_test` that restores it. Unset, `0` or a broken value means no disk gate, and neither does a floor at or above the volume itself (`floor_implausible`, reported rather than latched). `42949672960` is 40 GiB, the roadmap floor, since `df` counts in powers of 1024. Space already written is never reclaimed, deleted, or moved; started units and viewer streams are untouched. |
| `BACKGROUND_DISK_MIN_FREE_INODES` | unset | The same gate on **free inodes**, for a volume that runs out of file slots long before it runs out of bytes. Measured as `df -i` reports it (`f_favail`). |
| `BACKGROUND_DISK_RESUME_MARGIN_BYTES` | `2147483648` | Extra headroom required to *release* a floor that is already holding, so a purge that lands exactly on the boundary does not restart the whole fleet into the same wall. The stop stays at the configured floor; `0` removes the band. |
| `BACKGROUND_DISK_PATHS` | cache, media and data directories | `PATH`-style (`:`-separated) list of paths whose filesystems are watched. The tightest readable one decides, so a second mount filling first cannot hide behind a roomy root. Set it when the data lives on a mount none of the configured directories sits on. |
| `BACKGROUND_DISK_SAMPLE_SECONDS` | `60` | How often the reading is refreshed (`1`–`600`). A filesystem stat is cheap but is not done once per claim decision; between samples the cached decision is reused. The read runs outside the governor lock and one at a time, so a hung NFS or FUSE mount cannot stall playback diagnostics or claim decisions behind it. |
| `TELEGRAM_FINGERPRINT_DAILY_BYTE_BUDGET` | `30000000000` | Daily bandwidth quota allocated to background fingerprinting (30 GB). |
| `TELEGRAM_FINGERPRINT_MAX_BYTES_PER_SECOND`| `2097152` | Maximum download bandwidth for fingerprinting jobs (2 MB/s). |
| `TELEGRAM_FINGERPRINT_USAGE_PATH` | `/data/cache/telegram-fingerprint-daily-usage.json` | Path to persistent daily bandwidth counter. |

**Reaching the process (0.8.36).** These compose files hand every `BACKGROUND_DISK_*` name to
**both** `resolver:` and `sync:`, with an empty default (`${KEY:-}`) so an untouched install
still has no gate: `docker-compose.yml`, `compose.standalone.yml`,
`release/standalone/docker-compose.yml`. Setting the value in `.env` is therefore enough from
0.8.36 on, with no compose edit. A stack whose compose predates 0.8.36 does not gain the gate
from `.env` alone — an unlisted variable never arrives in the container, and the floor then
reads as unset in a running process that looks healthy. On such a host, add the five lines to
both service blocks (or take them from the shipped file) and confirm the count before trusting
the number: `docker compose config | grep -c BACKGROUND_DISK` is at least 6.

What the floor holds is new background work, and each holder says so in its own words: a refused
batch records `disk_floor` in the pace decision's reasons, a held schedule is left unqueued with
its slot still owed, and a queued backup or restore verification is handed back to the queue by a
`DiskFloorDeferred` whose message names the reason the governor reported (`low_space`,
`low_inodes`, `low_space_and_inodes`). In every case the pass resumes on the next sample once the space is back
past the floor by `BACKGROUND_DISK_RESUME_MARGIN_BYTES`; no operator step, no second job
behind the first, no result that claims the work happened.

What it never holds: playback and playing a copy, an admin operation someone asked for (including
a backup from the Admin panel or a schedule's run-now, which is what makes a full volume
recoverable), a variant a client requested (the request path still encodes it), and the cleanup
that frees space — history pruning and orphan removal stay open, because stopping them would keep
the reading below the floor forever.

#### Supply and throughput of the pHash queue

Two different numbers describe one backfill, and only one of them is a batch size. **Supply** is
how many films a dispatch hands to the worker: the `phash-generation` schedule runs at
`0 6-20 * * *`, so a batch of 20 can offer at most `15 x 20 = 300` films a day, and a paced batch
of 100 at most `1500`. **Throughput** is how fast one film is actually read: measured at 67.04 s
per film, a single worker drains about 1288 films in 24 h of continuous work. **What a day may pay
for** is a third number: the standing `TELEGRAM_FINGERPRINT_DAILY_BYTE_BUDGET` of 30 GB at the
measured 75.59 MB per film is ~396 films, before any other Telegram traffic on the same ledger.

Widening the supply with `sync.face_pace_*` therefore buys real time only up to the ledger: past
~396 finished films a day the profile walks its own offer back down (`transfer_budget`,
`budget_capped`) instead of queueing work the day cannot pay for. Reaching a thousand finished
films a day needs an operator to raise the daily byte budget, which this profile never does.

The same keys are documented in `CONFIGURATION.md`; the ceiling of 100 is enforced by the config
loader and again by `common/face_pace.py` at decision time.

#### Telling a viewer apart from indexer traffic

The lease file `/data/cache/active-telegram-playbacks.json` holds opaque handles, not people: a
handle only means "some request on the play route claimed the viewer role". Two independent
sources answer whether somebody was actually watching.

- `resolver_usage_events.kind` is `playback` only for a request that declared viewer intent
  (`usage=playback`) or came in unmarked. Indexer work must declare its own role in the URL
  (`usage=probe` for the bounded codec/availability probes, `usage=background` for a job that
  yields to a viewer) and is recorded as `scan`, so a scan-heavy hour with no `kind='playback'`
  row means nobody was watching, whatever the lease file shows.
- The user agent separates the tools: `Lavf/…` is ffprobe/ffmpeg, `python-httpx/…` is a sync
  worker, and a browser or TV player sends a `Mozilla/…` or device string. The resolver never
  trusts any of that on its own — it is a diagnostic, not an authorisation.

If `/admin/play/.../stream` requests arrive without a `usage` parameter and without the internal
transfer marker, the resolver must treat them as playback: refusing to protect an unmarked
request would leave a real viewer unprotected. The fix therefore lives in every automatic
caller, and the codec backfill names its role explicitly.

#### Optional wide frames for face matching

These switches make the pHash run also keep a few wider JPEG frames per video. The frames come from the same single decode pass that produces the pHash sample, so enabling them does not download anything extra. They are off by default: nothing in the application consumes the frames yet, and every enabled run writes them to disk.

| Variable | Default | Description |
| :--- | :--- | :--- |
| `PHASH_ML_FRAMES_ENABLED` | `false` | Save up to `PHASH_ML_MAX_FRAMES` wider frames per video next to the pHash sample. |
| `PHASH_ML_FRAMES_DIR` | `/data/cache/phash-ml-frames` | Root for the temporary per-job frame directories; each run uses its own `0700` subdirectory, removed when the run ends. |
| `PHASH_ML_FRAME_WIDTH` | `960` | Width of the saved frames, clamped to 320–1920. Small sources keep their own width instead of being upscaled, so a 374 px film yields 374 px frames. |
| `PHASH_ML_MAX_BYTES` | `67108864` | Byte budget for all frames of one video (64 MB), clamped to 0–512 MB; once it is reached, further frames of that video are skipped. |
| `PHASH_ML_MAX_FRAMES` | `25` | Frames per video, clamped to 0–25. |

Measured against a live Telegram stream behind the `256 KiB/s` fingerprinting limiter (3 films: 374x280, 640x360, 1280x720; 25 frames per run):

| Width | pHash | Telegram bytes vs. disabled | Frame bytes per film | Playback latency |
| :--- | :--- | :--- | :--- | :--- |
| `640` | identical | `+0.00%` to `-7.61%` | 226–440 KB | not worse than disabled |
| `960` | identical | `+0.00%` to `-1.76%` | 226–743 KB | not worse than disabled |

#### Face-shadow detection budget

Detection runs inside the pHash process, so it is bounded twice: it stops between
frames once `PHASH_FACE_SHADOW_TIMEOUT_SECONDS` passes, and the callback itself is
abandoned (as `MlTimeout`) if a single detector call never returns. Either way the
pHash result is still produced, and the parent records the attempt with
`reason=skipped:MlTimeout`.

| Variable | Default | Description |
| :--- | :--- | :--- |
| `PHASH_FACE_SHADOW_TIMEOUT_SECONDS` | `60` | Wall-clock budget for detection in one pHash job, clamped to 0–600. `0` removes the limit. Dropped frames are counted as `frames_skipped_deadline`. |
| `ADULT_HUB_BIOMETRIC_ENABLED` | `false` | Master biometric kill switch read by both `sync` and `resolver`. |
| `PHASH_FACE_SHADOW_ENABLED` | `false` | Read per job by both `sync` and `resolver`; setting it back to `false` stops frame extraction and detection on the next film without a restart. |
| `PHASH_SCHEDULE_FACE_ANALYSIS_ENABLED` | `false` | Allows scheduled `phash-generation` in `sync` to keep wide ML frames from the single stream read and enqueue `video_face_analysis_jobs` for `resolver`. |
| `PHASH_FACE_ANALYSIS_SEPARATE` | `false` | Runs face analysis outside the pHash subprocess in `resolver`. |
| `PHASH_FACE_ANALYSIS_QUEUE` | `false` | Runs the dedicated background `face_analysis_worker` inside `resolver`. |
| `FACE_CAST_AUTO_MODE` | `off` | Policy mode in `resolver`: `off`, `shadow`, or `auto`. `shadow` keeps the decision row plus one verdict code per film (would apply / blocked and why) and stores no crop, proposal, name, candidate id or cast list - the mode cannot be widened by a flag. A mode that cannot be read stops the run before anything is stored (`settings_unavailable`), so a transient database error never turns a measurement into a manual-review write. |
| `FACE_CAST_AUTO_APPLY_ENABLED` | `false` | Independent kill switch in `resolver`; must be `true` before `AUTO` can write to `videos.performers`. |
| `FACE_CAST_INDEPENDENT_METADATA_EVIDENCE` | `false` | Opt-in evidence-v2 independent-confirmation gate read per evaluation by `resolver`; `false` keeps the v0.8.17 legacy confirmation path unchanged. `true` reads real resolution schemas and provider-prefixed scene labels with provider-consistent scene id matching and excludes ML/phash/face-shadow/auto-cast/performer-duration derivatives. It never bypasses opt-in, gallery, promo, override or dry-run/auto parity gates. |
| `FACE_CAST_BOUND_ALIAS_SCOPE` | `false` | Only for secondary aliases from synchronization on both sides. Requires both `FACE_CAST_INDEPENDENT_METADATA_EVIDENCE` and `FACE_CAST_IDENTITY_LINK_EVIDENCE`, a unique name, a trusted scene with a single matching provider ID and exact name, and no contradictory evidence. Catalogue-only previews cannot prove this. All opt-in and override checks still apply. |
| `FACE_CAST_IDENTITY_LINK_EVIDENCE` | `false` | Opt-in alias-conflict attribution read per evaluation; `true` explains a hit only through a `confirmed` `performer_identity_links` row naming that exact pair, with its provenance. A `proposed` candidate proves nothing, a `contradicts` record blocks harder, and no code confirms a link without a named actor.
| `FACE_ANALYSIS_RECOVERY_HOURS` | `1` | A `processing` row older than this lost its worker: it returns to the queue while its frames exist, otherwise it is closed as `failed`/`frames_missing`. |

`tools/observe_face_shadow.py --since-hours 24` reports decisions per level and
reason (including `skipped:` attempts), the SHADOW verdicts per film and reason,
pHash timeouts and failures, and pHash duration and transfer for jobs with and
without a decision - the numbers Stage 5.2 watches while normal jobs run. In a
`shadow` pilot it also shows what the pilot cannot write: the decision summary has
no candidate to count, so `performers` stays 0.

#### Cast proposals from the shadow phase

A face decision that names a performer (`auto` or `candidate`) writes one row to
`video_cast_proposals` with source `phash` and the numbers behind it as evidence.
That row is a claim for a reviewer, not a cast change: the panel in
Library → Cast proposals approves, rejects or reverts it, and only an approved
row may be used by a cast write. A failed proposal write is logged and never fails
the pHash job.

#### Reference-gallery lookalike audit

An automatic face match must abstain when two performers' reference galleries are
too similar to tell apart. Comparing every gallery with every other one is
quadratic and costs seconds once the catalog grows (16 s for 1 172 galleries), so
the audit is a catalog job, not part of a film run:

```sh
python3 tools/find_performer_lookalikes.py --top 5            # report only
python3 tools/find_performer_lookalikes.py --top 5 --apply     # store the result
```

`--apply` writes `performer_lookalike_audits` (one row per run) and
`performer_lookalike_exclusions` (one row per performer to abstain on, migration
`0037`). The film worker reads those rows; when no audit exists it falls back to
computing the groups itself, so a fresh database still decides correctly - only
slower. Run it after a batch that changes reference galleries.

### 2.4 Duplicate Detection & Upkeep

| Variable | Default | Description |
| :--- | :--- | :--- |
| `DUPLICATE_AUTO_MERGE_ENABLED` | `false` | Automatically merge detected video duplicates during scheduled runs. |
| `DUPLICATE_AUTO_MERGE_TELEGRAM_FILE_ID` | `true` | Automatically merge videos sharing the identical Telegram file ID. |
| `VIDEO_VISUAL_WORKER_ENABLED` | `false` | Enable background visual duplicate screening in resolver. |
| `HIDE_DEAD_STREAMS` | `true` | Filter out videos whose stream links are confirmed deleted from Telegram. |
| `TELEGRAM_AVAILABILITY_CHECKS_PER_RUN` | `20` | Bounded message availability probes per channel per sync run. |

### 2.5 Supervisor Watchdog & Alarms

| Variable | Default | Description |
| :--- | :--- | :--- |
| `RESOLVER_WATCHDOG_INTERVAL_SECONDS` | `10` | Healthcheck poll interval in seconds. |
| `RESOLVER_WATCHDOG_TIMEOUT_SECONDS` | `4` | Timeout per healthcheck request before marking a failure. |
| `RESOLVER_WATCHDOG_FAILURES` | `3` | Consecutive failed checks before the supervisor restarts resolver (~30 seconds). |
| `RESOLVER_WATCHDOG_STARTUP_GRACE_SECONDS`| `45` | Grace period after container boot before watchdog enforcement begins. |
| `ADMIN_V2_MONITOR_BACKUPS` | `false` | Report missing database backups as an alarm in the Admin UI. |
| `ADMIN_V2_QUEUE_WARNING_SECONDS` | `3600` | Queue delay threshold triggering a warning issue (1 hour). |
| `ADMIN_V2_BACKUP_WARNING_SECONDS` | `129600` | Backup age threshold triggering a warning issue (36 hours). |

---

## 3. Supported Deployment Topologies

### Topology A: Standalone All-In-One (Default Quickstart)
Use `scripts/setup.sh` or `compose.standalone.yml` to run the complete stack on a single host.
- PostgreSQL 17 runs as an isolated container with named volume `postgres_data`.
- Resolver and sync connect via Docker internal DNS.

```sh
# Setup standalone environment
scripts/setup.sh --non-interactive
docker compose -f compose.standalone.yml up -d
```

### Topology B: External PostgreSQL Database
To connect Adult Hub to an existing PostgreSQL 17 cluster (e.g., self-hosted cluster, RDS, Supabase):
1. Create a dedicated database and user:
   ```sql
   CREATE DATABASE adulthub;
   CREATE USER adulthub WITH PASSWORD 'your_secure_password';
   GRANT ALL PRIVILEGES ON DATABASE adulthub TO adulthub;
   ```
2. Configure `.env`:
   ```env
   DATABASE_URL=postgresql://adulthub:your_secure_password@db.internal:5432/adulthub
   ```
3. Run schema migrations:
   ```sh
   python3 migrate_db.py apply
   ```

### Topology C: Reverse Proxy (Caddy / Nginx)
When exposing Adult Hub to companion players (Android TV, Desktop, Phone) over the internet:
1. Route `/play/*` and `/admin/*` to resolver port `8090`.
2. Configure `.env`:
   ```env
   RESOLVER_PUBLIC_URL=https://media.example.org
   PUBLIC_DOMAIN=media.example.org
   ADMIN_PUBLIC=true
   ADMIN_WRITE_TOKEN=your_secret_bearer_token
   RESOLVER_TRUSTED_PROXY_IPS=127.0.0.1,::1,172.18.0.1
   ```
3. Example Caddy configuration:
   ```caddy
   media.example.org {
       reverse_proxy 127.0.0.1:8090 {
           header_up Host {host}
           header_up X-Real-IP {remote_host}
           header_up X-Forwarded-For {remote_host}
           header_up X-Forwarded-Proto {scheme}
       }
   }
   ```

---

## 4. Configuration Migration & Verification

Adult Hub includes built-in migration tools to safely inspect and modernize configurations.

### 4.1 Auditing Environment
Run the audit check to verify settings and detect legacy aliases with redacted values:

```sh
python3 -c "
from common.config_migration import audit_configuration
res = audit_configuration()
print('Valid:', res['valid'])
print('Warnings:', res['warnings'])
print('Aliases in use:', res['aliases_in_use'])
"
```

### 4.2 Importing Legacy YAML Channels to Admin UI Overlay
If you have an existing `config.yaml` and wish to manage all channels exclusively through the web Admin panel without relying on the file:

```sh
# Dry run (inspection only)
python3 -c "
from common.config_migration import import_yaml_sources_to_overlay
print(import_yaml_sources_to_overlay(dry_run=True))
"

# Execute migration (idempotent, does not overwrite Admin edits)
python3 -c "
from common.config_migration import import_yaml_sources_to_overlay
print(import_yaml_sources_to_overlay(dry_run=False))
"
```

### 4.3 Legacy Variable Fallback Matrix

Older environment variables are automatically mapped to their canonical equivalents:

| Legacy Variable | Canonical Variable | Status |
| :--- | :--- | :--- |
| `ADMIN_DUPLICATE_TOKEN` | `ADMIN_WRITE_TOKEN` | Deprecated alias, accepted as fallback |
| `STASH_API_KEY` | `STASHDB_API_KEY` | Compatibility alias, accepted as fallback |
| `THEPORNDB_API_KEY` | `THEPORNDB_API_TOKEN` | Compatibility alias, accepted as fallback |
| `STANDALONE_DATABASE_URL`| `DATABASE_URL` | Standardized, accepted as fallback |
| `LUKAYAN_*` (fingerprints) | `TELEGRAM_*` | Internal legacy aliases |

---

## 5. Troubleshooting Common Issues

### Issue: "DATABASE_URL is not set"
- **Cause**: `.env` file is missing or `DATABASE_URL` is commented out.
- **Fix**: Copy `.env.example` to `.env` and verify `DATABASE_URL=postgresql://user:pass@host:5432/dbname`.

### Issue: "Telegram provider is not configured: set TELEGRAM_API_ID env var"
- **Cause**: Attempted to index or play Telegram media without MTProto credentials.
- **Fix**: Set `TELEGRAM_API_ID` and `TELEGRAM_API_HASH` from https://my.telegram.org.

### Issue: "403 Forbidden: Origin header does not match"
- **Cause**: Admin write operations require the browser `Origin` header to match `PUBLIC_DOMAIN`.
- **Fix**: Ensure your reverse proxy forwards `Host` and `X-Forwarded-Proto` and that `PUBLIC_DOMAIN` in `.env` matches the domain in your browser URL bar.
