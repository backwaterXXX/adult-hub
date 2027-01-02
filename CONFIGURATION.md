# Adult Hub Advanced Configuration Reference

This guide details advanced operational parameters, performance tuning options, deployment architectures, precedence rules, and configuration migration for Adult Hub.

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
│ 4. config.yaml (Checked-in / Mounted YAML, optional)         │ <- Base static configuration
├─────────────────────────────────────────────────────────────┤
│ 5. Built-in Code Defaults (common/config.py)                 │ <- Sane fallback values
└─────────────────────────────────────────────────────────────┘
```

### Precedence Guarantees:
1. **Dynamic Sources Win**: When a Telegram channel is added, edited, or removed via the Admin panel, the change is written to `/data/admin-source-overrides.json`. This override always takes precedence over any channel in `config.yaml`.
2. **Startup Safety**: Container startup **never overwrites** Admin UI values.
3. **Schedule Persistence**: System schedules (`database-backup`, `library-sync`, `artwork-generation`, `scene-fingerprints`, `phash-generation`, `catalog-audit`) are seeded into the `system_schedules` database table on initial boot using `ON CONFLICT DO NOTHING`. Once initialized, schedules edited in the Admin UI (`/admin/schedules`) persist across container restarts and are not reset by environment variables.
4. **Database Connection Precedence**: `DATABASE_URL` is the canonical connection string for PostgreSQL 17. If unset or empty, it falls back to the legacy `STANDALONE_DATABASE_URL`, and in standalone mode defaults to `postgresql://${POSTGRES_USER}:${POSTGRES_PASSWORD}@database:5432/${POSTGRES_DB}`. Inside standalone Docker networks, the database container hostname is `database` (aliased as `postgres` for backward compatibility). The same rule applies to the other legacy `STANDALONE_*` names in section 4.3: the canonical name wins whenever it is set, and the legacy name is used only when it is unset or empty.
5. **Optional `config.yaml`**: `config.yaml` is completely optional. If absent, Adult Hub boots with default sync schedules and sources loaded directly from the Admin overlay. An unset or default container path (`/config/config.yaml`) is tolerated on fresh installs; an explicitly configured missing custom path will fail fast with an actionable error.
6. **Environment Scoping**: Secrets (`DATABASE_URL`, `ADMIN_WRITE_TOKEN`, `TELEGRAM_API_HASH`, etc.) are scoped to the specific container that requires them.

---

## 2. Advanced Configuration Knobs

Configure these settings in `.env` or Compose only when tuning specific performance characteristics. A `.env` value reaches a container only if `docker-compose.yml` passes that variable through; otherwise the container uses the code default.

### 2.1 Concurrency & Cache Tuning

| Variable | Default | Description |
| :--- | :--- | :--- |
| `RESOLVER_CONCURRENCY_LIMIT` | `10` | Maximum simultaneous upstream video stream resolutions. |
| `CACHE_TTL_SECONDS` | `3600` | Resolver LRU cache TTL for stream URLs (60 minutes). |
| `MAX_CACHE_ENTRIES` | `2000` | Maximum entries cached in resolver memory before eviction. |

### 2.2 Telegram Stream & Transfer Tuning

| Variable | Default | Description |
| :--- | :--- | :--- |
| `TELEGRAM_PARALLEL_STREAM_ENABLED` | `true` | Enable multi-worker parallel chunk streaming for playback. |
| `TELEGRAM_DOWNLOAD_WORKERS` | `4` | Parallel chunk download workers per stream when parallel mode is active. |
| `TELEGRAM_DOWNLOAD_GLOBAL_WORKERS` | `12` | Global ceiling on concurrent Telegram download workers. |
| `TELEGRAM_DOWNLOAD_BLOCK_BYTES` | `524288` | Byte size of chunk downloads from Telegram MTProto (512 KB). |
| `TELEGRAM_READ_AHEAD_BYTES` | `67108864` | Read-ahead buffer size for progressive streaming (64 MB). |
| `TELEGRAM_STREAM_CACHE_BYTES` | `268435456`| In-memory ring buffer size for active streams (256 MB). |
| `TELEGRAM_STREAM_CACHE_TTL_SECONDS`| `300` | Cache lifetime for idle playback stream chunks (5 minutes). |
| `PLAYBACK_BUFFER_HYSTERESIS_ENABLED` | `false` | Hold the adaptive read-ahead reserve instead of following each instantaneous sample: deeper right away, shallower only after a confirmed dwell. Ships off (0.8.24) because its gain is measured in simulation only; the retire dwell reuses the governor's `background_resume_stable_seconds` (`15` by default). |
| `MP4_VIEW_ENABLED` | `false` | Serve a self-identified playback session a view of the MP4 — same length and packet bytes, chunk offsets rewritten so the head plays in presentation order — instead of the stored byte order. Ships off (0.8.38); one name drives the whole mechanism and the resolver reads it per request, so either direction needs a recreate. |
| `MP4_VIEW_BINDING_PATH` | `/data/cache/mp4-view-bindings.json` | Durable hashed per-session representation ledger for the safe MP4 view, on the persistent data volume; fail-closed when unreadable or unwritable. |
| `MP4_VIEW_BINDING_TTL_SECONDS` | `21600` | Lifetime of one durable view binding (6 hours; bounded `0.05..604800`). A session that is still reading extends it once less than half of it remains, so one long stream costs at most one write every 3 hours; a record past its horizon is still honoured for another 6 hours. |
| `MP4_VIEW_COHORT_PATH` | `/data/cache/mp4-view-cohort.json` | view71: path to a durable JSON document that narrows `MP4_VIEW_ENABLED` to specific paired devices for a bounded trial. Inert when absent; fail-closed (authorises nothing) when unreadable, corrupt or incomplete. Schema and semantics in the "Cohort gate" note below. |
| `TELEGRAM_DOWNLOAD_BLOCK_TIMEOUT_SECONDS` | `45` | Per-block stall timeout; failed blocks retry immediately. |
| `TELEGRAM_SESSION_PATH` | `/data/telegram.session` | MTProto session database path (falls back to legacy `/cache/telegram.session` if present). |
| `TELEGRAM_SIGNATURE_CHANNEL` | `""` | Telegram handle used in video captions to detect cast lists. |
| `PLAYBACK_PRIORITY_ENABLED` | `true` | While a playback lease is active, yield background pHash/thumbnail/OSHASH/prewarm transfers and keep viewer demand ahead of prefetch; `false` disables the priority path without a migration. |
| `PLAYBACK_PRIORITY_POLL_SECONDS` | `0.5` | Base polling interval for background clients waiting for the last viewer to finish (backs off to 2 s). |
| `PLAYBACK_PRIORITY_WORKER_POLL_SECONDS` | `2` | Worker sleep while a viewer is active; the queue performs no DB probes during that wait. |
| `TELEGRAM_PLAYBACK_LEASE_SECONDS` | `90` | Active playback lease TTL, renewed by heartbeat. |
| `TELEGRAM_PLAYBACK_GRACE_SECONDS` | `5` | Short protection kept after a stream ends so a seek/next Range has no unprotected gap. |
| `TELEGRAM_PLAYBACK_ERROR_GRACE_SECONDS` | `30` | Bounded fail-closed window when the shared lease file/lock is unreadable; afterwards background resumes. |

#### Committed playback reserve (0.8.24+, off by default)

`PLAYBACK_BUFFER_HYSTERESIS_ENABLED` decides how the resolver *holds* the read-ahead window of the
film being watched: with the switch off every block-interval sample is obeyed as it arrives, with it
on a deeper window is taken immediately while a shallower one is applied only after the same target
is seen twice and has been held for `sync.background_resume_stable_seconds` (the governor's dwell,
`15` by default — there is no separate variable for it on purpose). Memory pressure and the
reservation budget override the dwell in both directions, so the retreat under load stays immediate.

The variable is read once, when the resolver builds its stream manager, so **either direction needs
a process restart** (`docker compose up -d --force-recreate resolver`); editing the environment of a
running container changes nothing, which is also why a rollback must be confirmed by reading the
advice again after the restart rather than by reading the file.

Nothing about the flag is guesswork at runtime: `GET /api/v1/playback/capabilities` reports
`adaptive_buffering.reserve_item_diagnostics.enabled` (the effective switch, visible even with no
viewer), `reserve_budget.retire_dwell_seconds` / `dead_band_seconds` / `max_keys` (the rules that
process actually applies, not the ones the file suggests), `reserve_budget.committed_mib` and
`reserve_budget.per_file_ceiling_mib` (RAM the held windows cost, against `TELEGRAM_STREAM_CACHE_BYTES`),
`reserve_budget.transitions` (advice churn, the roadmap's stop signal is > 4 changes/h),
`reserve_item_diagnostics.pending_age_seconds` (how long a shallower target has been held, so the
retreat can be watched coming) and `reserve_scope` (`item` only when exactly one film is watched,
`global` when several are, `idle` when none is — the endpoint takes no item parameter, so a client
cannot be handed another film's window as if it were its own).  Since the session binding landed,
`reserve_scope` is distinct from `advice_scope`: the first counts films in the process, the second
says whether the answer is bound to the asking session's own film (`session`/`global`). The per-file ceiling is
`min(TELEGRAM_READ_AHEAD_BYTES / TELEGRAM_DOWNLOAD_BLOCK_BYTES,
(TELEGRAM_STREAM_CACHE_BYTES - in-flight reservations) / TELEGRAM_DOWNLOAD_BLOCK_BYTES)` blocks, and
the committed window of every file together is what `reserve_budget.committed_mib` sums.

It ships off because its only measured gain so far is a simulation, and because the released clients
(Android TV 0.1.126, web 0.2.11, desktop 0.2.103) either lack a buffer actuator or are not calibrated;
the switch is therefore a server-side experiment for one canary window, with the pilot's stop
criteria applied rather than a tuning pass. See `docs/ROADMAP.md`, *Następnie 1*.

#### Safe MP4 view (0.8.38+, off by default)

`MP4_VIEW_ENABLED` is the one switch for the presentation-order view of an MP4.  With it off every file
goes out in the byte order it was stored in.  With it on, a playback session that names itself may be
served a view of the same file instead: identical length, identical packet bytes, a chunk-offset table
rewritten in the head so the first bytes play in presentation order.  No second variable is needed to
turn the mechanism on — the remaining `MP4_VIEW_*` names only tune a switch that is already on — and a
file that never qualifies keeps the representation it was uploaded with.

One viewer of one file gets one byte order, from its first byte and for as long as the resolver can still
say which one it was: the order a session was served in outlives the record's own eviction, a seek that
arrives after a restart is judged from the file rather than guessed, a request too small to carry a verdict
is bound to the stored answer it gave, and a read that names no session is served the stored file and
leaves nothing behind it.  Qualifying for a view means having a stable `X-Playback-Session-Id` to be
recognised by, because an order this module cannot re-attach to its reader on the next request is a promise
it cannot keep across a restart (ttl38).  That is why switching the name either way is a recreate and not a
mid-stream change.

Named sessions also keep their chosen representation in a small opaque ledger on the persistent data
volume (`MP4_VIEW_BINDING_PATH`, default `/data/cache/mp4-view-bindings.json`) so a resolver restart or
RAM eviction does not move a client without `If-Range` to the other byte order.  A record holds only a
hash of the session/file identity and either `identity` or the 16-hex view digest, expires after
`MP4_VIEW_BINDING_TTL_SECONDS` (default `21600`, bounded to `0.05..604800`; a repeat of a still-live value
costs no write, and a session that is still reading extends its record once less than half of it remains —
so one continuous stream pays at most one durable write every 3 hours, instead of a hard horizon it could
wake up past), and the ledger is capped at 8192 entries (earliest expiry evicted first).  A record is read
back as a lapsed binding rather than as nothing at all for a further 6 hours, so a viewer whose playback
paused past its expiry is still served the order it was already watching, and that read gives the record a
fresh horizon.
Writes are atomic and fail closed: if the ledger cannot be read or written, a new view binding is refused
and stored bytes are served, and a session already bound to a view gets an error rather than a silent
switch if that view cannot be reproduced.  Recovering a lost layout reads the head in the foreground on
the request that needs it, bounded by `MP4_VIEW_PREFIX_BUDGET` (default 4 MiB), and never prefetches in
the background.  Short per-process scope caches (5 s, at most 512 scopes) avoid ledger I/O on Range
requests while still observing expiry and updates from another resolver process.

The resolver reads the name from its own process environment while it plans a read, so the operator's
route is: set `MP4_VIEW_ENABLED=true` in the deployment `.env`, then recreate the resolver
(`docker compose up -d --force-recreate resolver`); with `false` the same recreate is the kill switch.
Every maintained stack — `docker-compose.yml`, `compose.standalone.yml`,
`release/standalone/docker-compose.yml`, `docker-compose.dev.yml` — passes the name to the resolver with
a `false` default, so a release from `main` needs no compose edit and nothing written into a running
container.  Only the `resolver` service receives it — the view exists on the resolver's playback path
alone, and background reads never qualify — and `resolver-standby`, where a stack defines one, inherits
the value through `extends`.

What the switch decides is published, in aggregate only, on the periodic `transfer_metrics` line as
`mp4_view`: `qualify` counts reads by the answer the gate gave (`qualifies`, `probe`, `no-session`,
`role`, `no-total`, `no-file-id`), `raw` counts the named reason a qualified read stayed on the stored
file (`build-busy`, `registry-full`, `layout-none`, `tail-busy`, …), and `registry` carries the
retained bytes, view and pin counts that say whether the 96 MiB ceiling or `MAX_BUILDS` is what bounded
a window. Counts are names and totals — no ids, no file references, no per-request rows. While the
switch is off nothing is booked and no registry gauge is published, so `mp4_view` is `null`: an absent
measurement, never a zero. Read it as "this window never looked" rather than "no viewer qualified"; the
qualification of real sessions with an off switch is what the playback session diagnostics answer
(`tools/report_playback_measurement.py`), not this counter.  The measured window is graded against a named
GO condition by `tools/mp4_view_canary.py`, whose rollout and rollback procedure is
`docs/p0view60-canary/README.md`.

##### Cohort gate for a bounded trial (0.8.43+, inert by default)

The one switch above is process-global: set on, every self-named session qualifies at once. `view71` adds
an optional **narrowing** layer that sits on top of it and is a no-op unless a small JSON document is
present at `MP4_VIEW_COHORT_PATH` (default `/data/cache/mp4-view-cohort.json`, on the persistent data
volume). Nothing here turns the mechanism on — `MP4_VIEW_ENABLED` remains the master gate; the cohort only
decides which devices may *begin* a view while that gate happens to be open. An unconfigured install (no
file, or `"enabled": false`) behaves exactly as the section above describes.

The document (version `1`) authorises a new view only for a device the operator named:

```json
{"v":1,"enabled":true,"deadline_utc":"2027-01-08T00:00:00Z","max_new_sessions":25,
 "stop_new_sessions":false,"allow_devices":["<trusted-paired-device-id>"],"granted":{}}
```

* **Selection is by a trusted paired-device identifier only** — the `device_id` the client session was
  authenticated with, never a user agent, the client-chosen `X-Playback-Session-Id`, or a socket address.
  A read with no paired device (a browser Range request that never carried an authenticated session) is
  served the stored file, so **the web Range path cannot be enrolled in a cohort** until it authenticates a
  paired device; that is a stated limitation, not a silent grant.
* **Fixed UTC deadline and hard cap hold across a restart** and are independent of any worker: expiry is
  evaluated against wall-clock time in the resolver request path itself, and granted slots are written back
  into the same file's `granted` map (hashed, never a raw id), so `max_new_sessions` survives a restart.
* **Immediate stop for new sessions** — set `stop_new_sessions` to `true` (or move `deadline_utc` into
  the past): a *new* binding is refused within the 5 s read cache, no recreate needed. An already-bound
  session keeps the byte order it was served — this gate only refuses to *start* one, so representations
  are never mixed within a seance. The blunt kill switch remains `MP4_VIEW_ENABLED=false` plus a recreate.
* **Fail closed** — an absent file is inert; an unreadable, corrupt, wrong-version or incomplete file
  authorises nothing (every device served the stored file), and the refusal stands for the whole cache
  window rather than decaying into "inert". Absent or erroneous data means no experiment.

Delivery is through the maintained compose stack only: the path is passed to the `resolver` in
`docker-compose.yml`, `compose.standalone.yml`, `release/standalone/docker-compose.yml` and
`docker-compose.dev.yml`, and the file itself lives on the already-mounted `/data` volume — the operator
writes it there (the supported data-volume mechanism, like the binding ledger), no host or Caddy change,
nothing patched into a running container. **Stopping a trial means `stop_new_sessions` (or a deadline in
the past), not deleting the file:** deleting it or setting `"enabled": false` makes the gate inert, and
inert while `MP4_VIEW_ENABLED=true` is the *unrestricted* switch again — every self-named playback session
starts a view. Remove the document only after the master gate is off.

The cohort's own outcomes are tallied **separately** from the canary, on the same periodic
`transfer_metrics` line under `mp4_view.cohort`: `allow`, `no-device`, `not-allowed`, `deadline`,
`stopped`, `limit`, `bad-data`. It is booked only when a cohort is configured (never `off`), so a stock
install measures nothing here, and `tools/mp4_view_canary.py` (a `measure71` tool, left untouched) reads
its own `qualify`/`raw`/`registry` and ignores this key. A cohort denial is booked on the canary's `raw`
side as the benign, already-known `pinned-identity` reason, so the existing canary stays coherent across a
cohort window.

#### Adaptive background resource policy

#### Face analysis pace profile (off by default)

The `sync:` section also accepts `face_pace_enabled` (`false`), `face_pace_base_batch` (`20`),
`face_pace_max_batch` (`100`), `face_pace_step` (`20`), `face_pace_raise_after_seconds` (`900`),
`face_pace_budget_headroom` (`0.10`), `face_pace_queue_backlog_limit` (`300`) and
`face_pace_state_path` (`/data/cache/face-pace-state.json`). `FACE_PACE_ENABLED`,
`FACE_PACE_BASE_BATCH`, `FACE_PACE_MAX_BATCH`, `FACE_PACE_STEP`, `FACE_PACE_RAISE_AFTER_SECONDS`
and `FACE_PACE_STATE_PATH` override them for one host; the panel and its API are unchanged.

While the profile is off, nothing about the batch changes: the `phash-generation` schedule and
`tools/face_only_analysis.py` ask for exactly the number they always asked for, and no governor,
queue or ledger is consulted. Switching it on only widens the **supply** of films handed to the
worker: from the base batch the profile climbs one step per `face_pace_raise_after_seconds`
towards `face_pace_max_batch` while the machine is idle, never above the ceiling of `100`, and
returns to the base batch the moment the governor reports load, a viewer holds a lease, the queue
already holds more than `face_pace_queue_backlog_limit` waiting films, or the daily transfer
ledger cannot pay for one more step. Recovery is stepwise because the governor's own
`background_resume_stable_seconds` must elapse before a level drops. Unreadable telemetry, an
unavailable queue depth, an unmeasurable per-film cost and a corrupt state file all fall back to
the base batch rather than to optimism. Set `face_pace_enabled: false` (or unset the section) to
revert; deleting `face_pace_state_path` starts the ramp from the base again.

The profile reads the transfer ledger, the playback gate and the retry/cooldown rules; it widens
none of them. The standing `TELEGRAM_FINGERPRINT_DAILY_BYTE_BUDGET` of 30 GB stays the hard
ceiling on what a day may finish.

The `sync:` YAML section accepts `background_resource_optimization_enabled` (default `true`), `background_cpu_high`/`background_cpu_low` (`0.85`/`0.60`), `background_memory_high`/`background_memory_low` (`0.85`/`0.65`), `background_high_dwell_seconds` (`5`), `background_resume_stable_seconds` (`15`), `background_max_defer_seconds` (`900`) and `background_sample_seconds` (`5`). Low thresholds must be lower than high thresholds; the sample interval must be positive.

Level 1 halves new background concurrency and batch sizes and defers face analysis first. Level 2 quarters them and also defers pHash, artwork and metadata backfills. Level 3 permits only one background unit. High load must persist through the dwell window; recovery uses the lower thresholds and lowers one level per stable window. A started unit is never cancelled. After `background_max_defer_seconds`, one queued unit is allowed so a long session cannot starve the queue permanently.

The playback lease is only an **approximate activity signal**, not the player's buffer level. CPU and memory are read from the container cgroup and describe the whole container, not an individual film. If no CPU quota is readable, CPU falls back to explicitly shared process-plus-reaped-children counters; without a memory limit, memory utilization remains unavailable rather than being guessed from host RAM. The standalone compose examples do not add resource limits, so an operator must provide container CPU/memory limits for cgroup-based thresholding. Limit changes and reasons are logged without video, channel, stream or biometric identifiers.

Set `sync.background_resource_optimization_enabled: false` or `BACKGROUND_RESOURCE_OPTIMIZATION_ENABLED=false` to restore the previous adaptive policy. The switches are independent: `PLAYBACK_PRIORITY_ENABLED=false` disables the older binary playback deferral but does not disable this governor, and disabling this governor does not disable that older behavior. The governor reads the shared playback lease directly as its approximate activity signal. Apply configuration through the normal operator restart process; no restart is performed by the optimization code itself.

The disk floor is a separate protection from a cache's byte cap, and neither replaces the other: `PHASH_RANGE_CACHE_MAX_BYTES` bounds one directory, while `BACKGROUND_DISK_MIN_FREE_BYTES` / `BACKGROUND_DISK_MIN_FREE_INODES` stop **new** background work whenever the watched filesystem itself is at or below the floor. Nothing is written while it holds — no claim is issued, no sync stage is entered, no background slot is handed out — and nothing is undone: started units finish, viewer demand keeps its own slots, no process is killed, no byte is deleted and no budget is raised to make room. The floor is opt-in and reads the volume the way `df` does (`f_bavail x f_frsize`, so the super-user reserve is never counted as usable space) on the paths in `BACKGROUND_DISK_PATHS`, defaulting to the configured cache, media and data directories. Recovery is automatic on the next sample once free space has climbed past the floor by `BACKGROUND_DISK_RESUME_MARGIN_BYTES`; the CPU/memory ladder then returns each group one level per stable window, again with no operator step. Because one permitted claim past the floor is gigabytes nobody reclaims, the hard gate carries no anti-starvation allowance and stays in force even under `BACKGROUND_RESOURCE_OPTIMIZATION_ENABLED=false`, which switches off budget adaptation, not the refusal to fill a volume. A filesystem that cannot be measured never blocks work: `path_missing`, `statvfs_failed`, `unmeasured` or `floor_implausible` is reported with the other reasons and background continues, so a host without the data mount (tests, a fresh container, a probe that raises) keeps running. Continuing is not the same as saying nothing: the first sample that cannot use a configured floor logs one warning naming the paths it tried and the threshold it could not apply, and one more logs the recovery, so a floor that silently never engages is visible in the log instead of inferred after the volume is full.

Two other places in this repository also ask how much space is left, and they are deliberately not the same mechanism. `UPDATE_MIN_FREE_DISK_MB` (`scripts/update.sh`, documented in `INSTALL.md`) is checked **once, at update time**, in **MiB** from `df -Pk`, and it **fails closed**: a release whose free space cannot be read refuses to change state, because an unreadable volume while migrating schema is a reason not to start. `BACKGROUND_DISK_MIN_FREE_BYTES` is read **repeatedly by a running process**, in **bytes** from `statvfs`, and it **fails open with a warning**: a governor that stopped every background job because a mount name is wrong on a host that never had the data mount would break the catalogue pipeline to protect a filesystem it cannot see. The directions differ for that reason, and setting one value does not set the other.

A zero from `batch_size` is a decision and not a missing answer, and the places that ask for it act on it in the way their own work allows. The face-pace profile hands the run a batch of zero films, which stops it before the first frame is fetched. The schedule dispatcher leaves the slot unclaimed instead of queueing a pass whose size the floor just refused, so the run starts by itself once space returns. A Telegram channel that is already being synced keeps its page size, because `/admin/api/telegram/history` reads a zero limit as its own default and would walk the whole history one message at a time; admission for that channel is the sync stage gate, which does stop it.

From 0.8.36 the zero reaches the work that never asked for a batch, and it reaches it with the pace profile switched off: `FACE_PACE_ENABLED` absent means the standing operator number is handed over, so the refusal now happens in `refuse_under_floor`, which zeroes that number and records `disk_floor` among the decision's reasons instead of pretending the operator configured nothing. The same reading holds the artwork derivative prewarm sweep the sync daemon runs for itself, and the two schedules whose whole job is a large write — the dump and the restore that verifies it. A dump queued while the volume is under its floor is held before it is queued (the slot stays owed, so it starts again on its own) and again when it runs, because space can go after a job was written. Held work is requeued without burning an attempt and records no result, so nothing in the schedule or the restore-test history reads as a pass that happened. Never held: a person's own request — playback, playing a copy, an admin backup from the panel, a schedule's run-now — and the cleanup that lifts a floor, since pruning and orphan removal are how a full volume gets away from it. See `advanced-configuration.md` for the five names and how they reach both services.

Telegram access-state lookup normalizes numeric `-100`/canonical forms and `@name`/`name` aliases, but it does **not** map a `@username` to a numeric Telegram ID (or the reverse) without an explicit mapping. Store the restriction under the same channel form used by the caller, or provide that mapping separately. A missing row means only that no restriction was recorded; it is not proof that Telegram grants access. Database errors and conflicting alias rows fail closed in favor of the most restrictive state. Background prewarm applies this check before scheduling and again before each direct provider read; manual playback does not use the background candidate filter.

### 2.3 Fingerprinting & Video pHash Budgets

| Variable | Default | Description |
| :--- | :--- | :--- |
| `TELEGRAM_FINGERPRINTS_ENABLED` | `true` | Enable automated OSHASH and pHash fingerprinting for metadata matching. |
| `TELEGRAM_FINGERPRINT_BACKFILL_PER_RUN` | `200` | Maximum videos matched via existing fingerprints (OSHASH/pHash) per sync run. Videos with neither fingerprint are skipped until one exists; the `phash-generation` schedule creates pHashes. |
| `TELEGRAM_OSHASH_BACKFILL_PER_RUN` | `500` | Maximum unhashed videos probed with OSHASH per sync run. |
| `TELEGRAM_CODEC_BACKFILL_PER_RUN` | `200` | Maximum films probed for their real video codec per sync run. Clients need it to tell an undecodable DivX/MPEG-4 file from a playable one. |
| `TELEGRAM_PHASH_BATCH_SIZE` | `20` | Number of unhashed videos to compute visual pHash for per pHash generation batch run (e.g. 10, 20, 100). |
| `TELEGRAM_PHASH_ENABLED` | `true` | Match by cached visual pHash when OSHASH yields no duration match. |
| `TELEGRAM_PHASH_BYTE_BUDGET` | `268435456` | Byte limit for remote sample extraction when computing pHash (256 MB). |
| `TELEGRAM_PHASH_TIMEOUT_SECONDS` | `1200` | Timeout per pHash calculation task (20 minutes). |
| `TELEGRAM_FINGERPRINT_DAILY_BYTE_BUDGET` | `30000000000` | Daily bandwidth quota allocated to background fingerprinting (30 GB). |
| `TELEGRAM_FINGERPRINT_MAX_BYTES_PER_SECOND`| `2097152` | Maximum download bandwidth for fingerprinting jobs (2 MB/s). |
| `TELEGRAM_FINGERPRINT_USAGE_PATH` | `/data/cache/telegram-fingerprint-daily-usage.json` | Shared path to persistent daily bandwidth counter between resolver and sync. |
| `RANGE_PROBE_ENABLED` | `false` | Opt-in measurement of repeated background range fetches (0.8.16 T1). Writes anonymous JSONL events next to the range cache and never changes what is fetched. |
| `RANGE_PROBE_DIR` | *(empty → `<cache_dir>/_probe`)* | Single directory for those events; set it to also cover jobs that run without a cache directory. |
| `RANGE_PROBE_MAX_LINES` | `50000` | Events per process file, clamped to 100–2000000. |
| `RANGE_PROBE_MAX_BYTES` | `8388608` | Bytes per process file (8 MiB), clamped to 4096–268435456. |
| `RANGE_PROBE_TTL_SECONDS` | `86400` | Event files older than this are pruned when a probe opens, clamped to 60–2592000. |

The events are read offline by `python3 tools/report_range_repeats.py PROBE_DIR --top 10`, which needs no database and no network; `--demo` checks the tool's own arithmetic.

**Neither analysis tool is inside an image, and that is the way to run them.** `sync/Dockerfile` and `resolver/Dockerfile` copy an explicit list of `tools/*.py` and `report_range_repeats.py` / `measure_sync_resources.py` are not in it, so `docker compose exec sync python tools/report_range_repeats.py …` fails on a missing file. Nothing is missing for the analysis itself: both tools read files and never a service, so they run from a host checkout against the host side of the mount — standalone `./data/cache/phash-ranges/_probe`, production the `DATA_DIR`/`CACHE_DIR` path that maps to `/data/cache`. If the events exist only inside a container, copy them out and analyse them there: `docker compose cp sync:/data/cache/phash-ranges/_probe ./probe` reads the event files, starts nothing and changes nothing in the running services. `tools/measure_sync_resources.py --policy adaptive --output ./report` is likewise a synthetic before/after on this host's own governor module, so it belongs to the checkout too, not to the deployed container. Do not "fix" the missing file by adding a COPY line for a measurement window: an image change mid-window moves the thing being measured.

#### Whose bytes a probe event records (0.8.37)

The `service` field of an event names **the process that fetched the bytes**, never the package the fetching code lives in. This matters because the range gateway is shared: `sync/video_fingerprints.py` is imported by `resolver/phash_subprocess_entry.py` (the child `resolver/phash_worker.py` starts per job) and by `resolver/video_visual_worker.py`, so a resolver download used to be booked to `sync` and a night window could not be attributed to a container at all. Before 0.8.37 the tag was a constant in that shared module.

A role is taken from exactly two places, in this order:

1. `declare_process_role(...)` in the process's own startup code, called before any fetch — `resolver/phash_subprocess_entry.py` and `resolver/video_visual_worker.py` declare `resolver`, `sync/runner.py` and `sync/sync.py` declare `sync`;
2. otherwise the entry point the interpreter was actually executed as (`python -m resolver.…` → `resolver`, `python -m sync.…` → `sync`), read from `__main__.__spec__.name`;
3. anything else stays `?` (`UNLABELLED`). A tool run as `python tools/…` is `?` deliberately: an unknown emitter is worth more than a wrong one, and a label that says "sync" for traffic some other process paid for makes every downstream number unfalsifiable.

Roles are not configurable from outside and there is no marker, flag or API that overrides them per event. That is on purpose — a tag an operator could flip mid-window would make the recorded data unverifiable, and the window is exactly what the tag exists to reconstruct. The consequence for deployments: **the role is fixed by the image, so it arrives with a release, never with an edit of a running process.** Events written before 0.8.37 keep their literal `sync` tag and must be read as "emitter unknown", not as sync traffic.

**Enabling the reporting container is not enabling the producer.** A window records nothing when the flag is on in a service that did no fetching, which is how one night's activation read as an empty catalog: `RANGE_PROBE_ENABLED=true` reached `adult-sync` while every job of the window ran in `adult-resolver`, where the flag stayed `false`. So, for a window you intend to believe:

- set `RANGE_PROBE_ENABLED=true` for **every role that can fetch** — `resolver:` and `sync:` separately. Do not assume `extends` or an override carried the value: render it (`docker compose config`) and read `RANGE_PROBE_ENABLED` back from the process environment of the running container (`/proc/1/environ`), which is what the probe actually sees;
- give each role **its own** `RANGE_PROBE_DIR` (the default `<cache_dir>/_probe` only separates roles that already have separate cache directories). One directory holding two roles is readable — the aggregation key is `(directory, role, pid)` — but a per-task story is easier to defend when the files of a role cannot be confused;
- keep the window out of its own pruning. `RANGE_PROBE_TTL_SECONDS` is measured from `mtime` and pruning runs **when a sink opens**, so pointing a new window at a directory whose files are already older than the TTL deletes the history before the first event is written. Use a fresh directory, or a TTL above the whole comparison window;
- remember `os.environ` is frozen when the container is created. A `.env` or compose change has no effect on a running process: it lands on the next recreate, i.e. with the release. Nothing in the application reloads it, and nothing should be restarted mid-window to force it — a restarted emitter splits the window in two.

**Verifying the numbers before reporting them.** In order, each one checkable without touching production behaviour:

1. `python3 -m tools.report_range_repeats DIR --since … --until …` — the *Per process (pid/service)* rows must name the role you enabled. If the resolver fetched and the rows say `?`, the declaration is missing from that entry point; if they name a container that did not run, the directory is shared.
2. **Empty is not zero.** A probe directory whose `mtime` equals its birth time proves the emitter never ran — no event was written, so there is no measurement to interpret. The report's `NO DATA` status says the same thing from the file side. A `0` for repeated bytes is a different answer: it means spans were measured and none repeated.
3. **Cross-check the sources that do not depend on the probe** for the same window: `video_phash_jobs.bytes_read` and `resolver_usage_events.bytes_repeated` in PostgreSQL, and the `.range` files plus each entry's `usage.json` on disk. The disk view is a *bound*, not the metric: it is per cache entry over the entry's whole life, quantised to the prefetch block, and it has no per-task attribution — it can confirm an order of magnitude and cannot reproduce a percentage.
4. **Trust the invariants the reader asserts**, and refuse a number that breaks them: `in_task + across == total`, `retry + overlap == total`, and process rows adding up to the material totals. Several event files for the same `(pid, role)` are reported as `multi_file_sinks` / `overlapping_prefix_files` and their sums are refused as a measurement; byte-identical files are dropped as `duplicate_files` rather than counted twice.
5. **A measurement must not move the measured quantity.** The role fix changed attribution only: for the same film and the same stream, the served block count and byte totals are identical with and without it. If enabling the probe changes what is fetched, or changes a budget, that is a defect in the probe, not a result.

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
| `RESOLVER_WATCHDOG_FAILURES` | `3` | Consecutive failed checks before the supervisor restarts resolver (30 seconds). |
| `RESOLVER_WATCHDOG_STARTUP_GRACE_SECONDS`| `45` | Grace period after container boot before watchdog enforcement begins. |
| `ADMIN_V2_MONITOR_BACKUPS` | `false` | Report missing database backups as an alarm in the Admin UI. |
| `ADMIN_V2_QUEUE_WARNING_SECONDS` | `3600` | Queue delay threshold triggering a warning issue (1 hour). |
| `ADMIN_V2_BACKUP_WARNING_SECONDS` | `129600` | Backup age threshold triggering a warning issue (36 hours). |

### 2.6 Verified Opt-in Server & Worker pHash Tuning

Configure these opt-in variables only when enabling server-side or worker-uploaded visual fingerprinting.

| Variable | Default | Description |
| :--- | :--- | :--- |
| `PHASH_UPLOAD_ENABLED` | `false` | Enable client or worker uploaded visual pHash fingerprints. |
| `PHASH_SERVER_BYTE_BUDGET` | `268435456` | Byte limit for remote sample extraction when computing server pHash (256 MB). |
| `PHASH_SERVER_TIMEOUT_SECONDS` | `1200` | Timeout per server pHash extraction task (20 minutes). |
| `PHASH_SERVER_BYTES_PER_SECOND` | `2097152` | Download rate limit during active stream extraction (2 MB/s). |
| `PHASH_SERVER_IDLE_BYTES_PER_SECOND` | `10000000` | Download rate limit during idle extraction (10 MB/s). |
| `PHASH_RESOLVER_URL` | `""` | Resolver address an extraction process fetches its byte ranges through. Unset falls back to `RESOLVER_API_URL`, then to `http://127.0.0.1:8090` — loopback is correct inside `resolver` only, so `sync` needs one of the first two (`tools/face_only_analysis.py` refuses a run whose address does not answer). Only `http(s)://host[:port][/admin]` with a well-formed host is accepted: no credentials, query, fragment or other path, port within 1–65535, and an IPv6 literal bracketed and parsing (`http://[::1]:8090`). A refused address reports `resolver_url_invalid` or `resolver_url_unsupported` and never prints the value; an address that only redirects counts as not answering, because extraction asks for status 206 and never follows a redirect. |
| `PHASH_ACCEPTED_DECODER_PROFILES` | `""` | Comma-separated list of allowed decoder profile identifiers. |

#### Scheduled Face Analysis & Reversible Auto-Cast (0.8.2+, Default OFF)

All face-analysis and auto-cast flags default to disabled (`false` / `off`) and require explicit opt-in verification on both the performer and the material/channel before any automatic cast write can happen. Both `sync` and `resolver` containers run as UID `10000` (`appuser`) and mount the same `/data` host volume so `/data/cache/phash-ml-frames` can be written by `sync` and cleaned by `resolver`.

| Variable | Service(s) | Default | Description |
| :--- | :--- | :--- | :--- |
| `ADULT_HUB_BIOMETRIC_ENABLED` | `sync`, `resolver` | `false` | Master biometric kill switch required for any face detection or gallery work. |
| `PHASH_FACE_SHADOW_ENABLED` | `sync`, `resolver` | `false` | Master face-shadow kill switch gating frame extraction and shadow scoring. |
| `PHASH_SCHEDULE_FACE_ANALYSIS_ENABLED` | `sync`, `resolver` | `false` | Lets scheduled `phash-generation` extract frames during the same stream read and enqueue `video_face_analysis_jobs`. |
| `PHASH_ML_FRAMES_DIR` | `sync`, `resolver` | `/data/cache/phash-ml-frames` | Shared directory inside the `/data` mount visible to both `adult-sync` and `adult-resolver` (`0700` per-job subdirectories). |
| `PHASH_FACE_ANALYSIS_QUEUE` | `resolver` | `false` | Enables the background `face_analysis_worker` loop inside `resolver`. |
| `PHASH_FACE_ANALYSIS_SEPARATE` | `resolver` | `false` | Keeps manual/queue `video_phash_jobs` frame extraction separate from detector scoring. |
| `FACE_CAST_AUTO_MODE` | `resolver` | `off` | Auto-cast policy mode: `off` (default), `shadow`, or `auto` (requires `FACE_CAST_AUTO_APPLY_ENABLED=true`). `shadow` has no side effects at all: it keeps the decision row and one verdict code per film - how many would have been cast and why not - and writes no crop, no proposal, no name, no candidate id and no cast list. Nothing lifts that; there is no switch that makes SHADOW store people. If the settings row cannot be read, the run stops before it stores anything about the film and reports `settings_unavailable` instead of a decision - an unreadable row is not `off`, and `off` is the manual review that keeps a candidate on purpose. |
| `FACE_CAST_AUTO_APPLY_ENABLED` | `resolver` | `false` | Independent hard kill switch for automatic cast writes; must be `true` before DB or runtime `auto` mode can modify `videos.performers`. |
| `FACE_CAST_SUPERVISOR_ACTORS` | `resolver` | *(empty)* | Comma-separated operators that `tools/face_cast_control.py --supervised-off` may close the cast mode and the write consent for. Empty authorises nobody, so an unattended supervisor is refused instead of granted; enabling an actor is a configuration decision like turning the feature on. `--off` (the emergency stop) does not consult this list. |
| `FACE_CAST_INDEPENDENT_METADATA_EVIDENCE` | `resolver` | `false` | Opt-in evidence-v2 confirmation gate. Off keeps the v0.8.17 legacy confirmation path unchanged. On reads the real `performer_resolution` writer schemas and provider-prefixed scene labels, still requiring a trusted provider, a provider-consistent scene id tied to the current match, no contradiction/ambiguity, and no ML/phash/face-shadow/auto-cast/performer-duration derivative provenance. |
| `FACE_CAST_BOUND_ALIAS_SCOPE` | `resolver` | `false` | Only for secondary aliases from synchronization on both sides. Requires both `FACE_CAST_INDEPENDENT_METADATA_EVIDENCE` and `FACE_CAST_IDENTITY_LINK_EVIDENCE`, a unique name, a trusted scene with a single matching provider ID and exact name, and no contradictory evidence. Catalogue-only previews cannot prove this. All opt-in and override checks still apply. |
| `FACE_CAST_IDENTITY_LINK_EVIDENCE` | `resolver` | `false` | Opt-in attribution of an alias conflict to a durable `performer_identity_links` record. On, a hit on a row with an operator-confirmed id-level link to the target is explained; a proposed candidate, a standing contradiction, or any row without a link still blocks. Nothing links rows by name and no application path confirms a link by itself. |
| `FACE_ANALYSIS_RECOVERY_HOURS` | `resolver` | `1` | Age after which a `processing` analysis row whose worker died is returned to the queue (or closed as `failed`/`frames_missing` when its frames are gone). |

#### Why Nothing Is Cast, Answered Inside the Image (0.8.41+, read-only)

`tools/face_cast_dry_run.py` ships in both release images for the question the gate cannot answer.
With `FACE_CAST_AUTO_MODE=off` every real decision is `mode_off`, which is exactly right for a
writer and useless for an operator; the only other dry-run route was the admin endpoint, and the
panel is often the thing that is unavailable when the question is asked. The command prints the
supported dry-run's result **verbatim** (`actual`) and, beside it, aggregate cause counts from the
same existing predicates run outside the short-circuit: `chain_first_refusal` (the stage the chain
stopped at) and `co_occurring_causes` (everything else standing in the way — a real name/alias
collision versus a string a synchronizer copied, a refused consent versus a consent row that was
never written, an identity confirmation that is absent versus one the film's own metadata
contradicts, a source or performer grant, proof age, unreadable data). Every bucket carries
`decisions` and distinct `films`, so seven decisions about one film are
never read as seven films, and `consistency` states whether the diagnostic agreed with the gate
rather than asking to be trusted.

Nothing is flipped, created or written: no mode or flag change, no consent row, no identity link,
one server-declared `READ ONLY` transaction ended with `ROLLBACK`, consent rows read without
`FOR SHARE`, no media, no admin endpoint, counts only — an emission guard refuses to print a
payload that grew an identifier. Cost is bounded by `--limit` (the dry-run's own clamp) and
`--budget`; a run that stopped early says so in `truncated` instead of passing a fragment off as
the cohort. Code vocabulary and how to read the numbers: `docs/dryrun-3112/README.md`.

```sh
docker compose exec resolver python3 tools/face_cast_dry_run.py --limit 50 --hours 168
docker compose exec sync python3 tools/face_cast_dry_run.py --actual-only   # real result only
```

#### SHADOW All-Faces Pass (0.8.17, Default OFF)

One detection pass that keeps every usable face per frame next to the existing largest-face decision. Results are aggregate counters in a separate JSON ledger only - no cast, no identity rows, no crops, and no effect on auto-cast. With the flag off the legacy path is bit-identical.

| Variable | Service(s) | Default | Description |
| :--- | :--- | :--- | :--- |
| `FACE_MULTIFACE_SHADOW_ENABLED` | `sync`, `resolver` | `false` | Enables the all-faces SHADOW pass; only an explicit `true` turns it on. |
| `FACE_MULTIFACE_MAX_FACES_PER_FRAME` | `sync`, `resolver` | `8` | Faces kept per frame, clamped to 1-32. |
| `FACE_MULTIFACE_MAX_FACES_PER_VIDEO` | `sync`, `resolver` | `120` | Faces kept per video, clamped to 1-1000. |
| `FACE_MULTIFACE_SHADOW_METRICS_PATH` | `sync`, `resolver` | *(empty → beside the face worker heartbeat)* | JSON ledger path for the aggregate counters. |

#### pHash Download Dedup (0.8.17, Default OFF)

Single-flight for identical scheduled/resolver pHash work: one download serves both, coordination is `flock`-based with atomic claim handover, release on error/cancel and recovery after a crashed owner. Only coordination metadata is shared - never media caches, range ledgers or frame directories. `resolver` and `sync` must see the same `PHASH_DEDUP_DIR` for a shared claim to be possible; a reused result is only accepted when it covers the face frames the waiter still needs.

| Variable | Service(s) | Default | Description |
| :--- | :--- | :--- | :--- |
| `PHASH_DEDUP_ENABLED` | `sync`, `resolver` | `false` | Enables single-flight dedup; with it off every job downloads on its own as before. |
| `PHASH_DEDUP_DIR` | `sync`, `resolver` | `/data/cache/phash-dedup` | Shared coordination directory; must be identical in both services. |
| `PHASH_DEDUP_WAIT_SECONDS` | `sync`, `resolver` | `60` | Bound for a waiter on an in-flight owner. |
| `PHASH_DEDUP_POLL_SECONDS` | `sync`, `resolver` | `0.1` | Waiter poll interval. |
| `PHASH_DEDUP_RESULT_TTL_SECONDS` | `sync`, `resolver` | `600` | Reuse window for published results. |
| `PHASH_DEDUP_ACCESS_CONTEXT` | `sync`, `resolver` | *(empty)* | Optional context label recorded on claims for observability only. |

### 2.7 Catalog Automation: Which Path Runs It

Catalog automation reviews the waiting proposal queue. It has two possible owners and the
service resolves exactly one of them every time it needs to know:

| Owner | Where it runs | When it is chosen |
| :--- | :--- | :--- |
| Independent schedule | `catalog-automation` row in **Admin → Schedules** | The row is enabled. It runs on its own interval and does not need a sync pass. |
| Library-sync stage | The `catalog-automation` stage of the `library-sync` pass | The row is missing, disabled, or still disabled from its first install. |

`sync:` keys (YAML only — these settings have no environment variable, like the other
catalog-automation keys):

| Key | Default | Description |
| :--- | :--- | :--- |
| `catalog_automation_enabled` | `true` | Global switch. `false` stops both owners; the Admin row shows *switched off in the configuration*. |
| `catalog_automation_per_run` | `200` | Proposals one pass looks at. It also bounds the work when the schedule owns the pass. |
| `catalog_automation_independent_enabled` | `false` | Arms the independent schedule on the next start: the row is seeded enabled. Leave `false` to keep the work inside the library sync. |
| `catalog_automation_interval_minutes` | `30` | Base interval of the independent schedule (seeded cron) and the base for the adaptive backoff below. |
| `catalog_automation_adaptive` | `true` | Stretch the interval after an empty pass and shorten it after a truncated one. `false` keeps the base interval. |
| `catalog_automation_min_interval_minutes` | `15` | Shortest adaptive interval, used when a pass hit its per-run limit. |
| `catalog_automation_max_interval_minutes` | `120` | Longest adaptive interval, also caps the failure backoff. |

Precedence, highest first:

1. `catalog_automation_enabled: false` — nothing runs, whichever row exists.
2. An **enabled** `catalog-automation` row — the independent schedule owns cyclic runs.
3. A row **disabled in Admin** — the library sync runs the stage instead; the Admin panel says so.
4. A row still at its initial revision and disabled — `catalog_automation_independent_enabled`
   explains the state in the Admin panel, and the library sync keeps running the stage until a
   restart seeds the row enabled or an operator enables it in Admin.
5. The `catalog-automation` stage switched off in Admin while no schedule owns it — nothing runs
   and the Admin panel marks the row **with a problem**, rather than reporting a stale success.

An operator's own "Run now" request is honoured even when the row is disabled, because it is an
explicit instruction from a person, not a cyclic slot.

**Returning to the library sync:** open **Admin → Schedules**, disable the `catalog-automation`
row, and set `catalog_automation_independent_enabled: false` so the next start does not seed it
enabled again. The next sync pass picks the stage up; its result appears under `library-sync` in
the same panel, and the stage row shows the last automatic pass.

**Moving to the independent schedule:** set `catalog_automation_independent_enabled: true` and
restart the stack, or simply enable the row in Admin for an immediate switch. Leave
`catalog_automation_interval_minutes` at a value that keeps up with the queue; the adaptive
backoff stretches it when nothing waits.

When a run finds the sync pass holding the lock, the schedule records
`skipped_overlap` ("Previous run still active") and retries after about two minutes instead of
waiting for the full interval. A run an operator queued in the meantime always wins.

### 2.8 External Source Fates & Hold Windows

| Variable | Default | Description |
| :--- | :--- | :--- |
| `EXTERNAL_SOURCE_HOLD_SECONDS` | `21600` | How long a source that stopped answering (transport failure, HTTP 5xx, flood-wait, revoked credentials, disabled source) holds its records instead of burning retries on them. Clamped to 60–604800; anything that is not a positive number keeps the shipped default. |
| `EXTERNAL_SOURCE_ERROR_MAX_STREAK` | `6` | Consecutive failures after which an unclassified error stops walking the backoff ladder and is filed as `exhausted` for 30 days — the window `no_match` already earns. Clamped to 2–1000. |

Both knobs change only how long a record waits. Neither needs a migration.

**What a decision is.** Every fate is one row in `automation_decisions` with
`kind='source_attempt'`, `actor='source-fate'`, `decision='defer'`, `changed=false`
and `proposal_id=NULL`, so it is a note about an automatic choice rather than a
proposal, and it cannot move a qualification onto an administrator. The three rule
ids (`defer.source_quarantine`, `defer.source_exhausted`,
`defer.source_unsupported`) are registered in `common/automation_attention.py` as
`WAITING`: the system is holding the work, nobody owes it a click. `details` carries
the facts that explain the row — `entity_type`, `source`, `cause`, `fate`, `scope`,
`error_streak`, `recheck_seconds`, a sanitized `last_error_code` and a `note` of at
most 160 characters. No credential, URL or response body is ever stored.

**Two scopes, so one outage costs one row.** `scope='source'` files a single episode
per hold window however many films or performers the outage touched. `scope='record'`
belongs to one entity and is filed only when that entity crosses a line: a fate that
changed, or the last retry turning into `exhausted`. A provider that is down for a
day is therefore a handful of rows and one warning, not one per record.

**When it ends.** The horizon is a `next_attempt_at` value on
`external_metadata_attempts` and never a status column, so the pools that already run
on `next_attempt_at <= CURRENT_TIMESTAMP` take the row back without anyone editing it.
Any answer from the source closes the journal row: `reverted_at` is stamped and
`reverted_by` names the reason — `source-fate:answered` when the source replies,
`source-fate:superseded` when a different failure took over, `source-fate:released`
for an operator. `release_source_fate(conn, source=..., actor=...)` lifts a hold
without rewriting history.

**Retention.** `common/history_retention.py` prunes an
`external_metadata_attempts` row ten days after its horizon passed and never touches
`automation_decisions`, so the journal keeps the reasoning while the register stays
small. The rows it keeps are each worth reading: one per record per transition, plus
at most about four source episodes a day for a provider that is genuinely down.
Nothing is swept aside, and no row waits for a human to delete it.

---

## 3. Supported Deployment Topologies

### Topology A: Standalone All-In-One (Default Quickstart)
Use `scripts/setup.sh` or `compose.standalone.yml` to run the complete stack on a single host.
- PostgreSQL 17 runs as an isolated container with named volume `postgres_data`.
- Resolver and sync connect via Docker internal DNS.
- Automated database backups run via durable queue jobs claimed directly by the sync worker (no separate backup container).

```sh
# Setup standalone environment
scripts/setup.sh --non-interactive
docker compose -p adult-hub-standalone -f compose.standalone.yml up -d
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

### Topology C: Secure Reverse Proxy (Caddy / Nginx)
When exposing Adult Hub to companion players (Android TV, Desktop, Phone) over the internet:

> [!WARNING]
> **Admin Route Protection**: Do not expose management routes (`/admin/*`) publicly without explicit access controls (such as a VPN, client IP whitelist, or reverse-proxy basic auth). Remote playback clients and companion players only require access to playback and thumbnail endpoints (`/play/*`, `/admin/play/*`, `/api/thumb*`, and `/admin/api/thumb*`).

1. Route `/play/*`, `/admin/play/*`, `/api/thumb*`, and `/admin/api/thumb*` to Resolver port `8090`.
2. Restrict root `/admin/` access to trusted networks (e.g. LAN / VPN).
3. If public Admin access is explicitly desired, enable `ADMIN_PUBLIC=true` and configure `PUBLIC_DOMAIN`. Keep access controls on the reverse proxy and use HTTPS. To enable the optional application-level check, set `ADMIN_ACCESS_TOKEN` to a strong secret. In the browser, enter `admin` as the username and the token as the password. API callers can send it as a Bearer token. Management writes still require a matching Origin. Leaving `ADMIN_ACCESS_TOKEN` empty keeps the existing access rules. By default (`ADMIN_PUBLIC=false`), requests arriving via `PUBLIC_DOMAIN` are denied access to management routes.
4. Example Caddy configuration:
   ```caddy
   media.example.org {
       # Playback stream resolution and artwork (required for companion players)
       handle /play/* {
           reverse_proxy 127.0.0.1:8090
       }
       handle /admin/play/* {
           reverse_proxy 127.0.0.1:8090
       }
       handle /api/thumb* {
           reverse_proxy 127.0.0.1:8090
       }
       handle /admin/api/thumb* {
           reverse_proxy 127.0.0.1:8090
       }

       # Management interface restricted to trusted local network
       @trusted_admin {
           remote_ip 127.0.0.1 10.0.0.0/8 172.16.0.0/12 192.168.0.0/16
           path /admin*
       }
       handle @trusted_admin {
           reverse_proxy 127.0.0.1:8090
       }

       # Block all other /admin access from the public internet
       handle /admin* {
           respond "Access Denied" 403
       }

       # Answer everything else with a 404
       handle {
           respond "Not Found" 404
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
If you have an existing `config.yaml` and wish to manage all channels exclusively through the web Admin panel without relying on static files:

```sh
# Dry run (inspection only, completely side-effect-free)
python3 -c "
from common.config_migration import import_yaml_sources_to_overlay
print(import_yaml_sources_to_overlay(dry_run=True))
"

# Execute migration (atomic lock, idempotent, preserves all Admin UI edits)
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
| `STANDALONE_DATABASE_URL`| `DATABASE_URL` | Legacy standalone name, accepted as fallback |
| `STANDALONE_ADMIN_PUBLIC`| `ADMIN_PUBLIC` | Legacy standalone name, accepted as fallback |
| `STANDALONE_STREAM_RESOLVER_URL` | `RESOLVER_PUBLIC_URL` | Legacy standalone name, accepted as fallback. `RESOLVER_PUBLIC_URL` takes precedence when both are set |
| `RESOLVER_TRUSTED_PROXY_IPS`| `FORWARDED_ALLOW_IPS`| Compatibility alias, accepted as fallback |
| `MEDIA_PATH` | `MEDIA_DIR` | Directory path alias, accepted as fallback |

---

## 5. Troubleshooting Common Issues

### Issue: "DATABASE_URL is not configured"
- **Cause**: `.env` file is missing or `DATABASE_URL` is commented out.
- **Fix**: Copy `.env.example` to `.env` and verify `DATABASE_URL=postgresql://user:pass@host:5432/dbname`.

### Issue: "Setting 'ADMIN_WRITE_TOKEN' cannot be whitespace-only"
- **Cause**: An empty string with spaces was supplied for `ADMIN_WRITE_TOKEN`.
- **Fix**: Provide a valid secret token string or leave the variable completely unset/empty to run without token authorization.

### Issue: "403 Forbidden: Origin header does not match"
- **Cause**: Admin write operations require the browser `Origin` header to match `PUBLIC_DOMAIN` or the local host authority.
- **Fix**: Ensure your reverse proxy forwards `Host` and `X-Forwarded-Proto` and that `PUBLIC_DOMAIN` in `.env` matches the domain in your browser URL bar.

## 6. Quarantine & Retention Policy

Blocked channels leave their catalog rows behind on purpose: the metadata, pHash
fingerprints and source provenance are the only evidence of what those posts
contained, and they are what lets the deduplication pass match the same scene
when it appears on a channel that still works.

Nothing removes these rows on a timer.

### 6.1 What the quarantine holds

| Location | Holds | Removed when |
|---|---|---|
| `telegram_unavailable_quarantine` (table) | one row per Telegram post that missed twice: `suspect` after the first miss, `quarantined` after the second, plus the moved file list | the post answers again (the row is deleted and the files move back), or an operator removes the channel |
| `DATA_DIR/telegram-unavailable-quarantine/` | poster artwork for posts with no working Telegram source | a source becomes available again (artwork moves back to the media tree) |
| `DATA_DIR/duplicate-quarantine/<job id>/` | the files of items hidden or merged by a duplicate decision, kept for undo | undo restores them; there is no automatic expiry |

Quarantined rows keep `playable = 0`, so the client catalog never lists them, but
the row, its `video_sources`, its categories and its fingerprints stay in place.

### 6.2 What is never deleted by a timer

- **Telegram rows.** `sync.library_cleanup.cleanup_retention()` only considers
  providers other than `telegram`, and `cleanup_orphaned_entries()` excludes every
  video with a `quarantined` row through `NOT EXISTS`.
- **Files of quarantined videos.** They were moved out of the media tree, so the
  orphan detector cannot see them as missing files either.
- **Rows of a channel that left the configuration.** `is_cleanup_allowed()`
  requires the provider *and* the channel to be enabled in the current
  configuration and to have synced successfully in this run, so a blocked channel
  can never pass the gate.

`sync.retention_days` prunes only non-Telegram providers that synced fine in the
same run; the Telegram catalogue is out of its reach.

### 6.3 What is deleted, and when

- A duplicate decision (`hide`, `merge`) retires the losing row, but stores the
  full row, its sources, categories and file list in
  `video_duplicate_decisions.snapshot`, which undo restores. Active decisions are
  retained by the history job.
- Removing a channel through the admin job deletes that channel's own videos and
  its quarantine rows after restoring the moved files. Videos that another active
  source still serves are preserved (`_deletable_videos` counts them as
  `preserved_shared`).
- The monthly history retention (`common/history_retention.py`) prunes only
  bookkeeping older than one month: `admin_action_events`, `admin_audit_events`,
  `external_metadata_attempts`, `video_duplicate_jobs` and restored
  `admin_orphan_quarantine` entries. Active decisions, active quarantines and
  running jobs are skipped.

### 6.4 Why the metadata earns its disk space

The deduplication pass sorts candidate keepers by `playable` first, so a live
duplicate always outranks a blocked one and a merge cannot retire working content
in favour of a dead row. When the merge runs the other way, the loser's title,
performers and tags are copied into the keeper, so a blocked post still enriches
the live copy of the same scene. Deleting quarantined rows would therefore throw
away the only record of those scenes and the fingerprints that recognise them.

