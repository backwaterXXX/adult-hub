#!/usr/bin/env bash
# =============================================================================
# Adult Hub Standalone Maintenance and Update Workflow (Stage 5)
# =============================================================================
set -euo pipefail

# Locate root directory and script directory
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="${UPDATE_ROOT_DIR:-$(cd "${SCRIPT_DIR}/.." && pwd)}"

# Configuration defaults
DOCKER_BIN="${DOCKER_BIN:-docker}"

COMPOSE_PROJECT_NAME="adult-hub-standalone"
COMPOSE_FILE="compose.standalone.yml"
STANDALONE_MARKER="ADULT_HUB_STANDALONE=true"

SKIP_DOCKER_CHECK=0

print_usage() {
    cat <<EOF
Usage: scripts/update.sh [OPTIONS]

Adult Hub Standalone safe maintenance and update workflow.

Options:
  -h, --help               Show this help message and exit
  --docker-bin PATH        Path to Docker binary (default: docker)
  --root-dir PATH          Target installation directory root (default: repo root)
  --skip-docker-check      Skip Docker daemon connectivity check (for testing)

Environment:
  APP_VERSION              Target release tag (must match VERSION when both are set)
  CONFIRM_SCHEMA_UPGRADE   Set to 1 only after taking and verifying a fresh backup
                           when the database schema is behind (54 -> 56). The script
                           checks the confirmation flag; it does not verify the backup.
  UPDATE_MIN_FREE_DISK_MB  Minimum free space required before changing state (default: 1024)
EOF
}

# Parse command line arguments
while [[ $# -gt 0 ]]; do
    case "$1" in
        -h|--help)
            print_usage
            exit 0
            ;;
        --docker-bin)
            DOCKER_BIN="$2"
            shift 2
            ;;
        --root-dir)
            ROOT_DIR="$2"
            shift 2
            ;;
        --skip-docker-check)
            SKIP_DOCKER_CHECK=1
            shift
            ;;
        *)
            echo "Unknown option: $1" >&2
            print_usage >&2
            exit 1
            ;;
    esac
done

cd "${ROOT_DIR}"

# -----------------------------------------------------------------------------
# 0. Validate the target release version before changing any state
# -----------------------------------------------------------------------------
# Mirror common.deploy_upgrade.read_version: an explicit X.Y.Z release tag is
# required, APP_VERSION must agree with VERSION when both are present, and the
# version already installed/running is intentionally not compared here (an
# update naturally targets a newer release than the running containers).
FILE_VERSION=""
if [ -f "${ROOT_DIR}/VERSION" ]; then
    FILE_VERSION="$(sed -e 's/^[[:space:]]*//' -e 's/[[:space:]]*$//' "${ROOT_DIR}/VERSION" 2>/dev/null || true)"
    FILE_VERSION="${FILE_VERSION%$'\r'}"
fi
ENV_APP_VERSION="${APP_VERSION:-}"
ENV_APP_VERSION="$(printf '%s' "${ENV_APP_VERSION}" | sed 's/^[[:space:]]*//;s/[[:space:]]*$//')"

if [ -n "${ENV_APP_VERSION}" ] && [ -n "${FILE_VERSION}" ] && [ "${ENV_APP_VERSION}" != "${FILE_VERSION}" ]; then
    echo "[ERROR] Refusing to update: APP_VERSION '${ENV_APP_VERSION}' disagrees with the VERSION file ('${FILE_VERSION}')." >&2
    echo "        Set the target release in VERSION, or unset APP_VERSION, so the checkout is not labelled as another release." >&2
    exit 2
fi

if [ -n "${ENV_APP_VERSION}" ]; then
    TARGET_VERSION="${ENV_APP_VERSION}"
else
    TARGET_VERSION="${FILE_VERSION}"
fi

LOWER_TARGET_VERSION="$(printf '%s' "${TARGET_VERSION}" | tr '[:upper:]' '[:lower:]')"
case "${LOWER_TARGET_VERSION}" in
    ""|dev|latest|main|master|edge|none)
        echo "[ERROR] Refusing to update with target version '${TARGET_VERSION}': production images need an explicit release tag." >&2
        echo "        Set VERSION to an X.Y.Z release (for example 0.8.5); empty, dev, latest and partial versions are not allowed." >&2
        exit 2
        ;;
esac
if ! [[ "${TARGET_VERSION}" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]]; then
    echo "[ERROR] Refusing to update with invalid target version '${TARGET_VERSION}': expected an explicit X.Y.Z release tag." >&2
    echo "        Set VERSION to an X.Y.Z release (for example 0.8.5); partial or hand-typed tags are not allowed." >&2
    exit 2
fi

APP_VERSION="${TARGET_VERSION}"
export APP_VERSION

# -----------------------------------------------------------------------------
# 1. Environment and safety verification
# -----------------------------------------------------------------------------
echo "==> Verifying deployment environment safety for update..."

if [ ! -f .env ]; then
    echo "" >&2
    echo "================================================================================" >&2
    echo "[ERROR] No .env file found in '${ROOT_DIR}'!" >&2
    echo "================================================================================" >&2
    echo "Adult Hub Standalone is not installed in this directory." >&2
    echo "Please run 'make setup' or 'scripts/setup.sh' to perform the initial installation." >&2
    echo "================================================================================" >&2
    exit 1
fi

if ! grep -Eq '^[[:space:]]*ADULT_HUB_STANDALONE=true' .env; then
    echo "" >&2
    echo "================================================================================" >&2
    echo "[ERROR] Production deployment detected! 'make update' is standalone-only." >&2
    echo "================================================================================" >&2
    echo "The '.env' file in '${ROOT_DIR}' lacks the '${STANDALONE_MARKER}' marker." >&2
    echo "" >&2
    echo "To protect production services, credentials, and data:" >&2
    echo "  - For production releases, use: make deploy" >&2
    echo "  - For standalone updates, run 'make update' within a standalone installation." >&2
    echo "================================================================================" >&2
    exit 1
fi

# Refuse if active production Compose project 'adult-hub' is running
if command -v "${DOCKER_BIN}" >/dev/null 2>&1; then
    if "${DOCKER_BIN}" ps --filter "label=com.docker.compose.project=adult-hub" -q 2>/dev/null | grep -q .; then
        echo "" >&2
        echo "================================================================================" >&2
        echo "[ERROR] Active production Compose project 'adult-hub' is currently running." >&2
        echo "================================================================================" >&2
        echo "Refusing update to protect running production containers." >&2
        echo "================================================================================" >&2
        exit 1
    fi
fi

if [ ! -f "${COMPOSE_FILE}" ]; then
    echo "[ERROR] Standalone Compose file '${COMPOSE_FILE}' not found in '${ROOT_DIR}'." >&2
    exit 1
fi

# -----------------------------------------------------------------------------
# 2. Verify Docker CLI, Compose v2, and daemon availability
# -----------------------------------------------------------------------------
echo "==> Verifying system prerequisites..."

if ! command -v "${DOCKER_BIN}" >/dev/null 2>&1; then
    echo "[ERROR] Docker CLI '${DOCKER_BIN}' is not installed or not in PATH." >&2
    exit 1
fi

if ! "${DOCKER_BIN}" compose version >/dev/null 2>&1; then
    echo "[ERROR] Docker Compose v2 is required ('docker compose' plugin)." >&2
    exit 1
fi

if [ "${SKIP_DOCKER_CHECK}" -ne 1 ]; then
    if ! "${DOCKER_BIN}" info >/dev/null 2>&1; then
        echo "[ERROR] Cannot connect to the Docker daemon. Is Docker running?" >&2
        exit 1
    fi
fi

# Validate Compose configuration syntax
if ! "${DOCKER_BIN}" compose --env-file .env -p "${COMPOSE_PROJECT_NAME}" -f "${COMPOSE_FILE}" config --quiet; then
    echo "[ERROR] Docker Compose configuration validation failed for ${COMPOSE_FILE}." >&2
    exit 1
fi

# -----------------------------------------------------------------------------
# Shared helpers: one place that asks Docker about a service
# -----------------------------------------------------------------------------
# The standalone path polls explicitly instead of handing readiness to compose's
# own wait flag (the production deploy in common/deploy_upgrade.py owns that). Docker's
# `ps --format json` prints `"unhealthy"`, which a `grep healthy` matches, so
# nothing here compares text: the container is inspected and its state read.
UPDATE_READY_TIMEOUT_SECONDS="${UPDATE_READY_TIMEOUT_SECONDS:-180}"
# Schema that still predates this release's migrations (0055, 0056 and 0058). Below
# or equal to it, an old image is still compatible; above it, an old image must
# not return.
MAX_OLD_SCHEMA=54
# Must stay the head of common/migrations/runner.py MIGRATIONS: a database that is
# UP TO DATE at a higher version than this would otherwise read as "newer" and be
# refused at startup. 57 belongs to the identity branch and is skipped here, so the
# head of the merged chain is 58 either way.
LATEST_SCHEMA=58
MIN_FREE_DISK_MB="${UPDATE_MIN_FREE_DISK_MB:-1024}"

compose_standalone() {
    "${DOCKER_BIN}" compose --env-file .env -p "${COMPOSE_PROJECT_NAME}" -f "${COMPOSE_FILE}" "$@"
}

# Return 0 when the service has a running container, 1 when it is not running,
# and 2 when Docker/compose cannot be asked (an error is never "not running").
service_is_running() {
    local service="$1" ids
    if ! ids="$(compose_standalone ps --status running -q "${service}" 2>/dev/null)"; then
        return 2
    fi
    ids="$(printf '%s\n' "${ids}" | sed '/^[[:space:]]*$/d')"
    [ -n "${ids}" ]
}

# Resolve the standalone data directory from .env to an absolute host path.
host_data_dir() {
    local value
    value="$(grep -E '^[[:space:]]*STANDALONE_DATA_DIR=' .env | cut -d= -f2- | tr -d '\"'\'' ' || true)"
    value="${value:-./standalone/data}"
    if [[ "${value}" != /* ]]; then
        value="${ROOT_DIR}/${value#./}"
    fi
    printf '%s' "${value}"
}

# Refuse before any state change when the filesystem cannot prove enough free
# space for the image build/backup window. UPDATE_MIN_FREE_DISK_MB can tune the
# threshold for a host, but a failed/unreadable df is never treated as enough.
check_free_space() {
    local label="$1" path="$2" existing available_kb available_mb
    if ! [[ "${MIN_FREE_DISK_MB}" =~ ^[0-9]+$ ]]; then
        echo "[ERROR] UPDATE_MIN_FREE_DISK_MB must be a whole number of MiB, got '${MIN_FREE_DISK_MB}'." >&2
        exit 1
    fi
    existing="${path}"
    while [ ! -e "${existing}" ] && [ "${existing}" != "/" ]; do
        existing="$(dirname "${existing}")"
    done
    if ! available_kb="$(df -Pk -- "${existing}" 2>/dev/null | awk 'NR == 2 { print $4 }')" || [ -z "${available_kb}" ]; then
        echo "[ERROR] Cannot determine free disk space for ${label} (${path}); refusing to change state." >&2
        exit 1
    fi
    if ! [[ "${available_kb}" =~ ^[0-9]+$ ]]; then
        echo "[ERROR] Unexpected df output while checking ${label} (${path}); refusing to change state." >&2
        exit 1
    fi
    available_mb=$((available_kb / 1024))
    if [ "${available_kb}" -lt $((MIN_FREE_DISK_MB * 1024)) ]; then
        echo "[ERROR] Not enough free disk space for ${label} (${path}): ${available_mb} MiB available, ${MIN_FREE_DISK_MB} MiB required." >&2
        echo "        Free disk space or lower UPDATE_MIN_FREE_DISK_MB deliberately, then retry; nothing was changed." >&2
        exit 1
    fi
    echo "[SUCCESS] Free disk space for ${label}: ${available_mb} MiB (minimum ${MIN_FREE_DISK_MB} MiB)."
}

# Classify schema status output exactly like common/deploy_upgrade.py
# parse_status (state names: fresh, behind, current, newer, unknown).
# Prints "<state> <current>" on one line; current is -1 when unreadable.
classify_schema_status() {
    local text="$1" current pending
    current="$(printf '%s\n' "${text}" | sed -n 's/^Current Version:[[:space:]]*\([0-9][0-9]*\)[[:space:]]*$/\1/p' | head -1)"
    [ -n "${current}" ] || current=-1
    if printf '%s' "${text}" | grep -q 'NEWER SCHEMA'; then
        printf 'newer %s\n' "${current}"
        return 0
    fi
    if printf '%s' "${text}" | grep -q 'Unknown history:'; then
        printf 'unknown %s\n' "${current}"
        return 0
    fi
    if [ "${current}" -lt 0 ]; then
        printf 'unknown -1\n'
        return 0
    fi
    pending="$(printf '%s\n' "${text}" | sed -n 's/^Status:[[:space:]]*\([0-9][0-9]*\) PENDING[[:space:]]*$/\1/p' | head -1)"
    if [ -n "${pending}" ]; then
        if [ "${current}" -ge "${LATEST_SCHEMA}" ] && [ "${pending}" -ne 0 ]; then
            printf 'unknown %s\n' "${current}"
            return 0
        fi
        if [ "${current}" -eq 0 ]; then
            printf 'fresh 0\n'
        else
            printf 'behind %s\n' "${current}"
        fi
        return 0
    fi
    if printf '%s' "${text}" | grep -Eq '^Status:[[:space:]]*UP TO DATE[[:space:]]*$'; then
        if [ "${current}" -eq "${LATEST_SCHEMA}" ]; then
            printf 'current %s\n' "${current}"
        elif [ "${current}" -lt "${LATEST_SCHEMA}" ]; then
            printf 'behind %s\n' "${current}"
        else
            printf 'newer %s\n' "${current}"
        fi
        return 0
    fi
    printf 'unknown %s\n' "${current}"
}

read_schema_status() {
    local text="$1" classification
    classification="$(classify_schema_status "${text}")"
    SCHEMA_STATE="${classification%% *}"
    SCHEMA_CURRENT="${classification##* }"
}

# Print "<state>|<health>" for one service.
#   0 ok, 2 `ps` failed, 3 the container is missing, 4 `inspect` failed.
service_runtime_state() {
    local service="$1" ids cid state
    if ! ids="$(compose_standalone ps -q "${service}" 2>&1)"; then
        return 2
    fi
    cid="$(printf '%s\n' "${ids}" | sed -n '1p')"
    if [ -z "${cid}" ]; then
        return 3
    fi
    if ! state="$("${DOCKER_BIN}" inspect \
        --format '{{.State.Status}}|{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}' \
        "${cid}" 2>&1)"; then
        return 4
    fi
    printf '%s\n' "$(printf '%s\n' "${state}" | sed -n '1p')"
    return 0
}

# Wait until one service reports running+healthy, or fail with the reason.
# `starting` keeps waiting; missing, restarting, exited, unhealthy and an
# unreadable state fail immediately so a crash loop is not waited out.
wait_for_service_healthy() {
    local service="$1" deadline_seconds="${2:-${UPDATE_READY_TIMEOUT_SECONDS}}"
    local deadline=$((SECONDS + deadline_seconds))
    local rc state health
    while :; do
        rc=0
        state="$(service_runtime_state "${service}")" || rc=$?
        case "${rc}" in
            0) ;;
            2)
                echo "[ERROR] Cannot ask Docker about ${service}; refusing to call it healthy." >&2
                return 1
                ;;
            3)
                echo "[ERROR] The ${service} container is missing after start-up." >&2
                return 1
                ;;
            *)
                echo "[ERROR] Cannot inspect the ${service} container." >&2
                return 1
                ;;
        esac
        local status="${state%%|*}" health="${state##*|}"
        case "${status}" in
            running)
                case "${health}" in
                    healthy)
                        echo "[SUCCESS] ${service} is healthy."
                        return 0
                        ;;
                    starting) : ;;
                    unhealthy)
                        echo "[ERROR] ${service} is unhealthy (its health check is failing)." >&2
                        return 1
                        ;;
                    none)
                        echo "[ERROR] ${service} reports no health status; cannot confirm it works." >&2
                        return 1
                        ;;
                    *)
                        echo "[ERROR] ${service} has an unexpected health status: ${health}." >&2
                        return 1
                        ;;
                esac
                ;;
            created) : ;;
            restarting)
                echo "[ERROR] ${service} is restarting, which is a crash loop; check 'docker compose logs ${service}'." >&2
                return 1
                ;;
            exited|dead)
                echo "[ERROR] ${service} is ${status}; check 'docker compose logs ${service}'." >&2
                return 1
                ;;
            *)
                echo "[ERROR] ${service} is in an unexpected state: ${status}." >&2
                return 1
                ;;
        esac
        if [ "${SECONDS}" -ge "${deadline}" ]; then
            echo "[ERROR] ${service} did not become healthy within ${deadline_seconds}s (state ${status}/${health})." >&2
            return 1
        fi
        sleep 2
    done
}

# Read the schema version from the database container itself, so the answer does
# not depend on an application image: 0 when the bookkeeping table is absent.
database_schema_version() {
    local user db version
    user="$(grep -E '^[[:space:]]*POSTGRES_USER=' .env | head -1 || true)"
    user="${user#*=}"
    user="${user//\"/}"
    user="${user// /}"
    db="$(grep -E '^[[:space:]]*POSTGRES_DB=' .env | head -1 || true)"
    db="${db#*=}"
    db="${db//\"/}"
    db="${db// /}"
    [ -n "${user}" ] || return 1
    [ -n "${db}" ] || return 1
    if ! version="$(compose_standalone exec -T database \
        psql -U "${user}" -d "${db}" -tAc 'SELECT COALESCE(max(version),0) FROM schema_migrations' 2>/dev/null)"; then
        return 1
    fi
    version="$(printf '%s' "${version}" | tr -d '[:space:]')"
    [ -n "${version}" ] || return 1
    printf '%s' "${version}"
}

# Stop only the services this update actually started, never the database and
# never a service that was already running before our start attempt.
STARTED_SERVICES=()
stop_started_services() {
    local service
    if [ "${#STARTED_SERVICES[@]}" -gt 0 ]; then
        for service in "${STARTED_SERVICES[@]}"; do
            echo "==> Stopping ${service} (started by this update)..."
            if ! compose_standalone stop -t 30 "${service}" >/dev/null 2>&1; then
                echo "[WARN] Could not stop ${service} started by this update; stop it manually." >&2
            fi
        done
    fi
    STARTED_SERVICES=()
}

# Start updated application services and clean up only what this attempt started
# if compose fails partway. The database is never touched here.
start_services() {
    local -a services=("$@")
    local service probe_rc=0 rc=0
    for service in "${services[@]}"; do
        probe_rc=0
        service_is_running "${service}" || probe_rc=$?
        if [ "${probe_rc}" -eq 2 ]; then
            echo "[ERROR] Cannot ask Docker whether ${service} is already running; refusing to start updated services." >&2
            return 1
        fi
        if [ "${probe_rc}" -eq 0 ]; then
            echo "[ERROR] ${service} is already running before this update started it; refusing to start or stop it." >&2
            return 1
        fi
    done

    if compose_standalone up -d --no-build "${services[@]}"; then
        for service in "${services[@]}"; do
            STARTED_SERVICES+=("${service}")
        done
        return 0
    else
        rc=$?
    fi

    # Compose may have started some services before returning non-zero. They
    # were just verified not running, so only running targets belong to this
    # attempt and may be stopped. If state is unreadable, stop the target too so
    # a partial start is not left behind, and report it.
    for service in "${services[@]}"; do
        probe_rc=0
        service_is_running "${service}" || probe_rc=$?
        if [ "${probe_rc}" -eq 0 ]; then
            STARTED_SERVICES+=("${service}")
        elif [ "${probe_rc}" -eq 2 ]; then
            echo "[WARN] Cannot read whether ${service} started after the failed up; attempting to stop that target." >&2
            STARTED_SERVICES+=("${service}")
        fi
    done
    stop_started_services
    return "${rc}"
}

# Preflight checks that must happen before any stop/build/up/migration.
echo "==> Checking free disk space..."
HOST_DATA_DIR="$(host_data_dir)"
check_free_space "installation root" "${ROOT_DIR}"
if [ "${HOST_DATA_DIR}" != "${ROOT_DIR}" ] && [[ "${HOST_DATA_DIR}" != "${ROOT_DIR}/"* ]]; then
    check_free_space "standalone data directory" "${HOST_DATA_DIR}"
fi

echo "================================================================================"
echo "Updating Adult Hub Standalone to version ${APP_VERSION}"
echo "================================================================================"

# -----------------------------------------------------------------------------
# 3. Graceful shutdown of sync service
# -----------------------------------------------------------------------------
# The sync child answers SIGTERM between channels or stages; the runner waits up to
# sync.shutdown_grace_seconds (180s). We grant 240s (-t 240) to match stop_grace_period: 4m.
SYNC_WAS_RUNNING=0
sync_probe_rc=0
service_is_running sync || sync_probe_rc=$?
if [ "${sync_probe_rc}" -eq 2 ]; then
    echo "[ERROR] Cannot ask Docker whether sync is running; refusing to stop or update anything." >&2
    echo "        Start the Docker daemon (or fix the compose project) and run the update again." >&2
    exit 1
elif [ "${sync_probe_rc}" -eq 0 ]; then
    SYNC_WAS_RUNNING=1
    echo "==> Gracefully stopping sync worker (waiting up to 4m for current channel to finish)..."
    if ! compose_standalone stop -t 240 sync; then
        echo "[ERROR] Failed to stop sync worker gracefully." >&2
        exit 1
    fi
    echo "[SUCCESS] Sync worker stopped cleanly."
fi

# -----------------------------------------------------------------------------
# 4. Rebuild updated Compose application images (resolver and sync)
# -----------------------------------------------------------------------------
echo "==> Rebuilding application container images (version ${APP_VERSION})..."
if ! "${DOCKER_BIN}" compose --env-file .env -p "${COMPOSE_PROJECT_NAME}" -f "${COMPOSE_FILE}" build resolver sync; then
    echo "[ERROR] Container image build failed." >&2
    if [ "${SYNC_WAS_RUNNING}" -eq 1 ]; then
        # Only an old image on the old schema may come back. After a committed
        # 0056 the previous sync refuses the schema, and starting it anyway would
        # resurrect an old writer on a database it does not understand.
        previous_schema="$(database_schema_version || true)"
        if [ -z "${previous_schema}" ]; then
            echo "[WARN] Not restarting the previous sync: the database schema cannot be verified." >&2
            echo "       The sync stays stopped; rerun the update once the database is reachable." >&2
        elif [ "${previous_schema}" -le "${MAX_OLD_SCHEMA}" ] 2>/dev/null; then
            echo "==> Restoring sync worker since build failed before migrations..."
            compose_standalone up -d --no-build sync || true
        else
            echo "[WARN] Not restarting the previous sync: the database is at schema ${previous_schema}," >&2
            echo "       so an older sync would refuse to start or write against it. Rerun the update." >&2
        fi
    fi
    exit 1
fi
echo "[SUCCESS] Container images built successfully."

# -----------------------------------------------------------------------------
# 5. Ensure database is running and healthy
# -----------------------------------------------------------------------------
echo "==> Ensuring database service is running..."
if ! compose_standalone up -d database; then
    echo "[ERROR] Failed to start the database container; refusing to read or migrate the schema." >&2
    exit 1
fi
if ! wait_for_service_healthy database; then
    echo "[ERROR] The database is not healthy; refusing to read or migrate the schema." >&2
    echo "        No migration was attempted and no application service was started." >&2
    exit 1
fi

# -----------------------------------------------------------------------------
# 6. Read the schema with the new image before anything writes
# -----------------------------------------------------------------------------
# The old resolver has no schema gate: it would keep writing through the
# migration, and `restart: unless-stopped` would bring it back after a kill.
# `stop` is what survives a restart policy, so stop it here and verify it is
# gone before the schema is read with the new image. A database this release
# cannot manage is refused below, with nothing migrated and nothing started.
for writer in sync resolver; do
    running_ids=""
    if ! running_ids="$(compose_standalone ps --status running -q "${writer}" 2>&1)"; then
        echo "[ERROR] Cannot ask Docker whether ${writer} is running:" >&2
        printf '%s\n' "${running_ids}" | sed -n '1,3p' >&2
        echo "        The old writers cannot be ruled out, so the schema is not read or changed." >&2
        echo "        Start the Docker daemon (or fix the compose project) and run the update again." >&2
        exit 1
    fi
    running_ids="$(printf '%s\n' "${running_ids}" | sed '/^[[:space:]]*$/d')"
    if [ -n "${running_ids}" ]; then
        echo "==> Gracefully stopping the ${writer} before the schema changes..."
        if ! compose_standalone stop -t 30 "${writer}"; then
            echo "[ERROR] Failed to stop ${writer}; refusing to migrate while it may write." >&2
            exit 1
        fi
        if ! running_ids="$(compose_standalone ps --status running -q "${writer}" 2>&1)"; then
            echo "[ERROR] Cannot confirm that ${writer} stopped; refusing to migrate." >&2
            exit 1
        fi
        running_ids="$(printf '%s\n' "${running_ids}" | sed '/^[[:space:]]*$/d')"
        if [ -n "${running_ids}" ]; then
            echo "[ERROR] ${writer} is still running; stop it (docker compose rm -f ${writer}) and repeat." >&2
            exit 1
        fi
    fi
done
echo "[SUCCESS] No old writer is running."

echo "==> Reading the database schema with the new image..."
schema_status=""
schema_read_rc=0
schema_status="$(compose_standalone run --rm --no-deps resolver python3 migrate_db.py status 2>&1)" || schema_read_rc=$?
if [ "${schema_read_rc}" -ne 0 ]; then
    echo "" >&2
    echo "[ERROR] Reading the database schema failed (the migrator exited non-zero)." >&2
    printf '%s\n' "${schema_status}" | sed -n '1,6p' >&2
    echo "        Output from a failed read is not trusted, even when it prints a version:" >&2
    echo "        nothing was migrated and no service was started. Fix the cause and retry." >&2
    exit 2
fi
printf '%s\n' "${schema_status}" | sed -n '1,6p'
read_schema_status "${schema_status}"
if [ "${SCHEMA_STATE}" = "newer" ]; then
    echo "" >&2
    echo "[ERROR] The database was written by a newer release; this update refuses to touch it." >&2
    echo "        Nothing was migrated and no service was started. Start the release that" >&2
    echo "        created this schema, or restore a dump this release can manage" >&2
    echo "        (python3 restore_db.py --latest --dry-run first). Do not delete rows from" >&2
    echo "        schema_migrations and do not start an older release on top of it." >&2
    exit 2
fi
if [ "${SCHEMA_STATE}" = "unknown" ]; then
    echo "" >&2
    echo "[ERROR] The database schema could not be read or classified safely, so this update will not change it." >&2
    echo "        The status was unreadable, inconsistent, or has unknown schema history." >&2
    echo "        Nothing was migrated and no service was started. Check the database and the" >&2
    echo "        DATABASE_URL in .env, then run the update again. If the schema really is newer" >&2
    echo "        than this release, start the release that created it instead." >&2
    exit 2
fi
CURRENT_SCHEMA="${SCHEMA_CURRENT}"
echo "[SUCCESS] Database schema read: version ${CURRENT_SCHEMA} (${SCHEMA_STATE})."

# -----------------------------------------------------------------------------
# 7. Execute database schema migrations using the migration service
# -----------------------------------------------------------------------------
case "${SCHEMA_STATE}" in
    current)
        echo "==> Database schema is already current (version ${CURRENT_SCHEMA}); skipping migration."
        ;;
    fresh|behind)
        if [ "${SCHEMA_STATE}" = "behind" ] && [ "${CONFIRM_SCHEMA_UPGRADE:-}" != "1" ]; then
            echo "" >&2
            echo "================================================================================" >&2
            echo "[REFUSED] Schema upgrade ${CURRENT_SCHEMA} -> ${LATEST_SCHEMA} requires confirmation of a fresh, verified database backup." >&2
            echo "================================================================================" >&2
            echo "Take and verify a fresh backup of the current database first, for example:" >&2
            echo "  python3 backup_db.py --db-url \"\$DATABASE_URL\" --dest-dir ./standalone/data/backups --keep 7" >&2
            echo "  # verify the archive and its .sha256 sidecar, note the timestamp" >&2
            echo "Then repeat the update non-interactively with the confirmation:" >&2
            echo "  CONFIRM_SCHEMA_UPGRADE=1 make update" >&2
            echo "" >&2
            echo "This script only checks the confirmation flag; it does not inspect or verify the backup itself." >&2
            echo "Nothing was migrated and no application service was started; the old writers stay stopped." >&2
            echo "Do not start an older release on a newer schema and do not raise this flag without a fresh backup." >&2
            exit 2
        fi

        echo "==> Running database schema migrations..."
        migration_rc=0
        compose_standalone run --rm --no-deps migration || migration_rc=$?
        if [ "${migration_rc}" -ne 0 ]; then
            echo "" >&2
            echo "================================================================================" >&2
            echo "[ERROR] Database schema migration failed during update (exit ${migration_rc})!" >&2
            echo "================================================================================" >&2
            echo "Application services have NOT been replaced to prevent database inconsistency." >&2
            echo "Running an independent schema read with the new image; the migration output is not trusted..." >&2
            probe_status=""
            probe_rc=0
            probe_status="$(compose_standalone run --rm --no-deps resolver python3 migrate_db.py status 2>&1)" || probe_rc=$?
            probe_state="unknown"
            probe_current="-1"
            if [ "${probe_rc}" -eq 0 ]; then
                read_schema_status "${probe_status}"
                probe_state="${SCHEMA_STATE}"
                probe_current="${SCHEMA_CURRENT}"
                printf '%s\n' "${probe_status}" | sed -n '1,6p' >&2
            else
                echo "[ERROR] The independent schema read also failed (exit ${probe_rc})." >&2
                printf '%s\n' "${probe_status}" | sed -n '1,6p' >&2
            fi
            case "${probe_state}" in
                current)
                    echo "[ERROR] The migration command failed or timed out (exit ${migration_rc}), but the independent status read with the new image confirms schema ${probe_current} (UP TO DATE)." >&2
                    echo "        Application services stay stopped; the previous release is not restarted automatically." >&2
                    echo "        Do not start an older release against schema ${probe_current}; inspect the logs and rerun the update." >&2
                    ;;
                fresh|behind)
                    echo "[ERROR] The migration command failed or timed out (exit ${migration_rc}); the independent status read with the new image reports schema ${probe_current} (${probe_state}, not upgraded)." >&2
                    echo "        Application services stay stopped; the previous release is not restarted automatically." >&2
                    echo "        The database was preserved. Fix the cause and rerun the update." >&2
                    ;;
                *)
                    echo "[ERROR] The migration command failed or timed out, and the independent status read with the new image could not determine the schema (schema is unknown; state: ${probe_state})." >&2
                    echo "        Application services stay stopped; the previous release is not restarted automatically." >&2
                    echo "        Inspect the database manually before retrying; do not start an older release." >&2
                    ;;
            esac
            echo "        Check database logs and migration output above." >&2
            echo "================================================================================" >&2
            exit 1
        fi
        echo "[SUCCESS] Database migration completed successfully."

        after_status=""
        after_rc=0
        after_status="$(compose_standalone run --rm --no-deps resolver python3 migrate_db.py status 2>&1)" || after_rc=$?
        if [ "${after_rc}" -ne 0 ]; then
            echo "" >&2
            echo "[ERROR] The database is not at this release's schema after migrating (status read failed)." >&2
            printf '%s\n' "${after_status}" | sed -n '1,6p' >&2
            echo "        Services stay stopped. Fix the cause and run the update again; do not start" >&2
            echo "        an older release against this database." >&2
            exit 1
        fi
        read_schema_status "${after_status}"
        if [ "${SCHEMA_STATE}" != "current" ]; then
            echo "" >&2
            echo "[ERROR] The database is not at this release's schema after migrating (state: ${SCHEMA_STATE}, version ${SCHEMA_CURRENT})." >&2
            printf '%s\n' "${after_status}" | sed -n '1,6p' >&2
            echo "        Services stay stopped. Fix the cause and run the update again; do not start" >&2
            echo "        an older release against this database." >&2
            exit 1
        fi
        echo "[SUCCESS] Database schema verified after migration."
        ;;
esac

# -----------------------------------------------------------------------------
# 8. Check Telegram authorization before starting worker/resolver
# -----------------------------------------------------------------------------
# The resolver was already stopped before the schema was read, so the session
# database is free. Stop it again only if something restarted it meanwhile.
is_authed=0
if "${DOCKER_BIN}" compose --env-file .env -p "${COMPOSE_PROJECT_NAME}" -f "${COMPOSE_FILE}" run --rm --no-deps resolver python3 -m resolver.providers.telegram_auth check 2>/dev/null; then
    is_authed=1
fi

# Ensure core services (database) are running
compose_standalone up -d database

if [ "${is_authed}" -eq 1 ]; then
    echo "==> Telegram session authorized. Updating and starting resolver and sync..."
    if ! start_services resolver sync; then
        echo "[ERROR] Failed to start updated application services; this update stopped only the services it started and preserved the database." >&2
        exit 1
    fi
else
    echo "==> Telegram session not authorized. Starting resolver (sync remains withheld)..."
    if ! start_services resolver; then
        echo "[ERROR] Failed to start updated resolver service; this update stopped only the services it started and preserved the database." >&2
        exit 1
    fi
fi

# -----------------------------------------------------------------------------
# 9. Readiness verification
# -----------------------------------------------------------------------------
# A healthy resolver is not a finished update: the sync has to be alive too, and
# an installation without an authorized Telegram session deliberately runs
# without it. States are matched exactly, so "unhealthy" is never read as
# "healthy" just because it contains the word.
echo "==> Verifying service readiness..."
readiness_failed=0
if ! wait_for_service_healthy resolver; then
    readiness_failed=1
fi
if [ "${readiness_failed}" -eq 0 ] && [ "${is_authed}" -eq 1 ]; then
    if ! wait_for_service_healthy sync; then
        readiness_failed=1
    fi
fi
if [ "${readiness_failed}" -ne 0 ]; then
    echo "" >&2
    echo "=================================================================================" >&2
    echo "[ERROR] The update did not become healthy; it is not reported as succeeded." >&2
    echo "=================================================================================" >&2
    if [ "${is_authed}" -eq 1 ]; then
        echo "        Required: resolver and sync. Check 'docker compose logs resolver sync'." >&2
    else
        echo "        Required: resolver (sync is withheld until Telegram is authorized)." >&2
        echo "        Check 'docker compose logs resolver'." >&2
    fi
    echo "        The services this update started are being stopped so nothing is left" >&2
    echo "        half-up. The database keeps the schema it has; do not start older images." >&2
    echo "        Fix the cause and run the update again." >&2
    stop_started_services
    exit 1
fi

RESOLVER_BIND_IP="$(grep -E '^[[:space:]]*RESOLVER_BIND_IP=' .env | cut -d= -f2- | tr -d '[:space:]"' || echo "127.0.0.1")"
RESOLVER_PORT="$(grep -E '^[[:space:]]*RESOLVER_PORT=' .env | cut -d= -f2- | tr -d '[:space:]"' || echo "8090")"
RESOLVER_PUBLIC_URL="$(grep -E '^[[:space:]]*RESOLVER_PUBLIC_URL=' .env | cut -d= -f2- | tr -d '[:space:]"' || true)"
if [ -z "${RESOLVER_PUBLIC_URL}" ]; then
    # Legacy name read second so installs written before RESOLVER_PUBLIC_URL keep their URL.
    RESOLVER_PUBLIC_URL="$(grep -E '^[[:space:]]*STANDALONE_RESOLVER_PUBLIC_URL=' .env | cut -d= -f2- | tr -d '[:space:]"' || echo "http://${RESOLVER_BIND_IP}:${RESOLVER_PORT}")"
fi

echo ""
echo "================================================================================"
echo "             Adult Hub Standalone Update Succeeded                              "
echo "================================================================================"
echo "Version:            ${APP_VERSION}"
echo "Admin UI:           ${RESOLVER_PUBLIC_URL}/admin/"
if [ "${is_authed}" -eq 1 ]; then
    echo "Services:           resolver healthy, sync healthy, database running"
else
    echo "Services:           database, resolver running (sync withheld)"
    echo "Next Steps:         Run 'make setup' to authenticate Telegram"
fi
echo "================================================================================"
echo ""
