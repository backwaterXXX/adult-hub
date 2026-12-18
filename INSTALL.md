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
   - [Updating Production Deployments](#updating-production-deployments)
   - [Upgrading to and Rolling Back 0.8.4 (Playback Priority)](#upgrading-to-and-rolling-back-084-playback-priority)
   - [Upgrading to and Rolling Back 0.8.5 (Legacy Suggestions and the Automation Stop)](#upgrading-to-and-rolling-back-085-legacy-suggestions-and-the-automation-stop)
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

Before launching application services, apply schema migrations to the external database:

```sh
# Inspect current migration status
python3 migrate_db.py status

# Apply pending migrations
python3 migrate_db.py apply
```

*(Note: The main `docker-compose.yml` stack uses an external PostgreSQL database and has no `migration` service. Run `migrate_db.py apply` against that database before starting or upgrading the services. The standalone Compose files run the `migration` service automatically and gate resolver/sync on it.)*

#### Upgrading from a pre-0.6.0 database

0.6.0 squashes the schema into one tracked baseline (`schema_migrations` holds a
single row: `1 | 0001_baseline`). The numbered upgrade chain no longer exists.

- A database created by 0.5.x already records `0001_baseline`, so `apply` finds
  nothing to do and the upgrade is a no-op.
- An older database — or one that lost its `schema_migrations` table — is
  refused with `Schema history predates the 0.6.0 squash`. Restore a dump
  instead; `migrate_db.py recreate` is only for disposable data.

### Deployment with `make deploy`

To build and start application containers:

```sh
make deploy
```

What `make deploy` does:
1. Reads `VERSION` from the repository root and exports it as `APP_VERSION`.
2. Builds `resolver` and `sync` images tagged as `adult-hub-resolver:${APP_VERSION}` and `adult-hub-sync:${APP_VERSION}`.
3. Restarts `resolver` and `sync` services using `--no-build`.

What `make deploy` does **not** do:
- It does **not** run `git pull`.
- It does **not** restart any service outside the `resolver` and `sync` containers.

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

The script executes the following automated sequence:
1. **Safety Verification**:
   - Ensures `.env` exists and contains `ADULT_HUB_STANDALONE=true`.
   - Verifies that no production `adult-hub` Compose project is running.
2. **Graceful Sync Shutdown**:
   - If the `sync` service is currently running, sends SIGTERM and waits up to 240 seconds (`stop -t 240 sync`) for the worker to drain the current channel or stage boundary cleanly, preventing corrupted or half-synced batches.
3. **Rebuild Application Images**:
   - Builds fresh `resolver` and `sync` images tagged with the release version in `VERSION`.
4. **Database Verification and Migration**:
   - Ensures the standalone PostgreSQL container is running and healthy.
   - Launches the one-off `migration` container to execute any pending schema migrations.
   - **Safety gate**: If migration fails, the update halts immediately; old application containers are **not** replaced, preventing data inconsistencies.
5. **Telegram Authorization Verification**:
   - Verifies that the Telegram session remains valid.
   - If valid, starts `resolver` and `sync` containers with `--no-build`.
   - If authorization is missing or revoked, starts only `resolver` and withholds `sync` until re-authenticated.
6. **Readiness Probe**:
   - Polls the resolver readiness endpoint (`/admin/health/ready`) until healthy.
   - Displays a completion summary with endpoints.

Available flags for direct invocation (`scripts/update.sh [OPTIONS]`):
- `-h, --help`: Display usage summary.
- `--docker-bin PATH`: Custom path to Docker binary (default: `docker`).
- `--root-dir PATH`: Target installation root (default: repository root).
- `--skip-docker-check`: Skip Docker daemon connectivity check (for testing or non-standard environments).

### Updating Production Deployments

For production deployments:

1. Pull the desired commit or release tag:
   ```sh
   git pull
   ```
2. Apply database migrations:
   ```sh
   python3 migrate_db.py apply
   ```
3. Rebuild and launch application services:
   ```sh
   make deploy
   ```
4. Verify resolver readiness:
   ```sh
   curl http://127.0.0.1:8090/admin/health/ready
   ```

### Upgrading to and Rolling Back 0.8.4 (Playback Priority)

0.8.4 writes no schema: the database stays at 0051, the chain of `migrate_db.py` does not grow,
and the migrator reports `UP TO DATE` before and after. Upgrading is therefore the ordinary
release step — pull the tag, `python3 migrate_db.py apply` (a no-op here), `make deploy` — and
rolling back is starting the 0.8.3 images again. Nothing has to be restored and no row is lost.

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
4. Failure is explicit. Exit code `2` means *refused*: nothing was written and nothing was
   started. Exit code `3` means *failed after the migration began*: a migration step runs in one
   transaction, so the schema is unchanged, and the services stay stopped for you to fix the
   cause. Neither outcome is repaired by starting 0.8.4 — see below.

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

Standalone / prebuilt (`scripts/update.sh`): stop `sync`, stop `resolver`, rebuild, then read the
schema with the new image (a newer or unreadable history is refused with exit 2 and nothing is
started), run the `migration` service, verify `UP TO DATE`, and only then start the new services.
The `migration` gate in `compose.standalone.yml` (`service_completed_successfully`) keeps a failed
migration from starting the resolver or sync at all.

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
