# Adult Hub Installation and Operations Guide

This guide covers deployment options, operational workflows, storage architecture, backup procedures, catalog clients, and troubleshooting for Adult Hub.

For a fast three-command setup on a new system, see the [Quick Start in README.md](README.md#quick-start).

---

## Table of Contents

1. [Deployment Architectures](#1-deployment-architectures)
2. [Standalone Prebuilt Image Bundle (Downloadable Archive)](#2-standalone-prebuilt-image-bundle-downloadable-archive)
   - [Overview and Bundle Contents](#overview-and-bundle-contents)
   - [Prerequisites](#prerequisites)
   - [Three-Step Installation](#three-step-installation)
   - [Interactive Telegram Authentication Service](#interactive-telegram-authentication-service)
   - [Network Binding and Client-Facing Playback](#network-binding-and-client-facing-playback)
   - [Updating Prebuilt Deployments](#updating-prebuilt-deployments)
3. [Standalone Repository Installer (`make setup`)](#3-standalone-repository-installer-make-setup)
   - [Overview and Directory Layout](#overview-and-directory-layout)
   - [Running `make setup`](#running-make-setup)
   - [Setup Options, Prebuilt Consumption, and Source Build](#setup-options-prebuilt-consumption-and-source-build)
   - [Resuming or Recovering Interrupted Setup](#resuming-or-recovering-interrupted-setup)
4. [Existing Infrastructure / Production Deployment (`make deploy`)](#4-existing-infrastructure-production-deployment-make-deploy)
   - [Overview and Differences from Standalone](#overview-and-differences-from-standalone)
   - [Prerequisites and External Services](#prerequisites-and-external-services)
   - [Initial Configuration](#initial-configuration)
   - [Applying Migrations](#applying-migrations)
   - [Deployment with `make deploy`](#deployment-with-make-deploy)
5. [Maintenance and Updates](#5-maintenance-and-updates)
   - [Updating Prebuilt Standalone Deployments](#updating-prebuilt-standalone-deployments)
   - [Updating Repository Standalone Deployments (`make update`)](#updating-repository-standalone-deployments-make-update)
   - [Updating Production Deployments (WTR with prebuilt GHCR images)](#updating-production-deployments-wtr-with-prebuilt-ghcr-images)
   - [Upgrading to and Rolling Back 0.8.4 (Playback Priority)](#upgrading-to-and-rolling-back-084-playback-priority)
   - [Upgrading to and Rolling Back 0.8.5 (Legacy Suggestions and the Automation Stop)](#upgrading-to-and-rolling-back-085-legacy-suggestions-and-the-automation-stop)
   - [Upgrading to and Rolling Back 0.8.6 (Client pHash and Partial Playback Metrics)](#upgrading-to-and-rolling-back-086-client-phash-and-partial-playback-metrics)
   - [Upgrading to and Rolling Back 0.8.7 (Seek Cancellation)](#upgrading-to-and-rolling-back-087-seek-cancellation)
   - [Upgrading to and Rolling Back 0.8.8 (Transfer Metrics and Idle Measurement)](#upgrading-to-and-rolling-back-088-transfer-metrics-and-idle-measurement)
   - [Upgrading to and Rolling Back 0.8.9 (Disconnect Classification and ContextVar Fix)](#upgrading-to-and-rolling-back-089-disconnect-classification-and-contextvar-fix)
   - [Upgrading to and Rolling Back 0.8.10 (Adaptive Background Resource Control & Channel Access Guards)](#upgrading-to-and-rolling-back-0810-adaptive-background-resource-control--channel-access-guards)
   - [Upgrading to and Rolling Back 0.8.11 (Multi-Account Telegram Telemetry, Routing & Failover)](#upgrading-to-and-rolling-back-0811-multi-account-telegram-telemetry-routing--failover)
   - [Schema History, Rollback and Recovery](#schema-history-rollback-and-recovery)
6. [Storage, Volumes, and Data Persistence](#6-storage-volumes-and-data-persistence)
7. [Backup and Database Restoration](#7-backup-and-database-restoration)
   - [Automated Scheduled Backups](#automated-scheduled-backups)
   - [Manual Database Snapshots](#manual-database-snapshots)
   - [Restore Test of the Newest Backup (0.8.3, Default OFF)](#restore-test-of-the-newest-backup-083-default-off)
   - [What a Database Snapshot Does Not Contain](#what-a-database-snapshot-does-not-contain)
   - [Which Container Runs What](#which-container-runs-what)
   - [Restoring from a Backup](#restoring-from-a-backup)
8. [Catalog Clients and Companion Players](#8-catalog-clients-and-companion-players)
   - [Artwork Storage](#artwork-storage)
   - [Client API Access](#client-api-access)
9. [Reverse Proxy and Network Configuration](#9-reverse-proxy-and-network-configuration)
   - [Routing Requirements](#routing-requirements)
   - [Adult Hub Client API v1](#adult-hub-client-api-v1)
   - [Example Caddy Configuration](#example-caddy-configuration)
   - [Trusted Proxy Configuration](#trusted-proxy-configuration)
10. [Troubleshooting and Common Issues](#10-troubleshooting-and-common-issues)
11. [Operational Limitations and Safety Bounds](#11-operational-limitations-and-safety-bounds)
12. [Verification Scope and Runtime Limits](#12-verification-scope-and-runtime-limits)

---

## 1. Deployment Architectures

Adult Hub supports three deployment workflows:

| Feature | Prebuilt Release Bundle (Recommended) | Standalone Repository Installer | Existing Infrastructure / Production |
|---|---|---|---|
| **Primary File** | `docker-compose.yml` (from bundle) | `compose.standalone.yml` | `docker-compose.yml` |
| **Compose Project** | `adult-hub-standalone` | `adult-hub-standalone` | `adult-hub` |
| **Setup Workflow** | `pull` -> `run telegram-auth` -> `up -d` | `make setup` (`scripts/setup.sh`) | Manual config + `make deploy` |
| **Update Command** | `docker compose pull && docker compose up -d` | `make update` (`scripts/update.sh`) | `make deploy` |
| **Build Directives** | None (prebuilt published images) | Local build fallback / `--source-build` | Source build via `make deploy` |
| **Marker in `.env`** | `ADULT_HUB_STANDALONE=true` | `ADULT_HUB_STANDALONE=true` | None (omitted) |
| **Database** | Bundled PostgreSQL 17 (`postgres:17-alpine`) | Bundled PostgreSQL 17 (`postgres:17-alpine`) | External PostgreSQL 17 cluster |
| **Database Migrations**| Automatic via ephemeral `migration` container | Automatic via ephemeral `migration` container | Manual via `python3 migrate_db.py apply` |
| **Docker Network** | Internal Compose network | Internal Compose network | External network (`selfhost`) |
| **Data Layout** | Isolated under `./data`, `./media`, `./cache` | Isolated under `./standalone/` | Dedicated host paths (`./data`, etc.) |

---

## 2. Standalone Prebuilt Image Bundle (Downloadable Archive)

The standalone release bundle is the fastest and cleanest installation method for users who do not intend to modify the Adult Hub codebase. It does not require cloning the Git repository, installing build dependencies, or compiling container images locally.

> [!NOTE]
> **Prebuilt Image Availability**: Official container images (`ghcr.io/backwaterxxx/adult-hub-resolver` and `ghcr.io/backwaterxxx/adult-hub-sync`) are published automatically to the GitHub Container Registry (GHCR) upon publication of tagged releases.

### Overview and Bundle Contents

The downloadable archive (`adult-hub-standalone-v0.6.0.tar.gz` or `.zip`) contains everything needed to operate the stack:

```
adult-hub/
├── docker-compose.yml        # Self-contained Compose file (no build directives or repo mounts)
├── .env.example              # Environment configuration template
├── config.example.yaml       # Channel and sync configuration template
└── README.md                 # Quick reference instructions
```

### Prerequisites

- **Docker Engine** (24.0+) with the **Docker Compose v2** plugin (`docker compose`).
- **Telegram MTProto API Credentials**: Register an application at [my.telegram.org](https://my.telegram.org) under *API development tools* to obtain an integer `API ID` and hexadecimal `API Hash`.
- Access to your Telegram account to receive login codes and 2FA authentication.

### Three-Step Installation

1. **Extract Release Bundle & Prepare Configuration**:

   ```sh
   mkdir adult-hub && cd adult-hub
   curl -sSL https://github.com/backwaterXXX/adult-hub/releases/latest/download/adult-hub-standalone.tar.gz | tar -xz
   cp .env.example .env
   ```

   > [!NOTE]
   > `config.yaml` is optional: you can add channels directly via the Admin UI, or copy `cp config.example.yaml config.yaml` if you prefer static configuration. For advanced overrides, see [CONFIGURATION.md](CONFIGURATION.md).

   Edit `.env` to configure:
   - `POSTGRES_PASSWORD`: A strong random password for the internal database.
   - `ADMIN_ACCESS_TOKEN`: Optional secret for the web admin panel and management API.
   - `TELEGRAM_API_ID` and `TELEGRAM_API_HASH`: Your Telegram API credentials from [my.telegram.org](https://my.telegram.org).

2. **Pull Images & Authenticate Telegram**:

   Pull the prebuilt images:
   ```sh
   docker compose pull
   ```

   Run the interactive Telegram login service:
   ```sh
   docker compose run --rm telegram-auth
   ```

   Follow the interactive prompts:
   - Enter your phone number in international format (e.g. `+1234567890`).
   - Enter the login code delivered to your Telegram app.
   - Enter your 2FA cloud password if enabled.

   The session token is saved securely to `./data/telegram.session`.

3. **Start Core and Application Services**:

   ```sh
   docker compose up -d
   ```

   Docker Compose starts PostgreSQL, executes schema migrations via an ephemeral `migration` container gated by `service_completed_successfully`, and brings up the Resolver API and the Sync worker (which also runs scheduled backups and queue processing). This applies to the standalone stack (`compose.standalone.yml` / the release Compose file).

### Interactive Telegram Authentication Service

The `telegram-auth` service is declared under the `tools` Compose profile (`profiles: ["tools"]`). This design guarantees that:
- `docker compose up -d` will **never** inadvertently start or block on the authentication service.
- Running `docker compose run --rm telegram-auth` executes in an isolated one-off container before long-running services start, preventing SQLite session database lock collisions on `telegram.session`.
- Startup of `sync` will fail fast and clearly if `telegram.session` has not been generated yet, advising the operator to run `telegram-auth`.

### Network Binding and Client-Facing Playback

By default, services bind to `127.0.0.1` (loopback) for security. To enable streaming to smart TVs, Android TV players, and companion apps on your home network:

1. In `.env`, set `RESOLVER_BIND_IP` to your host's private LAN IP (e.g. `192.168.1.100`):
   ```env
   RESOLVER_BIND_IP=192.168.1.100
   ```
2. Set `RESOLVER_PUBLIC_URL` to your resolver endpoint reachable by client devices:
   ```env
   RESOLVER_PUBLIC_URL=http://192.168.1.100:8090
   ```
   Inside the Docker bridge network, services use Compose internal DNS (`http://resolver:8090`), while client-facing players use the configured LAN URL.

### Updating Prebuilt Deployments

To update an existing release bundle installation to a new version:

```sh
docker compose pull
docker compose up -d
```

Compose automatically downloads newer image versions, runs schema migrations via the migration container, and restarts application services without modifying configuration, media, or database files.

---

## 3. Standalone Repository Installer (`make setup`)

Standalone deployment via repository checkout bundles all services (PostgreSQL 17, Resolver, and Sync worker). It requires no pre-existing database or external Docker network.

### Overview and Directory Layout

Standalone deployment stores all runtime files in an isolated `./standalone/` directory:

```
adult-hub/
├── .env                          # Root environment with ADULT_HUB_STANDALONE=true
├── compose.standalone.yml        # Standalone Compose specification
└── standalone/
    ├── config.yaml               # Application configuration (sync & channel sources)
    ├── data/                     # Mounted to /data (Telegram session, SQLite locks, linkcheck logs)
    │   └── backups/              # Automated database snapshots
    ├── cache/                    # Mounted to /cache (worker capabilities, temp caches)
    └── media/                    # Mounted to /media/adult (poster artwork)
```

In addition, Docker manages one named volume for the database state:
- `adult-hub-standalone_postgres_data`: PostgreSQL cluster files (`/var/lib/postgresql/data`).

### Running `make setup`

Run the interactive installer from the repository root:

```sh
make setup
```

The installer executes `scripts/setup.sh` and performs the following steps:

1. **Safety Environment Check**:
   - Refuses to run if a production `.env` (without `ADULT_HUB_STANDALONE=true`) exists.
   - Refuses to run if an active production Compose project `adult-hub` is running.
   - Refuses to run if an existing `postgres_data` volume is detected without credentials in `.env`, preventing accidental database password desynchronization.
2. **Prerequisites Check**: Verifies Docker CLI, Compose v2 (`docker compose`), daemon accessibility, and write permissions in the repository.
3. **Network Mode Selection**:
   - **Loopback (`127.0.0.1`)** [Default]: Safe host-only binding. Resolver binds to `127.0.0.1:8090`. Services are not accessible from external network devices.
   - **Local Network (LAN)**: Detects host network interfaces and binds to a specific private LAN IP (e.g., `192.168.1.50`). Allows smart TVs, Android TV players, and phones on your home network to access streams. Wildcard `0.0.0.0` is prohibited for safety.
4. **Port Conflict Detection**: Probes candidate ports (default `8090` for Resolver). If occupied, automatically suggests and allows choosing available alternative ports.
5. **Directory Creation**: Initializes `./standalone/data/backups`, `./standalone/cache`, and `./standalone/media` with restricted permissions (`chmod 750`).
6. **Credential Generation**: Atomically writes a new `.env` (mode `0600`) with cryptographically secure random values for `POSTGRES_PASSWORD` and `ADMIN_WRITE_TOKEN`.
7. **Configuration Generation**: Writes an initial `standalone/config.yaml` with a valid default sync configuration and an empty `channels: []` list.
8. **Core Service Startup and Migration**:
   - Starts the `database` container.
   - Awaits database health check.
   - Runs database schema migrations via a one-off `migration` container.
9. **Interactive Telegram Authentication**:
   - Prompts for your Telegram `API ID` and `API Hash` (from [my.telegram.org](https://my.telegram.org)).
   - Checks if resolver or sync containers are running to prevent SQLite session locking.
   - Runs `python3 -m resolver.providers.telegram_auth auth` in an interactive container. Enter your phone number (international format, e.g. `+1234567890`), login code received in Telegram, and 2FA password (if enabled).
10. **Application Stack Startup**: Starts `resolver` and `sync` services once authorization succeeds. If authentication is postponed, the database service remains running while resolver and sync remain withheld until authorization is completed.

### Setup Options, Prebuilt Consumption, and Source Build

By default, `scripts/setup.sh` is configured to consume prebuilt published container images (`ghcr.io/backwaterxxx/adult-hub-resolver` and `ghcr.io/backwaterxxx/adult-hub-sync`). If the prebuilt images are not yet available on the registry (for example, on development branches prior to publication), the installer falls back to building images from repository source.

To explicitly force building from local source:

```sh
scripts/setup.sh --source-build
# or using make:
make setup SOURCE_BUILD=1
```

You can also bypass prompts or inspect status using flags with `scripts/setup.sh`:

```sh
# Show configuration summary and service health without modifying anything
scripts/setup.sh --status

# Non-interactive loopback installation (useful for headless setups or scripts)
scripts/setup.sh -y --bind-mode loopback

# Non-interactive LAN installation binding to a specific host IP
scripts/setup.sh -y --bind-mode lan --bind-ip 192.168.1.100

# Custom port assignments
scripts/setup.sh --resolver-port 8091

# Prepare config and directories without launching Docker containers
scripts/setup.sh --skip-docker-start

# Force building images from local source code
scripts/setup.sh --source-build
```

Available flags:
- `-h, --help`: Display usage summary.
- `-y, --non-interactive`: Accept defaults or environment variables without prompting.
- `--status`: Display current service status, endpoints, and authentication state without altering files.
- `--source-build`: Build container images locally from repository Dockerfiles instead of consuming prebuilt images.
- `--bind-mode MODE`: Network binding mode: `loopback` (default) or `lan`.
- `--bind-ip IP`: Private IP address to bind (required when `--bind-mode lan` is used non-interactively).
- `--resolver-port PORT`: Port for resolver API and admin panel (default: `8090`).
- `--public-url URL`: Client-facing stream URL for LAN playback.
- `--skip-docker-start`: Generate `.env`, configuration, and directories without starting containers.
- `--skip-docker-check`: Skip Docker daemon connectivity check (useful for automated testing or non-standard environments).
- `--docker-bin PATH`: Custom path to Docker binary (default: `docker`).
- `--root-dir PATH`: Target installation root (default: repository root).

### Resuming or Recovering Interrupted Setup

The installer is idempotent and safe to re-run at any time:

- **Interrupted Network/Credential Wizard**: If setup is halted before containers start, running `make setup` again re-reads any preserved values or re-prompts safely.
- **Preserved Secrets**: If `.env` already contains `ADULT_HUB_STANDALONE=true`, existing credentials (`POSTGRES_PASSWORD`, `ADMIN_WRITE_TOKEN`, port bindings) are preserved; existing secrets are never overwritten.
- **Existing Valid Configuration**: If `standalone/config.yaml` already exists and validates against the configuration schema, it is preserved untouched.
- **Interrupted Telegram Authentication**: If you cancel during the phone/code prompt, run `make setup` again. It will detect existing database and configuration, verify that containers are not locking the session, and re-open the interactive login prompt.
- **Session File Safety**: If a `telegram.session` file already exists but authorization fails, `scripts/setup.sh` will **never** overwrite or delete the session file. It reports an error and requests that the operator either restore the valid session or manually delete the stale file before re-authenticating.
- **Volume Desynchronization Guard**: If the `adult-hub-standalone_postgres_data` volume exists but `.env` was deleted, `scripts/setup.sh` safely aborts to prevent creating a new password that the existing database cluster would reject. You must either restore your previous `.env` file or explicitly wipe the orphaned volume (`docker volume rm adult-hub-standalone_postgres_data`) before starting clean.

---

## 4. Existing Infrastructure / Production Deployment (`make deploy`)

The production deployment uses `docker-compose.yml` to integrate Adult Hub into an existing self-hosted server environment alongside an external PostgreSQL cluster and reverse proxy.

### Overview and Differences from Standalone

- **No Bundled Database**: Production does not start a PostgreSQL container. It connects to an existing PostgreSQL 17 server specified by `DATABASE_URL`.
- **External Docker Network**: Relies on an external Docker network named `selfhost` so containers can communicate with your external database and reverse proxy.
- **Release Version Pinning**: `make deploy` reads `VERSION` and builds/tags release images matching the version string.

### Prerequisites and External Services

1. **Docker and Docker Compose v2**: Installed and running on the host.
2. **External Docker Network**: Create the network before starting:
   ```sh
   docker network create selfhost
   ```
3. **PostgreSQL 17 Database**:
   - Create a database and user (e.g. `adulthub`).
   - Note the connection string: `postgresql://user:password@postgres:5432/adulthub` (where `postgres` is the container/host name on the `selfhost` network).
4. **Dedicated Test Database**: If running automated tests or migrations on the host, configure a separate `TEST_DATABASE_URL` (never point tests at the production database).

### Initial Configuration

1. Copy the example configuration files:
   ```sh
   cp .env.example .env
   cp config.example.yaml config.yaml
   ```
   *(Ensure `.env` does **not** contain `ADULT_HUB_STANDALONE=true`.)*

2. Edit `.env`:
   - Set `HOST_IP` to your host's LAN IP.
   - Set `DATABASE_URL` to your PostgreSQL 17 connection string.
   - Set `RESOLVER_PUBLIC_URL` to your external HTTPS URL (e.g., `https://media.example.org`).
   - Set `TELEGRAM_API_ID` and `TELEGRAM_API_HASH`.
   - Set `MEDIA_PATH` (defaults to `./media/adult`).

3. Edit `config.yaml`:
   - Add your Telegram channels under `sources.channels`.

4. Authenticate Telegram:
   - For a production deployment, place an authorized session file at `./data/telegram.session` (or run one-time authentication in an isolated container).

### Applying Migrations

Schema changes belong to the deploy, not before it. `make deploy` stops every writer first, reads
the schema with the **new** image, and migrates only when the database is behind (see
[Deployment with `make deploy`](#deployment-with-make-deploy)). A fresh install needs no separate
migration step; an existing database at `0051` needs a verified backup and
`CONFIRM_SCHEMA_UPGRADE=1 make deploy`.

Do **not** run `python3 migrate_db.py apply` against a database whose old `resolver`, `sync` or
`resolver-standby` are still running. Those processes keep writing through the migration, and an
`apply` that lands `0052` under a still-running 0.8.4 resolver is exactly the state the ordered
deploy exists to prevent. Use the same command to inspect only:

```sh
python3 migrate_db.py status
```

*(Note: The main `docker-compose.yml` stack uses an external PostgreSQL database and has no `migration` service, so the one-off container in the deploy does the work: `docker compose run --rm --no-deps resolver python3 migrate_db.py status`. The standalone Compose files run the `migration` service automatically and gate resolver/sync on it.)*

#### Upgrading from a pre-0.6.0 database

0.6.0 squashes the schema into one tracked baseline (`schema_migrations` holds a
single row: `1 | 0001_baseline`). The numbered upgrade chain no longer exists.

- A database created by 0.5.x already records `0001_baseline`, so `apply` finds
  nothing to do and the upgrade is a no-op.
- An older database — or one that lost its `schema_migrations` table — is
  refused with `Schema history predates the 0.6.0 squash`. Restore a dump
  instead; `migrate_db.py recreate` is only for disposable data.

### Deployment with `make deploy`

`make deploy` is the ordered deploy itself (`common/deploy_upgrade.py`), not a `docker compose up`
with a build in front of it:

1. Reads `VERSION`, exports it as `APP_VERSION`, and refuses `dev`, `latest`, a partial tag or an
   `APP_VERSION` that disagrees with `VERSION`.
2. Builds `resolver` and `sync` and remembers the image id of each.
3. Stops `sync`, `resolver` and (with the `deploy` profile) `resolver-standby`, and proves they
   stopped before the database is touched.
4. Reads the schema with the new image; refuses a newer or unreadable history; migrates only when
   the schema is behind, and only with `CONFIRM_SCHEMA_UPGRADE=1`.
5. Verifies the schema, starts the standby, the resolver and sync with `--no-build`, and checks
   that each running container is the image this deploy built.
6. On a failure it stops the services this run started and exits non-zero: `2` refused before the
   database was read or changed, `3` a step that had already begun failed. The message says which,
   and never claims the services are stopped when they are not.

```sh
make deploy
# a database at 0051, after a verified backup:
CONFIRM_SCHEMA_UPGRADE=1 make deploy
```

What `make deploy` does **not** do:
- It does **not** run `git pull`.
- It does **not** build from a registry image or touch any host outside the compose project.

---

## 5. Maintenance and Updates

### Updating Prebuilt Standalone Deployments

For release bundle deployments, updating is entirely container-native:

```sh
docker compose pull
docker compose up -d
```

Compose automatically downloads newer image versions, runs schema migrations via the migration container, and restarts application services without modifying configuration, media, or database files.

### Updating Repository Standalone Deployments (`make update`)

For standalone installations, `make update` runs `scripts/update.sh` to safely upgrade images, apply migrations, and restart containers without data loss.

> [!IMPORTANT]
> `make update` updates the local containers from the current repository files. It does **not** run `git pull`. If you want to pull the latest code from GitHub, run `git pull` before running `make update`.

#### Update Workflow Steps:

```sh
git pull
make update
```

For the `0051 → 0052` step the update needs a confirmation, so the usual invocation is:

```sh
git pull
CONFIRM_SCHEMA_UPGRADE=1 make update     # only after a backup you verified
```

The script executes the following automated sequence:
1. **Version gate (before any Docker command)**:
   - Accepts only an explicit `X.Y.Z` from `VERSION` (or a matching `APP_VERSION`) and refuses `dev`, `latest`, `main`, `edge`, a partial tag or a disagreement with `VERSION`, with exit `2`.
2. **Free-space preflight**:
   - Requires `UPDATE_MIN_FREE_DISK_MB` (default `1024`) MiB on the install directory and on an external `STANDALONE_DATA_DIR`; an unreadable `df` is never treated as enough.
3. **Safety Verification**:
   - Ensures `.env` exists and contains `ADULT_HUB_STANDALONE=true`.
   - Verifies that no production `adult-hub` Compose project is running.
4. **Graceful Sync Shutdown**:
   - If the `sync` service is currently running, sends SIGTERM and waits up to 240 seconds (`stop -t 240 sync`) for the worker to drain the current channel or stage boundary cleanly, preventing corrupted or half-synced batches.
5. **Rebuild Application Images**:
   - Builds fresh `resolver` and `sync` images tagged with the release version in `VERSION`. If the build fails, the previous sync is restarted only when the database is still at `0051` or older.
6. **Database Verification and Migration**:
   - Ensures the standalone PostgreSQL container is `running` + `healthy`; a database that does not become healthy stops the run.
   - Stops `sync` and `resolver` before the schema is read, and refuses to migrate when `ps` cannot say whether they are still running.
   - Reads the schema with the new image and applies the same classification as production: a failed read, a missing `Status:` line, `52 + N PENDING`, `NEWER SCHEMA` or `Unknown history` is exit `2` before anything is migrated.
   - Requires `CONFIRM_SCHEMA_UPGRADE=1` for `0051 → 0052`; a fresh database and an already-current `52` need no flag, and at `52` the migration is skipped.
   - **Safety gate**: if the migration fails or times out, the script reads the schema again with the new image and says whether the database is at `51`, at `52` or unknown; services stay stopped and 0.8.4 is never started automatically.
7. **Telegram Authorization Verification**:
   - Verifies that the Telegram session remains valid.
   - If valid, starts `resolver` and `sync` containers with `--no-build`.
   - If authorization is missing or revoked, starts only `resolver` and withholds `sync` until re-authenticated.
8. **Readiness Probe**:
   - Requires `resolver` **and** `sync` to be `running` + `healthy` (state read with `docker inspect`, so `unhealthy` can never pass), and requires only the resolver when sync is deliberately withheld.
   - On failure it stops the services this run started, reports what is actually running, and exits non-zero without printing a success banner.

Available flags for direct invocation (`scripts/update.sh [OPTIONS]`):
- `-h, --help`: Display usage summary, including the environment variables below.
- `--docker-bin PATH`: Custom path to Docker binary (default: `docker`).
- `--root-dir PATH`: Target installation root (default: repository root).
- `--skip-docker-check`: Skip Docker daemon connectivity check (for testing or non-standard environments).

Environment used by the script:
- `APP_VERSION`: Target release tag; must agree with `VERSION` when both are set.
- `CONFIRM_SCHEMA_UPGRADE=1`: Your confirmation of a verified backup for the `0051 → 0052` step. The script checks the flag, not the archive.
- `UPDATE_MIN_FREE_DISK_MB`: Free-space threshold in MiB (default `1024`).
- `UPDATE_READY_TIMEOUT_SECONDS`: How long each service gets to become healthy (default `180`).

### Updating Production Deployments (WTR with prebuilt GHCR images)

This is the path for a host that runs the images exactly as they were published, pinned by digest:
no `git pull` of application code on the host, no `make deploy`, no `docker compose build`, no
local Python. The host keeps `docker-compose.yml`, `.env`, `config.yaml` and the media/data
directories; everything else comes from the registry.

**Pin by digest, not by tag.** A tag can be moved under you; a digest cannot. Resolve the two
release images once, offline from the update window, and put them in `.env`:

```sh
# the release images for 0.8.5, resolved once and recorded
docker pull ghcr.io/backwaterxxx/adult-hub-resolver@sha256:<resolver-digest>
docker pull ghcr.io/backwaterxxx/adult-hub-sync@sha256:<sync-digest>
```

```sh
# .env  — both services, and the standby, run these exact images
RESOLVER_IMAGE=ghcr.io/backwaterxxx/adult-hub-resolver@sha256:<resolver-digest>
SYNC_IMAGE=ghcr.io/backwaterxxx/adult-hub-sync@sha256:<sync-digest>
APP_VERSION=0.8.5
```

**Before the window** (none of these steps may be skipped, and none is automated on this path):

1. **A verified backup of the schema you are leaving.** For a production database at `0051`:
   ```sh
   python3 backup_db.py --db-url "$DATABASE_URL" --dest-dir ./data/backups --keep 7
   # check the archive and its .sha256 sidecar, and note the timestamp
   ```
2. **Free space** for the two new images plus the backup, on the Docker root and on the backup
   target: `df -h`. A build or pull that runs out of space is how a half-written image ends up
   being started.
3. **A maintenance window with no traffic.** Stop or drain the reverse proxy upstream (Caddy) so no
   client is mid-playback when the resolver goes down; playback leases held by clients expire, the
   watch progress they report afterwards still lands, but a request during the gap fails.
4. **The current state, recorded**: `docker compose ps`, `docker compose --profile deploy ps`,
   and `python3 migrate_db.py status` (read-only — never `apply` while the old services run).

**The order.** `0052` is a schema step, so the old writers must be gone before the database moves
and the new images must not start before the schema is proven:

```sh
# 1. take every writer down; `stop` survives restart: unless-stopped, `kill`/`rm -f` does not
docker compose stop -t 240 sync
docker compose --profile deploy stop -t 30 resolver-standby
docker compose stop -t 30 resolver
docker compose ps                                    # none of sync / resolver / resolver-standby
docker compose --profile deploy ps

# 2. read the schema with the NEW image (a throwaway container; nothing long-lived starts)
docker compose run --rm --no-deps resolver python3 migrate_db.py status

# 3. only for 0051 -> 0052, and only after the backup in step 1 is verified
docker compose run --rm --no-deps resolver python3 migrate_db.py apply

# 4. prove where the database is before starting anything
docker compose run --rm --no-deps resolver python3 migrate_db.py status   # 52, UP TO DATE

# 5. start the images that were pinned in .env; --no-build, nothing is compiled here
docker compose --profile deploy up -d --no-build resolver-standby
docker compose up -d --no-build resolver
docker compose up -d --no-build sync
```

If step 2 already prints `Current Version: 52` with `UP TO DATE`, skip step 3: there is nothing to
migrate, and the rest of the order still applies. A `NEWER SCHEMA` or `Unknown history` answer means
the database was written by a later release — stop here and start that release instead.

**Verify both services, not one.** A resolver that answers `/admin/health/ready` with `200` proves
nothing about `sync`, and a `sync` that is "running" but `unhealthy` is a stack that looks up and
does no work:

```sh
docker compose --profile deploy ps        # resolver, sync: running + healthy; standby gone or stopped
curl -fsS http://127.0.0.1:8090/admin/health/ready
docker compose ps -q resolver | xargs docker inspect --format '{{.Image}}'
docker image inspect "$RESOLVER_IMAGE" --format '{{.Id}}'   # the two must be the same id
docker compose ps -q sync     | xargs docker inspect --format '{{.Image}}'
docker image inspect "$SYNC_IMAGE"     --format '{{.Id}}'
```

Then re-enable the proxy upstream and watch the first requests before calling the window closed.

**After an error, read the schema before doing anything else.** Every failed step on this path has
the same first move — a read with the new image, never a guess:

```sh
docker compose run --rm --no-deps resolver python3 migrate_db.py status
```

- `Current Version: 51` — the migration did not run or rolled back. Fix the cause and repeat step 3
  **with every writer still stopped**.
- `Current Version: 52`, `UP TO DATE` — the commit landed even though the command reported a
  failure. The database is on this release: start 0.8.5 (step 5), never 0.8.4.
- `NEWER SCHEMA`, `Unknown history`, a traceback or no output — the state is unknown. Start no
  release until you know which schema is in place; a running older resolver is not evidence, it
  answers `200` while hiding rows it does not understand.

**0.8.4 is not a rollback on a database at `0052`** — see
[Upgrading to and Rolling Back 0.8.5](#upgrading-to-and-rolling-back-085-legacy-suggestions-and-the-automation-stop).
The supported rollback is a previously prepared 0.8.5 image that understands `0052`, or the
pre-upgrade dump through `python3 restore_db.py --latest --skip-migrations` as a last resort, with
everything written since the dump lost.

On a checkout, `make deploy` performs this same order for you (including the `ps` exit status, the
standby and the image-id check); the manual sequence above is for hosts that deliberately run the
published images only.

### Upgrading to and Rolling Back 0.8.4 (Playback Priority)

0.8.4 writes no schema: the database stays at 0051, the chain of `migrate_db.py` does not grow,
and the migrator reports `UP TO DATE` before and after. Upgrading is therefore the ordinary
release step, in the order that always applies — the manual sequence in
[Updating Production Deployments](#updating-production-deployments-wtr-with-prebuilt-ghcr-images)
for prebuilt hosts, `make deploy` on a checkout — and rolling back is starting the 0.8.3 images
again. Nothing has to be restored and no row is lost. This section is historical: 0.8.5 does change
the schema, so its rules are the ones to follow from here on.

1. Update `resolver` and `sync` from the same release, in that order. A new resolver with an
   old sync is safe: the old sync simply never marks its reads as background. The reverse is
   not: a new sync behind an old resolver sends background markers to code that cannot read
   them and then defers to the playback lease its own requests create, so its work stalls until
   the lease expires.
2. If the pilot shows a problem, `PLAYBACK_PRIORITY_ENABLED=false` in `.env` and a restart of
   both containers restore the 0.8.3 transfer behaviour without a migration and without a
   downgrade. The lease file under `/data/cache/` is ignored while the flag is off and expires
   within 90 s of the last stream, so it can stay in place.
3. Rolling back the images to 0.8.3 is allowed because 0.8.4 adds no table, no column and no
   row. The 0.8.3 migrator sees the same chain and changes nothing.
4. A rollback of `resolver` while `sync` stays on 0.8.4 is the mistake to avoid; see step 1.
   If it happens, set `PLAYBACK_PRIORITY_ENABLED=false` on the sync until both are in step.

### Upgrading to and Rolling Back 0.8.5 (Legacy Suggestions and the Automation Stop)

0.8.5 adds exactly one migration, `0052_legacy_proposal_policy`. It is additive and idempotent:
both legacy suggestion queues (`metadata_review_proposals`, `telegram_performer_proposals`) gain
a fourth state `deferred` and the audit columns `deferred_at`, `deferred_by`, `policy_token`,
`policy_reason`, `policy_batch_id`, `policy_checked_at` and `policy_history`. No row is rewritten,
nothing is dropped, and every earlier step `0001`–`0051` is byte-identical to 0.8.4. A schema
created by `migrate_db.py apply` on 0.8.5 is identical to a 0.8.4 database upgraded in place.

**Upgrade order matters more than in 0.8.4, because the schema changes.**

Production (`/app/adult-hub`, `make deploy`): the order is not a checklist any more, it is the
deploy itself (`common/deploy_upgrade.py`, tested on stubs in
`tests/test_deploy_upgrade_085.py`):

1. Take and verify a backup of the 0051 database, and record `python3 migrate_db.py status`.
2. Run `make deploy`. When the schema is behind, add the confirmation it asks for:
   ```sh
   CONFIRM_SCHEMA_UPGRADE=1 make deploy
   ```
   A fresh installation and a database that is already current need no flag.
3. `make deploy` then, in this order: builds the images; **stops every writer** — `sync`,
   `resolver` and, when the `deploy` profile is used, `resolver-standby` — and proves they stopped;
   reads the schema with the **new** image; refuses a newer or unreadable history; applies `0052`
   only when the schema is behind; verifies the schema afterwards; and only then starts the
   standby, the resolver and sync, checking that each container runs the image id it just built.
4. Failure is explicit, and it says which failure it was. Exit code `2` means *refused before the
   database was read or changed*: nothing was migrated and nothing was started — an ambiguous
   version, a writer Docker could not confirm stopped (`compose ps` itself failing counts here),
   a newer or unreadable schema, or a missing `CONFIRM_SCHEMA_UPGRADE=1`. Exit code `3` means a
   step that had already begun failed: the migrator itself, a read of the schema that could not be
   completed (before or after the migration), or a service that would not start. After a failed
   migration the deploy reads the schema again with the new image and tells you which happened —
   `52 UP TO DATE` (the commit landed) or `unchanged at 51` (it rolled back) — instead of assuming
   either. Whatever the run had
   started is stopped again and named, so a half-up stack is never left silently behind. Neither
   outcome is repaired by starting 0.8.4 — see below.

Two details matter more than they look:

- **`stop` is the reliable way to take a writer down**, not `kill` or `docker rm -f` on a service
  with `restart: unless-stopped`: a stopped container stays stopped, a killed one is restarted by
  its policy. The deploy relies on that, and it verifies the result before touching the database.
- **The image has to be the image.** `make deploy` refuses a version that is `dev`, `latest`, a
  partial tag, or an `APP_VERSION` that disagrees with `VERSION`, so a checkout is never labelled
  as another release. `docker-compose.yml` no longer falls back to a `dev` tag: it fails to
  resolve without `APP_VERSION`, which `make deploy` exports. Verify what is running with:

  ```sh
  docker compose ps -q resolver | xargs docker inspect --format '{{.Image}}'
  docker image inspect adult-hub-resolver:0.8.5 --format '{{.Id}}'
  ```

Standalone (`make update` → `scripts/update.sh`): the same order on one host, plus the gates that
path needs. It stops `sync`, stops `resolver`, rebuilds, reads the schema with the new image, runs
the `migration` service, verifies `UP TO DATE`, and only then starts the new services; the
`migration` gate in `compose.standalone.yml` (`service_completed_successfully`) keeps a failed
migration from starting the resolver or sync at all. Around that order:

- **Version first, before Docker is touched.** Only an explicit `X.Y.Z` is accepted (`VERSION`, or a
  matching `APP_VERSION`); `dev`, `latest`, `main`, `edge`, a partial tag like `0.8`, an invalid tag
  or an `APP_VERSION` that disagrees with `VERSION` exits `2` with no Docker command run. A natural
  0.8.4 → 0.8.5 upgrade is not a disagreement.
- **Free space before any state change.** At least `UPDATE_MIN_FREE_DISK_MB` (default `1024`) MiB on
  the install directory, and on an external `STANDALONE_DATA_DIR` when it is on another filesystem;
  a failed or unreadable `df` is never treated as enough.
- **A backup confirmation for `0051 → 0052`.** `CONFIRM_SCHEMA_UPGRADE=1 make update` (the flag
  passes through `make`) is required; without it the run exits `2` before the migration and before
  any start, with the old writers still stopped and the database unchanged. The flag is your
  confirmation — the script checks the flag, not the archive — so take and verify the backup first.
  A fresh install (`0`) and a database already at `52` need no flag; at `52` the migration is skipped
  and the update is an ordinary restart.
- **The same schema reading as production.** A failed `status` command (even with a plausible
  version in its output), a missing `Status:` line, `Current Version: 52` next to `3 PENDING`,
  `NEWER SCHEMA`, `Unknown history` or an unreadable answer is exit `2` before anything is migrated
  or started. A database that does not become healthy stops the run before the schema is read.
- **An independent read after a failed migration.** Any non-zero migration result, timeouts
  included, is followed by `migrate_db.py status` in the new image, and the run says whether the
  database is at `51` (not raised), at `52` (the commit landed) or unknown. Services stay stopped in
  every case and it never starts 0.8.4 by itself.
- **Both services, exactly.** After starting, `resolver` must be `running` + `healthy`, and `sync` too
  whenever Telegram is authorized (an unauthorized install withholds sync and does not demand its
  health). States are read through `docker inspect`, never by grepping for "healthy", which
  "unhealthy" also contains. A start or readiness failure stops only the services that run started
  and reports what is actually running, and the run exits non-zero without printing "Update
  Succeeded".

**0.8.4 is not a rollback for a database at 0052.** After `0052`, the 0.8.4 `migrate_db.py apply`
answers `Schema history belongs to a newer release …` and exits with status 2, the old
`migration` service fails and the Compose gate stops the stack, and `python3 -m sync.runner`
refuses to start. Only the 0.8.4 **resolver** has no schema gate: it starts, reports
`/admin/health/ready` = 200 with `database: ok`, and is still wrong — it hides every `deferred`
row and refuses decisions on them. A green readiness probe of an older resolver is therefore not
evidence of schema compatibility.

The supported rollback is the same release line: fix forward with a corrected 0.8.5 image, or
start a previously prepared image that understands 0052. Reverting the code with `git checkout`
does not revert the schema, and deleting rows from `schema_migrations` is not a supported
downgrade. Restoring the pre-upgrade dump is the last resort, not a rollback: use
`python3 restore_db.py --latest --skip-migrations` (a plain `restore_db.py` re-applies 0.8.5's
migrations and brings the database back to 0052), restore into a separate target while writes are
stopped, and accept that everything written after that dump is gone — films, watch progress,
favourites, manual metadata and cast corrections, the policy decisions and the stop history.

**`deferred` is neither consent nor rejection.** A suggestion the policy left in history keeps
its row with the reason, the batch and the actor that deferred it, and can be reopened or
reverted (`--archive-optional`, `--revert-batch`). The panel no longer shows suggestion queues,
so protected `pending` rows (trusted sources, retry errors, unrecognised cases) and `deferred`
rows are counted and inspected outside the UI:

```sh
docker compose exec sync python3 tools/catalog_automation.py --policy-summary
```

**Automation off is not an application outage.** These are two different levers and they do not
substitute for each other:

- `--stop` stops *automatic catalog writes* (schedule, fallback stage, rule decisions, automatic
  cast-spelling corrections, the legacy policy pass). The resolver keeps serving, playback keeps
  working, watch progress and favourites keep saving, manual decisions keep working, backups keep
  running. Use it when the automation is the problem.
- An application outage — the resolver does not become ready, sync refuses to start, the database
  is unreadable — is not fixed by `--stop`. Fix forward inside 0.8.5 (a corrected image, a
  configuration fix, a restore that you decided on deliberately); do not start 0.8.4 against a
  schema it refuses to manage.

**Stopping catalog automation without the panel.** 0.8.5 ships a reversible, audited switch that
needs no schema change. Both images (`adult-hub-resolver` and `adult-hub-sync`) contain the
operator tools `tools/catalog_automation.py`, `tools/face_cast_control.py`,
`tools/apply_approved_cast.py` and `tools/undo_performer_merge.py`, so the switch works from the
image itself and never depends on a checkout on the host:

```sh
# the normal case: the service is running
docker compose exec sync python3 tools/catalog_automation.py --stop --actor "your name" --reason "why"
docker compose exec sync python3 tools/catalog_automation.py --status
docker compose exec sync python3 tools/catalog_automation.py --resume --actor "your name"

# the service is stopped, crash-looping, or you are mid-update: a one-off container does the same
docker compose run --rm --no-deps sync python3 tools/catalog_automation.py --status
docker compose run --rm --no-deps sync python3 tools/catalog_automation.py --policy-summary

# no compose project at all, only the image and a database URL
docker run --rm -e DATABASE_URL="postgresql://user:pass@host:5432/adulthub" \
  ghcr.io/backwaterxxx/adult-hub-sync:0.8.5 python3 tools/catalog_automation.py --status
```

The face switch is separate and equally available:
`docker compose exec sync python3 tools/face_cast_control.py --status --json` and
`--off --actor "your name" --reason "why"`. It never turns anything on and it never touches the
catalog stop.

- It stops automatic catalog writes only: the catalog-automation schedule, the library-sync
  fallback stage, rule-driven decisions, automatic cast-spelling corrections and the legacy
  policy pass.
- It does not stop playback, watch progress, favourites, hiding, backups, Telegram or the manual
  tools (`undo`, `apply_approved_cast`, `face_cast_control`). Human decisions keep working.
- It writes one `meta` row (`catalog_automation_stop`) with an audit history. Rule disables,
  schedule rows and stage switches are never rewritten, so resuming restores exactly the earlier
  per-rule state.
- Exit codes: `0` the requested state is in force, `2` it is not (already in the other state or
  not confirmed), `3` the stored state cannot be read. An unreadable record fails closed — the
  automation stays blocked — and the CLI refuses to overwrite it so the audit history is not
  lost. Repair it deliberately, then use the CLI again (from a container that can reach the
  database, e.g. `docker compose run --rm --no-deps sync psql "$DATABASE_URL" -c ...` if the
  client is available, or from your own psql):
  `DELETE FROM meta WHERE key = 'catalog_automation_stop';`
- The stop protects only while every automatic writer is 0.8.5. A 0.8.4 sync still running after
  the upgrade ignores it, so stop or remove old writers first.

### Upgrading to and Rolling Back 0.8.6 (Client pHash and Partial Playback Metrics)

0.8.6 adds **no migration**. The schema stays at `0052`, steps `0001`–`0052` are byte-identical to
0.8.5, and nothing is created, altered or dropped. An upgrade from 0.8.5 is therefore a version and
image change: no `CONFIRM_SCHEMA_UPGRADE`, no `migrate_db.py apply`, no `--skip-migrations` caveat.
A database still at `0051` (an installation coming from 0.8.4) applies `0052` in one pass exactly as
described in [Upgrading to and Rolling Back 0.8.5](#upgrading-to-and-rolling-back-085-legacy-suggestions-and-the-automation-stop) —
follow that section, not this one.

**The order is still stop, pin, verify, start.** `make deploy` performs it; on a host that runs the
published images only, the manual sequence from
[Updating Production Deployments](#updating-production-deployments-wtr-with-prebuilt-ghcr-images)
applies with one difference: because the schema does not move, step 3 (`migrate_db.py apply`) is
always skipped and step 2 prints `Current Version: 52`, `UP TO DATE`. Pin both digests before the
window (`RESOLVER_IMAGE`, `SYNC_IMAGE`, `APP_VERSION=0.8.6`) and start `resolver` and `sync`
together — the sync image carries the same version and operator tools, and a mixed pair is not a
supported state even when the difference looks cosmetic.

**What to check after the start**, beyond the readiness probe that proves nothing on its own:

```sh
curl -fsS http://127.0.0.1:8090/admin/health/ready
docker compose ps -q resolver | xargs docker inspect --format '{{.Image}}'
docker image inspect "$RESOLVER_IMAGE" --format '{{.Id}}'    # the same id
curl -fsS http://127.0.0.1:8090/api/v1/version | jq '.capabilities, .endpoints'
```

- `/api/v1/version` exists only with `ADULT_HUB_ENABLE_DESKTOP_API=true`; it now also carries
  `capabilities.video_phash`, `capabilities.playback_quality_metrics_version` and
  `endpoints.video_phash`. `video_phash` is `true` only when `PHASH_UPLOAD_ENABLED=true`: the
  capability reports the feature switch, and a read that fails is reported as `false` instead of
  failing the whole discovery response.
- The client pHash routes (`/api/v1/video-phash/generate`, `/jobs/{job_id}`, `/thumbnail`) are
  mounted independently of the Desktop API flag, so a player that finds them by path still has to be
  enabled by `PHASH_UPLOAD_ENABLED`; with the flag off they answer `404 {"error":"Fingerprint
  generation is disabled."}` and nothing is queued.
- **A narrower admin exemption now exists and is worth knowing about.** The three legacy pHash
  operations under `/admin/api/v2/video-phash/*` authenticate with the client session instead of
  `ADMIN_ACCESS_TOKEN`, so exactly those method/path pairs skip the admin-token middleware; the rest
  of `/admin/api/v2/` — including `/video-phash/status` and `/video-phash/frames` — stays behind it.
  Nothing else about admin protection changes, and with `ADMIN_ACCESS_TOKEN` unset the admin API is
  open exactly as it was before.
- Telemetry: `POST /api/v1/usage/playback-quality` accepts `metrics_version: 2`. Only
  `first_frame_ms` and `seek_resume_avg_ms` may be absent or `null` and are stored as `NULL`; a v2
  body that omits any other counter is refused with `400` and the field named, because those columns
  are `NOT NULL DEFAULT 0`. Version 1 bodies are unchanged. Nothing reads or aggregates
  `resolver_playback_quality_events` yet — the table has a writer and a retention prune only — so no
  report or panel can be distorted by a missing counter, and any future aggregate must use
  `NULL`-skipping `AVG`/`COUNT`.

**Rolling back to 0.8.5 needs no restore.** Both releases are `0052`, so stopping 0.8.6 and starting
the pinned 0.8.5 digests is a supported rollback with nothing lost: no migration to reverse, no
`restore_db.py`, no `--skip-migrations`. Two asymmetries are worth stating instead of discovering:

- `/api/v1/version` on 0.8.5 loses `video_phash` and `playback_quality_metrics_version`, so a newer
  player stops using the v1 pHash routes and version 2 reports, and falls back to version 1 and the
  legacy admin path. That is a degradation, not a failure.
- The 0.8.5 validator ignores an unknown `metrics_version` and fills absent counters with zero, so a
  newer client's partial report is **accepted there as a zero** rather than refused. Reports written
  during a rollback window are therefore less trustworthy than reports written before or after it;
  note the window if those numbers ever matter.

0.8.6 changes no playback setting: the read-ahead of 16 MiB, the playback-priority switches, the
face-analysis flags and the automatic cast switch are exactly as 0.8.5 left them.

### Upgrading to and Rolling Back 0.8.7 (Seek Cancellation)

0.8.7 adds **no migration**. The schema stays at `0052`, steps `0001`–`0052` are byte-identical to
0.8.6, and nothing is created, altered or dropped. An upgrade from 0.8.6 is a version and image
change only: no `CONFIRM_SCHEMA_UPGRADE`, no `migrate_db.py apply`.

0.8.7 fixes seek cancellation in the resolver's Telegram proxy. When a client abandons a stream
before the first block arrives, the pending provider download is now cancelled instead of holding
its queue slot until the first block completes. When a download job loses its last consumer, the
job is dropped instead of continuing to fetch bytes nobody will read. No API endpoint, request or
response shape changes; no playback setting (read-ahead, priority switches, buffer sizes) changes.

**The order is still stop, pin, verify, start.** Pin both digests before the window
(`RESOLVER_IMAGE`, `SYNC_IMAGE`, `APP_VERSION=0.8.7`) and start `resolver` and `sync` together.

**Rolling back to 0.8.6 needs no restore.** Both releases are `0052`, so stopping 0.8.7 and starting
the pinned 0.8.6 digests is a supported rollback with nothing lost. The only asymmetry: 0.8.6 does
not cancel a pending first-block download on early client disconnect, so a rollback reverts to the
0.8.6 behaviour where abandoned pre-header streams hold their queue slot until the first block
completes. No data is affected.

### Upgrading to and Rolling Back 0.8.8 (Transfer Metrics and Idle Measurement)

0.8.8 adds **no migration**. The schema stays at `0052`, steps `0001`–`0052` are byte-identical to
0.8.7, and nothing is created, altered or dropped. An upgrade from 0.8.7 is a version and image
change only: no `CONFIRM_SCHEMA_UPGRADE`, no `migrate_db.py apply`.

0.8.8 adds process-local, ID-free transfer diagnostics to the resolver. A single periodic logger
task emits bounded JSON lines with cumulative and per-window counters for provider payload,
client bytes, cache hits, dropped bytes, and block completions, split by playback/background
role. An anonymous per-process `run_id` lets log aggregators distinguish interleaved series and
segment counters across restarts. Consumer-idle measurement reports the maximum gap without a
playback yield and provider bytes fetched while consumers were idle, with explicit
`idle_measurement` modes (`active`, `sequential`, `mixed`, `no_active_playback_stream`).
SEEK79 fixes ensure idle periods ending in resume-from-cache or stream close are not lost,
sequential streams are distinguishable from no-stream, demand-driven fetches (resume, seek,
slow source) are not misclassified as consumer idle, and logger error rollback preserves
per-window idle data. No API endpoint, request or response shape changes; no playback setting
(read-ahead, priority switches, buffer sizes) changes. The logger can be disabled with
`TRANSFER_METRICS_LOG_ENABLED=false` and its interval tuned with
`TRANSFER_METRICS_LOG_INTERVAL_SECONDS` (clamped to 300–900 s).

**The order is still stop, pin, verify, start.** Pin both digests before the window
(`RESOLVER_IMAGE`, `SYNC_IMAGE`, `APP_VERSION=0.8.8`) and start `resolver` and `sync` together.

**Rolling back to 0.8.7 needs no restore.** Both releases are `0052`, so stopping 0.8.8 and
starting the pinned 0.8.7 digests is a supported rollback with nothing lost. The only asymmetry:
0.8.7 does not emit periodic transfer-metrics log lines, so a rollback silences the diagnostics
introduced in 0.8.8. No data is affected.

### Upgrading to and Rolling Back 0.8.9 (Disconnect Classification and ContextVar Fix)

0.8.9 adds **no migration**. The schema stays at `0052`, steps `0001`–`0052` are byte-identical to
0.8.8, and nothing is created, altered or dropped. An upgrade from 0.8.8 is a version and image
change only: no `CONFIRM_SCHEMA_UPGRADE`, no `migrate_db.py apply`.

0.8.9 fixes two defects found in 0.8.8 production logs. First, the sequential streaming path held
a `ContextVar` token across an `await` boundary between asyncio tasks, causing
`ValueError: Token was created in a different Context` on stream completion, source error,
cancellation and close — masking real provider errors and losing dropped-byte accounting. The
provider-attempt token is now scoped to a single `__anext__` call and ended before the chunk is
yielded. Second, confirmed client disconnects (observed via the shared `http.disconnect` watcher)
were logged as ASGI error tracebacks; they are now classified as expected client behavior —
499 before response headers, clean stream termination mid-response — while unconfirmed
disconnects and real provider failures remain visible. Generator cleanup (`aclose`), background
tasks and playback lease release are now deterministic in `finally` blocks and do not rely on
garbage collection. No API endpoint, request or response shape changes; no playback setting
(read-ahead, priority switches, buffer sizes) changes.

**The order is still stop, pin, verify, start.** Pin both digests before the window
(`RESOLVER_IMAGE`, `SYNC_IMAGE`, `APP_VERSION=0.8.9`) and start `resolver` and `sync` together.

**Rolling back to 0.8.8 needs no restore.** Both releases are `0052`, so stopping 0.8.9 and
starting the pinned 0.8.8 digests is a supported rollback with nothing lost. The only asymmetry:
0.8.8 logs confirmed client disconnects as ASGI error tracebacks and can raise `ValueError:
Token was created in a different Context` on the sequential path. No data is affected.

### Upgrading to and Rolling Back 0.8.10 (Adaptive Background Resource Control & Channel Access Guards)

0.8.10 adds **no migration**. The schema stays at `0052`, steps `0001`–`0052` are byte-identical to
0.8.9, and nothing is created, altered or dropped. An upgrade from 0.8.9 is a version and image
change only: no `CONFIRM_SCHEMA_UPGRADE`, no `migrate_db.py apply`.

0.8.10 adds adaptive background resource throttling (`AdaptiveResourceGovernor` backed by cgroup
v2 CPU/memory metrics and active playback state), enforces `telegram_channel_access` checks before
background `HEAD`/GET stream probes, `/variants`, background `/api/thumb`, and catalog republication
using `425 X-Adult-Hub-Deferred: source_unavailable` without aborting valid batches or looping on
playback deferral, preserves sync cursor position and error isolation on temporary denials, and
prevents starvation across shared duplicate-job queues. Both resolver and sync resource optimization
can be disabled without rollback via `BACKGROUND_RESOURCE_OPTIMIZATION_ENABLED=false` or
`sync.background_resource_optimization_enabled: false`.

**The order is still stop, pin, verify, start.** Pin both digests before the window
(`RESOLVER_IMAGE`, `SYNC_IMAGE`, `APP_VERSION=0.8.10`) and start `resolver` and `sync` together.

**Rolling back to 0.8.9 needs no restore.** Both releases are `0052`, so stopping 0.8.10 and
starting the pinned 0.8.9 digests is a supported rollback with nothing lost. No data is affected.

### Upgrading to and Rolling Back 0.8.11 (Multi-Account Telegram Telemetry, Routing & Failover)

0.8.11 adds **no migration**. The schema stays at `0052`, steps `0001`–`0052` are byte-identical to
0.8.10, and nothing is created, altered or dropped. An upgrade from 0.8.10 is a version and image
change only: no `CONFIRM_SCHEMA_UPGRADE`, no `migrate_db.py apply`.

0.8.11 expands multi-account Telegram telemetry (`active_playback_ops`, `active_background_ops`,
`operation_latency_ms`, `flood_wait_seconds_total`, and `last_flood_wait_seconds` in Admin V2 and
`/api/v2/telegram/accounts`), routes shared-channel tasks by access tier, role/playback priority,
operation/stream latency, and throughput within concurrency and `FloodWait` limits, and adds single
bounded failover across eligible accounts for metadata, thumbnail, file-size, and history fetches
so single-account channel loss never interrupts sync or drops cursor continuity.

**The order is still stop, pin, verify, start.** Pin both digests before the window
(`RESOLVER_IMAGE`, `SYNC_IMAGE`, `APP_VERSION=0.8.11`) and start `resolver` and `sync` together.

**Rolling back to 0.8.10 needs no restore.** Both releases are `0052`, so stopping 0.8.11 and
starting the pinned 0.8.10 digests is a supported rollback with nothing lost. No data is affected.

### Upgrading to and Rolling Back 0.8.15 (Offline Repair Tools for Historical Dates and Artwork)

0.8.15 adds **no migration**. The schema stays at `0054` (unchanged since 0.8.13/0.8.14), and an
upgrade from 0.8.14 is a version and image change only: no `CONFIRM_SCHEMA_UPGRADE`, no
`migrate_db.py apply`. **Rolling back to 0.8.14 needs no restore** — both releases are `0054`.

What 0.8.15 ships is two offline repair tools, run from a source checkout (they are deliberately
**not** inside the images yet):

- `tools/repair_scene_match_dates.py` backfills historical `videos.scene_matched_at` from donor
  snapshot proof. `--mode dry-run` (default) is a verified READ ONLY pass that prints fingerprint
  counters and a deterministic `plan_id`; apply requires `--plan-id` + `--confirm` + `--max-rows`
  equal to the dry-run batch and writes one guarded, reversible batch; `--mode rollback` reverses
  a committed plan without overwriting later edits. Every operation appends to a private,
  fsync'd JSONL journal (`data/scene-date-repair.jsonl`, mode 0600): **keep that journal** — without
  its `commit` entry the automatic rollback refuses. Plan ids bind the bytes of both this tool and
  `tools/preview_scene_date_candidates.py`, so a code change invalidates outstanding plans by
  design; always dry-run again after an update.
- `tools/backfill_artwork_metadata.py` measures the bytes behind historical `unknown`-provenance
  poster rows and fills only the missing SHA-256/width/height columns. `scan` (default) is a
  verified READ ONLY keyset pass (`--max-rows` is a hard cap on rows fetched); `apply` takes a
  0600 plan document written by `--plan-out`, requires `--plan-id`, re-verifies every file and row,
  and caps each batch at `--apply-limit` (hard maximum 25). It never changes `artwork_source` and
  never overwrites rival values; conflicts are counted, not fixed. stdout carries fingerprints
  only — raw paths stay in the 0600 plan/cursor files. Resume with `--cursor-out`/`--after-cursor`.

Both tools refuse implicit connections: an explicit database URL is required
(`DATABASE_URL` / `ADULT_HUB_BACKFILL_DATABASE_URL`), and neither one falls back to the
application connection or a default database.

### Schema History, Rollback and Recovery

`schema_migrations` is bookkeeping: one row per migration step that ran. It says nothing about
the data. `backup_verification_history` and `backup_restore_test_history` are ordinary
application tables holding real rows about backups, and deleting a bookkeeping row never touches
them. A "rollback" that changes the application version does not restore data either.

**Returning the application to the released 0.8.2 (compatible schema, no restore).** The schema
is additive, so the 0.8.3 objects may stay while 0.8.2 runs:

1. Stop the newer services (`docker compose stop sync resolver`) — do not remove volumes.
2. Start the 0.8.2 images with the 0.8.2 `VERSION`. 0.8.2's own migrator prunes the `0051` row
   because it does not know it, and reports the schema as current. Its objects and their data
   stay in place, so nothing is lost, but the bookkeeping no longer records the newer step.
3. When 0.8.3 runs again it re-applies `0051` idempotently and the schema ends where it was.
   This is measured behaviour, not a promise about the released 0.8.2 code: 0.8.2 cannot be
   changed retroactively, so the trace of that downgrade exists only in 0.8.3 (see below).
4. Do not edit `schema_migrations` by hand to "fix" the history. Re-running the newer migrator
   is the supported path.

**From 0.8.3 onwards, the migrator refuses instead of pruning.** A database whose history holds
rows stamped after the baseline and past the end of this release's chain was written by a newer
release. Such a run now says `Schema history belongs to a newer release …` and exits with status
2, having changed nothing: no row deleted, no object touched, no data written. `migrate_db.py
status` reports `NEWER SCHEMA - this release cannot upgrade it` instead of `UP TO DATE`. The
Compose `migration` gate therefore stops the stack, which is the intended fail-safe: start the
release that created the database, or restore a dump this release can manage.

**Emergency database recovery from a dump (data loss after the dump).** Only when the database
itself is unusable, never as a version rollback:

1. Stop `sync` and `resolver` so nothing writes during the restore.
2. Restore with the tool of the release you are running: `python3 restore_db.py --latest
   --dry-run` first, then `python3 restore_db.py --latest`. It verifies the checksum, replaces
   the schema objects and runs this release's migrations.
3. Every row written after that dump is gone: films added, watch progress, favourites, proposals
   and the backup history of that window. Note the dump's timestamp in the incident note.
4. Restoring a dump written by a *newer* release is refused by 0.8.3, correctly: start the newer
   release instead of forcing the older one.
5. A restore into the live database is not the same test as the panel's `Test restore`, which
   runs on a separate cluster. Practise the restore on a copy before you need it.

---

## 6. Storage, Volumes, and Data Persistence

Understanding where data is stored is critical for backups, disk sizing, and persistence:

| Data Type | Standalone Path | Production Path | Notes |
|---|---|---|---|
| **Database Data** | Volume `adult-hub-standalone_postgres_data` | External PostgreSQL storage | Contains catalog, channel state, performers, tags, migration history. |
| **Artwork** | Host `./standalone/media/` (in container `/media/adult`) | Host `${MEDIA_PATH}` (in container `/media/adult`) | Cached `.jpg` posters and thumbnails. Resolver/Sync have write access. |
| **Database Backups** | Host `./standalone/data/backups/` | Host `./data/backups/` | Compressed PostgreSQL snapshots (`.dump.gz` and `.sha256`). |
| **Telegram Session** | Host `./standalone/data/telegram.session` | Host `./data/telegram.session` | MTProto SQLite session token. Keep strictly confidential; never commit to version control. |
| **Application Cache** | Host `./standalone/cache/` | Host `./data/cache/` | Worker heartbeat capabilities, temporary sync files. |

---

## 7. Backup and Database Restoration

### Automated Scheduled Backups

Scheduled backups execute through Adult-Hub's durable worker queue (`video_duplicate_jobs`, action `backup_create`) consumed by `adult-sync`. There is no standalone backup container or auxiliary background thread/daemon.

- **Mechanism**: The sync runner periodically checks due system schedules (`database-backup`) while waiting, during full sync passes (at safe checkpoints), and while the worker is active. When due, a `backup_create` job is atomically enqueued into the shared durable queue and claimed by the sync worker.
- **Archive Integrity**: Backups produce a verified PostgreSQL snapshot using `pg_dump` custom format, verified via `pg_restore --list`, compressed with gzip (`adulthub-job-<id>.dump.gz` or `adulthub-YYYYMMDD-HHMM.dump.gz`), and secured with a companion `.sha256` checksum sidecar.
- **Schedule & Slot Progression**: Governed by `BACKUP_DAILY_AT` (default `04:30 Europe/Warsaw`). The schedule slot only advances to the next day upon a successful backup. If a backup fails, the owed slot remains due with an automatic five-minute retry delay.
- **Idempotency & Crash Recovery**: If a worker process is interrupted and restarted, retrying the same job verifies and reuses the existing archive if valid, avoiding redundant `pg_dump` invocations.
- **Follow-up Stages**: When the `history-cleanup` stage is enabled in schedule settings, a durable `history_cleanup` job is automatically queued after a successful backup. A history cleanup failure is tracked in stage status and never causes another database dump.
- **Retention**: Prunes archives older than `BACKUP_KEEP_DAYS` (default: 7 days), removing both `.dump.gz` files and their `.sha256` sidecars together across legacy timestamp and job-id naming conventions. Any individual prune error is logged as a warning without failing the backup.
- **Location**: Snapshots are saved to `/data/backups` (`./standalone/data/backups/` in standalone, `./data/backups/` in production).

### Manual Database Snapshots

You can trigger an immediate database snapshot at any time:

```sh
# Via running sync container (recommended: includes pg_dump and database credentials)
# Standalone:
docker compose -p adult-hub-standalone -f compose.standalone.yml exec sync python3 backup_db.py

# Production:
docker compose exec sync python3 backup_db.py

# Via the schedules API (queues a durable worker job):
curl -X POST http://127.0.0.1:8090/admin/api/v2/schedules/system/database-backup/run \
  -H "Origin: http://127.0.0.1:8090" \
  -H "Authorization: Bearer $ADMIN_ACCESS_TOKEN"

# The same action from the panel: Maintenance → Schedules → "Run now" on the database backup row.

# Via Backups API (independent snapshot):
curl -X POST http://127.0.0.1:8090/admin/api/v2/backups/create \
  -H "Origin: http://127.0.0.1:8090" \
  -H "Authorization: Bearer $ADMIN_ACCESS_TOKEN"

# Direct host execution (requires pg_dump/pg_restore client binaries on host PATH and DATABASE_URL)
python3 backup_db.py --db-url "$DATABASE_URL" --dest-dir ./standalone/data/backups --keep 7
```

### Restore Test of the Newest Backup (0.8.3, Default OFF)

A snapshot that has never been restored is a hope, not a backup. The restore test proves one
specific archive can still be read: it copies that file, checks it against its own `.sha256`
sidecar, decompresses it, restores it into a **brand-new disposable database** on a separate
cluster, compares the catalog, relations, sequences and a write inside a transaction, then
drops that database again. It never touches the primary database or the archive it read.

- **Where**: Admin → Backup (`/admin/backups`). The panel separates four facts about one file:
  the archive exists, the recorded checksum matches the file, the file was verified listable,
  and a restore of exactly this version passed. The `Test restore` button is only offered for
  the newest archive while a recent verification of that same version exists.
- **Manual run**: `POST /admin/api/v2/backups/restore-test` queues a durable
  `backup_restore_test` job for the sync worker; the history row appears in the panel and in
  `backup_restore_test_history`.
- **Scheduled run**: system schedule `backup-restore-test`, seeded **disabled** with
  `0 6 * * 0` (Sundays 06:00 Europe/Warsaw). Enable it in Admin → Schedules, or leave it off
  and use the button. A scheduled run only tests the newest archive and does not fall back to
  an older one when the newest is broken.
- **Required configuration**: `BACKUP_RESTORE_DATABASE_URL`, pointing at a dedicated
  PostgreSQL cluster that is **not** the production cluster, with a dedicated login that has
  `CREATEDB` (plus `pg_monitor` for `pg_control_system()`) and **no** superuser rights. These
  targets are refused before anything is created: the primary database, the primary cluster
  (even under a different database name), a superuser role, or a database that already exists
  under the disposable name. With no target configured the panel says the test cannot run; it
  never reports success.
- **Not a substitute for**: a restore you have practised on the real host with the real
  archive. The test restores into a scratch database on another cluster; it does not exercise
  your reverse proxy, media mount, or Compose files.

### What a Database Snapshot Does Not Contain

`backup_create` / `backup_db.py` run `pg_dump` against one database. Recovering the database
is **not** the same as recovering the installation:

- PostgreSQL **roles and passwords** (the disposable restore target needs its own role, and the
  application role is created by the stack, not by the dump);
- **media files** (`./data/media`, `./standalone/media`) and generated artwork caches;
- **configuration and secrets**: `config.yaml`, `.env`, `ADMIN_ACCESS_TOKEN`,
  `BACKUP_RESTORE_DATABASE_URL`, TLS certificates, and Telegram session files under
  `./data/` that are not part of the database schema;
- other databases on the cluster and any second application instance;
- the **images and Compose files** themselves, so a full recovery needs the release artifacts
  and `VERSION` from the same commit.

Keep a copy of the configuration, the release tag and the media outside the host to call the
installation recoverable. Copying them to a second machine is a separate project and is not
performed by this release.

### Which Container Runs What

- Schema migrations run from the **resolver** image: it carries `migrate_db.py` and the
  PostgreSQL 19 client. The `sync` image does not include `migrate_db.py`, so
  `docker compose exec sync python3 migrate_db.py ...` is not a supported command — use the
  ephemeral `migration` service (`docker compose run --rm migration`) or `exec resolver`.
- `backup_create`, `backup_restore_test` and pruning run inside **`sync`**, which ships
  `backup_db.py`, `restore_db.py` and `pg_dump`/`pg_restore` (PostgreSQL 19 client) for that
  reason.
- Checksum verification, the `Test restore` button and the issue list run inside
  **`resolver`**, which ships the same client tools.

### Restoring from a Backup

The repository includes `restore_db.py` to restore snapshots safely. The tool verifies checksums, drops and recreates schema objects, and executes versioned migrations to ensure schema convergence.

```sh
# Standalone (backups located in ./standalone/data/backups/):
# Dry-run inspection of the latest backup
python3 restore_db.py --backup-dir ./standalone/data/backups --latest --dry-run

# Restore the latest backup
python3 restore_db.py --backup-dir ./standalone/data/backups --latest

# Restore a specific snapshot file
python3 restore_db.py --file ./standalone/data/backups/adulthub-20261101-0430.dump.gz

# Production (backups located in ./data/backups/):
python3 restore_db.py --latest --dry-run
python3 restore_db.py --latest
```

> [!CAUTION]
> Restoring a database drops and replaces existing catalog tables. Always stop `sync` (`docker compose stop sync`) before restoring to avoid concurrent write conflicts.

### Cutover Runbook: Transition from Standalone Backup Container

When upgrading an existing deployment to the queue-based backup architecture:

> [!NOTE]
> The commands below illustrate the standard `docker compose` stack (`docker-compose.yml`). For standalone repository deployments, pass `-p adult-hub-standalone -f compose.standalone.yml` (e.g., `docker compose -p adult-hub-standalone -f compose.standalone.yml stop -t 240 sync`).

1. **Graceful Scheduler Drain (Pre-Cutover)**:
   While still running the legacy Compose definition, signal the old standalone `backup` service and allow any active `pg_dump` operation to complete cleanly:
   ```sh
   docker compose stop -t 120 backup
   ```
2. **Remove Legacy Backup Container**:
   Remove only the retired `backup` container prior to swapping Compose files. Do **not** use `docker compose down -v` or prune volumes:
   ```sh
   docker compose rm -f backup
   ```
3. **Graceful Sync Drain**:
   Stop the `sync` service with sufficient shutdown grace period so in-flight tasks finish cleanly (matches the 4-minute `stop_grace_period`):
   ```sh
   docker compose stop -t 240 sync
   ```
4. **Update Code, Compose Configuration & Build**:
   Swap or pull the updated code and Compose configuration, then build and validate images:
   ```sh
   docker compose build resolver sync
   ```
5. **Apply Database Migration & Start Services**:
   Apply migrations (adds nullable `last_job_id` to `system_schedules`) and start updated services:
   ```sh
   docker compose up -d resolver sync
   ```
6. **Verify State & Recovery**:
   - Inspect sync logs: `docker compose logs -f sync`
   - Verify orphaned queued/processing schedule states from prior crashes are recovered.
   - Verify schedule status in the panel (Maintenance → Schedules) or via API (`GET /admin/api/v2/schedules`).
   - Trigger a manual backup via Admin UI or API to verify end-to-end execution through the queue worker.
   - Verify daily artwork generation dispatch is active in the sync logs.

#### Rollback Outline
If a rollback is required:
1. Stop updated services: `docker compose stop -t 240 sync resolver`
2. Restore previous Compose configuration or git commit (restoring the `backup` service definition).
3. Bring up previous services: `docker compose up -d resolver sync backup`
4. This sequencing ensures old and new backup schedulers never execute simultaneously.

The `.strm` to artwork migration is one-way. Rolling back application code alone is not sufficient after it runs; restore the database and media directory from backups taken before the migration.

---

## 8. Catalog Clients and Companion Players

Adult Hub publishes the catalog and playback sources through its own APIs. The database is the source of truth for Telegram links.

### Artwork Storage

Sync writes `.jpg` thumbnails and cover artwork into the media directory. Playback links and available copies remain in PostgreSQL.

Catalog metadata (titles, plots, tags, performers, premiere dates) lives only in PostgreSQL and is served by the APIs; no Kodi-compatible metadata sidecars are written.

### Client API Access

Playback and browsing happen through the Adult Hub APIs served by the resolver:

- **Admin UI** at `/admin/` for browsing, searching, and managing the library.
- **Client API v1** at `/api/v1/*` for the Android and desktop companions, enabled with `ADULT_HUB_ENABLE_DESKTOP_API=true` and authenticated with a client Bearer token (see [Adult Hub Client API v1](#adult-hub-client-api-v1)).
- **Stream endpoints** at `/admin/play/*` and artwork at `/admin/api/thumb*`, reachable from client devices.

Pair a companion player with `/api/v1/auth/*` (login, refresh, or TV pairing) to obtain an access token. A paired television displays a code; approve it in the panel under **System → Devices**, where the same tab lists paired devices and revokes one immediately. See [CONFIGURATION.md](CONFIGURATION.md) for the related environment variables.

---

## 9. Reverse Proxy and Network Configuration

When accessing Adult Hub from remote devices or outside your home network, use a reverse proxy (such as Caddy or Nginx) with HTTPS.

### Routing Requirements

- **Stream Playback & Artwork**: Route `/admin/play/*` and `/admin/api/thumb*` to the **Resolver** service (`http://127.0.0.1:8090`). These endpoints are needed by remote companion players.
- **Client API v1**: Route `/api/v1/*` to the **Resolver** service (`http://127.0.0.1:8090`), preserving the prefix. Requires setting `ADULT_HUB_ENABLE_DESKTOP_API=true`.
- **Management Interface**: Restrict `/admin/*` access to trusted networks (LAN / VPN) or protect it with reverse proxy authentication. Do not publish `/admin/*` publicly without explicit access controls.
- Set `RESOLVER_PUBLIC_URL` in `.env` to the resolver address reachable by your clients (for example `https://hub.example.com`).

### Adult Hub Client API v1

For deployments supporting direct client applications (such as the desktop client) using the Client API v1:

- **Service Opt-In**: The Client API mount is opt-in and disabled by default. Set `ADULT_HUB_ENABLE_DESKTOP_API=true` in `.env` for the resolver service to mount `/api/v1/*`.
- **Prefix Preservation**: Route `/api/v1/*` to the Resolver service (`127.0.0.1:8090`), preserving the full path prefix. Do **not** use `handle_path` or strip the `/api/v1` prefix.
- **Security & Headers**: Keep `/admin*` behind trusted networks or reverse proxy authentication—do not expose administrative interfaces publicly. Keep HTTPS enforced and forward standard proxy headers including `Host` and `X-Forwarded-Proto`.
- **Trusted Proxy IPs**: Allow exact reverse proxy IP address(es) via the existing `FORWARDED_ALLOW_IPS` or `RESOLVER_TRUSTED_PROXY_IPS` configuration in `.env` (e.g. `RESOLVER_TRUSTED_PROXY_IPS=127.0.0.1,::1` or `FORWARDED_ALLOW_IPS=127.0.0.1`) so client IP addresses and protocols are securely recognized.

#### Caddy Snippet

```caddy
# Forward Adult Hub Client API v1 to Resolver (preserve path prefix)
handle /api/v1/* {
    reverse_proxy 127.0.0.1:8090
}
```

#### Operator Verification

After configuring the reverse proxy and starting the service with `ADULT_HUB_ENABLE_DESKTOP_API=true`, verify the endpoint using `curl`:

```sh
curl -i https://hub.example.com/api/v1/version
```

Expected response: HTTP `200 OK` JSON with `api_version`, `server_version`, and `capabilities`:

```json
{"api_version":"1.0.0","supported_versions":["1.0.0"],"server_version":"0.6.0","status":"ok","capabilities":{"desktop_api":true,"tv_pairing":true,"direct_play":true,"user_state":true,"transcoding":false},"endpoints":{"auth":"/api/v1/auth","catalog":"/api/v1/catalog","channels":"/api/v1/catalog/channels","playback":"/api/v1/playback","user":"/api/v1/user","artwork":"/api/v1/artwork"}}
```

### Example Caddy Configuration

```caddy
hub.example.com {
    # Forward stream playback resolution and artwork to Resolver
    handle /admin/play/* {
        reverse_proxy 127.0.0.1:8090
    }
    handle /admin/api/thumb* {
        reverse_proxy 127.0.0.1:8090
    }

    # Forward Client API v1 to Resolver (preserve prefix: do not use handle_path)
    handle /api/v1/* {
        reverse_proxy 127.0.0.1:8090
    }

    # Restrict management interface to trusted local/VPN networks
    @trusted_admin {
        remote_ip 127.0.0.1 10.0.0.0/8 172.16.0.0/12 192.168.0.0/16
        path /admin*
    }
    handle @trusted_admin {
        reverse_proxy 127.0.0.1:8090
    }

    # Block public access to management interface
    handle /admin* {
        respond "Access Denied" 403
    }

    handle {
        reverse_proxy 127.0.0.1:8096
    }
}
```

### Trusted Proxy Configuration

To ensure Uvicorn correctly identifies client IP addresses and protocols behind a reverse proxy, configure `RESOLVER_TRUSTED_PROXY_IPS` or `FORWARDED_ALLOW_IPS` in `.env` (e.g., `RESOLVER_TRUSTED_PROXY_IPS=127.0.0.1,::1` or `FORWARDED_ALLOW_IPS=127.0.0.1`).

---

## 10. Troubleshooting and Common Issues

### Port Conflict on 8090

- **Symptom**: `scripts/setup.sh` warns that port 8090 is already bound.
- **Cause**: Another service is using the port.
- **Fix**: The standalone installer detects conflicts and suggests an alternate port (e.g. 8091). Alternatively, specify the override explicitly:
  ```sh
  scripts/setup.sh --resolver-port 8091
  ```

### Docker Daemon Permission Denied

- **Symptom**: `Cannot connect to the Docker daemon. Is Docker running?`
- **Cause**: Your user account does not have permission to access the Docker socket.
- **Fix**: Add your user to the `docker` group:
  ```sh
  sudo usermod -aG docker "$USER"
  newgrp docker
  ```

### "Cannot authenticate while resolver or sync service is running"

- **Symptom**: Installer reports an error during Telegram authentication check.
- **Cause**: SQLite session files (`telegram.session`) use exclusive file locking. If resolver or sync containers are running, interactive login is blocked to prevent database corruption.
- **Fix**: Stop application containers before re-authenticating:
  ```sh
  docker compose -p adult-hub-standalone -f compose.standalone.yml stop resolver sync
  make setup
  ```

### Telegram Authorization Fails or Expired

- **Symptom**: Admin UI shows Telegram unauthorized; sync logs report authentication failure.
- **Cause**: Session revoked in Telegram app or invalid API ID / Hash.
- **Fix**:
  1. Verify credentials at [my.telegram.org](https://my.telegram.org).
  2. If the session was revoked, remove the stale file:
     ```sh
     rm ./standalone/data/telegram.session
     ```
  3. Re-run `make setup` to log in again.

### Standalone Database Password Desynchronization

- **Symptom**: `Existing standalone database volume found with missing .env!`
- **Cause**: The named volume `adult-hub-standalone_postgres_data` exists, but `.env` was removed. PostgreSQL initializes credentials only once when the volume is created; generating a new `.env` would cause connection authentication failures.
- **Fix**:
  - If recovering: Restore the original `.env` file containing the matching `POSTGRES_PASSWORD`.
  - If starting fresh: Delete the orphaned volume:
    ```sh
    docker volume rm adult-hub-standalone_postgres_data
    make setup
    ```

### Library Shows No Videos

- **Symptom**: Channels are synced, but the Library view is empty.
- **Checklist**:
  1. Verify files exist on the host in `./standalone/media/` (`ls ./standalone/media/`).
  2. Confirm the sync pass finished without failures in **System** -> **Status** and **Tasks**.
  3. Check that the source channel reports a successful scan under **Sources** before the catalog is populated.

---

## 11. Operational Limitations and Safety Bounds

- **Single Worker Topology**: Run only one sync worker against a single data mount. Worker coordination and job queues use Linux filesystem locks (`flock`) under `/data`. Multi-host distributed worker clusters sharing network shares (NFS/CIFS) are unsupported.
- **On-Demand Streaming**: Adult Hub does not download full video files to disk; it indexes metadata and streams chunks on demand over Telegram MTProto. If a message is deleted from Telegram or upstream servers throttle your IP, playback will stall or fail.
- **Telegram MTProto Limits**: Telegram applies strict flood wait limits. The sync service enforces delays between upstream requests (`category_fetch_delay_seconds: 2.5`) and bounds daily bandwidth usage (`TELEGRAM_FINGERPRINT_DAILY_BYTE_BUDGET`). Do not bypass these throttles.
- **Media Volume Deletion Safeguard**: The sync service refuses an upkeep pass that would delete more than 25% of a source's catalog entries in one run. This prevents an unmounted or replaced media volume from wiping your catalog.

---

## 12. Verification Scope and Runtime Limits

This documentation was written and verified against the repository implementation as follows:

- **Source Code Verification**: All documented behaviors, flags, and mechanics for `make setup`, `scripts/setup.sh`, `make update`, `scripts/update.sh`, `make deploy`, `compose.standalone.yml`, `docker-compose.yml`, and `Makefile` were verified directly from source code.
- **Executed Safe Checks**:
  - `make help`: Successfully verified Makefile targets and descriptions.
  - `make lint`: Verified Ruff correctness across Python code.
  - `git diff --check`: Verified no whitespace or git formatting issues.
- **Unverified Runtime Operations**:
  - A clean-host execution of `make setup`, `make deploy`, and `make update` was **not** run in this environment to protect running containers, active database volumes, and live runtime secrets.
  - No Docker containers were started, stopped, built, or modified during verification.
