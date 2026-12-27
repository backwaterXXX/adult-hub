"""Tests for the squashed migration baseline and schema recreation engine."""

from __future__ import annotations

import threading
import time
import unittest
from unittest import mock

import psycopg

from common import db
from common.migrations import (
    APPLICATION_TABLES,
    MIGRATIONS,
    RevertUnavailable,
    SCHEMA_MIGRATIONS_TABLE,
    apply_migrations,
    get_applied_migrations,
    get_migration_status,
    recreate_database,
    reversible_through,
    revert_migrations,
)

from common.migrations.base import Migration
from common.migrations.m0002_catalog_sort_indexes import migration as catalog_sort_indexes
from common.migrations.m0001_baseline import SCHEMA_BASELINE_SQL, migration as baseline
from common.migrations.m0059_face_ledger_job_identity import RollbackNeedsConsent
from common.video_cast_proposals import upsert_proposal
from common.migrations.runner import (
    MIGRATION_LOCK_ID,
    RESERVED_MIGRATION_VERSIONS,
    _classify_unknown_history,
    _validate_active_migrations,
    ensure_schema_migrations_table,
)
from tests.pg_helper import PgTestCase


# The chain this release applies, in order. 14 was pruned by the squash; 0057
# (identity links), 0058 (moment ledger), 0059 (the ledger's real parent), 0060
# (the run a ledger row belongs to) and 0061 (in-playback telemetry) all ship, so
# the chain is dense from 15 to head.
FULL_CHAIN = list(range(1, 14)) + list(range(15, 62))
HEAD = FULL_CHAIN[-1]
# A chain assertion written as a literal head goes stale on the next migration and
# then fails for the wrong reason, so every expected run is spelled from the head.


def chain_from(first: int) -> list[int]:
    """The versions a database at `first - 1` is upgraded through."""
    return list(range(first, HEAD + 1))


def chain_sql(first: int) -> str:
    """`chain_from` as an ``IN (...)`` list."""
    return ", ".join(str(version) for version in chain_from(first))


# A stamp this chain cannot explain. It sits past the head, so no released chain
# here knows its name and the refusal paths have to refuse it.
NEWER_RELEASE = 99


def _record(conn: db.Connection, version: int, name: str, *, days_ago: int = 0) -> None:
    conn.execute(
        f"INSERT INTO {SCHEMA_MIGRATIONS_TABLE} (version, name, applied_at) "
        "VALUES (%s, %s, CURRENT_TIMESTAMP - make_interval(days => %s))",
        (version, name, days_ago),
    )


def _drop_everything(conn: db.Connection) -> None:
    # Drop every table the schema actually holds, not just the managed list:
    # other test modules create ad-hoc tables in this database.
    with conn:
        for table in sorted(db.table_names(conn)):
            conn.execute(f"DROP TABLE IF EXISTS {table} CASCADE")


SNAPSHOT_SQL = """
SELECT 'column', table_name || '.' || column_name,
       data_type || '|' || is_nullable || '|' || coalesce(column_default, '')
FROM information_schema.columns
WHERE table_schema = current_schema() AND table_name <> 'schema_migrations'
UNION ALL
SELECT 'index', indexname, indexdef FROM pg_indexes
WHERE schemaname = current_schema() AND tablename <> 'schema_migrations'
UNION ALL
SELECT 'constraint', conname, pg_get_constraintdef(oid) FROM pg_constraint
WHERE connamespace = current_schema()::regnamespace
  AND conrelid::regclass::text <> 'schema_migrations'
UNION ALL
SELECT 'function', proname, pg_get_functiondef(oid) FROM pg_proc
WHERE pronamespace = current_schema()::regnamespace
UNION ALL
SELECT 'trigger', tgname, pg_get_triggerdef(oid) FROM pg_trigger WHERE NOT tgisinternal
"""


def schema_snapshot(conn: db.Connection) -> set[tuple[str, str, str]]:
    return {tuple(row) for row in conn.execute(SNAPSHOT_SQL).fetchall()}


class TestActiveMigrationValidation(unittest.TestCase):
    @staticmethod
    def _migration(version: int) -> Migration:
        return Migration(version, f"migration_{version}", "test fixture", lambda conn: None)

    def test_active_migration_versions_must_be_unique(self):
        with self.assertRaisesRegex(ValueError, "must be unique"):
            _validate_active_migrations((self._migration(1), self._migration(1)))

    def test_active_migrations_must_be_ordered(self):
        with self.assertRaisesRegex(ValueError, "ordered by version"):
            _validate_active_migrations((self._migration(2), self._migration(1)))

    def test_chain_is_the_baseline_plus_appended_migrations(self):
        self.assertEqual([migration.version for migration in MIGRATIONS], FULL_CHAIN)
        self.assertEqual(MIGRATIONS[0].name, "0001_baseline")
        self.assertIs(MIGRATIONS[0], baseline)
        self.assertEqual(MIGRATIONS[1].name, "0002_catalog_sort_indexes")


class TestBitrateGeneratedColumn(PgTestCase):
    """The bitrate column is generated, so row snapshots must drop it."""

    def test_bitrate_is_generated_and_writable_snapshots_drop_it(self):
        with self.conn:
            self.conn.execute(
                "INSERT INTO videos (id, provider, title, duration, first_seen, playable, file_size_bytes) "
                "VALUES ('generated-1', 'telegram', 'Generated', 1800, '2026-10-01 12:00:00+00', 1, 2700000000)"
            )
        row = self.conn.execute("SELECT * FROM videos WHERE id = 'generated-1'").fetchone()
        columns = db.table_columns(self.conn, "videos")
        stored = dict(zip(columns, row))
        # 2 700 000 000 bytes over 1 800 seconds is 12 000 kbit/s.
        self.assertEqual(stored["bitrate_kbps"], 12000)
        self.assertEqual(
            db.generated_table_columns(self.conn, "videos"),
            {"bitrate_kbps", "quality_tier"},
        )

        writable = db.writable_row_dict(self.conn, "videos", row, columns)
        self.assertNotIn("bitrate_kbps", writable)
        names = list(writable)
        with self.conn:
            # Duplicate undo replays a whole snapshot row as one INSERT; the
            # generated column cannot be part of it.
            self.conn.execute(
                f"INSERT INTO videos ({','.join(names)}) VALUES ({','.join(['%s'] * len(names))}) "
                "ON CONFLICT (id) DO UPDATE SET title = EXCLUDED.title",
                [writable[name] for name in names],
            )
        self.assertEqual(
            self.conn.execute(
                "SELECT title, bitrate_kbps, quality_tier FROM videos WHERE id = 'generated-1'"
            ).fetchone(),
            ("Generated", 12000, "high"),
        )

        # A low bitrate file becomes high as soon as Telegram reports 2160p: the
        # tier sums the two signals with OR, so nothing that was HQ drops back.
        with self.conn:
            self.conn.execute(
                "UPDATE videos SET file_size_bytes = 300000000, height = 2160 WHERE id = 'generated-1'"
            )
        self.assertEqual(
            self.conn.execute(
                "SELECT bitrate_kbps, quality_tier FROM videos WHERE id = 'generated-1'"
            ).fetchone(),
            (1333, "high"),
        )
        with self.conn:
            self.conn.execute("UPDATE videos SET height = 720 WHERE id = 'generated-1'")
        # 720p is HD: the 700 pixel cut keeps it out of the SD tier.
        self.assertEqual(
            self.conn.execute("SELECT quality_tier FROM videos WHERE id = 'generated-1'").fetchone()[0],
            "medium",
        )
        with self.conn:
            self.conn.execute("UPDATE videos SET height = 480 WHERE id = 'generated-1'")
        self.assertEqual(
            self.conn.execute("SELECT quality_tier FROM videos WHERE id = 'generated-1'").fetchone()[0],
            "low",
        )


class TestTitleSortColumn(PgTestCase):
    """The stored sort key follows both the video title and its override."""

    def _key(self) -> str | None:
        return self.conn.execute(
            "SELECT title_sort FROM videos WHERE id = 'ts-1'"
        ).fetchone()[0]

    def test_the_sort_key_follows_the_title_and_the_override(self):
        recreate_database(self.conn)
        with self.conn:
            self.conn.execute(
                "INSERT INTO videos (id, title, duration) VALUES ('ts-1', 'Beta', 600)"
            )
        self.assertEqual(self._key(), "beta")

        with self.conn:
            self.conn.execute("UPDATE videos SET title = 'Alpha' WHERE id = 'ts-1'")
        self.assertEqual(self._key(), "alpha")

        with self.conn:
            self.conn.execute(
                "INSERT INTO video_metadata_overrides (video_id, fields, revision) "
                "VALUES ('ts-1', '{\"title\": \"Zulu\"}'::jsonb, 1)"
            )
        self.assertEqual(self._key(), "zulu")

        with self.conn:
            self.conn.execute(
                "UPDATE video_metadata_overrides SET fields = '{\"title\": \"Yankee\"}'::jsonb "
                "WHERE video_id = 'ts-1'"
            )
        self.assertEqual(self._key(), "yankee")

        with self.conn:
            self.conn.execute("DELETE FROM video_metadata_overrides WHERE video_id = 'ts-1'")
        self.assertEqual(self._key(), "alpha")


class TestMigrationsEngine(PgTestCase):
    def test_fresh_database_applies_the_chain_and_is_then_up_to_date(self):
        applied = recreate_database(self.conn)
        self.assertEqual([m.version for m in applied], FULL_CHAIN)
        self.assertEqual(applied[0].name, "0001_baseline")

        status = get_migration_status(self.conn)
        self.assertTrue(status.is_up_to_date)
        self.assertEqual(status.current_version, HEAD)
        self.assertEqual(status.pending, [])

        records = get_applied_migrations(self.conn)
        self.assertEqual([(r.version, r.name) for r in records],
                         [(1, "0001_baseline"), (2, "0002_catalog_sort_indexes"),
                      (3, "0003_performer_stats"), (4, "0004_admin_audit_open_findings"),
                      (5, "0005_video_channel_name"),
                      (6, "0006_video_bitrate_quality"),
                      (7, "0007_video_resolution_quality_tier"),
                      (8, "0008_quality_tier_hd_cut"),
                      (9, "0009_video_channel_name_index"),
                      (10, "0010_catalog_search_trigram_favorites_index"),
                      (11, "0011_video_title_sort"),
                      (12, "0012_duplicate_job_lease"),
                      (13, "0013_duplicate_job_dedupe_key"),
                      (15, "0015_visual_archive_skip"),
                      (16, "0016_visual_archive_safe"),
                      (17, "0017_telegram_channel_access_state"),
                      (18, "0018_catalog_name_search"),
                      (19, "0019_client_hidden_videos"),
                      (20, "0020_playback_handoffs"),
                      (21, "0021_system_schedule_catalog_audit"),
                      (22, "0022_video_codec"),
                      (23, "0023_synced_files_poster_paths"),
                      (24, "0024_performer_name_trgm_indexes"),
                      (25, "0025_duplicate_job_attempts"),
                      (26, "0026_availability_sweep_action"),
                      (27, "0027_performer_stats_photo_count"),
                     (28, "0028_resolver_usage_events"),
                     (29, "0029_resolver_usage_daily"),
                     (30, "0030_usage_device_id"),
                     (31, "0031_usage_start_ms"),
                     (32, "0032_flatten_duplicate_alias_chains"),
                      (33, "0033_phash_job_priority"),
                      (34, "0034_playback_quality_events"),
                      (35, "0035_performer_reference_images"),
                      (36, "0036_video_face_decisions"),
                      (37, "0037_performer_lookalike_exclusions"),
                      (38, "0038_video_cast_proposals"),
                      (39, "0039_cast_proposal_application"),
                      (40, "0040_face_match_evidence"),
                      (41, "0041_cast_proposal_skipped"),
                      (42, "0042_unified_proposals"),
                      (43, "0043_face_analysis_queue"),
                      (44, "0044_performer_merge_journal"),
                      (45, "0045_catalog_automation"),
                      (46, "0046_automation_settled_rows"),
                      (47, "0047_videos_source_text_trgm_indexes"),
                      (48, "0048_system_schedule_catalog_automation"),
                      (49, "0049_phash_schedule_face_auto_cast"),
                      (50, "0050_face_decision_auto_gate"),
                      (51, "0051_backup_recovery_history"),
                      (52, "0052_legacy_proposal_policy"),
                      (53, "0053_playback_session_diagnostics"),
                      (54, "0054_synced_files_artwork_provenance"),
                      (55, "0055_video_metadata_enrichment_guards"),
                      (56, "0056_face_cast_pilot"),
                      (57, "0057_performer_identity_links"),
                      (58, "0058_face_evidence_moments"),
                      (59, "0059_face_ledger_job_identity"),
                      (60, "0060_face_run_attribution"),
                      (61, "0061_playback_progress_events")])

        existing_tables = db.table_names(self.conn)
        for table in APPLICATION_TABLES:
            self.assertIn(table, existing_tables, f"Table {table} must exist")
        self.assertIn(SCHEMA_MIGRATIONS_TABLE, existing_tables)

    def test_baseline_script_covers_every_application_table(self):
        _drop_everything(self.conn)
        self.addCleanup(recreate_database, self.conn)
        with self.conn:
            self.conn.execute(SCHEMA_BASELINE_SQL.read_text(encoding="utf-8"))
        created = set(db.table_names(self.conn)) - {SCHEMA_MIGRATIONS_TABLE}
        self.assertEqual(created, set(APPLICATION_TABLES))

    def test_baseline_seeds_the_reconcile_schedule_disabled(self):
        recreate_database(self.conn)
        row = self.conn.execute(
            "SELECT enabled, next_run_at, revision, action FROM admin_schedules "
            "WHERE id = 'duplicate-reconcile'"
        ).fetchone()
        self.assertEqual(row[0], False)
        self.assertIsNone(row[1])
        self.assertEqual(row[2], 1)
        self.assertEqual(row[3], "duplicate_reconcile")

    def test_migration_0049_defaults_all_face_auto_cast_features_off(self):
        recreate_database(self.conn)
        row = self.conn.execute(
            "SELECT schedule_analysis_enabled, auto_apply_enabled, auto_mode "
            "FROM face_cast_settings WHERE id = 1"
        ).fetchone()
        self.assertEqual(row, (False, False, "off"))
        self.assertEqual(
            self.conn.execute("SELECT count(*) FROM face_cast_eligible_performers").fetchone()[0],
            0,
        )
        self.assertEqual(
            self.conn.execute("SELECT count(*) FROM face_cast_eligible_sources").fetchone()[0],
            0,
        )

    def _strip_0049_objects(self) -> None:
        """Turn a fresh database into one the previous release created.

        The baseline already mirrors 0049, so the chain alone cannot produce a
        0.8.1-shaped database; dropping exactly what the migration adds does.
        """
        with self.conn:
            for statement in (
                "DROP TABLE IF EXISTS face_cast_decisions_audit CASCADE",
                "DROP TABLE IF EXISTS face_cast_setting_events CASCADE",
                "DROP TABLE IF EXISTS face_cast_settings CASCADE",
                "DROP TABLE IF EXISTS face_cast_eligible_sources CASCADE",
                "DROP TABLE IF EXISTS face_cast_eligible_performers CASCADE",
                "DROP INDEX IF EXISTS video_phash_jobs_source_idx",
                "DROP INDEX IF EXISTS video_face_analysis_jobs_source_idx",
                "DROP INDEX IF EXISTS video_face_analysis_jobs_run_idx",
                "ALTER TABLE video_phash_jobs DROP COLUMN IF EXISTS source_kind,"
                " DROP COLUMN IF EXISTS run_id",
                "ALTER TABLE video_face_analysis_jobs DROP COLUMN IF EXISTS source_kind,"
                " DROP COLUMN IF EXISTS run_id, DROP COLUMN IF EXISTS trigger_mode",
            ):
                self.conn.execute(statement)

    def _strip_0048_objects(self) -> None:
        """Undo 0048 so the database looks like the 0.8.0 release created it."""
        with self.conn:
            self.conn.execute(
                "ALTER TABLE public.system_schedules DROP CONSTRAINT IF EXISTS"
                " system_schedules_id_check"
            )
            self.conn.execute(
                "ALTER TABLE public.system_schedules ADD CONSTRAINT"
                " system_schedules_id_check CHECK (id = ANY (ARRAY['library-sync',"
                "'database-backup','artwork-generation','scene-fingerprints',"
                "'phash-generation','catalog-audit']::text[]))"
            )

    def _a_080_database(self) -> None:
        """Recreate the 0.8.0 end state: chain up to 0047, no 0048/0049 objects."""
        _drop_everything(self.conn)
        self.addCleanup(recreate_database, self.conn)
        with mock.patch(
            "common.migrations.runner.MIGRATIONS",
            tuple(migration for migration in MIGRATIONS if migration.version <= 47),
        ):
            applied = apply_migrations(self.conn)
        self.assertEqual(applied[-1].version, 47)
        self._strip_0048_objects()
        self._strip_0049_objects()

    def _seed_a_080_library(self) -> None:
        """The data an upgrade must not touch: cast, settings, schedules, queues."""
        with self.conn:
            self.conn.execute(
                "INSERT INTO videos (id, provider, title, source_filename, duration, performers)"
                " VALUES ('v-080', 'telegram', 'Old Film', 'old-film.mp4', 600,"
                " '[\"Manual Choice\"]'::jsonb)"
            )
            self.conn.execute(
                "INSERT INTO video_phash_jobs (id, video_id, algorithm_version,"
                " decoder_profile, duration_us, submitted_by_user_id, state, job_kind)"
                " VALUES ('p-080', 'v-080', 'stash-v1', 'default', 600000000, 'operator',"
                " 'queued', 'phash')"
            )
            # processing and a lease arrive together: the schema ties them.
            self.conn.execute(
                "UPDATE video_phash_jobs SET state = 'processing', lease_token = 'lease-old',"
                " lease_until = now() + interval '1 hour' WHERE id = 'p-080'"
            )
            self.conn.execute(
                "INSERT INTO video_face_analysis_jobs (job_id, video_id, frames_dir, state)"
                " VALUES ('f-080', 'v-080', '/tmp/frames-080', 'queued')"
            )
            self.conn.execute(
                "INSERT INTO system_schedules (id, name, cron_expression, enabled, revision)"
                " VALUES ('phash-generation', 'pHash generation', '0 3 * * *', true, 4)"
                " ON CONFLICT (id) DO UPDATE SET enabled = true,"
                " cron_expression = '0 3 * * *', revision = 4"
            )

    def test_a_080_database_upgrades_to_0050_in_one_run_and_keeps_the_library(self):
        """0.8.1 is not a release: 0.8.0 must reach 0.8.2 in a single migrator pass."""
        self._a_080_database()
        self._seed_a_080_library()
        self.assertEqual(get_migration_status(self.conn).current_version, 47)

        step = apply_migrations(self.conn)

        self.assertEqual([migration.version for migration in step], chain_from(48),
                         "the upgrade applies 0048 through the head in one pass, in order")
        self.assertEqual(get_migration_status(self.conn).current_version, HEAD)
        self.assertEqual(apply_migrations(self.conn), [], "a second run has nothing to do")

        video = self.conn.execute(
            "SELECT performers::text FROM videos WHERE id = 'v-080'").fetchone()
        self.assertEqual(video[0], '["Manual Choice"]', "a manual cast is never rewritten")
        phash = self.conn.execute(
            "SELECT state, submitted_by_user_id, source_kind, run_id, lease_token"
            " FROM video_phash_jobs WHERE id = 'p-080'").fetchone()
        self.assertEqual(phash, ("processing", "operator", "queue", None, "lease-old"),
                         "an operator's running pHash job keeps its owner and its lease")
        face = self.conn.execute(
            "SELECT state, source_kind, run_id, trigger_mode FROM video_face_analysis_jobs"
            " WHERE job_id = 'f-080'").fetchone()
        self.assertEqual(face, ("queued", "queue", None, "queue"),
                         "the new provenance columns fall back to the queue defaults")
        schedule = self.conn.execute(
            "SELECT enabled, cron_expression, revision FROM system_schedules"
            " WHERE id = 'phash-generation'").fetchone()
        self.assertEqual(schedule, (True, "0 3 * * *", 4),
                         "a schedule a person edited keeps its interval and revision")
        settings = self.conn.execute(
            "SELECT schedule_analysis_enabled, auto_apply_enabled, auto_mode"
            " FROM face_cast_settings WHERE id = 1").fetchone()
        self.assertEqual(settings, (False, False, "off"), "the new switches arrive OFF")

    def test_an_upgraded_080_database_matches_a_fresh_install(self):
        """The chain and the baseline must describe the same schema."""
        self._a_080_database()
        self._seed_a_080_library()
        apply_migrations(self.conn)
        upgraded = schema_snapshot(self.conn)

        recreate_database(self.conn)
        fresh = schema_snapshot(self.conn)

        self.assertEqual(upgraded, fresh,
                         "a database upgraded from 0.8.0 differs from a fresh 0.8.2 install")
        self.assertEqual(apply_migrations(self.conn), [])

    def test_migration_0049_upgrades_a_0048_database_and_keeps_existing_jobs(self):
        """A 0.8.1 installation sitting at schema 48 upgrades in place.

        Rows the pHash queue and the face queue already hold must survive, and the
        new provenance columns must fall back to 'queue' instead of NULL.
        """
        _drop_everything(self.conn)
        self.addCleanup(recreate_database, self.conn)
        with mock.patch("common.migrations.runner.MIGRATIONS",
                        tuple(migration for migration in MIGRATIONS if migration.version <= 48)):
            applied = apply_migrations(self.conn)
        self.assertEqual(applied[-1].version, 48)
        self._strip_0049_objects()
        self.assertNotIn("face_cast_settings", db.table_names(self.conn))

        with self.conn:
            self.conn.execute(
                "INSERT INTO videos (id, provider, title, source_filename, duration)"
                " VALUES ('v-49', 'telegram', 'A Film', 'a-film.mp4', 600)"
                " ON CONFLICT (id) DO NOTHING")
            self.conn.execute(
                "INSERT INTO video_phash_jobs (id, video_id, algorithm_version,"
                " decoder_profile, duration_us, submitted_by_user_id, state, job_kind)"
                " VALUES ('p-49', 'v-49', 'stash-v1', 'default', 600000000, 'test',"
                " 'done', 'phash') ON CONFLICT (id) DO NOTHING")
            self.conn.execute(
                "INSERT INTO video_face_analysis_jobs (job_id, video_id, frames_dir)"
                " VALUES ('f-49', 'v-49', '/tmp/frames-49')"
                " ON CONFLICT (job_id) DO NOTHING")

        step = apply_migrations(self.conn)
        self.assertEqual([migration.version for migration in step], chain_from(49))

        phash_row = self.conn.execute(
            "SELECT source_kind, run_id FROM video_phash_jobs WHERE id = 'p-49'").fetchone()
        self.assertEqual(phash_row, ("queue", None))
        face_row = self.conn.execute(
            "SELECT source_kind, run_id, trigger_mode FROM video_face_analysis_jobs"
            " WHERE job_id = 'f-49'").fetchone()
        self.assertEqual(face_row, ("queue", None, "queue"))
        self.assertEqual(
            self.conn.execute(
                "SELECT schedule_analysis_enabled, auto_apply_enabled, auto_mode"
                " FROM face_cast_settings WHERE id = 1").fetchone(),
            (False, False, "off"),
        )
        self.assertEqual(get_migration_status(self.conn).current_version, HEAD)

    def _a_0049_database(self) -> None:
        """Recreate the 0.8.2-without-0050 state: the chain up to 0049, no verdicts."""
        _drop_everything(self.conn)
        self.addCleanup(recreate_database, self.conn)
        with mock.patch("common.migrations.runner.MIGRATIONS",
                        tuple(migration for migration in MIGRATIONS if migration.version <= 49)):
            applied = apply_migrations(self.conn)
        self.assertEqual(applied[-1].version, 49)
        self._strip_0050_objects()

    def _strip_0050_objects(self) -> None:
        with self.conn:
            self.conn.execute(
                "ALTER TABLE public.video_face_decisions"
                " DROP CONSTRAINT IF EXISTS video_face_decisions_auto_gate_ck,"
                " DROP CONSTRAINT IF EXISTS video_face_decisions_auto_gate_reason_ck")
            self.conn.execute(
                "DROP INDEX IF EXISTS video_face_decisions_auto_gate_idx")
            self.conn.execute(
                "ALTER TABLE public.video_face_decisions"
                " DROP COLUMN IF EXISTS auto_gate,"
                " DROP COLUMN IF EXISTS auto_gate_reason")

    def _seed_a_0049_decision(self) -> None:
        with self.conn:
            self.conn.execute(
                "INSERT INTO videos (id, provider, title, source_filename, duration, performers)"
                " VALUES ('v-50', 'telegram', 'Measured Film', 'measured.mp4', 600,"
                " '[\"Manual Choice\"]'::jsonb) ON CONFLICT (id) DO NOTHING")
            self.conn.execute(
                "INSERT INTO video_phash_jobs (id, video_id, algorithm_version,"
                " decoder_profile, duration_us, submitted_by_user_id, state, job_kind)"
                " VALUES ('p-50', 'v-50', 'stash-v1', 'default', 600000000, 'operator',"
                " 'done', 'phash') ON CONFLICT (id) DO NOTHING")
            self.conn.execute(
                "INSERT INTO video_face_decisions (job_id, phash_job_id, video_id,"
                " model_version, threshold, required_margin, level, reason, performer_id,"
                " score, score_margin, support, frames_in, frames_without_face,"
                " frames_multiple_faces, frames_small_face, frames_invalid, faces_usable)"
                " VALUES ('p-50', 'p-50', 'v-50', 'arcface-v1', 0.35, 0.05, 'auto',"
                " 'auto_match', 'stashdb:alice', 0.61, 0.11, 4, 12, 1, 0, 0, 0, 11)")
            # A SHADOW outcome the previous release already wrote to its audit.
            self.conn.execute(
                "INSERT INTO face_cast_decisions_audit (batch_id, job_id, video_id,"
                " performer_id, performer_name, mode, outcome, reason, cast_before,"
                " cast_after, added_names, decided_by)"
                " VALUES ('batch-50', 'p-50', 'v-50', 'stashdb:alice', 'Alice Able',"
                " 'shadow', 'shadow_would_apply', 'auto_match', '[]'::jsonb,"
                " '[\"Alice Able\"]'::jsonb, '[\"Alice Able\"]'::jsonb, 'system')")

    def test_migration_0050_upgrades_a_0049_database_and_keeps_the_decisions(self):
        """The verdict column arrives without rewriting a single decision."""
        self._a_0049_database()
        self._seed_a_0049_decision()
        before = self.conn.execute(
            "SELECT count(*) FROM video_face_decisions").fetchone()[0]
        self.assertEqual(before, 1)

        step = apply_migrations(self.conn)

        self.assertEqual([migration.version for migration in step], chain_from(50))
        self.assertEqual(get_migration_status(self.conn).current_version, HEAD)
        self.assertEqual(apply_migrations(self.conn), [], "a second run has nothing to do")

        row = self.conn.execute(
            "SELECT level, reason, performer_id, score FROM video_face_decisions"
            " WHERE job_id = 'p-50'").fetchone()
        self.assertEqual(row[0], "auto", "the measurement the matcher made survives")
        self.assertEqual(row[1], "auto_match")
        self.assertEqual(row[2], "stashdb:alice", "off/auto decisions keep their candidate")
        self.assertEqual(row[3], 0.61)
        self.assertEqual(
            self.conn.execute(
                "SELECT auto_gate, auto_gate_reason FROM video_face_decisions"
                " WHERE job_id = 'p-50'").fetchone(),
            (None, None),
            "an upgraded decision has no verdict until the next analysis run",
        )
        self.assertEqual(
            self.conn.execute("SELECT count(*) FROM face_cast_decisions_audit").fetchone()[0],
            1,
            "0050 does not touch the audit rows already written",
        )
        self.assertEqual(
            self.conn.execute(
                "SELECT performers::text FROM videos WHERE id = 'v-50'").fetchone()[0],
            '[\"Manual Choice\"]',
            "a manual cast is still never rewritten",
        )

    def test_0050_accepts_a_verdict_code_and_refuses_a_person_in_the_reason(self):
        """The verdict is countable and its reason code cannot smuggle a name."""
        self._a_0049_database()
        self._seed_a_0049_decision()
        apply_migrations(self.conn)

        with self.conn:
            self.conn.execute(
                "UPDATE video_face_decisions SET auto_gate = 'would_apply',"
                " auto_gate_reason = 'shadow_auto_match' WHERE job_id = 'p-50'")
        self.assertEqual(
            self.conn.execute(
                "SELECT auto_gate, auto_gate_reason FROM video_face_decisions"
                " WHERE job_id = 'p-50'").fetchone(),
            ("would_apply", "shadow_auto_match"),
        )

        for gate, reason in (("applied", "shadow_auto_match"),
                             ("would_apply", "Alice Able"),
                             ("would_apply", "stashdb:alice"),
                             ("would_apply", "x" * 65)):
            with self.subTest(gate=gate, reason=reason):
                with self.assertRaises(Exception):
                    with self.conn:
                        self.conn.execute(
                            "UPDATE video_face_decisions SET auto_gate = %s,"
                            " auto_gate_reason = %s WHERE job_id = 'p-50'",
                            (gate, reason))
        self.assertEqual(
            self.conn.execute(
                "SELECT auto_gate, auto_gate_reason FROM video_face_decisions"
                " WHERE job_id = 'p-50'").fetchone(),
            ("would_apply", "shadow_auto_match"),
            "the refused updates leave the recorded verdict alone",
        )

    def test_0050_reapplies_cleanly_after_a_rollback_pruned_it(self):
        """0.8.2-without-0050 prunes the stamp but keeps the columns."""
        recreate_database(self.conn)
        self.addCleanup(recreate_database, self.conn)
        self._seed_a_0049_decision()
        with self.conn:
            self.conn.execute(
                "UPDATE video_face_decisions SET auto_gate = 'blocked',"
                " auto_gate_reason = 'manual_cast_present' WHERE job_id = 'p-50'")
        before = schema_snapshot(self.conn)

        with self.conn:
            self.conn.execute(
                f"DELETE FROM {SCHEMA_MIGRATIONS_TABLE} WHERE version IN ({chain_sql(50)})")
        self.assertEqual(get_migration_status(self.conn).current_version, 49)

        step = apply_migrations(self.conn)

        self.assertEqual([migration.version for migration in step], chain_from(50))
        self.assertEqual(schema_snapshot(self.conn), before,
                         "re-applying 0050 must not change the schema")
        self.assertEqual(
            self.conn.execute(
                "SELECT auto_gate, auto_gate_reason FROM video_face_decisions"
                " WHERE job_id = 'p-50'").fetchone(),
            ("blocked", "manual_cast_present"),
            "a verdict counted before the rollback stays countable",
        )

    def test_the_0050_verdict_index_is_partial_and_used(self):
        recreate_database(self.conn)
        indexdef = self.conn.execute(
            "SELECT indexdef FROM pg_indexes WHERE tablename = 'video_face_decisions'"
            " AND indexname = 'video_face_decisions_auto_gate_idx'").fetchone()
        self.assertIsNotNone(indexdef, "the panel's verdict counters need the index")
        self.assertIn("WHERE", indexdef[0])
        self.assertIn("auto_gate IS NOT NULL", indexdef[0])

    def test_previous_release_writes_still_work_on_the_0049_schema(self):
        """0.8.1 code knows nothing about the 0049 columns or tables.

        Its inserts leave the new NOT NULL columns to their defaults and the rows it
        reads back are unchanged, so a resolver/sync rollback to 0.8.1 does not need
        the migration reverted.
        """
        recreate_database(self.conn)
        with self.conn:
            self.conn.execute(
                "INSERT INTO videos (id, provider, title, source_filename, duration)"
                " VALUES ('v-old', 'telegram', 'Old Film', 'old-film.mp4', 600)"
                " ON CONFLICT (id) DO NOTHING")
            self.conn.execute(
                "INSERT INTO video_phash_jobs (id, video_id, algorithm_version,"
                " decoder_profile, duration_us, submitted_by_user_id, state, job_kind)"
                " VALUES ('p-old', 'v-old', 'stash-v1', 'default', 600000000, 'operator',"
                " 'queued', 'phash') ON CONFLICT (id) DO NOTHING")
            self.conn.execute(
                "INSERT INTO video_face_analysis_jobs (job_id, video_id, frames_dir)"
                " VALUES ('f-old', 'v-old', '/tmp/old-frames')"
                " ON CONFLICT (job_id) DO NOTHING")

        self.assertEqual(
            self.conn.execute(
                "SELECT state, job_kind FROM video_phash_jobs WHERE id = 'p-old'").fetchone(),
            ("queued", "phash"),
        )
        self.assertEqual(
            self.conn.execute(
                "SELECT state, frames_dir FROM video_face_analysis_jobs"
                " WHERE job_id = 'f-old'").fetchone(),
            ("queued", "/tmp/old-frames"),
        )
        self.assertEqual(
            self.conn.execute(
                "SELECT count(*) FROM video_phash_jobs WHERE state = 'queued'").fetchone()[0],
            1,
        )

    def test_0048_0049_and_0050_reapply_cleanly_after_a_rollback_pruned_them(self):
        """A rollback to 0.8.0 forgets these versions; the upgrade must survive it.

        0.8.0's migrator prunes history rows it does not know, so the objects of
        0048/0049/0050 stay in place while their stamps disappear. Upgrading again
        has to re-run all three without touching the data or failing on what
        already exists.
        """
        recreate_database(self.conn)
        self.addCleanup(recreate_database, self.conn)
        with self.conn:
            self.conn.execute(
                "INSERT INTO videos (id, provider, title, source_filename, duration)"
                " VALUES ('v-roll', 'telegram', 'Rollback Film', 'rollback.mp4', 600)"
                " ON CONFLICT (id) DO NOTHING")
            self.conn.execute(
                "INSERT INTO face_cast_settings (id, schedule_analysis_enabled,"
                " auto_apply_enabled, auto_mode, updated_by)"
                " VALUES (1, true, false, 'shadow', 'operator')"
                " ON CONFLICT (id) DO UPDATE SET schedule_analysis_enabled = true,"
                " auto_mode = 'shadow', updated_by = 'operator'")
        before = schema_snapshot(self.conn)

        with self.conn:
            self.conn.execute(
                f"DELETE FROM {SCHEMA_MIGRATIONS_TABLE} WHERE version IN ({chain_sql(48)})")
        self.assertEqual(get_migration_status(self.conn).current_version, 47)

        step = apply_migrations(self.conn)

        self.assertEqual([migration.version for migration in step], chain_from(48))
        self.assertEqual(schema_snapshot(self.conn), before,
                         "re-applying 0048/0049/0050 must not change the schema")
        self.assertEqual(
            self.conn.execute(
                "SELECT schedule_analysis_enabled, auto_mode, updated_by"
                " FROM face_cast_settings WHERE id = 1").fetchone(),
            (True, "shadow", "operator"),
            "a measured setting survives the second run",
        )
        self.assertEqual(
            self.conn.execute(
                "SELECT count(*) FROM videos WHERE id = 'v-roll'").fetchone()[0], 1)

    def _strip_0052_objects(self) -> None:
        """Turn a fresh database into the 0.8.4 (schema 51) shape."""
        with self.conn:
            for statement in (
                "DROP INDEX IF EXISTS idx_metadata_review_deferred",
                "DROP INDEX IF EXISTS idx_metadata_review_policy_check",
                "DROP INDEX IF EXISTS idx_telegram_performer_proposals_deferred",
                "DROP INDEX IF EXISTS idx_telegram_performer_proposals_policy_check",
                "ALTER TABLE public.metadata_review_proposals"
                " DROP CONSTRAINT IF EXISTS metadata_review_proposals_policy_history_check",
                "ALTER TABLE public.metadata_review_proposals"
                " DROP COLUMN IF EXISTS deferred_at, DROP COLUMN IF EXISTS deferred_by,"
                " DROP COLUMN IF EXISTS policy_token, DROP COLUMN IF EXISTS policy_reason,"
                " DROP COLUMN IF EXISTS policy_batch_id,"
                " DROP COLUMN IF EXISTS policy_checked_at,"
                " DROP COLUMN IF EXISTS policy_history",
                "ALTER TABLE public.telegram_performer_proposals"
                " DROP CONSTRAINT IF EXISTS telegram_performer_proposals_policy_history_check",
                "ALTER TABLE public.telegram_performer_proposals"
                " DROP COLUMN IF EXISTS deferred_at, DROP COLUMN IF EXISTS deferred_by,"
                " DROP COLUMN IF EXISTS policy_token, DROP COLUMN IF EXISTS policy_reason,"
                " DROP COLUMN IF EXISTS policy_batch_id,"
                " DROP COLUMN IF EXISTS policy_checked_at,"
                " DROP COLUMN IF EXISTS policy_history",
                "ALTER TABLE public.metadata_review_proposals"
                " DROP CONSTRAINT IF EXISTS metadata_review_proposals_status_check",
                "ALTER TABLE public.metadata_review_proposals"
                " ADD CONSTRAINT metadata_review_proposals_status_check CHECK"
                " (status = ANY (ARRAY['pending'::text, 'accepted'::text,"
                " 'rejected'::text]))",
                "ALTER TABLE public.telegram_performer_proposals"
                " DROP CONSTRAINT IF EXISTS telegram_performer_proposals_status_check",
                "ALTER TABLE public.telegram_performer_proposals"
                " ADD CONSTRAINT telegram_performer_proposals_status_check CHECK"
                " (status = ANY (ARRAY['pending'::text, 'approved'::text,"
                " 'rejected'::text]))",
            ):
                self.conn.execute(statement)

    def _strip_0053_objects(self) -> None:
        """Remove 0053 additive diagnostic columns/indexes from a fresh database."""
        with self.conn:
            for statement in (
                "DROP INDEX IF EXISTS resolver_playback_quality_events_video_ts_idx",
                "DROP INDEX IF EXISTS resolver_usage_events_session_idx",
                "ALTER TABLE public.resolver_playback_quality_events"
                " DROP COLUMN IF EXISTS video_id, DROP COLUMN IF EXISTS client_platform,"
                " DROP COLUMN IF EXISTS playback_duration_ms, DROP COLUMN IF EXISTS post_cancel_bytes,"
                " DROP COLUMN IF EXISTS error_category, DROP COLUMN IF EXISTS buffer_profile,"
                " DROP COLUMN IF EXISTS bitrate_bps",
                "ALTER TABLE public.resolver_usage_events"
                " DROP COLUMN IF EXISTS playback_session_id",
            ):
                self.conn.execute(statement)

    def _strip_0054_objects(self) -> None:
        """Remove the 0054 artwork provenance columns from a fresh database."""
        with self.conn:
            self.conn.execute(
                "ALTER TABLE public.synced_files"
                " DROP COLUMN IF EXISTS artwork_source,"
                " DROP COLUMN IF EXISTS artwork_sha256,"
                " DROP COLUMN IF EXISTS artwork_width,"
                " DROP COLUMN IF EXISTS artwork_height")

    def _strip_0055_objects(self) -> None:
        """Remove the 0055 enrichment guard table from a fresh database."""
        with self.conn:
            self.conn.execute("DROP TABLE IF EXISTS public.video_metadata_enrichment_guards CASCADE")

    def _strip_0056_objects(self) -> None:
        """Undo every 0056 object so the upgrade path runs the migration for real.

        The squashed baseline carries the pilot schema, so fixtures built from it
        would otherwise "upgrade" over objects that already exist (a CHECK drift
        between baseline and m0056 would stay invisible - raport-face-pilot-review
        -2412 B2). Restoring the job FK re-creates the v0.8.16 shape exactly.
        """
        with self.conn:
            for statement in (
                "DROP TABLE IF EXISTS face_cast_rejection_counters",
                "ALTER TABLE public.face_cast_settings"
                " DROP COLUMN IF EXISTS pilot_enabled,"
                " DROP COLUMN IF EXISTS pilot_max_applies,"
                " DROP COLUMN IF EXISTS pilot_applied_count",
                "ALTER TABLE public.face_cast_decisions_audit ADD CONSTRAINT"
                " face_cast_decisions_audit_job_id_fkey FOREIGN KEY (job_id)"
                " REFERENCES public.video_phash_jobs (id) ON DELETE CASCADE",
            ):
                self.conn.execute(statement)
        self.assertNotIn("pilot_enabled", db.table_columns(self.conn, "face_cast_settings"))
        self.assertNotIn("face_cast_rejection_counters", db.table_names(self.conn))

    def _strip_0057_objects(self) -> None:
        """Undo every 0057 object so the upgrade path runs the migration for real.

        The table owns the identity sequence its bigint column is bound to, and
        the three indexes are named objects the baseline declares as well; a
        CHECK drift between baseline and m0057 must not stay invisible here.
        """
        with self.conn:
            for statement in (
                "DROP INDEX IF EXISTS public.performer_identity_links_live_pair",
                "DROP INDEX IF EXISTS public.performer_identity_links_left",
                "DROP INDEX IF EXISTS public.performer_identity_links_right",
                "DROP TABLE IF EXISTS public.performer_identity_links CASCADE",
            ):
                self.conn.execute(statement)
        self.assertNotIn("performer_identity_links", db.table_names(self.conn))

    def _a_0051_database(self) -> None:
        _drop_everything(self.conn)
        self.addCleanup(recreate_database, self.conn)
        with mock.patch("common.migrations.runner.MIGRATIONS",
                        tuple(m for m in MIGRATIONS if m.version <= 51)):
            applied = apply_migrations(self.conn)
        self.assertEqual(applied[-1].version, 51)
        self._strip_0052_objects()
        self._strip_0053_objects()
        self._strip_0054_objects()
        self._strip_0055_objects()
        self._strip_0056_objects()
        self._strip_0057_objects()
        self.assertEqual(get_migration_status(self.conn).current_version, 51)

    def _a_0052_database(self) -> None:
        _drop_everything(self.conn)
        self.addCleanup(recreate_database, self.conn)
        with mock.patch("common.migrations.runner.MIGRATIONS",
                        tuple(m for m in MIGRATIONS if m.version <= 52)):
            applied = apply_migrations(self.conn)
        self.assertEqual(applied[-1].version, 52)
        self._strip_0053_objects()
        self._strip_0054_objects()
        self._strip_0055_objects()
        self._strip_0056_objects()
        self._strip_0057_objects()
        self.assertEqual(get_migration_status(self.conn).current_version, 52)

    def test_migration_0052_upgrades_0051_and_preserves_existing_proposals(self):
        self._a_0051_database()
        with self.conn:
            self.conn.execute(
                "INSERT INTO videos (id, provider, title, duration) VALUES"
                " ('v-52', 'telegram', 'Legacy', 600)")
            self.conn.execute(
                "INSERT INTO metadata_review_proposals"
                " (video_id, candidate_fingerprint, changes, source, external_id,"
                "  expected_revision, status)"
                " VALUES ('v-52', 'fp-52', '{\"plot\": \"Old\"}'::jsonb, 'other:source',"
                "         'ext-52', 0, 'pending')")
            self.conn.execute(
                "INSERT INTO telegram_performer_proposals"
                " (video_id, candidate, normalized, matched_text, source_field, reason)"
                " VALUES ('v-52', 'Legacy Name', 'legacyname', 'Legacy Name',"
                "         'caption', 'possible_typo')")
        self.assertNotIn("policy_token", db.table_columns(self.conn, "metadata_review_proposals"))

        applied = apply_migrations(self.conn)

        self.assertEqual([m.version for m in applied], chain_from(52))
        self.assertEqual(apply_migrations(self.conn), [], "a second run has nothing to do")
        self.assertEqual(get_migration_status(self.conn).current_version, HEAD)
        for table in ("metadata_review_proposals", "telegram_performer_proposals"):
            columns = set(db.table_columns(self.conn, table))
            for column in ("deferred_at", "deferred_by", "policy_token", "policy_reason",
                           "policy_batch_id", "policy_checked_at", "policy_history"):
                self.assertIn(column, columns)
            self.assertEqual(
                self.conn.execute(
                    f"SELECT status, policy_token, policy_reason, policy_history"
                    f" FROM {table}").fetchone(),
                ("pending", "", "", "[]"),
                f"{table} rows keep pending status and empty policy defaults",
            )
            with self.conn:
                self.conn.execute(
                    f"UPDATE {table} SET status = 'deferred',"
                    " deferred_at = CURRENT_TIMESTAMP, deferred_by = 'policy'")
        self.assertEqual(self.conn.execute(
            "SELECT count(*) FROM metadata_review_proposals WHERE status='deferred'"
        ).fetchone()[0], 1)
        self.assertEqual(self.conn.execute(
            "SELECT count(*) FROM telegram_performer_proposals WHERE status='deferred'"
        ).fetchone()[0], 1)

    def test_a_fresh_0052_install_matches_the_51_to_52_upgrade(self):
        self._a_0051_database()
        apply_migrations(self.conn)
        upgraded = schema_snapshot(self.conn)
        recreate_database(self.conn)
        fresh = schema_snapshot(self.conn)
        self.assertEqual(upgraded, fresh,
                         "the baseline and the 0051→head chain must describe the same schema")

    def test_a_fresh_0052_install_matches_the_52_to_head_upgrade(self):
        self._a_0052_database()
        applied = apply_migrations(self.conn)
        self.assertEqual([m.version for m in applied], chain_from(53))
        upgraded = schema_snapshot(self.conn)
        recreate_database(self.conn)
        fresh = schema_snapshot(self.conn)
        self.assertEqual(upgraded, fresh,
                         "the baseline and the 0052→head chain must describe the same schema")

    def _a_0053_database(self) -> None:
        """The 0.8.5 state: the chain to 0053 without the 0054 provenance columns."""
        _drop_everything(self.conn)
        self.addCleanup(recreate_database, self.conn)
        with mock.patch("common.migrations.runner.MIGRATIONS",
                        tuple(m for m in MIGRATIONS if m.version <= 53)):
            applied = apply_migrations(self.conn)
        self.assertEqual(applied[-1].version, 53)
        self._strip_0054_objects()
        self._strip_0055_objects()
        self._strip_0056_objects()
        self._strip_0057_objects()
        self.assertEqual(get_migration_status(self.conn).current_version, 53)

    def test_migration_0054_upgrades_a_0053_database_and_keeps_existing_rows(self):
        """Artwork provenance arrives as unknown defaults; no source is guessed."""
        self._a_0053_database()
        with self.conn:
            self.conn.execute(
                "INSERT INTO videos (id, provider, title, duration)"
                " VALUES ('v-54', 'telegram', 'Provenance', 600)")
            self.conn.execute(
                "INSERT INTO synced_files (file_path, video_id, category, created_at)"
                " VALUES ('adult/telegram/v-54.jpg', 'v-54', 'video',"
                " '2026-11-01 12:00:00+00')")
        self.assertNotIn("artwork_source", db.table_columns(self.conn, "synced_files"))

        applied = apply_migrations(self.conn)

        self.assertEqual([m.version for m in applied], chain_from(54))
        self.assertEqual(get_migration_status(self.conn).current_version, HEAD)
        self.assertEqual(apply_migrations(self.conn), [], "a second run has nothing to do")
        self.assertEqual(
            self.conn.execute(
                "SELECT artwork_source, artwork_sha256, artwork_width, artwork_height"
                " FROM synced_files WHERE file_path = 'adult/telegram/v-54.jpg'").fetchone(),
            ("unknown", None, None, None),
            "an existing row keeps its file and gains only the unknown defaults",
        )

    def test_a_fresh_0053_install_matches_the_53_to_head_upgrade(self):
        self._a_0053_database()
        applied = apply_migrations(self.conn)
        self.assertEqual([m.version for m in applied], chain_from(54))
        upgraded = schema_snapshot(self.conn)
        recreate_database(self.conn)
        fresh = schema_snapshot(self.conn)
        self.assertEqual(upgraded, fresh,
                         "the baseline and the 0053→head chain must describe the same schema")

    def test_pre_0056_upgrade_recreates_the_pilot_objects_identically(self):
        """B2: the v0.8.16 (schema 54) → now path must end in exactly the fresh schema.

        The fixture strips every 0056 object and restores the audit→job FK, so
        m0056 really runs; the parity test above then compares full snapshots, and
        this one pins the semantics the pilot code relies on.
        """
        self._a_0053_database()
        with self.conn:
            self.conn.execute(
                "INSERT INTO videos (id, provider, title, duration)"
                " VALUES ('v-56u', 'telegram', 'Upgrade', 600)")
            self.conn.execute(
                "INSERT INTO video_phash_jobs (id, video_id, algorithm_version, decoder_profile,"
                " duration_us, submitted_by_user_id, state, job_kind, source_kind)"
                " VALUES ('job-56u', 'v-56u', 'stash-v2', 'ffmpeg-v2', 1, 'phash-generation',"
                "         'done', 'phash', 'phash-generation')")
            self.conn.execute(
                "INSERT INTO face_cast_decisions_audit (batch_id, job_id, video_id, mode,"
                " outcome, reason, performer_id, performer_name, decided_by,"
                " cast_before, cast_after, added_names)"
                " VALUES ('b-56u', 'job-56u', 'v-56u', 'auto', 'applied', 'auto_applied',"
                "         'stashdb:up', 'Up', 'test@ci',"
                "         '[]'::jsonb, '[\"Up\"]'::jsonb, '[\"Up\"]'::jsonb)")
        self.assertIsNotNone(self.conn.execute("SELECT 1 FROM face_cast_decisions_audit").fetchone())

        apply_migrations(self.conn)

        fk = self.conn.execute(
            "SELECT count(*) FROM pg_constraint WHERE conrelid = 'face_cast_decisions_audit'::regclass"
            " AND confrelid = 'video_phash_jobs'::regclass").fetchone()[0]
        self.assertEqual(fk, 0, "0056 must drop the job FK by name and by reference")
        with self.conn:
            self.conn.execute("DELETE FROM video_phash_jobs WHERE id = 'job-56u'")
        self.assertEqual(self.conn.execute(
            "SELECT count(*) FROM face_cast_decisions_audit WHERE job_id = 'job-56u'").fetchone()[0],
            1, "the upgraded database keeps the undo trail past job deletion")

        def check(name):
            row = self.conn.execute(
                "SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conname = %s",
                (name,)).fetchone()
            self.assertIsNotNone(row, name)
            return row[0]

        reason_def = check("face_cast_rejection_counters_reason_check")
        self.assertIn("$", reason_def, "the anchored regex is the whole point of the check")
        cap_def = check("face_cast_settings_pilot_enabled_requires_cap_check")
        self.assertIn("pilot_max_applies", cap_def)
        for bad in ("abc!", "x" * 65):
            with self.assertRaises(db.IntegrityError):
                self.conn.execute(
                    "INSERT INTO face_cast_rejection_counters (reason) VALUES (%s)", (bad,))
            self.conn.rollback()
        with self.assertRaises(db.IntegrityError):
            self.conn.execute("UPDATE face_cast_settings SET pilot_enabled = true")
        self.conn.rollback()
        with self.conn:
            self.conn.execute("UPDATE face_cast_settings SET pilot_enabled = true,"
                              " pilot_max_applies = 5")
            self.conn.execute("INSERT INTO face_cast_rejection_counters (reason, count)"
                              " VALUES ('manual_override_present', 1)")
        self.assertEqual(self.conn.execute(
            "SELECT count FROM face_cast_rejection_counters").fetchone()[0], 1)

    def test_the_chain_is_dense_after_both_new_steps_landed(self):
        """0055 through the head ship together: no undeclared hole.

        raport-face-moments-2512: a hole in the chain is allowed exactly when it is
        declared in ``RESERVED_MIGRATION_VERSIONS``. The merged release filled the
        only declared hole by shipping the identity step, so the declared set is
        empty and the chain is contiguous (apart from the long-standing squash gap
        at 14).
        """
        versions = [migration.version for migration in MIGRATIONS]
        self.assertEqual(versions, FULL_CHAIN)
        self.assertEqual(versions[-len(chain_from(55)):], chain_from(55),
                         "the tail of the chain is 0055 through the head, whatever the head is")
        self.assertNotIn(14, versions, "the squash took number 14 away for good")
        self.assertEqual(set(range(15, HEAD + 1)) - set(versions), set(RESERVED_MIGRATION_VERSIONS),
                         "the only unapplied number in the range is a declared reservation")
        self.assertIn("video_metadata_enrichment_guards", APPLICATION_TABLES)
        self.assertIn("face_cast_rejection_counters", APPLICATION_TABLES)
        self.assertIn("performer_identity_links", APPLICATION_TABLES)

        recreate_database(self.conn)
        self.addCleanup(recreate_database, self.conn)
        renamed, leftovers, newer = _classify_unknown_history(
            get_applied_migrations(self.conn))
        self.assertEqual((renamed, leftovers, newer), ([], [], []))
        status = get_migration_status(self.conn)
        self.assertEqual(status.unknown_versions, ())
        self.assertFalse(status.schema_is_newer)
        self.assertTrue(status.is_up_to_date)

    def test_a_renamed_identity_step_is_rerun_under_its_real_name(self):
        """A 57 row stamped under a foreign name is re-run, and its objects survive.

        The merged release ships 0057 itself, so the face-moments placeholder
        (refuse a reserved row) is superseded: the chain now knows the number, an
        unexplained name at that number classifies as renamed, and the runner
        re-stamps the step under its real name. Only the bookkeeping row is
        replaced; every step is idempotent, so the objects stay in place.
        """
        recreate_database(self.conn)
        self.addCleanup(recreate_database, self.conn)
        with self.conn:
            self.conn.execute(
                f"DELETE FROM {SCHEMA_MIGRATIONS_TABLE} WHERE version = 57")
            _record(self.conn, 57, "0057_from_the_identity_branch")

        renamed, leftovers, newer = _classify_unknown_history(get_applied_migrations(self.conn))
        self.assertEqual((renamed, leftovers, newer), ([57], [], []))
        status = get_migration_status(self.conn)
        self.assertFalse(status.schema_is_newer)
        self.assertEqual(status.unknown_versions, (57,))

        applied = apply_migrations(self.conn)
        self.assertEqual([m.version for m in applied], [57])
        self.assertEqual(
            sorted(record.name for record in get_applied_migrations(self.conn)
                   if record.version == 57),
            ["0057_performer_identity_links"],
            "the rerun re-stamps the renamed row under the chain's own name")
        self.assertIn("performer_identity_links", db.table_names(self.conn),
                      "the re-run replaced the bookkeeping row, not the table")

    def _strip_0058_objects(self) -> None:
        """Put ``video_face_evidence`` back into the shape v0.8.17 shipped with.

        The squashed baseline already carries the re-keyed table, so a fixture that
        did not undo 0058 would "upgrade" over objects that exist and hide any drift
        between the migration and the baseline.
        """
        with self.conn:
            for statement in (
                "DROP INDEX IF EXISTS public.idx_video_face_evidence_moments",
                "DROP INDEX IF EXISTS public.idx_video_face_evidence_video_run",
                "ALTER TABLE public.video_face_evidence"
                " DROP CONSTRAINT IF EXISTS video_face_evidence_shape_ck,"
                " DROP CONSTRAINT IF EXISTS video_face_evidence_ordinal_ck,"
                " DROP CONSTRAINT IF EXISTS video_face_evidence_run_ck,"
                " DROP CONSTRAINT IF EXISTS video_face_evidence_pkey,"
                " DROP COLUMN IF EXISTS run_number,"
                " DROP COLUMN IF EXISTS moment_ordinal,"
                " ALTER COLUMN timestamp_seconds SET NOT NULL,"
                " ALTER COLUMN image_bytes SET NOT NULL,"
                " ALTER COLUMN image_sha256 SET NOT NULL,"
                " ALTER COLUMN box_min_side DROP DEFAULT,"
                " DROP CONSTRAINT IF EXISTS video_face_evidence_timestamp_ck,"
                " DROP CONSTRAINT IF EXISTS video_face_evidence_sha_ck,"
                " ADD CONSTRAINT video_face_evidence_timestamp_ck CHECK (timestamp_seconds >= 0),"
                " ADD CONSTRAINT video_face_evidence_sha_ck"
                " CHECK (image_sha256 ~ '^[0-9a-f]{64}$'),"
                " ADD CONSTRAINT video_face_evidence_pkey PRIMARY KEY (job_id)",
            ):
                self.conn.execute(statement)
        columns = set(db.table_columns(self.conn, "video_face_evidence"))
        self.assertNotIn("run_number", columns)
        self.assertNotIn("moment_ordinal", columns)

    def test_migration_0058_rekeys_the_evidence_of_a_v0817_database_and_keeps_it(self):
        """One stored crop per job becomes row one of that job's ledger - nothing is lost.

        raport-face-moments-2512: the pre-0058 rows are exactly "one moment of one
        run", so the re-key must hand them ``run_number = 1, moment_ordinal = 1`` and
        leave their timestamp, bytes and digest alone. The fixture runs on the current
        schema, so it also names the parent 0059 demands of every ledger row.
        """
        recreate_database(self.conn)
        self.addCleanup(recreate_database, self.conn)
        self._strip_0058_objects()
        with self.conn:
            self.conn.execute("INSERT INTO videos (id, provider, title, duration)"
                              " VALUES ('v-58', 'telegram', 'Legacy crop', 600)")
            self.conn.execute("INSERT INTO video_phash_jobs (id, video_id, algorithm_version,"
                              " decoder_profile, duration_us, submitted_by_user_id, state)"
                              " VALUES ('j-58', 'v-58', 'stash-v2', 'ffmpeg-v2', 1,"
                              " 'phash-generation', 'done')")
            self.conn.execute(
                "INSERT INTO video_face_evidence (job_id, phash_job_id, video_id,"
                " timestamp_seconds, box_min_side, detector_score, image_bytes,"
                " image_sha256, model_version)"
                " VALUES ('j-58', 'j-58', 'v-58', 12.5, 88, 0.75, 'old-bytes', %s,"
                " 'buffalo_l')",
                ("a" * 64,),
            )
        with self.conn:
            self.conn.execute(
                f"DELETE FROM {SCHEMA_MIGRATIONS_TABLE} WHERE version = 58")
        status = get_migration_status(self.conn)
        # Only 0058's own stamp is gone, so the schema is still at head: the re-key has to
        # be offered as the single pending step it is, beside the ledger identity of 0059.
        self.assertEqual(status.current_version, HEAD)
        self.assertEqual([m.version for m in status.pending], [58])

        applied = apply_migrations(self.conn)

        self.assertEqual([m.version for m in applied], [58])
        self.assertEqual(
            self.conn.execute(
                "SELECT run_number, moment_ordinal, timestamp_seconds, box_min_side,"
                " detector_score, image_bytes, image_sha256, model_version"
                " FROM video_face_evidence WHERE job_id = 'j-58'").fetchone(),
            (1, 1, 12.5, 88, 0.75, b"old-bytes", "a" * 64, "buffalo_l"),
            "the legacy crop survives the re-key byte for byte",
        )
        upgraded = schema_snapshot(self.conn)
        recreate_database(self.conn)
        self.assertEqual(upgraded, schema_snapshot(self.conn),
                         "the baseline and the 0056→head upgrade must describe the same schema")

    def test_0058_reapplies_after_a_rollback_pruned_the_stamp(self):
        """A rerun of the re-key must neither change the schema nor the ledger rows."""
        recreate_database(self.conn)
        self.addCleanup(recreate_database, self.conn)
        with self.conn:
            self.conn.execute("INSERT INTO videos (id, provider, title, duration)"
                              " VALUES ('v-58r', 'telegram', 'Rerun', 600)")
            self.conn.execute("INSERT INTO video_phash_jobs (id, video_id, algorithm_version,"
                              " decoder_profile, duration_us, submitted_by_user_id, state)"
                              " VALUES ('j-58r', 'v-58r', 'stash-v2', 'ffmpeg-v2', 1,"
                              " 'phash-generation', 'done')")
            self.conn.execute(
                "INSERT INTO video_face_evidence (job_id, phash_job_id, run_number,"
                " moment_ordinal, video_id, timestamp_seconds, box_min_side, image_bytes,"
                " image_sha256)"
                " VALUES ('j-58r', 'j-58r', 1, 0, 'v-58r', NULL, 0, NULL, NULL),"
                "        ('j-58r', 'j-58r', 1, 1, 'v-58r', 4.0, 90, 'a', %s),"
                "        ('j-58r', 'j-58r', 1, 2, 'v-58r', 26.0, 90, NULL, %s)",
                ("b" * 64, "c" * 64))
        before = schema_snapshot(self.conn)
        with self.conn:
            self.conn.execute(
                f"DELETE FROM {SCHEMA_MIGRATIONS_TABLE} WHERE version = 58")
        self.assertEqual(get_migration_status(self.conn).current_version, HEAD)

        applied = apply_migrations(self.conn)

        self.assertEqual([m.version for m in applied], [58])
        self.assertEqual(schema_snapshot(self.conn), before,
                         "re-applying 0058 must not change the schema")
        self.assertEqual(
            self.conn.execute(
                "SELECT count(*), coalesce(sum(moment_ordinal), 0) FROM video_face_evidence"
                " WHERE job_id = 'j-58r'").fetchone(),
            (3, 3), "re-applying 0058 must not empty the ledger")

    _LEDGER_TABLES = ("video_face_evidence", "video_face_decisions")

    def _strip_0059_objects(self) -> None:
        """Put both ledgers back into the v0.8.20 shape: one phash key, no parent columns.

        The squashed baseline already carries migration 0059, so a fixture that only
        deleted the stamp would "upgrade" over the new objects and prove nothing about
        the path the night scan's database takes.
        """
        with self.conn:
            for table in self._LEDGER_TABLES:
                self.conn.execute(
                    f"DROP INDEX IF EXISTS public.idx_{table}_phash_job;"
                    f" DROP INDEX IF EXISTS public.idx_{table}_analysis_job;"
                    f" ALTER TABLE public.{table}"
                    f"  DROP CONSTRAINT IF EXISTS {table}_parent_ck,"
                    f"  DROP CONSTRAINT IF EXISTS {table}_parent_job_ck,"
                    f"  DROP CONSTRAINT IF EXISTS {table}_phash_job_fkey,"
                    f"  DROP CONSTRAINT IF EXISTS {table}_analysis_job_fkey,"
                    "  DROP COLUMN IF EXISTS phash_job_id,"
                    "  DROP COLUMN IF EXISTS analysis_job_id,"
                    f"  ADD CONSTRAINT {table}_job_fkey FOREIGN KEY (job_id)"
                    "   REFERENCES public.video_phash_jobs(id) ON DELETE CASCADE")
        for table in self._LEDGER_TABLES:
            columns = set(db.table_columns(self.conn, table))
            self.assertNotIn("phash_job_id", columns)
            self.assertNotIn("analysis_job_id", columns)

    def _v0820_ledger(self) -> None:
        """One decision and one moment of a phash job, exactly as 0.8.20 wrote them."""
        with self.conn:
            self.conn.execute("INSERT INTO videos (id, provider, title, duration)"
                              " VALUES ('v-59', 'telegram', 'Night scan', 600)")
            self.conn.execute("INSERT INTO video_phash_jobs (id, video_id, algorithm_version,"
                              " decoder_profile, duration_us, submitted_by_user_id, job_kind,"
                              " state) VALUES ('j-59', 'v-59', 'stash-v2', 'ffmpeg-v2', 1,"
                              " 'phash-generation', 'phash', 'done')")
            self.conn.execute(
                "INSERT INTO video_face_decisions (job_id, video_id, model_version, threshold,"
                " required_margin, level, reason, support, frames_in, frames_without_face,"
                " frames_multiple_faces, frames_small_face, frames_invalid, faces_usable)"
                " VALUES ('j-59', 'v-59', 'buffalo_l', 0.6, 0.2, 'candidate',"
                " 'margin_too_small', 2, 25, 4, 0, 2, 0, 19)")
            self.conn.execute(
                "INSERT INTO video_face_evidence (job_id, run_number, moment_ordinal, video_id,"
                " timestamp_seconds, box_min_side, image_sha256)"
                " VALUES ('j-59', 1, 1, 'v-59', 18.0, 96, %s)", ("d" * 64,))

    def test_migration_0059_names_the_parent_of_a_v0820_ledger_and_keeps_it(self):
        """Every 0.8.20 row already referenced a pHash job, so it becomes the phash parent.

        The night scan's database is the one that upgrades here: its ledgers hold only
        ``p-``/``t-``/scheduled ids, all of which the old key guaranteed were live. The
        upgrade must therefore re-stamp them as phash children byte for byte - and keep
        the cascade, because that is the pHash retention the tests of 0052 rely on.
        """
        recreate_database(self.conn)
        self.addCleanup(recreate_database, self.conn)
        self._strip_0059_objects()
        self._v0820_ledger()
        with self.conn:
            self.conn.execute(f"DELETE FROM {SCHEMA_MIGRATIONS_TABLE} WHERE version = 59")
        self.assertEqual(get_migration_status(self.conn).current_version, HEAD)
        self.assertEqual([m.version for m in get_migration_status(self.conn).pending], [59])

        applied = apply_migrations(self.conn)

        self.assertEqual([m.version for m in applied], [59])
        for table in self._LEDGER_TABLES:
            self.assertEqual(
                self.conn.execute(
                    f"SELECT phash_job_id, analysis_job_id FROM {table}"
                    " WHERE job_id = 'j-59'").fetchone(),
                ("j-59", None), f"{table} must name the fingerprint job it already named")
        with self.conn:
            self.conn.execute("DELETE FROM video_phash_jobs WHERE id = 'j-59'")
        self.assertEqual(
            [self.conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
             for table in self._LEDGER_TABLES],
            [0, 0], "deleting the fingerprint task still takes its ledgers with it")

        upgraded = schema_snapshot(self.conn)
        recreate_database(self.conn)
        self.assertEqual(upgraded, schema_snapshot(self.conn),
                         "the baseline and the 0058→head upgrade must describe the same schema")

    def test_0059_holds_a_face_only_ledger_the_old_key_refused(self):
        """The row the night scan could not write is writable, and a false parent is not.

        Migration 0059 exists for ``fo-…`` job ids, which live only in
        ``video_face_analysis_jobs``. The checks beside the two keys have to keep their
        meaning: exactly one parent, and the parent the ``job_id`` names.
        """
        with self.conn:
            self.conn.execute("INSERT INTO videos (id, provider, title, duration)"
                              " VALUES ('v-59f', 'telegram', 'Face only', 600)")
            self.conn.execute("INSERT INTO video_face_analysis_jobs (job_id, video_id,"
                              " frames_dir, state, source_kind) VALUES ('fo-59', 'v-59f',"
                              " '/data/ml-frames-59', 'done', 'face-only')")
            self.conn.execute(
                "INSERT INTO video_face_decisions (job_id, phash_job_id, analysis_job_id,"
                " video_id, model_version, threshold, required_margin, level, reason, support,"
                " frames_in, frames_without_face, frames_multiple_faces, frames_small_face,"
                " frames_invalid, faces_usable)"
                " VALUES ('fo-59', NULL, 'fo-59', 'v-59f', 'buffalo_l', 0.6, 0.2, 'candidate',"
                " 'margin_too_small', 2, 25, 4, 0, 2, 0, 19)")
            self.conn.execute(
                "INSERT INTO video_face_evidence (job_id, phash_job_id, analysis_job_id,"
                " run_number, moment_ordinal, video_id, timestamp_seconds, box_min_side)"
                " VALUES ('fo-59', NULL, 'fo-59', 1, 1, 'v-59f', 7.5, 90)")
        decision_columns = (
            "job_id, phash_job_id, analysis_job_id, video_id, model_version, threshold,"
            " required_margin, level, reason, support, frames_in, frames_without_face,"
            " frames_multiple_faces, frames_small_face, frames_invalid, faces_usable")

        for parents, label in (
            ("NULL, 'fo-nope'", "a queue row nobody holds"),
            ("'j-59', 'fo-59'", "two parents for one row"),
            ("NULL, 'fo-somebody-else'", "a parent that is not the job_id"),
        ):
            with self.assertRaises((psycopg.errors.ForeignKeyViolation,
                                    psycopg.errors.CheckViolation)):
                with self.conn:
                    self.conn.execute(
                        f"INSERT INTO video_face_decisions ({decision_columns})"
                        f" VALUES ('fo-59x', {parents}, 'v-59f', 'buffalo_l', 0.6, 0.2,"
                        " 'candidate', 'margin_too_small', 2, 25, 4, 0, 2, 0, 19)",
                    )
            self.assertEqual(
                self.conn.execute("SELECT count(*) FROM video_face_decisions"
                                  " WHERE job_id = 'fo-59x'").fetchone()[0],
                0, f"0059 must refuse {label}")

        with self.conn:
            self.conn.execute("DELETE FROM video_face_analysis_jobs WHERE job_id = 'fo-59'")
        self.assertEqual(
            self.conn.execute("SELECT count(*) FROM video_face_decisions"
                              " WHERE job_id = 'fo-59'").fetchone()[0],
            0, "the queue row owns its ledger the way a pHash job owns its own")
        self.assertEqual(
            self.conn.execute("SELECT count(*) FROM video_face_evidence"
                              " WHERE job_id = 'fo-59'").fetchone()[0],
            0, "and so it takes its moments with it")

    def test_0059_reapplies_after_a_rollback_pruned_the_stamp(self):
        """A rerun must neither change the schema nor hand a face-only row a fake parent."""
        with self.conn:
            self.conn.execute("INSERT INTO videos (id, provider, title, duration)"
                              " VALUES ('v-59r', 'telegram', 'Rerun', 600)")
            self.conn.execute("INSERT INTO video_face_analysis_jobs (job_id, video_id,"
                              " frames_dir, state, source_kind) VALUES ('fo-59r', 'v-59r',"
                              " '/data/ml-frames-59r', 'done', 'face-only')")
            self.conn.execute(
                "INSERT INTO video_face_decisions (job_id, phash_job_id, analysis_job_id,"
                " video_id, model_version, threshold, required_margin, level, reason, support,"
                " frames_in, frames_without_face, frames_multiple_faces, frames_small_face,"
                " frames_invalid, faces_usable)"
                " VALUES ('fo-59r', NULL, 'fo-59r', 'v-59r', 'buffalo_l', 0.6, 0.2, 'auto',"
                " 'unambiguous', 3, 25, 4, 0, 2, 0, 19)")
        before = schema_snapshot(self.conn)
        with self.conn:
            self.conn.execute(f"DELETE FROM {SCHEMA_MIGRATIONS_TABLE} WHERE version = 59")
        self.assertEqual(get_migration_status(self.conn).current_version, HEAD)

        applied = apply_migrations(self.conn)

        self.assertEqual([m.version for m in applied], [59])
        self.assertEqual(schema_snapshot(self.conn), before,
                         "re-applying 0059 must not change the schema")
        self.assertEqual(
            self.conn.execute("SELECT phash_job_id, analysis_job_id FROM video_face_decisions"
                              " WHERE job_id = 'fo-59r'").fetchone(),
            (None, "fo-59r"), "re-applying 0059 must not invent a fingerprint job")

    # --- B8: the rollback has to exist, and it has to say what it costs -------------

    _ROLLBACK_RUN_TOKEN = "aaaaaaaa11111111bbbbbbbb"

    def _a_ledger_naming_both_parents(self) -> None:
        """Two ledgers at head: one child of a fingerprint job, one of a queue row.

        Both carry a ``run_token``, and the face-only one has the claim its moments
        supported, because the rollback's promise is not only about columns.
        """
        with self.conn:
            self.conn.execute("INSERT INTO videos (id, provider, title, duration)"
                              " VALUES ('v-60', 'telegram', 'Rollback', 600)")
            self.conn.execute("INSERT INTO video_phash_jobs (id, video_id, algorithm_version,"
                              " decoder_profile, duration_us, submitted_by_user_id, job_kind,"
                              " state) VALUES ('j-60', 'v-60', 'stash-v2', 'ffmpeg-v2', 1,"
                              " 'phash-generation', 'phash', 'done')")
            self.conn.execute("INSERT INTO video_face_analysis_jobs (job_id, video_id,"
                              " frames_dir, state, source_kind)"
                              " VALUES ('fo-60', 'v-60', '/data/ml-frames-60', 'done',"
                              " 'face-only')")
            for job, phash, analysis in (("j-60", "j-60", None), ("fo-60", None, "fo-60")):
                self.conn.execute(
                    "INSERT INTO video_face_decisions (job_id, phash_job_id, analysis_job_id,"
                    " video_id, model_version, threshold, required_margin, level, reason,"
                    " performer_id, support, frames_in, frames_without_face,"
                    " frames_multiple_faces, frames_small_face, frames_invalid, faces_usable,"
                    " run_token) VALUES (%s, %s, %s, 'v-60', 'buffalo_l', 0.6, 0.2, 'auto',"
                    " 'unambiguous', 'stashdb:alice', 3, 25, 4, 0, 2, 0, 19, %s)",
                    (job, phash, analysis, self._ROLLBACK_RUN_TOKEN))
                self.conn.execute(
                    "INSERT INTO video_face_evidence (job_id, phash_job_id, analysis_job_id,"
                    " run_number, moment_ordinal, video_id, timestamp_seconds, box_min_side,"
                    " run_token) VALUES (%s, %s, %s, 1, 1, 'v-60', 12.5, 90, %s)",
                    (job, phash, analysis, self._ROLLBACK_RUN_TOKEN))
            upsert_proposal(self.conn, video_id="v-60", performer_name="Alice Able",
                            source="phash", performer_id="stashdb:alice",
                            confidence=0.61, evidence={"support": 3},
                            decision_job_id="fo-60")
            self.conn.execute(
                "INSERT INTO video_proposals (proposal_id, video_id, kind, performer_id,"
                " source, status, payload, evidence, dedupe_key, source_ref)"
                " VALUES ('prop-shared-60', 'v-60', 'cast', 'stashdb:alice', 'phash',"
                " 'pending', '{}'::jsonb, '{}'::jsonb, 'dk-60', 'fo-60')")

    def _ledger_counts(self) -> dict[str, int]:
        return {table: int(self.conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0])
                for table in ("video_face_decisions", "video_face_evidence",
                              "video_cast_proposals", "video_proposals")}

    def test_the_head_rollback_downgrades_the_real_schema_and_the_upgrade_rebuilds_it(self):
        """raport-review59-2612 B8: the reversible steps revert, and head comes back identical.

        Deleting the ``schema_migrations`` row and re-running (the test above) proves
        idempotency, not reversibility. Here the columns, constraints and indexes of 0059
        and 0060 actually go away, and the schema that is left is the schema release
        0.8.20 wrote against - so the same chain can be walked back and forward again.
        """
        recreate_database(self.conn)
        self.addCleanup(recreate_database, self.conn)
        self._a_ledger_naming_both_parents()
        head = schema_snapshot(self.conn)
        ledger_before = self._ledger_counts()

        reverted = revert_migrations(self.conn, to_version=59)

        # 0061 is the head above 0060, so a rollback to 59 steps over both: newest
        # first, and the progress table is dropped by its own declared down path.
        self.assertEqual([record.version for record in reverted], [61, 60])
        self.assertEqual(get_migration_status(self.conn).current_version, 59)
        self.assertEqual([m.version for m in get_applied_migrations(self.conn)],
                         [v for v in FULL_CHAIN if v < 60])
        self.assertNotIn("resolver_playback_progress_events",
                         set(db.table_names(self.conn)),
                         "0061 is a table of its own, and its rollback removes it")
        for table in self._LEDGER_TABLES:
            columns = set(db.table_columns(self.conn, table))
            self.assertNotIn("run_token", columns,
                             f"{table} must lose the run attribution it never had at 59")
            self.assertIn("phash_job_id", columns,
                          "reverting 0060 must not revert 0059 with it")
        self.assertNotIn("available_at",
                         set(db.table_columns(self.conn, "video_face_analysis_jobs")))
        self.assertEqual(self._ledger_counts(), ledger_before,
                         "0060 drops a column, it does not delete a single row")

        up = apply_migrations(self.conn)

        self.assertEqual([m.version for m in up], [60, 61])
        self.assertEqual(schema_snapshot(self.conn), head,
                         "the chain must return to the identical head schema")

    def test_the_rollback_of_0059_costs_the_face_only_ledger_and_asks_first(self):
        """raport-review59-2612 B8: no silent data loss, and one step is one transaction.

        Schema 58's single ``job_id -> video_phash_jobs`` key cannot hold a ``fo-…`` row,
        so rolling back deletes the face-only ledger and the claim that named a performer
        above it. That is a decision an operator owns, so the step refuses until told, and
        the refusal must leave the schema exactly as it was.
        """
        recreate_database(self.conn)
        self.addCleanup(recreate_database, self.conn)
        self._a_ledger_naming_both_parents()
        revert_migrations(self.conn, to_version=59)
        before = schema_snapshot(self.conn)

        with self.assertRaisesRegex(RollbackNeedsConsent, "would delete the face-only ledger"):
            revert_migrations(self.conn, to_version=58)

        self.assertEqual(schema_snapshot(self.conn), before,
                         "a refused rollback must not have rewritten anything")
        self.assertIn(59, [record.version for record in get_applied_migrations(self.conn)])
        self.assertEqual(self._ledger_counts()["video_face_decisions"], 2)

        reverted = revert_migrations(self.conn, to_version=58,
                                     drop_face_only_ledgers=True)

        self.assertEqual([record.version for record in reverted], [59])
        self.assertEqual(get_migration_status(self.conn).current_version, 58)
        for table in self._LEDGER_TABLES:
            columns = set(db.table_columns(self.conn, table))
            self.assertNotIn("phash_job_id", columns)
            self.assertNotIn("analysis_job_id", columns)
        self.assertEqual(self._ledger_counts(),
                         {"video_face_decisions": 1, "video_face_evidence": 1,
                          "video_cast_proposals": 0, "video_proposals": 0},
                         "the fingerprint ledger stays; the face-only ledger and the claim"
                         " it supported go together")

        # 58 is the schema 0.8.20 wrote against, so its writer fits again - the exact
        # inserts the head schema refuses below.
        with self.conn:
            self.conn.execute("INSERT INTO video_face_decisions (job_id, video_id,"
                              " model_version, threshold, required_margin, level, reason,"
                              " support, frames_in, frames_without_face,"
                              " frames_multiple_faces, frames_small_face, frames_invalid,"
                              " faces_usable) VALUES ('j-60', 'v-60', 'buffalo_l', 0.6, 0.2,"
                              " 'candidate', 'margin_too_small', 2, 25, 4, 0, 2, 0, 19)"
                              " ON CONFLICT (job_id) DO NOTHING")
            self.conn.execute("INSERT INTO video_face_evidence (job_id, run_number,"
                              " moment_ordinal, video_id, timestamp_seconds, box_min_side)"
                              " VALUES ('j-60', 2, 1, 'v-60', 30.0, 88)")
        self.assertEqual(self._ledger_counts()["video_face_evidence"], 2)

        up = apply_migrations(self.conn)

        self.assertEqual([m.version for m in up], chain_from(59))
        self.assertEqual(get_migration_status(self.conn).current_version, HEAD)
        self.assertEqual(
            self.conn.execute("SELECT phash_job_id, analysis_job_id, run_token"
                              " FROM video_face_decisions WHERE job_id = 'j-60'").fetchone(),
            ("j-60", None, None),
            "history written under 58 keeps its parent and stays unattributed")

    def test_a_rollback_stops_at_the_first_step_this_chain_cannot_undo(self):
        """raport-review59-2612 B8: the floor is stated, not skipped over.

        Half-downgraded tables - history saying 57, columns saying 60 - are the state an
        operator cannot reason about, so a request below the floor is refused before the
        lock is taken, and a stamp this release cannot name is never deleted.
        """
        recreate_database(self.conn)
        self.addCleanup(recreate_database, self.conn)
        self.assertEqual(reversible_through(), 58)
        before = schema_snapshot(self.conn)
        history_before = [record.version for record in get_applied_migrations(self.conn)]

        with self.assertRaisesRegex(RevertUnavailable, "can only revert down to 58"):
            revert_migrations(self.conn, to_version=57)
        with self.assertRaisesRegex(ValueError, "not reversible"):
            revert_migrations(self.conn, to_version=0)

        self.assertEqual([record.version for record in get_applied_migrations(self.conn)],
                         history_before)
        self.assertEqual(schema_snapshot(self.conn), before)

        with self.conn:
            self.conn.execute(f"INSERT INTO {SCHEMA_MIGRATIONS_TABLE} (version, name)"
                              " VALUES (%s, '0099_something_else')", (NEWER_RELEASE,))
        with self.assertRaisesRegex(RevertUnavailable, "is not in this release's chain"):
            revert_migrations(self.conn, to_version=59)
        self.assertIn(NEWER_RELEASE, [record.version
                                      for record in get_applied_migrations(self.conn)])
        with self.conn:
            self.conn.execute(f"DELETE FROM {SCHEMA_MIGRATIONS_TABLE}"
                              " WHERE version = %s", (NEWER_RELEASE,))
        self.assertEqual(schema_snapshot(self.conn), before)

    def test_the_v0820_writer_is_refused_by_the_head_schema(self):
        """raport-review59-2612 B8: an old image cannot file a parentless ledger.

        The refusal is the deployment contract: 0.8.20 wrote ``job_id`` alone, which head
        rejects instead of accepting a row whose parent nobody knows. Reverting the image
        after the schema moved forward therefore breaks the ledger loudly, which is why
        ``common.deploy_upgrade`` pins the head and ``scripts/update.sh`` migrates first.
        """
        recreate_database(self.conn)
        self.addCleanup(recreate_database, self.conn)
        self._a_ledger_naming_both_parents()
        counts = self._ledger_counts()

        for table, statement in (
            ("video_face_decisions",
             "INSERT INTO video_face_decisions (job_id, video_id, model_version, threshold,"
             " required_margin, level, reason, support, frames_in, frames_without_face,"
             " frames_multiple_faces, frames_small_face, frames_invalid, faces_usable)"
             " VALUES ('j-60', 'v-60', 'buffalo_l', 0.6, 0.2, 'candidate',"
             " 'margin_too_small', 2, 25, 4, 0, 2, 0, 19)"),
            ("video_face_evidence",
             "INSERT INTO video_face_evidence (job_id, run_number, moment_ordinal, video_id,"
             " timestamp_seconds, box_min_side) VALUES ('j-60', 3, 1, 'v-60', 44.0, 80)"),
        ):
            with self.subTest(table=table):
                with self.assertRaises(psycopg.errors.CheckViolation):
                    with self.conn:
                        self.conn.execute(statement)
                self.assertEqual(self._ledger_counts(), counts,
                                 f"the old writer of {table} must write nothing at all")

    def test_restoring_the_old_key_by_hand_destroys_the_face_only_ledger(self):
        """raport-review59-2612 B8: the manual downgrade the report could not complete.

        Adding 0.8.20's foreign key back by hand is what an operator without a declared
        ``down`` reaches for. It fails on the row that has no fingerprint job, so the
        only way through it is to delete the ledger first - which is the consent the
        declared rollback asks for, said out loud instead of discovered halfway.
        """
        recreate_database(self.conn)
        self.addCleanup(recreate_database, self.conn)
        self._a_ledger_naming_both_parents()

        with self.assertRaises(psycopg.errors.ForeignKeyViolation):
            with self.conn:
                self.conn.execute(
                    "ALTER TABLE public.video_face_decisions ADD CONSTRAINT"
                    " video_face_decisions_job_fkey FOREIGN KEY (job_id)"
                    " REFERENCES public.video_phash_jobs(id) ON DELETE CASCADE")
        self.assertEqual(
            self.conn.execute("SELECT count(*) FROM video_face_decisions"
                              " WHERE phash_job_id IS NULL").fetchone()[0],
            1, "the refused statement must not have dropped the face-only row either")
        self.assertNotIn(
            "video_face_decisions_job_fkey",
            {row[0] for row in self.conn.execute(
                "SELECT conname FROM pg_constraint WHERE conrelid ="
                " 'public.video_face_decisions'::regclass").fetchall()})

    def test_migration_0056_upgrades_a_0055_database_and_preserves_guard_rows(self):
        """A real Stage 6 database gains 0056 and 0057; row 55 and its guards stay."""
        self._a_0055_database()
        with self.conn:
            self.conn.execute(
                "INSERT INTO videos (id, provider, title, duration)"
                " VALUES ('v-55u', 'telegram', 'Stage 6', 600)")
            self.conn.execute(
                "INSERT INTO video_metadata_enrichment_guards"
                " (video_id, field, batch_id, applied_value) VALUES (%s, %s, %s, %s::jsonb)",
                ("v-55u", "plot", "batch-55", '"Guarded plot"'))
            self.conn.execute(
                "INSERT INTO video_phash_jobs (id, video_id, algorithm_version, decoder_profile,"
                " duration_us, submitted_by_user_id, state, job_kind, source_kind)"
                " VALUES ('job-55u', 'v-55u', 'stash-v2', 'ffmpeg-v2', 1, 'phash-generation',"
                "         'done', 'phash', 'phash-generation')")
            self.conn.execute(
                "INSERT INTO face_cast_decisions_audit (batch_id, job_id, video_id, mode,"
                " outcome, reason, performer_id, performer_name, decided_by,"
                " cast_before, cast_after, added_names)"
                " VALUES ('b-55u', 'job-55u', 'v-55u', 'auto', 'applied', 'auto_applied',"
                "         'stashdb:up', 'Up', 'test@ci',"
                "         '[]'::jsonb, '[\"Up\"]'::jsonb, '[\"Up\"]'::jsonb)")
        self.assertNotIn("face_cast_rejection_counters", db.table_names(self.conn))
        self.assertNotIn("pilot_enabled", db.table_columns(self.conn, "face_cast_settings"))
        audit_fk = self.conn.execute(
            "SELECT count(*) FROM pg_constraint WHERE conrelid = 'face_cast_decisions_audit'::regclass"
            " AND confrelid = 'video_phash_jobs'::regclass").fetchone()[0]
        self.assertEqual(audit_fk, 1, "the Stage 6 database still cascades audit from the job")

        applied = apply_migrations(self.conn)

        self.assertEqual([m.version for m in applied], chain_from(56))
        self.assertEqual(get_migration_status(self.conn).current_version, HEAD)
        self.assertEqual(get_migration_status(self.conn).unknown_versions, ())
        self.assertIn(55, [record.version for record in get_applied_migrations(self.conn)],
                      "the dense chain keeps the Stage 6 stamp instead of pruning it")
        self.assertEqual(apply_migrations(self.conn), [], "a second run has nothing to do")
        self.assertEqual(
            self.conn.execute(
                "SELECT video_id, field, batch_id, applied_value::text"
                " FROM video_metadata_enrichment_guards").fetchall(),
            [("v-55u", "plot", "batch-55", '"Guarded plot"')],
            "upgrading to 0056 must not touch Stage 6 guard rows",
        )
        self.assertIn("face_cast_rejection_counters", db.table_names(self.conn))
        self.assertEqual(self.conn.execute(
            "SELECT pilot_enabled, pilot_max_applies, pilot_applied_count"
            " FROM face_cast_settings WHERE id = 1").fetchone(), (False, None, 0))
        self.assertEqual(self.conn.execute(
            "SELECT count(*) FROM face_cast_decisions_audit WHERE batch_id = 'b-55u'").fetchone()[0],
            1)
        self.assertEqual(self.conn.execute(
            "SELECT count(*) FROM pg_constraint WHERE conrelid = 'face_cast_decisions_audit'::regclass"
            " AND confrelid = 'video_phash_jobs'::regclass").fetchone()[0],
            0, "0056 drops the job FK on an upgraded database")
        upgraded = schema_snapshot(self.conn)
        recreate_database(self.conn)
        self.assertEqual(upgraded, schema_snapshot(self.conn),
                         "the baseline and the 0055→head upgrade must describe the same schema")

    def test_migration_0057_arrives_from_a_0056_database_and_keeps_its_rules(self):
        """The identity-link proof store is real schema, not a report's memory.

        The upgrade path must create the table from scratch (the fixtures strip it
        from a baseline database), and the constraints are the safety story: a
        candidate needs nothing, a confirmation needs an actor, a pair cannot be
        live twice, and the proof survives deleting the catalogue rows it names.
        """
        recreate_database(self.conn)
        self.addCleanup(recreate_database, self.conn)
        self._strip_0057_objects()
        self._strip_0058_objects()
        with self.conn:
            self.conn.execute(
                f"DELETE FROM {SCHEMA_MIGRATIONS_TABLE} WHERE version IN ({chain_sql(57)})")
        self.assertEqual(get_migration_status(self.conn).current_version, 56)

        applied = apply_migrations(self.conn)

        self.assertEqual([m.version for m in applied], chain_from(57))
        self.assertEqual(apply_migrations(self.conn), [], "a second run has nothing to do")
        self.assertIn("performer_identity_links", db.table_names(self.conn))
        self.assertEqual(
            self.conn.execute(
                "SELECT count(*) FROM pg_class WHERE relname ="
                " 'performer_identity_links_link_id_seq'").fetchone()[0],
            1, "the bigint key is an identity column with its own sequence")
        # A supplied key is refused with 428C9 ("cannot insert a non-DEFAULT value
        # into an identity column"), which is not an integrity violation, so the
        # assertion names the state the contract actually depends on.
        with self.assertRaises(db.Error) as caught:
            self.conn.execute(
                "INSERT INTO performer_identity_links (link_id, left_performer_id,"
                " right_performer_id, provider_pair, evidence_kind, origin_table,"
                " origin_key, assertion_sha256) VALUES (1, 'a:1', 'b:2', 'a|b',"
                " 'operator_decision', 't', 'k', %s)", ("a" * 64,))
        self.assertEqual(caught.exception.sqlstate, "428C9")
        self.conn.rollback()

        with self.conn:
            self.conn.execute(
                "INSERT INTO performer_identity_links (left_performer_id,"
                " right_performer_id, provider_pair, evidence_kind, origin_table,"
                " origin_key, assertion_sha256) VALUES ('fansdb:1', 'stashdb:2',"
                " 'fansdb|stashdb', 'operator_decision', 'performer_merge_journal',"
                " 'journal:7', %s)", ("a" * 64,))
        self.assertEqual(
            self.conn.execute(
                "SELECT status, polarity, actor, confirmed_at IS NOT NULL"
                " FROM performer_identity_links").fetchone(),
            ("proposed", "supports", None, False),
            "an acquired claim is a candidate until somebody confirms it",
        )
        for label, statement in (
            ("ordered pair", "INSERT INTO performer_identity_links (left_performer_id,"
             " right_performer_id, provider_pair, evidence_kind, origin_table, origin_key,"
             " assertion_sha256) VALUES ('stashdb:9', 'fansdb:8', 'fansdb|stashdb',"
             " 'operator_decision', 't', 'k', 'a64')"),
            ("unknown evidence", "INSERT INTO performer_identity_links (left_performer_id,"
             " right_performer_id, provider_pair, evidence_kind, origin_table, origin_key,"
             " assertion_sha256) VALUES ('fansdb:8', 'stashdb:9', 'fansdb|stashdb',"
             " 'name_similarity', 't', 'k', 'a64')"),
            ("confirmation without an actor",
             "INSERT INTO performer_identity_links (left_performer_id, right_performer_id,"
             " provider_pair, evidence_kind, status, origin_table, origin_key,"
             " assertion_sha256, confirmed_at) VALUES ('fansdb:8', 'stashdb:9',"
             " 'fansdb|stashdb', 'operator_decision', 'confirmed', 't', 'k', 'a64',"
             " CURRENT_TIMESTAMP)"),
            ("retraction without a timestamp",
             "INSERT INTO performer_identity_links (left_performer_id, right_performer_id,"
             " provider_pair, evidence_kind, status, origin_table, origin_key,"
             " assertion_sha256) VALUES ('fansdb:8', 'stashdb:9', 'fansdb|stashdb',"
             " 'operator_decision', 'retracted', 't', 'k', 'a64')"),
            ("digest shape", "INSERT INTO performer_identity_links (left_performer_id,"
             " right_performer_id, provider_pair, evidence_kind, origin_table, origin_key,"
             " assertion_sha256) VALUES ('fansdb:8', 'stashdb:9', 'fansdb|stashdb',"
             " 'operator_decision', 't', 'k', 'nope')"),
        ):
            with self.subTest(rule=label):
                with self.assertRaises(db.IntegrityError):
                    self.conn.execute(statement.replace("'a64'", f"'{'a' * 64}'"))
                self.conn.rollback()

        # One live claim per pair *and* polarity: an opposite-polarity claim states
        # something different about the same pair, so it coexists; a second live
        # claim of the same polarity is a duplicate and is refused.
        with self.conn:
            self.conn.execute(
                "INSERT INTO performer_identity_links (left_performer_id,"
                " right_performer_id, provider_pair, evidence_kind, origin_table,"
                " origin_key, assertion_sha256) VALUES ('fansdb:8', 'stashdb:9',"
                " 'fansdb|stashdb', 'profile_backlink_id', 't', 'k2', %s)", ("c" * 64,))
            self.conn.execute(
                "INSERT INTO performer_identity_links (left_performer_id,"
                " right_performer_id, provider_pair, evidence_kind, polarity, origin_table,"
                " origin_key, assertion_sha256) VALUES ('fansdb:8', 'stashdb:9',"
                " 'fansdb|stashdb', 'scene_co_credit', 'contradicts', 'videos', 'v:1', %s)",
                ("b" * 64,))
        with self.assertRaises(db.IntegrityError):
            self.conn.execute(
                "INSERT INTO performer_identity_links (left_performer_id,"
                " right_performer_id, provider_pair, evidence_kind, origin_table,"
                " origin_key, assertion_sha256) VALUES ('fansdb:8', 'stashdb:9',"
                " 'fansdb|stashdb', 'shared_provider_person_ref', 't', 'k3', %s)",
                ("d" * 64,))
        self.conn.rollback()
        # Retracting the live supports claim frees the slot: history is not a
        # live duplicate, so the retracted row stays and a new candidate is stored.
        with self.conn:
            self.conn.execute(
                "UPDATE performer_identity_links SET status = 'retracted',"
                " retracted_at = CURRENT_TIMESTAMP WHERE origin_key = 'k2'")
            self.conn.execute(
                "INSERT INTO performer_identity_links (left_performer_id,"
                " right_performer_id, provider_pair, evidence_kind, origin_table,"
                " origin_key, assertion_sha256) VALUES ('fansdb:8', 'stashdb:9',"
                " 'fansdb|stashdb', 'shared_provider_person_ref', 't', 'k3', %s)",
                ("d" * 64,))
        self.assertEqual(self.conn.execute(
            "SELECT count(*) FROM performer_identity_links WHERE origin_key = 'k2'"
        ).fetchone()[0], 1, "a retracted claim stays in the history it documents")
        self.assertEqual(self.conn.execute(
            "SELECT count(*) FROM performer_identity_links"
            " WHERE left_performer_id = 'fansdb:8' AND polarity = 'supports'"
            " AND status <> 'retracted'"
        ).fetchone()[0], 1, "exactly one live claim per pair and polarity")

        # No foreign keys: proof must outlive the catalogue rows it describes.
        with self.conn:
            self.conn.execute("DELETE FROM performer_catalog WHERE id = 'fansdb:1'")
        self.assertEqual(self.conn.execute(
            "SELECT count(*) FROM performer_identity_links WHERE left_performer_id = 'fansdb:1'"
        ).fetchone()[0], 1)
        self.assertEqual(
            self.conn.execute(
                "SELECT count(*) FROM pg_constraint WHERE conrelid ="
                " 'performer_identity_links'::regclass AND contype = 'f'").fetchone()[0],
            0, "identity links are deliberately not cascade-deleted with the catalog")
        upgraded = schema_snapshot(self.conn)
        self.assertEqual(upgraded, schema_snapshot(self.conn))

    def test_0055_to_0057_reapply_without_losing_guard_pilot_or_link_data(self):
        """A rollback that forgets the stamps keeps every feature's rows intact."""
        recreate_database(self.conn)
        self.addCleanup(recreate_database, self.conn)
        with self.conn:
            self.conn.execute(
                "INSERT INTO videos (id, provider, title, duration)"
                " VALUES ('v-reapply', 'telegram', 'Reapply', 600)")
            self.conn.execute(
                "INSERT INTO video_metadata_enrichment_guards"
                " (video_id, field, batch_id, applied_value) VALUES (%s, %s, %s, %s::jsonb)",
                ("v-reapply", "studio", "batch-r", '"Studio"'))
            self.conn.execute(
                "UPDATE face_cast_settings SET pilot_enabled = true,"
                " pilot_max_applies = 7, pilot_applied_count = 2 WHERE id = 1")
            self.conn.execute(
                "INSERT INTO face_cast_rejection_counters (reason, count)"
                " VALUES ('no_evidence', 3)")
            self.conn.execute(
                "INSERT INTO performer_identity_links (left_performer_id,"
                " right_performer_id, provider_pair, evidence_kind, status, origin_table,"
                " origin_key, assertion_sha256, actor, confirmed_at)"
                " VALUES ('fansdb:r', 'stashdb:r', 'fansdb|stashdb', 'operator_decision',"
                "         'confirmed', 'performer_merge_journal', 'journal:r', %s,"
                "         'admin', CURRENT_TIMESTAMP)", ("d" * 64,))
        before = schema_snapshot(self.conn)
        with self.conn:
            self.conn.execute(
                f"DELETE FROM {SCHEMA_MIGRATIONS_TABLE} WHERE version IN ({chain_sql(55)})")
        self.assertEqual(get_migration_status(self.conn).current_version, 54)
        self.assertEqual(get_migration_status(self.conn).is_up_to_date, False)

        applied = apply_migrations(self.conn)

        self.assertEqual([m.version for m in applied], chain_from(55))
        self.assertEqual(schema_snapshot(self.conn), before,
                         "re-applying 0055 through 0058 must not change the schema")
        self.assertEqual(self.conn.execute(
            "SELECT video_id, field, batch_id, applied_value::text"
            " FROM video_metadata_enrichment_guards").fetchall(),
            [("v-reapply", "studio", "batch-r", '"Studio"')])
        self.assertEqual(self.conn.execute(
            "SELECT pilot_enabled, pilot_max_applies, pilot_applied_count"
            " FROM face_cast_settings WHERE id = 1").fetchone(), (True, 7, 2),
            "re-applying 0056 must not reset the pilot configuration")
        self.assertEqual(self.conn.execute(
            "SELECT reason, count FROM face_cast_rejection_counters").fetchall(),
            [("no_evidence", 3)])
        self.assertEqual(self.conn.execute(
            "SELECT status, actor FROM performer_identity_links"
            " WHERE origin_key = 'journal:r'").fetchone(), ("confirmed", "admin"),
            "re-applying 0057 must not demote an operator's confirmation")
        self.assertEqual(apply_migrations(self.conn), [])

    def test_older_chains_refuse_a_0058_database_without_writing(self):
        """An old release ending at 55 or 54 must not start on schema 59."""
        recreate_database(self.conn)
        self.addCleanup(recreate_database, self.conn)
        before = get_applied_migrations(self.conn)
        for chain_end, expected_newer in ((55, tuple(chain_from(56))), (54, tuple(chain_from(55)))):
            with self.subTest(chain_end=chain_end):
                with mock.patch("common.migrations.runner.MIGRATIONS",
                                tuple(m for m in MIGRATIONS if m.version <= chain_end)):
                    status = get_migration_status(self.conn)
                    self.assertEqual(status.current_version, chain_end)
                    self.assertEqual(status.newer_versions, expected_newer)
                    self.assertTrue(status.schema_is_newer)
                    self.assertFalse(status.is_up_to_date)
                    with self.assertRaisesRegex(RuntimeError, "belongs to a newer release"):
                        apply_migrations(self.conn)
                    self.assertEqual(get_migration_status(self.conn).newer_versions,
                                     expected_newer)
                self.assertEqual(get_applied_migrations(self.conn), before,
                                 "a refused upgrade must not alter schema_migrations")

    def test_0054_reapplies_after_a_rollback_pruned_the_stamp(self):
        """A rollback forgets 0054 but keeps its columns; re-running must not reset them."""
        recreate_database(self.conn)
        self.addCleanup(recreate_database, self.conn)
        with self.conn:
            self.conn.execute(
                "INSERT INTO videos (id, provider, title, duration)"
                " VALUES ('v-54r', 'telegram', 'Reapply', 600)")
            self.conn.execute(
                "INSERT INTO synced_files (file_path, video_id, category)"
                " VALUES ('adult/telegram/v-54r.jpg', 'v-54r', 'video')")
            self.conn.execute(
                "UPDATE synced_files SET artwork_source = 'scene_poster',"
                " artwork_sha256 = %s, artwork_width = 640, artwork_height = 360"
                " WHERE file_path = 'adult/telegram/v-54r.jpg'",
                ("a" * 64,))
        before = schema_snapshot(self.conn)
        with self.conn:
            self.conn.execute(
                f"DELETE FROM {SCHEMA_MIGRATIONS_TABLE} WHERE version = 54")
        # 0058 and 0059 are still stamped, so the head stays 59 while 54 goes pending.
        self.assertEqual(get_migration_status(self.conn).current_version, HEAD)

        applied = apply_migrations(self.conn)

        self.assertEqual([m.version for m in applied], [54])
        self.assertEqual(schema_snapshot(self.conn), before,
                         "re-applying 0054 must not change the schema")
        self.assertEqual(
            self.conn.execute(
                "SELECT artwork_source, artwork_width, artwork_height FROM synced_files"
                " WHERE file_path = 'adult/telegram/v-54r.jpg'").fetchone(),
            ("scene_poster", 640, 360),
            "re-applying 0054 must not rewrite recorded provenance",
        )

    def _a_0054_database(self) -> None:
        """v0.8.16 shape: chain to 0054, no guard table and no pilot objects."""
        _drop_everything(self.conn)
        self.addCleanup(recreate_database, self.conn)
        with mock.patch("common.migrations.runner.MIGRATIONS",
                        tuple(m for m in MIGRATIONS if m.version <= 54)):
            applied = apply_migrations(self.conn)
        self.assertEqual(applied[-1].version, 54)
        self._strip_0055_objects()
        self._strip_0056_objects()
        self._strip_0057_objects()
        self.assertEqual(get_migration_status(self.conn).current_version, 54)

    def _a_0055_database(self) -> None:
        """Stage 6 release shape: chain to 0055 with guards, no pilot objects."""
        _drop_everything(self.conn)
        self.addCleanup(recreate_database, self.conn)
        with mock.patch("common.migrations.runner.MIGRATIONS",
                        tuple(m for m in MIGRATIONS if m.version <= 55)):
            applied = apply_migrations(self.conn)
        self.assertEqual(applied[-1].version, 55)
        self._strip_0056_objects()
        self._strip_0057_objects()
        self.assertEqual(
            db.table_columns(self.conn, "video_metadata_enrichment_guards"),
            ["video_id", "field", "batch_id", "applied_value", "created_at"],
        )
        self.assertEqual(get_migration_status(self.conn).current_version, 55)

    def test_migration_0055_upgrades_a_0054_database_and_keeps_its_rows(self):
        """Enrichment protection arrives empty; nothing about existing videos changes."""
        self._a_0054_database()
        with self.conn:
            self.conn.execute(
                "INSERT INTO videos (id, provider, title, duration)"
                " VALUES ('v-55', 'telegram', 'Guarded', 600)")
        self.assertNotIn("video_metadata_enrichment_guards", db.table_names(self.conn))

        applied = apply_migrations(self.conn)

        self.assertEqual([m.version for m in applied], chain_from(55))
        self.assertEqual(get_migration_status(self.conn).current_version, HEAD)
        self.assertEqual(apply_migrations(self.conn), [], "a second run has nothing to do")
        self.assertEqual(
            db.table_columns(self.conn, "video_metadata_enrichment_guards"),
            ["video_id", "field", "batch_id", "applied_value", "created_at"],
        )
        self.assertEqual(
            self.conn.execute("SELECT count(*) FROM video_metadata_enrichment_guards").fetchone()[0],
            0, "an upgraded library starts with nothing protected",
        )
        with self.conn:
            self.conn.execute(
                "INSERT INTO video_metadata_enrichment_guards"
                " (video_id, field, batch_id, applied_value) VALUES (%s, %s, %s, %s::jsonb)",
                ("v-55", "plot", "pilot-01", '"Written plot"'))
        with self.conn:
            self.conn.execute("DELETE FROM videos WHERE id = 'v-55'")
        self.assertEqual(
            self.conn.execute("SELECT count(*) FROM video_metadata_enrichment_guards").fetchone()[0],
            0, "deleting the video releases its protection",
        )

    def test_a_fresh_0054_install_matches_the_54_to_head_upgrade(self):
        self._a_0054_database()
        applied = apply_migrations(self.conn)
        self.assertEqual([m.version for m in applied], chain_from(55))
        upgraded = schema_snapshot(self.conn)
        recreate_database(self.conn)
        fresh = schema_snapshot(self.conn)
        self.assertEqual(upgraded, fresh,
                         "the baseline and the 0054→head chain must describe the same schema")

    def test_migration_0055_rejects_a_field_it_does_not_protect(self):
        recreate_database(self.conn)
        with self.conn:
            self.conn.execute(
                "INSERT INTO videos (id, provider, title, duration)"
                " VALUES ('v-55c', 'telegram', 'Constraints', 600)")
        for row in (
            ("v-55c", "performers", "pilot-01", '"[]"'),      # review-only field
            ("v-55c", "plot", "", '"x"'),                     # anonymous owner
            ("v-55c", "plot", "pilot-01", "5"),               # not a written value
        ):
            with self.subTest(field=row[1], batch=row[2]):
                with self.assertRaises(psycopg.Error):
                    self.conn.execute(
                        "INSERT INTO video_metadata_enrichment_guards"
                        " (video_id, field, batch_id, applied_value) VALUES (%s, %s, %s, %s::jsonb)",
                        row)
                self.conn.rollback()

    def test_0052_reapplies_after_a_rollback_pruned_the_stamp(self):
        recreate_database(self.conn)
        self.addCleanup(recreate_database, self.conn)
        with self.conn:
            self.conn.execute(
                "INSERT INTO videos (id, provider, title, duration)"
                " VALUES ('v-52r', 'telegram', 'Reapply', 600)")
            self.conn.execute(
                "INSERT INTO telegram_performer_proposals"
                " (video_id, candidate, normalized, status, policy_token,"
                "  policy_reason, policy_history)"
                " VALUES ('v-52r', 'Kept Name', 'keptname', 'deferred', 'tok',"
                "         'optional_identity', '[{\"action\":\"policy_deferred\"}]'::jsonb)")
        before = schema_snapshot(self.conn)
        with self.conn:
            self.conn.execute(
                f"DELETE FROM {SCHEMA_MIGRATIONS_TABLE} WHERE version IN ({chain_sql(52)})")
        self.assertEqual(get_migration_status(self.conn).current_version, 51)
        self.assertEqual([m.version for m in apply_migrations(self.conn)], chain_from(52))
        self.assertEqual(schema_snapshot(self.conn), before)
        self.assertEqual(
            self.conn.execute(
                "SELECT status, policy_token, policy_history FROM"
                " telegram_performer_proposals WHERE video_id='v-52r'").fetchone(),
            ("deferred", "tok", '[{"action": "policy_deferred"}]'),
            "re-applying 0052 must not rewrite a decided policy row",
        )

    def test_a_084_migrator_refuses_the_0052_schema(self):
        recreate_database(self.conn)
        self.addCleanup(recreate_database, self.conn)
        with mock.patch("common.migrations.runner.MIGRATIONS",
                        tuple(m for m in MIGRATIONS if m.version <= 51)):
            status = get_migration_status(self.conn)
            self.assertEqual(status.current_version, 51)
            self.assertEqual(status.newer_versions, tuple(chain_from(52)))
            self.assertTrue(status.schema_is_newer)
            self.assertFalse(status.is_up_to_date)
            with self.assertRaisesRegex(RuntimeError, "belongs to a newer release"):
                apply_migrations(self.conn)
            self.assertEqual(get_migration_status(self.conn).newer_versions, tuple(chain_from(52)))

    def test_apply_migrations_is_idempotent(self):
        recreate_database(self.conn)
        self.assertEqual(apply_migrations(self.conn), [])
        self.assertTrue(get_migration_status(self.conn).is_up_to_date)

    def test_apply_migrations_on_an_empty_database_stamps_the_baseline(self):
        _drop_everything(self.conn)
        self.addCleanup(recreate_database, self.conn)
        applied = apply_migrations(self.conn)
        self.assertEqual([m.version for m in applied], FULL_CHAIN)

    def test_concurrent_apply_migrations_is_serialized(self):
        # Containers starting together may both call apply_migrations on an
        # empty database; the advisory lock must keep the second writer from
        # hitting a duplicate-key insert in schema_migrations.
        _drop_everything(self.conn)
        self.addCleanup(recreate_database, self.conn)

        results: list[list] = []
        errors: list[BaseException] = []

        def worker():
            try:
                results.append(apply_migrations(self.db_url))
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=worker) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=120)

        self.assertEqual(errors, [])
        self.assertEqual(sorted(len(result) for result in results), [0, len(MIGRATIONS)])
        duplicate_rows = self.conn.execute(
            f"SELECT version, COUNT(*) FROM {SCHEMA_MIGRATIONS_TABLE} "
            "GROUP BY version HAVING COUNT(*) > 1"
        ).fetchall()
        self.assertEqual(duplicate_rows, [])

    def test_recreate_database_clears_old_data_and_reapplies(self):
        recreate_database(self.conn)
        with self.conn:
            self.conn.execute(
                "INSERT INTO videos (id, title, duration) VALUES ('v-test-1', 'Test Video', 600)")
        self.assertIsNotNone(
            self.conn.execute("SELECT id FROM videos WHERE id='v-test-1'").fetchone())

        applied = recreate_database(self.conn)
        self.assertEqual([m.version for m in applied], FULL_CHAIN)
        self.assertIsNone(
            self.conn.execute("SELECT id FROM videos WHERE id='v-test-1'").fetchone())

    def test_stale_rows_of_the_removed_chain_are_dropped(self):
        recreate_database(self.conn)
        with self.conn:
            # The removed chain was applied before the squash stamped the baseline.
            _record(self.conn, 14, "0014_admin_operation_plans", days_ago=400)
            _record(self.conn, 77, "0077_remove_dangling_synced_files", days_ago=400)

        self.assertEqual(apply_migrations(self.conn), [])

        versions = [record.version for record in get_applied_migrations(self.conn)]
        self.assertNotIn(14, versions)
        self.assertNotIn(77, versions)
        status = get_migration_status(self.conn)
        self.assertEqual(status.current_version, HEAD)
        self.assertTrue(status.is_up_to_date)

    def test_a_newer_schema_is_refused_before_any_write(self):
        """A database migrated by a newer release must not be rewritten.

        The row the newer release stamped stays, the objects and the data stay,
        and this migrator refuses instead of dropping what it cannot explain.
        """
        recreate_database(self.conn)
        self.addCleanup(recreate_database, self.conn)
        with self.conn:
            _record(self.conn, NEWER_RELEASE, "0099_from_a_newer_release")
        with self.conn:
            self.conn.execute(
                "INSERT INTO videos (id, title, duration) VALUES ('kept-1', 'Kept', 600)"
                " ON CONFLICT (id) DO NOTHING")
        before = schema_snapshot(self.conn)
        rows_before = [record.version for record in get_applied_migrations(self.conn)]

        with self.assertRaisesRegex(RuntimeError, "belongs to a newer release"):
            apply_migrations(self.conn)

        self.assertEqual(
            [record.version for record in get_applied_migrations(self.conn)], rows_before,
            "refusing must not delete or add schema_migrations rows")
        self.assertEqual(schema_snapshot(self.conn), before, "refusing must not touch the schema")
        self.assertEqual(
            self.conn.execute("SELECT title FROM videos WHERE id='kept-1'").fetchone()[0],
            "Kept", "refusing must not touch application data")

    def test_status_reports_a_newer_schema_instead_of_up_to_date(self):
        recreate_database(self.conn)
        self.addCleanup(recreate_database, self.conn)
        with self.conn:
            _record(self.conn, NEWER_RELEASE, "0099_from_a_newer_release")

        status = get_migration_status(self.conn)

        self.assertEqual(status.current_version, HEAD)
        self.assertEqual(status.newer_versions, (NEWER_RELEASE,),
                         "the row a newer release wrote has to be visible")
        self.assertTrue(status.schema_is_newer)
        self.assertFalse(status.is_up_to_date,
                         "a newer schema must not read as UP TO DATE")
        self.assertEqual(status.pending, [], "there is nothing this release may apply")

    def test_a_renamed_step_and_a_pre_squash_row_are_still_dropped(self):
        """The refusal must not freeze the bookkeeping the squash relies on."""
        recreate_database(self.conn)
        self.addCleanup(recreate_database, self.conn)
        with self.conn:
            _record(self.conn, 14, "0014_admin_operation_plans", days_ago=400)
            self.conn.execute(
                f"DELETE FROM {SCHEMA_MIGRATIONS_TABLE} WHERE version = 21")
            _record(self.conn, 21, "0021_old_name_for_the_same_step")

        status = get_migration_status(self.conn)
        self.assertEqual(status.newer_versions, ())
        self.assertEqual(sorted(status.unknown_versions), [14, 21])

        applied = [migration.version for migration in apply_migrations(self.conn)]

        self.assertEqual(applied, [21], "the renamed step re-runs, the leftover does not")
        versions = [record.version for record in get_applied_migrations(self.conn)]
        self.assertNotIn(14, versions)
        self.assertEqual(get_migration_status(self.conn).unknown_versions, ())

    def test_a_migrator_waiting_on_the_lock_refuses_a_newer_schema_when_it_wins(self):
        """A newer migrator that finishes first has to be seen before any write."""
        recreate_database(self.conn)
        self.addCleanup(recreate_database, self.conn)
        other = db.connect(self.db_url)
        self.addCleanup(other.close)
        other.execute("SELECT pg_advisory_lock(%s)", (MIGRATION_LOCK_ID,))
        other.commit()
        outcome = {}

        def run_apply():
            try:
                outcome["applied"] = [m.version for m in apply_migrations(self.conn)]
            except RuntimeError as exc:
                outcome["error"] = str(exc)
            except Exception as exc:  # the test reports what actually happened
                outcome["error"] = f"{type(exc).__name__}: {exc}"

        worker = threading.Thread(target=run_apply)
        worker.start()
        time.sleep(0.5)
        with other:
            # A real migrator commits its rows before it releases the lock.
            other.execute(
                f"INSERT INTO {SCHEMA_MIGRATIONS_TABLE} (version, name) VALUES (%s, %s)",
                (NEWER_RELEASE, "0099_from_a_newer_release"))
        other.execute("SELECT pg_advisory_unlock(%s)", (MIGRATION_LOCK_ID,))
        other.commit()
        worker.join(timeout=30)

        self.assertFalse(worker.is_alive(), "apply must finish after the lock is released")
        self.assertIn("belongs to a newer release", outcome.get("error", ""),
                      "the newer row must be refused, not rewritten")
        self.assertEqual(
            [row[0] for row in self.conn.execute(
                f"SELECT version FROM {SCHEMA_MIGRATIONS_TABLE} WHERE version = %s",
                (NEWER_RELEASE,))],
            [NEWER_RELEASE], "the newer row must survive the refused run")

    def _a_0050_database(self) -> None:
        """The 0.8.2 end state: chain to 0050, without the backup history objects.

        The squashed baseline already mirrors 0051, so dropping exactly what 0051
        adds is what turns a fresh database into one 0.8.2 created.
        """
        _drop_everything(self.conn)
        self.addCleanup(recreate_database, self.conn)
        with mock.patch("common.migrations.runner.MIGRATIONS",
                        tuple(m for m in MIGRATIONS if m.version <= 50)):
            pre_applied = apply_migrations(self.conn)
        self.assertEqual(pre_applied[-1].version, 50)
        self._strip_0051_objects()
        self.assertEqual(get_migration_status(self.conn).current_version, 50)

    def _strip_0051_objects(self) -> None:
        with self.conn:
            self.conn.execute(
                "DROP TABLE IF EXISTS backup_restore_test_history,"
                " backup_verification_history CASCADE")
            self.conn.execute(
                "ALTER TABLE system_schedules DROP CONSTRAINT system_schedules_id_check")
            self.conn.execute(
                "ALTER TABLE system_schedules ADD CONSTRAINT system_schedules_id_check "
                "CHECK (id = ANY (ARRAY['library-sync','database-backup','artwork-generation',"
                "'scene-fingerprints','phash-generation','catalog-audit',"
                "'catalog-automation']::text[]))")

    def _seed_a_0050_install(self) -> None:
        """Rows 0051 must not disturb: schedules, face settings, decisions, library."""
        with self.conn:
            self.conn.execute(
                "INSERT INTO videos (id, provider, title, source_filename, duration, performers)"
                " VALUES ('v-51', 'telegram', 'Measured Film', 'measured.mp4', 600,"
                " '[\"Manual Choice\"]'::jsonb) ON CONFLICT (id) DO NOTHING")
            self.conn.execute(
                "INSERT INTO video_phash_jobs (id, video_id, algorithm_version,"
                " decoder_profile, duration_us, submitted_by_user_id, state, job_kind)"
                " VALUES ('p-51', 'v-51', 'stash-v1', 'default', 600000000, 'operator',"
                " 'done', 'phash') ON CONFLICT (id) DO NOTHING")
            self.conn.execute(
                "INSERT INTO video_face_decisions (job_id, phash_job_id, video_id,"
                " model_version, threshold, required_margin, level, reason, performer_id, score,"
                " score_margin, support, frames_in, frames_without_face, frames_multiple_faces,"
                " frames_small_face, frames_invalid, faces_usable, auto_gate, auto_gate_reason)"
                " VALUES ('p-51', 'p-51', 'v-51', 'arcface-v1', 0.35, 0.05, 'auto',"
                " 'auto_match', NULL, 0.61, 0.11, 4, 12, 1, 0, 0, 0, 11, 'would_apply',"
                " 'shadow_simulated')")
            self.conn.execute(
                "UPDATE face_cast_settings SET auto_mode = 'shadow', updated_by = 'operator'"
                " WHERE id = 1")
            self.conn.execute(
                "INSERT INTO system_schedules (id, name, cron_expression, enabled, revision)"
                " VALUES ('phash-generation', 'pHash generation', '0 3 * * *', true, 5)"
                " ON CONFLICT (id) DO UPDATE SET enabled = true,"
                " cron_expression = '0 3 * * *', revision = 5")

    def test_migration_0051_upgrades_a_0050_database_and_keeps_the_install(self):
        """0.8.2 → 0.8.3 adds history tables and leaves every measurement alone."""
        self._a_0050_database()
        self._seed_a_0050_install()
        self.assertNotIn("backup_verification_history", db.table_names(self.conn))
        before = schema_snapshot(self.conn)

        applied = apply_migrations(self.conn)

        self.assertEqual([m.version for m in applied], chain_from(51))
        self.assertEqual(apply_migrations(self.conn), [], "a second run has nothing to do")
        self.assertEqual(get_migration_status(self.conn).current_version, HEAD)
        self.assertIn("backup_verification_history", db.table_names(self.conn))
        self.assertIn("backup_restore_test_history", db.table_names(self.conn))
        self.assertEqual(
            self.conn.execute(
                "SELECT enabled, cron_expression, revision FROM system_schedules"
                " WHERE id = 'phash-generation'").fetchone(),
            (True, "0 3 * * *", 5),
            "0051 must not rewrite a schedule a person edited",
        )
        self.assertEqual(
            self.conn.execute(
                "SELECT auto_mode, updated_by FROM face_cast_settings WHERE id = 1").fetchone(),
            ("shadow", "operator"),
            "0051 must not touch the face-cast settings",
        )
        self.assertEqual(
            self.conn.execute(
                "SELECT auto_gate, auto_gate_reason, performer_id FROM video_face_decisions"
                " WHERE job_id = 'p-51'").fetchone(),
            ("would_apply", "shadow_simulated", None),
            "the SHADOW verdict row survives the upgrade",
        )
        self.assertEqual(
            self.conn.execute(
                "SELECT performers::text FROM videos WHERE id = 'v-51'").fetchone()[0],
            '[\"Manual Choice\"]',
        )
        after = schema_snapshot(self.conn)
        added = {row for row in after if row not in before}
        self.assertTrue(
            any(row[1].startswith("backup_verification_history.") for row in added),
            "0051 must create the verification history columns",
        )
        self.assertTrue(
            any(row[1].startswith("backup_restore_test_history.") for row in added),
            "0051 must create the restore-test history columns",
        )
        # The one object 0051 rewrites on purpose is the schedule id CHECK: it has to
        # accept 'backup-restore-test'. Nothing else may disappear.
        removed = {row for row in before
                   if row not in after and row[1] != "system_schedules_id_check"}
        self.assertEqual(removed, set(), "0051 must not drop or rewrite another object")

    def test_0051_reapplies_cleanly_after_a_rollback_pruned_it(self):
        """0.8.2 keeps the tables but forgets the stamp; the upgrade must survive."""
        recreate_database(self.conn)
        self.addCleanup(recreate_database, self.conn)
        with self.conn:
            self.conn.execute(
                "INSERT INTO backup_verification_history (filename, version_token,"
                " archive_size_bytes, archive_sha256, checksum_status, archive_status,"
                " verified_ok, trigger_source)"
                " VALUES ('adulthub-job-x.dump.gz', 'tok', 10, 'sha', 'valid', 'valid',"
                " true, 'manual')")
        before = schema_snapshot(self.conn)
        with self.conn:
            self.conn.execute(
                f"DELETE FROM {SCHEMA_MIGRATIONS_TABLE} WHERE version IN ({chain_sql(51)})")
        self.assertEqual(get_migration_status(self.conn).current_version, 50)

        applied = apply_migrations(self.conn)

        self.assertEqual([m.version for m in applied], chain_from(51))
        self.assertEqual(schema_snapshot(self.conn), before,
                         "re-applying 0051 must not change the schema")
        self.assertEqual(
            self.conn.execute(
                "SELECT count(*) FROM backup_verification_history").fetchone()[0],
            1,
            "re-applying 0051 must not empty the history",
        )

    def test_migration_0017_normalizes_channel_aliases_and_clears_historical_denials(self):
        _drop_everything(self.conn)
        self.addCleanup(recreate_database, self.conn)
        with mock.patch("common.migrations.runner.MIGRATIONS", tuple(m for m in MIGRATIONS if m.version < 17)):
            pre_applied = apply_migrations(self.conn)
            self.assertEqual(pre_applied[-1].version, 16)

        with self.conn:
            self.conn.execute(
                "INSERT INTO telegram_accounts (account_id, label, enabled, session_file) "
                "VALUES ('acc_a', 'A', true, '/tmp/a.session'), ('acc_b', 'B', true, '/tmp/b.session')"
            )
            self.conn.execute(
                "INSERT INTO telegram_account_channels "
                "(account_id, channel_id, access_status, last_checked_at, error_detail) VALUES "
                "('acc_a', '-1001618765010', 'no_access', '2026-11-28 10:00:00+00', 'Could not find the input entity'), "
                "('acc_a', '1618765010', 'accessible', '2026-11-27 10:00:00+00', ''), "
                "('acc_b', '-1001618765010', 'inaccessible', '2026-11-28 11:00:00+00', 'ChannelPrivateError'), "
                "('acc_b', '-100999888777', 'accessible', '2026-11-28 12:00:00+00', '')"
            )

        with mock.patch("common.migrations.runner.MIGRATIONS", tuple(m for m in MIGRATIONS if m.version <= 17)):
            applied = apply_migrations(self.conn)
        self.assertEqual([m.version for m in applied], [17])

        rows = self.conn.execute(
            "SELECT account_id, channel_id, access_status, reason_code, recheck_required "
            "FROM telegram_account_channels ORDER BY account_id, channel_id"
        ).fetchall()
        self.assertEqual(
            rows,
            [
                ("acc_a", "1618765010", "unknown", "legacy_unverified_denial", True),
                ("acc_b", "1618765010", "unknown", "legacy_unverified_denial", True),
                ("acc_b", "999888777", "accessible", "", False),
            ],
        )
        self.assertIn("telegram_channel_access", db.table_names(self.conn))

    def test_migration_0023_registers_posters_by_their_artwork_path(self):
        """A legacy stream anchor names the same item as its sibling poster."""
        _drop_everything(self.conn)
        self.addCleanup(recreate_database, self.conn)
        with mock.patch("common.migrations.runner.MIGRATIONS", tuple(m for m in MIGRATIONS if m.version < 23)):
            pre_applied = apply_migrations(self.conn)
            self.assertEqual(pre_applied[-1].version, 22)

        with self.conn:
            self.conn.execute(
                "INSERT INTO videos (id, provider, title, duration) VALUES "
                "('telegram:a:1:1', 'telegram', 'One', 600), ('telegram:a:2:2', 'telegram', 'Two', 600), "
                "('telegram:a:3:3', 'telegram', 'Three', 600)"
            )
            self.conn.execute(
                "INSERT INTO synced_files (file_path, video_id, category, created_at) VALUES "
                "('telegram [a_1_1-hash].strm', 'telegram:a:1:1', '', to_timestamp(1)), "
                "('telegram [a_2_2-hash].strm', 'telegram:a:2:2', '', to_timestamp(2)), "
                "('telegram [a_2_2-hash].jpg', 'telegram:a:2:2', '', to_timestamp(3)), "
                "('telegram [a_3_3-hash].jpg', 'telegram:a:3:3', '', to_timestamp(4))"
            )

        with mock.patch("common.migrations.runner.MIGRATIONS", tuple(m for m in MIGRATIONS if m.version <= 23)):
            applied = apply_migrations(self.conn)
        self.assertEqual([m.version for m in applied], [23])

        rows = self.conn.execute(
            "SELECT file_path, video_id FROM synced_files ORDER BY file_path"
        ).fetchall()
        self.assertEqual(
            rows,
            [
                ("telegram [a_1_1-hash].jpg", "telegram:a:1:1"),
                ("telegram [a_2_2-hash].jpg", "telegram:a:2:2"),
                ("telegram [a_3_3-hash].jpg", "telegram:a:3:3"),
            ],
        )
        # Idempotent: a second run finds no anchors left.
        with mock.patch("common.migrations.runner.MIGRATIONS", tuple(m for m in MIGRATIONS if m.version <= 23)):
            self.assertEqual(apply_migrations(self.conn), [])

    def test_a_new_migration_takes_over_a_number_the_removed_chain_held(self):
        recreate_database(self.conn)
        self.addCleanup(recreate_database, self.conn)
        with self.conn:
            self.conn.execute("DELETE FROM schema_migrations WHERE version=18")
            self.conn.execute("DROP INDEX idx_videos_normalized_title_trgm")
            _record(self.conn, 18, "0018_admin_operation_plans")

        applied = apply_migrations(self.conn)

        self.assertEqual([record.version for record in applied], [18])
        self.assertEqual(applied[0].name, "0018_catalog_name_search")
        self.assertIsNotNone(self.conn.execute(
            "SELECT to_regclass('public.idx_videos_normalized_title_trgm')"
        ).fetchone()[0])

    def test_catalog_sort_indexes_exist_after_the_chain(self):
        recreate_database(self.conn)
        names = {row[0] for row in self.conn.execute(
            "SELECT indexname FROM pg_indexes WHERE tablename='videos'").fetchall()}
        self.assertIn("idx_videos_client_latest", names)
        self.assertIn("idx_videos_client_duration", names)

    def test_catalog_sort_index_migration_is_idempotent(self):
        recreate_database(self.conn)
        with self.conn:
            catalog_sort_indexes.apply(self.conn)
        with self.conn:
            catalog_sort_indexes.apply(self.conn)

    def test_database_with_tables_and_no_history_is_refused(self):
        # A pre-0.6.0 database, or one that lost schema_migrations, must not be
        # stamped as current: the numbered chain it needs no longer exists.
        _drop_everything(self.conn)
        self.addCleanup(recreate_database, self.conn)
        with self.conn:
            self.conn.execute("CREATE TABLE videos (id text PRIMARY KEY)")

        with self.assertRaisesRegex(RuntimeError, "predates the 0.6.0 squash"):
            get_migration_status(self.conn)
        with self.assertRaisesRegex(RuntimeError, "predates the 0.6.0 squash"):
            apply_migrations(self.conn)
        # Nothing but the hand-made probe and the bookkeeping table survives.
        self.assertEqual(
            sorted(db.table_names(self.conn)),
            ["schema_migrations", "videos"],
        )

    def test_database_with_old_history_but_no_baseline_is_refused(self):
        _drop_everything(self.conn)
        self.addCleanup(recreate_database, self.conn)
        with self.conn:
            self.conn.execute("CREATE TABLE videos (id text PRIMARY KEY)")
            ensure_schema_migrations_table(self.conn)
            _record(self.conn, 40, "0040_performer_profile_overrides")

        with self.assertRaisesRegex(RuntimeError, "predates the 0.6.0 squash"):
            apply_migrations(self.conn)
        self.assertEqual(
            [row[0] for row in self.conn.execute(
                f"SELECT version FROM {SCHEMA_MIGRATIONS_TABLE}").fetchall()],
            [40],
        )

    def test_recorded_baseline_without_tables_rebuilds_the_schema(self):
        # A stale history row is metadata, not a promise: a dropped schema is
        # recreated rather than reported as up to date.
        _drop_everything(self.conn)
        self.addCleanup(recreate_database, self.conn)
        ensure_schema_migrations_table(self.conn)
        with self.conn:
            for migration in MIGRATIONS:
                _record(self.conn, migration.version, migration.name)

        self.assertTrue(get_migration_status(self.conn).is_up_to_date)
        self.assertEqual(recreate_database(self.conn)[0].version, 1)
        self.assertIn("videos", db.table_names(self.conn))


class TestMigrationRecoverability(PgTestCase):
    """A failing statement must leave the schema at the last committed state."""

    def test_failed_migration_does_not_corrupt_schema(self):
        _drop_everything(self.conn)
        self.addCleanup(recreate_database, self.conn)
        ensure_schema_migrations_table(self.conn)
        with self.conn:
            baseline.apply(self.conn)
            _record(self.conn, baseline.version, baseline.name)
        snapshot_before = schema_snapshot(self.conn)

        try:
            with self.conn:
                self.conn.execute("CREATE TABLE _test_rollback_probe (x int)")
                raise RuntimeError("simulated migration failure")
        except RuntimeError:
            pass

        self.assertEqual(snapshot_before, schema_snapshot(self.conn))
        self.assertNotIn("_test_rollback_probe", db.table_names(self.conn))

    def test_idempotent_apply_does_not_alter_schema(self):
        _drop_everything(self.conn)
        self.addCleanup(recreate_database, self.conn)
        ensure_schema_migrations_table(self.conn)
        apply_migrations(self.conn)
        snapshot_before = schema_snapshot(self.conn)

        apply_migrations(self.conn)

        self.assertEqual(snapshot_before, schema_snapshot(self.conn))


if __name__ == "__main__":
    unittest.main()
