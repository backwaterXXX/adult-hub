"""Migration 0056: the reversible auto-cast pilot (A58).

The gate audit (raport-face-auto-gate-2412) found four things a production pilot
needs that v0.8.16 lacks, all fixed here without touching any live flag:

1. ``face_cast_decisions_audit.job_id`` cascaded from ``video_phash_jobs``, so a
   forced pHash regeneration deleted the audit row and with it the operator's
   only undo trail. The cascade is dropped: the audit outlives its job (it still
   cascades from ``videos``, which is the movie deletion policy, unchanged).
2. No hard cap on successful auto-applies. Three columns on the single settings
   row define the pilot: ``pilot_enabled`` (default false - enabling stays an
   explicit, event-logged operator act), ``pilot_max_applies`` and
   ``pilot_applied_count``. The write path reserves quota with a conditional
   UPDATE, so parallel workers and job retries can never race past the cap, and
   a CHECK makes ``pilot_enabled`` without an explicit ``pilot_max_applies``
   unrepresentable even to raw SQL.
3. No identity-free rejection telemetry. ``face_cast_rejection_counters`` maps a
   gate reason code to a count - the table cannot hold a name or a film id by
   construction, so it is safe to keep while the per-decision audit keeps its own
   retention.
4. The counters are maintained only while ``pilot_enabled`` is true, so a
   database that never runs the pilot sees no new writes at all.

Version 0056 is deliberate: 0055 is the parallel Stage 6 guard migration.
"""

from __future__ import annotations

from typing import Any

from common.migrations.base import Migration

STATEMENTS: tuple[str, ...] = (
    # 1. Audit durability: the audit must outlive a forced pHash regeneration.
    "ALTER TABLE public.face_cast_decisions_audit"
    " DROP CONSTRAINT IF EXISTS face_cast_decisions_audit_job_id_fkey",
    # Belt and braces: drop the job FK under any name, so a database whose
    # constraint was renamed still loses the cascade. The video FK stays.
    """
    DO $$
    DECLARE
        constraint_name text;
    BEGIN
        FOR constraint_name IN
            SELECT con.conname FROM pg_constraint con
            WHERE con.conrelid = 'public.face_cast_decisions_audit'::regclass
              AND con.contype = 'f'
              AND con.confrelid = 'public.video_phash_jobs'::regclass
        LOOP
            EXECUTE format('ALTER TABLE public.face_cast_decisions_audit'
                           ' DROP CONSTRAINT %I', constraint_name);
        END LOOP;
    END $$;
    """,
    # 2. Pilot config and quota on the single settings row.
    "ALTER TABLE public.face_cast_settings"
    " ADD COLUMN IF NOT EXISTS pilot_enabled boolean NOT NULL DEFAULT false",
    "ALTER TABLE public.face_cast_settings"
    " ADD COLUMN IF NOT EXISTS pilot_max_applies integer",
    "ALTER TABLE public.face_cast_settings"
    " ADD COLUMN IF NOT EXISTS pilot_applied_count integer NOT NULL DEFAULT 0",
    # The names match what the squashed baseline's inline column CHECKs get, so
    # an upgraded and a freshly created database end up with identical schemas.
    "ALTER TABLE public.face_cast_settings"
    " DROP CONSTRAINT IF EXISTS face_cast_settings_pilot_max_applies_check",
    "ALTER TABLE public.face_cast_settings"
    " ADD CONSTRAINT face_cast_settings_pilot_max_applies_check"
    " CHECK (pilot_max_applies IS NULL OR pilot_max_applies >= 0)",
    "ALTER TABLE public.face_cast_settings"
    " DROP CONSTRAINT IF EXISTS face_cast_settings_pilot_applied_count_check",
    "ALTER TABLE public.face_cast_settings"
    " ADD CONSTRAINT face_cast_settings_pilot_applied_count_check"
    " CHECK (pilot_applied_count >= 0)",
    # The API and CLI validate this too, but the invariant "enabled implies an
    # explicit cap" must survive raw SQL as well, because consume_apply_quota
    # counts against the cap and a NULL cap with pilot_enabled=true would
    # silently mean "uncapped".
    "ALTER TABLE public.face_cast_settings"
    " DROP CONSTRAINT IF EXISTS face_cast_settings_pilot_enabled_requires_cap_check",
    "ALTER TABLE public.face_cast_settings"
    " ADD CONSTRAINT face_cast_settings_pilot_enabled_requires_cap_check"
    " CHECK (NOT pilot_enabled OR pilot_max_applies IS NOT NULL)",
    # 3. Identity-free rejection telemetry. Reason codes mirror
    # common.video_face_decisions.gate_reason_code: lowercase snake case only.
    """
    CREATE TABLE IF NOT EXISTS public.face_cast_rejection_counters (
        reason text PRIMARY KEY
            CHECK (reason ~ '^[a-z0-9_]{1,64}$'),
        count bigint NOT NULL DEFAULT 0 CHECK (count >= 0),
        updated_at timestamp with time zone NOT NULL DEFAULT CURRENT_TIMESTAMP
    )
    """,
)


def apply(conn: Any, **_kwargs) -> None:
    for statement in STATEMENTS:
        conn.execute(statement)


migration = Migration(
    version=56,
    name="0056_face_cast_pilot",
    description="Durable auto-cast audit, pilot quota columns, and identity-free rejection counters",
    apply_fn=apply,
)
