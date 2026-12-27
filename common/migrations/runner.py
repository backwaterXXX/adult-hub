"""Migration runner and schema recreation engine for Adult Hub.

The schema has a single tracked migration: the squashed baseline (version 1),
which runs ``schema_baseline.sql`` in one transaction. A 0.6.0 database
therefore records exactly one row in ``schema_migrations``.

Databases that still carry the numbered pre-0.6.0 history cannot be upgraded in
place: that chain was removed with the squash. They are refused with a clear
error instead of being silently mis-stamped, because the only safe paths are a
dump restore or ``recreate_database``. Future schema changes are new numbered
migrations appended to ``MIGRATIONS`` and mirrored in ``schema_baseline.sql``.
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any

from common import db
from common.migrations.base import (
    Migration,
    MigrationRecord,
    MigrationStatus,
    RevertUnavailable,
)
from common.migrations.m0001_baseline import migration as baseline
from common.migrations.m0002_catalog_sort_indexes import migration as catalog_sort_indexes
from common.migrations.m0003_performer_stats import migration as performer_stats
from common.migrations.m0004_admin_audit_open_findings import migration as audit_open_findings
from common.migrations.m0005_video_channel_name import migration as video_channel_name
from common.migrations.m0006_video_bitrate_quality import migration as video_bitrate_quality
from common.migrations.m0007_video_resolution_quality_tier import migration as video_resolution_quality_tier
from common.migrations.m0008_quality_tier_hd_cut import migration as quality_tier_hd_cut
from common.migrations.m0009_video_channel_name_index import migration as video_channel_name_index
from common.migrations.m0010_catalog_search_trigram_favorites_index import migration as catalog_search_indexes
from common.migrations.m0011_video_title_sort import migration as video_title_sort
from common.migrations.m0012_duplicate_job_lease import migration as duplicate_job_lease
from common.migrations.m0013_duplicate_job_dedupe_key import migration as duplicate_job_dedupe_key
from common.migrations.m0015_visual_archive_skip import migration as visual_archive_skip
from common.migrations.m0016_visual_archive_safe import migration as visual_archive_safe
from common.migrations.m0017_telegram_channel_access_state import migration as telegram_channel_access_state
from common.migrations.m0018_catalog_name_search import migration as catalog_name_search
from common.migrations.m0019_client_hidden_videos import migration as client_hidden_videos
from common.migrations.m0020_playback_handoffs import migration as playback_handoffs
from common.migrations.m0021_system_schedule_catalog_audit import migration as system_schedule_catalog_audit
from common.migrations.m0022_video_codec import migration as video_codec
from common.migrations.m0023_synced_files_poster_paths import migration as synced_files_poster_paths
from common.migrations.m0024_performer_name_trgm_indexes import migration as performer_name_trgm_indexes
from common.migrations.m0025_duplicate_job_attempts import migration as duplicate_job_attempts
from common.migrations.m0026_availability_sweep_action import migration as availability_sweep_action
from common.migrations.m0027_performer_stats_photo_count import migration as performer_stats_photo_count
from common.migrations.m0028_resolver_usage_events import migration as resolver_usage_events
from common.migrations.m0029_resolver_usage_daily import migration as resolver_usage_daily
from common.migrations.m0030_usage_device_id import migration as usage_device_id
from common.migrations.m0031_usage_start_ms import migration as usage_start_ms
from common.migrations.m0032_flatten_duplicate_alias_chains import migration as flatten_duplicate_alias_chains
from common.migrations.m0033_phash_job_priority import migration as phash_job_priority
from common.migrations.m0034_playback_quality_events import migration as playback_quality_events
from common.migrations.m0035_performer_reference_images import migration as performer_reference_images
from common.migrations.m0036_video_face_decisions import migration as video_face_decisions
from common.migrations.m0037_performer_lookalike_exclusions import migration as performer_lookalike_exclusions
from common.migrations.m0038_video_cast_proposals import migration as video_cast_proposals
from common.migrations.m0039_cast_proposal_application import migration as cast_proposal_application
from common.migrations.m0040_face_match_evidence import migration as face_match_evidence
from common.migrations.m0041_cast_proposal_skipped import migration as cast_proposal_skipped
from common.migrations.m0042_unified_proposals import migration as unified_proposals
from common.migrations.m0043_face_analysis_queue import migration as face_analysis_queue
from common.migrations.m0044_performer_merge_journal import (
    migration as performer_merge_journal,
)
from common.migrations.m0045_catalog_automation import (
    migration as catalog_automation,
)
from common.migrations.m0046_automation_settled_rows import (
    migration as automation_settled_rows,
)
from common.migrations.m0047_videos_source_text_trgm_indexes import (
    migration as videos_source_text_trgm_indexes,
)
from common.migrations.m0048_system_schedule_catalog_automation import (
    migration as system_schedule_catalog_automation,
)
from common.migrations.m0049_phash_schedule_face_auto_cast import (
    migration as phash_schedule_face_auto_cast,
)
from common.migrations.m0050_face_decision_auto_gate import (
    migration as face_decision_auto_gate,
)
from common.migrations.m0051_backup_recovery_history import (
    migration as backup_recovery_history,
)
from common.migrations.m0052_legacy_proposal_policy import (
    migration as legacy_proposal_policy,
)
from common.migrations.m0053_playback_session_diagnostics import (
    migration as playback_session_diagnostics,
)
from common.migrations.m0054_synced_files_artwork_provenance import (
    migration as synced_files_artwork_provenance,
)
from common.migrations.m0055_video_metadata_enrichment_guards import (
    migration as video_metadata_enrichment_guards,
)
from common.migrations.m0056_face_cast_pilot import (
    migration as face_cast_pilot,
)
from common.migrations.m0057_performer_identity_links import (
    migration as performer_identity_links,
)
from common.migrations.m0058_face_evidence_moments import (
    migration as face_evidence_moments,
)
from common.migrations.m0059_face_ledger_job_identity import (
    migration as face_ledger_job_identity,
)
from common.migrations.m0060_face_run_attribution import (
    migration as face_run_attribution,
)
from common.migrations.m0061_playback_progress_events import (
    migration as playback_progress_events,
)

logger = logging.getLogger(__name__)

SCHEMA_MIGRATIONS_TABLE = "schema_migrations"
MIGRATION_LOCK_ID = 0xAD01780B

MIGRATIONS: tuple[Migration, ...] = (
    baseline,
    catalog_sort_indexes,
    performer_stats,
    audit_open_findings,
    video_channel_name,
    video_bitrate_quality,
    video_resolution_quality_tier,
    quality_tier_hd_cut,
    video_channel_name_index,
    catalog_search_indexes,
    video_title_sort,
    duplicate_job_lease,
    duplicate_job_dedupe_key,
    visual_archive_skip,
    visual_archive_safe,
    telegram_channel_access_state,
    catalog_name_search,
    client_hidden_videos,
    playback_handoffs,
    system_schedule_catalog_audit,
    video_codec,
    synced_files_poster_paths,
    performer_name_trgm_indexes,
    duplicate_job_attempts,
    availability_sweep_action,
    performer_stats_photo_count,
    resolver_usage_events,
    resolver_usage_daily,
    usage_device_id,
    usage_start_ms,
    flatten_duplicate_alias_chains,
    phash_job_priority,
    playback_quality_events,
    performer_reference_images,
    video_face_decisions,
    performer_lookalike_exclusions,
    video_cast_proposals,
    cast_proposal_application,
    face_match_evidence,
    cast_proposal_skipped,
    unified_proposals,
    face_analysis_queue,
    performer_merge_journal,
    catalog_automation,
    automation_settled_rows,
    videos_source_text_trgm_indexes,
    system_schedule_catalog_automation,
    phash_schedule_face_auto_cast,
    face_decision_auto_gate,
    backup_recovery_history,
    legacy_proposal_policy,
    playback_session_diagnostics,
    synced_files_artwork_provenance,
    video_metadata_enrichment_guards,
    face_cast_pilot,
    performer_identity_links,
    # 0057 is the identity-links migration from `qoder/alias-backlink-2512`; 0058 is
    # numbered after it so the merged chain reads 56, 57, 58 with no gap, and 0059
    # follows them. The reservation below still refuses to prune a 57 row that
    # predates this tree.
    face_evidence_moments,
    # The night scan of 25.12 lost every face-only ledger write to the single
    # phash-job foreign key; 0059 names both possible parents.
    face_ledger_job_identity,
    # 0059 made the ledger name its task; 0060 makes it name the *run*, which is what
    # lets a re-run tell its own rows from the history it reads back, and defers a
    # retry in the queue instead of inside the row lock that held it.
    face_run_attribution,
    # Live web telemetry: cumulative in-playback samples in their own table, so the
    # released one-row-per-session quality report keeps its exact meaning.
    playback_progress_events,
)


def _validate_active_migrations(migrations: tuple[Migration, ...]) -> None:
    """Reject duplicate or out-of-order versions in a chain."""
    versions = [migration.version for migration in migrations]
    if len(versions) != len(set(versions)):
        raise ValueError("Active migration versions must be unique")
    if versions != sorted(versions):
        raise ValueError("Active migrations must be ordered by version")


_validate_active_migrations(MIGRATIONS)

USER_STATE_TABLES: tuple[str, ...] = (
    "client_users",
    "client_user_watch_progress",
    "client_user_favorites",
    "client_user_hidden_videos",
)

AUTH_TABLES: tuple[str, ...] = (
    "client_playback_receivers",
    "client_session_spent_tokens",
    "client_sessions",
    "client_pairing_sessions",
    "client_auth_rate_limits",
)

PRESERVED_RECREATE_TABLES: tuple[str, ...] = (
    *USER_STATE_TABLES,
    "client_sessions",
    "client_session_spent_tokens",
)

APPLICATION_TABLES: tuple[str, ...] = (
    "video_sources",
    "video_categories",
    "video_performers",
    "video_performer_migration_issues",
    "video_metadata_migration_issues",
    "performer_bio_migration_issues",
    "synced_files",
    "video_fingerprints",
    "video_phash_provenance",
    "video_phash_thumbnails",
    "video_phash_jobs",
    "video_face_evidence",
    "video_cast_proposal_events",
    "video_cast_proposals",
    "video_face_decisions",
    "video_proposals",
    "video_proposal_events",
    "proposal_kinds",
    "video_face_analysis_jobs",
    "face_cast_eligible_performers",
    "face_cast_eligible_sources",
    "face_cast_settings",
    "face_cast_setting_events",
    "face_cast_decisions_audit",
    "face_cast_rejection_counters",
    "video_visual_signatures",
    "video_visual_comparisons",
    "video_visual_jobs",
    "video_visual_state",
    "video_visual_history",
    "videos",
    "dead_streams",
    "meta",
    "video_duplicate_jobs",
    "video_duplicate_decisions",
    "video_duplicate_dismissals",
    "telegram_accounts",
    "telegram_account_channels",
    "telegram_channel_access",
    "telegram_channel_state",
    "performer_aliases",
    "performer_bios",
    "performer_photos",
    "performer_reference_images",
    "performer_lookalike_audits",
    "performer_lookalike_exclusions",
    "performer_merge_journal",
    "performer_identity_links",
    "automation_rules",
    "automation_proposal_state",
    "automation_decisions",
    "processing_state",
    "performer_reference_galleries",
    "performer_reference_embeddings",
    "performer_catalog",
    "performer_catalog_aliases",
    "performer_profile_overrides",
    "performer_stats",
    "performer_stats_meta",
    "telegram_performer_proposals",
    "telegram_performer_rebuild_backup",
    "stream_cache",
    "diagnostic_settings",
    "diagnostic_reports",
    "admin_operation_plans",
    "video_metadata_enrichment_guards",
    "video_metadata_overrides",
    "video_availability_checks",
    "telegram_unavailable_quarantine",
    "admin_audit_items",
    "admin_schedules",
    "system_schedules",
    "system_schedule_stages",
    "admin_action_events",
    "admin_audit_events",
    "admin_orphan_quarantine",
    "admin_quality_acknowledgements",
    "external_metadata_attempts",
    "metadata_review_proposals",
    "resolver_usage_events",
    "resolver_usage_daily",
    "resolver_playback_quality_events",
    "resolver_playback_progress_events",
    "backup_verification_history",
    "backup_restore_test_history",
    *USER_STATE_TABLES,
    *AUTH_TABLES,
)


def _resolve_connection(conn_or_url: db.Connection | str | None) -> tuple[db.Connection, bool]:
    """Return (connection, owned). Caller must close owned connections."""
    if isinstance(conn_or_url, db.Connection):
        return conn_or_url, False
    return db.connect(conn_or_url), True


def ensure_schema_migrations_table(conn: db.Connection) -> None:
    """Ensure the version tracking table exists."""
    conn.execute(f"""
        CREATE TABLE IF NOT EXISTS {SCHEMA_MIGRATIONS_TABLE} (
            version INTEGER PRIMARY KEY,
            name TEXT NOT NULL,
            applied_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
    """)
    conn.commit()


def get_applied_migrations(conn: db.Connection) -> list[MigrationRecord]:
    """List all migrations applied in the target database."""
    ensure_schema_migrations_table(conn)
    rows = conn.execute(
        f"SELECT version, name, applied_at FROM {SCHEMA_MIGRATIONS_TABLE} ORDER BY version"
    ).fetchall()
    conn.commit()
    return [
        MigrationRecord(version=int(r[0]), name=str(r[1]), applied_at=r[2])
        for r in rows
    ]


def _has_tables(conn: db.Connection) -> bool:
    """True once any application schema is already present."""
    return conn.execute("SELECT to_regclass('videos')").fetchone()[0] is not None


def _baseline_is_recorded(applied: list[MigrationRecord]) -> bool:
    """True when history proves the database belongs to the squashed schema."""
    return any(
        record.version == baseline.version and record.name == baseline.name
        for record in applied
    )


def _migration_plan(applied: list[MigrationRecord]) -> list[Migration]:
    """Migrations this database still needs, by recorded history alone."""
    applied_versions = {record.version for record in applied}
    if _baseline_is_recorded(applied):
        return [
            migration for migration in MIGRATIONS
            if migration.version not in applied_versions
        ]
    return list(MIGRATIONS)


def _pre_squash_history(applied: list[MigrationRecord]) -> RuntimeError:
    recorded = ", ".join(str(record.version) for record in applied) or "nothing"
    return RuntimeError(
        "Schema history predates the 0.6.0 squash: the database holds hub tables but "
        f"records {recorded} and no 0001_baseline row. The numbered upgrade chain was "
        "removed, so this schema cannot be upgraded in place. Restore a dump of this "
        "database, or run 'python3 migrate_db.py recreate' if its contents are disposable."
    )


def _epoch(value) -> float | None:
    """Read a stored timestamp as epoch seconds.

    ``common.db`` hands timestamptz columns back as epoch seconds, so history
    rows carry ints here even though the dataclass says ``datetime``.
    """
    if isinstance(value, datetime):
        return value.timestamp()
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    return None


RESERVED_MIGRATION_VERSIONS: dict[int, str] = {
    # Declared here: a number a parallel branch owns that this chain must neither
    # reuse nor prune. The merged release ships 0057 (identity links) and 0058
    # (moment ledger) in one chain, so nothing is spoken for below the head right
    # now; the mechanism stays because branches mint steps in parallel.
}


def _classify_unknown_history(
    applied: list[MigrationRecord],
) -> tuple[list[int], list[int], list[int]]:
    """Split the history rows this release cannot name into three groups.

    ``renamed`` — the number belongs to an active migration under another name:
    the migration was renamed after it ran, so re-running it is what we want.

    ``leftovers`` — the numbering of the pre-0.6.0 chain, which the squash
    replaced. A row below the end of the active chain can only come from there.
    A row above it is a leftover only when the baseline row proves the database
    was squashed afterwards, i.e. the row was stamped before the baseline.

    ``newer`` — rows stamped at or after the baseline and above the end of the
    chain: the database was migrated by a release that ships more migrations
    than this one. Refusing is the only safe answer, because this release cannot
    know what those rows did to the schema. A row on a number in
    ``RESERVED_MIGRATION_VERSIONS`` joins it for the same reason even though the
    number is below the head.
    """
    known = {(migration.version, migration.name) for migration in MIGRATIONS}
    known_versions = {migration.version for migration in MIGRATIONS}
    unknown = [record for record in applied if (record.version, record.name) not in known]
    if not unknown:
        return [], [], []
    end_of_chain = max(known_versions, default=0)
    baseline_at = None
    for record in applied:
        if record.version == baseline.version and record.name == baseline.name:
            baseline_at = _epoch(record.applied_at)
    renamed: list[int] = []
    leftovers: list[int] = []
    newer: list[int] = []
    for record in unknown:
        if record.version in known_versions:
            renamed.append(record.version)
            continue
        stamp = _epoch(record.applied_at)
        predates_baseline = (baseline_at is not None and stamp is not None
                             and stamp < baseline_at)
        if record.version in RESERVED_MIGRATION_VERSIONS and not predates_baseline:
            # A reserved number below the head would otherwise read as pre-squash
            # history and be pruned, which would let a later release re-run a step
            # whose objects are already in the database.
            newer.append(record.version)
        elif record.version <= end_of_chain:
            leftovers.append(record.version)
        elif predates_baseline:
            leftovers.append(record.version)
        else:
            newer.append(record.version)
    return sorted(renamed), sorted(leftovers), sorted(newer)


def _unknown_history(applied: list[MigrationRecord]) -> list[int]:
    """Recorded versions this release does not know, newest first."""
    renamed, leftovers, newer = _classify_unknown_history(applied)
    return sorted(set(renamed) | set(leftovers) | set(newer), reverse=True)


def _newer_schema_history(versions: list[int]) -> RuntimeError:
    end_of_chain = MIGRATIONS[-1].version if MIGRATIONS else 0
    reserved = [version for version in versions if version in RESERVED_MIGRATION_VERSIONS]
    detail = ""
    if reserved:
        detail = " " + ", ".join(
            f"{version} is reserved by {RESERVED_MIGRATION_VERSIONS[version]}, which this "
            "release does not ship yet" for version in reserved) + "."
    return RuntimeError(
        "Schema history belongs to a newer release: "
        f"schema_migrations records {', '.join(str(version) for version in versions)}, "
        f"past the end of this release's chain ({end_of_chain}).{detail} Nothing was changed and "
        "no row was removed. Start the release that created this database, or restore a "
        "dump written by this release; do not delete schema_migrations rows by hand - the "
        "rows are bookkeeping for objects and data that stay in place."
    )


def _prune_stale_history(
    conn: db.Connection,
    applied: list[MigrationRecord],
) -> list[MigrationRecord]:
    """Drop the bookkeeping of the numbered chain the squash replaced.

    A database squashed in place keeps the rows of the removed chain next to the
    baseline row. Their numbers stay taken, so a new migration with the same
    number looks already applied (or collides on the primary key) and never
    reaches the schema. Once the baseline row proves this is the squashed
    history, a row that names a removed chain migration is dropped, and so is a
    renamed migration of this chain: re-running it is what the rename asks for,
    and every step is idempotent.

    A row stamped at or after the baseline and past the end of the chain is not
    a leftover but the trace of a newer release. Refusing keeps this release from
    rewriting history it cannot explain: the rows, the data and the objects stay
    exactly as they are (see ``_newer_schema_history``).
    """
    renamed, leftovers, newer = _classify_unknown_history(applied)
    if newer:
        raise _newer_schema_history(newer)
    stale = sorted(set(renamed) | set(leftovers))
    if not stale or not _baseline_is_recorded(applied):
        return applied
    known = {(migration.version, migration.name) for migration in MIGRATIONS}
    with conn:
        conn.execute(
            f"DELETE FROM {SCHEMA_MIGRATIONS_TABLE} WHERE version = ANY(%s)",
            (stale,),
        )
    logger.info(
        "Dropped %d bookkeeping rows of the pre-0.6.0 chain or renamed migrations "
        "(versions %s).",
        len(stale), ", ".join(str(version) for version in stale),
    )
    return [record for record in applied if (record.version, record.name) in known]


def _plan_for_connection(
    conn: db.Connection,
    applied: list[MigrationRecord],
) -> list[Migration]:
    """Resolve pending migrations, refusing schemas the squash cannot upgrade.

    Tables without a recorded baseline mean either a pre-0.6.0 database or a
    database whose ``schema_migrations`` was lost. Replaying the baseline over
    either one would fail halfway or stamp an unknown schema as current, so the
    runner says no and names the escape hatch.
    """
    plan = _migration_plan(applied)
    if plan and not _baseline_is_recorded(applied) and _has_tables(conn):
        raise _pre_squash_history(applied)
    return plan


def get_migration_status(conn_or_url: db.Connection | str | None = None) -> MigrationStatus:
    """Inspect current schema migration status."""
    conn, owned = _resolve_connection(conn_or_url)
    try:
        applied = get_applied_migrations(conn)
        pending = _plan_for_connection(conn, applied)
        # Report the version of this chain: a squashed database can still list
        # rows of the removed one, and its highest number says nothing here.
        known = {(migration.version, migration.name) for migration in MIGRATIONS}
        curr_ver = max((rec.version for rec in applied
                        if (rec.version, rec.name) in known), default=0)
        _renamed, _leftovers, newer = _classify_unknown_history(applied)
        return MigrationStatus(current_version=curr_ver, applied=applied, pending=pending,
                               unknown_versions=tuple(_unknown_history(applied)),
                               newer_versions=tuple(newer))
    finally:
        if owned:
            conn.close()


def apply_migrations(
    conn_or_url: db.Connection | str | None = None,
    **kwargs: Any,
) -> list[MigrationRecord]:
    """Apply every migration this database still needs."""
    conn, owned = _resolve_connection(conn_or_url)
    applied_now: list[MigrationRecord] = []
    try:
        # Serialize against concurrent containers that start together and both
        # call apply_migrations; without this the check-then-insert can race.
        conn.execute("SELECT pg_advisory_lock(%s)", (MIGRATION_LOCK_ID,))
        conn.commit()
        try:
            ensure_schema_migrations_table(conn)
            applied = _prune_stale_history(conn, get_applied_migrations(conn))
            plan = _plan_for_connection(conn, applied)
            for migration in plan:
                logger.info("Applying migration %04d: %s...", migration.version, migration.name)
                with conn:
                    migration.apply(conn, **kwargs)
                    if migration is baseline:
                        # Stale rows from a wiped database would otherwise make
                        # the plan look partially applied forever.
                        conn.execute(f"DELETE FROM {SCHEMA_MIGRATIONS_TABLE}")
                    conn.execute(
                        f"INSERT INTO {SCHEMA_MIGRATIONS_TABLE} (version, name, applied_at) "
                        "VALUES (%s, %s, CURRENT_TIMESTAMP)",
                        (migration.version, migration.name),
                    )

                rec_row = conn.execute(
                    f"SELECT version, name, applied_at FROM {SCHEMA_MIGRATIONS_TABLE} WHERE version = %s",
                    (migration.version,),
                ).fetchone()
                conn.commit()
                # The migration may have changed columns; drop cached INSERT column lists.
                db.clear_table_columns_cache()
                if rec_row:
                    record = MigrationRecord(
                        version=int(rec_row[0]),
                        name=str(rec_row[1]),
                        applied_at=rec_row[2],
                    )
                    applied_now.append(record)
                    if migration is baseline:
                        applied = [record]
                    else:
                        applied.append(record)
                logger.info("Applied migration %04d: %s successfully.", migration.version, migration.name)

            return applied_now
        finally:
            conn.execute("SELECT pg_advisory_unlock(%s)", (MIGRATION_LOCK_ID,))
            conn.commit()
    finally:
        if owned:
            conn.close()


def reversible_through(migrations: tuple[Migration, ...] = MIGRATIONS) -> int:
    """Lowest schema version this chain can be rolled back to.

    A step with no ``revert_fn`` ends the rollback, because the honest alternative -
    skipping it and leaving the schema half-way - produces exactly the state an operator
    cannot reason about: history saying 58 and tables saying 60. The baseline is never
    reversible; unbuilding the whole schema is ``recreate_database``, which says so out
    loud instead of pretending it is a downgrade.
    """
    return max((migration.version for migration in migrations if not migration.is_reversible),
               default=baseline.version)


def revert_migrations(
    conn_or_url: db.Connection | str | None = None,
    *,
    to_version: int,
    **kwargs: Any,
) -> list[MigrationRecord]:
    """Roll the schema back to ``to_version``, newest step first, under the migration lock.

    Every rule here is a refusal, because a rollback is the operation nobody practises:

    * ``to_version`` must be at or above ``reversible_through()`` - a step this chain
      cannot undo is never skipped over;
    * the baseline is not undone (``to_version`` below it is an error, not a drop);
    * each version being dropped must be recorded in this database *under the name this
      chain knows*, so a history row this release cannot name is not silently deleted;
    * one step is one transaction: ``down`` and its ``schema_migrations`` delete commit
      together, so a failed revert leaves the version recorded and the schema whole.

    Extra keyword arguments reach every ``revert_fn`` - migration 0059 needs an explicit
    ``drop_face_only_ledgers=True`` consent to delete rows schema 58 cannot hold.
    """
    target = int(to_version)
    floor = reversible_through()
    if target < baseline.version:
        raise ValueError(
            f"The squashed baseline (version {baseline.version}) is not reversible;"
            " rebuilding a schema is recreate_database(), not a downgrade")
    if target < floor:
        raise RevertUnavailable(
            f"Rollback to {target} is not supported: this chain can only revert down to"
            f" {floor}, and the steps below it have no declared rollback")
    conn, owned = _resolve_connection(conn_or_url)
    reverted: list[MigrationRecord] = []
    try:
        # The same lock the forward path holds: a container that migrates while another
        # one reverts would leave both reading a schema the other is changing.
        conn.execute("SELECT pg_advisory_lock(%s)", (MIGRATION_LOCK_ID,))
        conn.commit()
        try:
            ensure_schema_migrations_table(conn)
            chain = {migration.version: migration for migration in MIGRATIONS}
            recorded = {record.version: record for record in get_applied_migrations(conn)}
            for version in sorted((v for v in recorded if v > target), reverse=True):
                migration = chain.get(version)
                if migration is None:
                    raise RevertUnavailable(
                        f"Schema version {version} is not in this release's chain;"
                        " it cannot be reverted by code that does not know it")
                if not migration.is_reversible:
                    raise RevertUnavailable(
                        f"Migration {version:04d} ({migration.name}) has no rollback;"
                        f" rollback stops at version {version}")
                record = recorded[version]
                if record.name != migration.name:
                    raise RevertUnavailable(
                        f"Schema version {version} is recorded as {record.name!r} but this"
                        f" chain knows it as {migration.name!r}; refusing to run a"
                        " rollback against a history this release cannot read")
                logger.info("Reverting migration %04d: %s...", migration.version,
                            migration.name)
                with conn:
                    migration.down(conn, **kwargs)
                    conn.execute(
                        f"DELETE FROM {SCHEMA_MIGRATIONS_TABLE} WHERE version = %s",
                        (version,),
                    )
                db.clear_table_columns_cache()
                reverted.append(record)
                logger.info("Reverted migration %04d: %s successfully.", migration.version,
                            migration.name)
            return reverted
        finally:
            conn.execute("SELECT pg_advisory_unlock(%s)", (MIGRATION_LOCK_ID,))
            conn.commit()
    finally:
        if owned:
            conn.close()


def recreate_database(
    conn_or_url: db.Connection | str | None = None,
    *,
    preserve_user_state: bool = True,
    **kwargs: Any,
) -> list[MigrationRecord]:
    """Drop hub tables and run all versioned migrations from scratch.

    By default, user state tables (`USER_STATE_TABLES`) are preserved across
    recreation while all prior application tables are dropped and rebuilt.
    Pass ``preserve_user_state=False`` to drop user state tables as well.
    """
    conn, owned = _resolve_connection(conn_or_url)
    try:
        # Hold the migration lock across the destructive drop and schema
        # rebuild. If another container starts applying migrations between the
        # drop and apply_migrations' own lock, it can observe a half-empty
        # database or stamp a plan against the wrong schema.
        conn.execute("SELECT pg_advisory_lock(%s)", (MIGRATION_LOCK_ID,))
        conn.commit()
        try:
            if preserve_user_state:
                tables_to_drop = [
                    table for table in APPLICATION_TABLES if table not in PRESERVED_RECREATE_TABLES
                ]
            else:
                tables_to_drop = list(APPLICATION_TABLES)
            all_to_drop = (*tables_to_drop, SCHEMA_MIGRATIONS_TABLE)
            with conn:
                for table in all_to_drop:
                    conn.execute(f"DROP TABLE IF EXISTS {table} CASCADE")

            logger.info("Recreating database: dropped %d tables.", len(all_to_drop))
            return apply_migrations(conn, **kwargs)
        finally:
            conn.execute("SELECT pg_advisory_unlock(%s)", (MIGRATION_LOCK_ID,))
            conn.commit()
    finally:
        if owned:
            conn.close()
