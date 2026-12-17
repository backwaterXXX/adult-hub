"""Migration 0051: backup verification/restore history and weekly restore-test id.

Additive migration integrated after 0050_face_decision_auto_gate (0.8.2). It only
adds two history tables, their indexes and the ``backup-restore-test`` id to the
schedule check, so a 0.8.2 database upgrades in place and a database rolled back to
0.8.2 keeps working because the old code never reads these objects.
"""

from __future__ import annotations

from typing import Any

from common.migrations.base import Migration

STATEMENTS = (
    "ALTER TABLE public.system_schedules DROP CONSTRAINT IF EXISTS system_schedules_id_check",
    "ALTER TABLE public.system_schedules ADD CONSTRAINT system_schedules_id_check "
    "CHECK (id = ANY (ARRAY['library-sync','database-backup','artwork-generation',"
    "'scene-fingerprints','phash-generation','catalog-audit','catalog-automation',"
    "'backup-restore-test']::text[]))",
    """
    CREATE TABLE IF NOT EXISTS public.backup_verification_history (
        id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        filename text NOT NULL,
        version_token text NOT NULL,
        archive_size_bytes bigint NOT NULL,
        archive_sha256 text NOT NULL,
        checksum_status text NOT NULL,
        archive_status text NOT NULL,
        verified_ok boolean NOT NULL,
        failure_code text,
        trigger_source text DEFAULT 'manual' NOT NULL,
        verified_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS public.backup_restore_test_history (
        id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        job_id text NOT NULL UNIQUE,
        filename text NOT NULL,
        version_token text NOT NULL,
        archive_sha256 text,
        outcome text NOT NULL,
        failure_code text,
        cleanup_failed boolean DEFAULT false NOT NULL,
        duration_ms integer DEFAULT 0 NOT NULL,
        catalog_rows bigint,
        schema_version integer,
        validation jsonb DEFAULT '{}'::jsonb NOT NULL,
        trigger_source text DEFAULT 'manual' NOT NULL,
        started_at timestamp with time zone NOT NULL,
        finished_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_backup_verification_history_file "
    "ON public.backup_verification_history (filename, verified_at DESC, id DESC)",
    "CREATE INDEX IF NOT EXISTS idx_backup_restore_test_history_file "
    "ON public.backup_restore_test_history (filename, finished_at DESC, id DESC)",
    "CREATE INDEX IF NOT EXISTS idx_backup_restore_test_history_outcome "
    "ON public.backup_restore_test_history (outcome, finished_at DESC)",
)


def apply(conn: Any, **_kwargs) -> None:
    for statement in STATEMENTS:
        conn.execute(statement)


migration = Migration(
    version=51,
    name="0051_backup_recovery_history",
    description="Add backup verification/restore history and the weekly restore-test schedule id",
    apply_fn=apply,
)
