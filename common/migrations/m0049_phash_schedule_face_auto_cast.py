"""Migration 0049: scheduled pHash face-analysis metadata, opt-in eligibility, and auto-cast audit."""

from __future__ import annotations

from typing import Any

from common.migrations.base import Migration

STATEMENTS: tuple[str, ...] = (
    "ALTER TABLE public.video_phash_jobs ADD COLUMN IF NOT EXISTS source_kind text NOT NULL DEFAULT 'queue'",
    "ALTER TABLE public.video_phash_jobs ADD COLUMN IF NOT EXISTS run_id text",
    "CREATE INDEX IF NOT EXISTS video_phash_jobs_source_idx ON public.video_phash_jobs (source_kind, created_at DESC)",
    "ALTER TABLE public.video_face_analysis_jobs ADD COLUMN IF NOT EXISTS source_kind text NOT NULL DEFAULT 'queue'",
    "ALTER TABLE public.video_face_analysis_jobs ADD COLUMN IF NOT EXISTS run_id text",
    "ALTER TABLE public.video_face_analysis_jobs ADD COLUMN IF NOT EXISTS trigger_mode text NOT NULL DEFAULT 'queue'",
    "CREATE INDEX IF NOT EXISTS video_face_analysis_jobs_source_idx ON public.video_face_analysis_jobs (source_kind, created_at DESC)",
    "CREATE INDEX IF NOT EXISTS video_face_analysis_jobs_run_idx ON public.video_face_analysis_jobs (run_id, state) WHERE run_id IS NOT NULL",
    """
    CREATE TABLE IF NOT EXISTS public.face_cast_eligible_performers (
        performer_id text PRIMARY KEY REFERENCES public.performer_catalog(id) ON DELETE CASCADE,
        opt_in_enabled boolean NOT NULL DEFAULT false,
        adult_verified boolean NOT NULL DEFAULT false,
        verification_note text,
        verified_by text,
        verified_at timestamp with time zone,
        revoked_at timestamp with time zone,
        revoked_by text,
        updated_at timestamp with time zone NOT NULL DEFAULT CURRENT_TIMESTAMP,
        updated_by text
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS public.face_cast_eligible_sources (
        source_key text PRIMARY KEY,
        source_kind text NOT NULL CHECK (source_kind = ANY (ARRAY['channel'::text, 'video'::text])),
        source_value text NOT NULL,
        opt_in_enabled boolean NOT NULL DEFAULT false,
        adult_verified boolean NOT NULL DEFAULT false,
        allow_without_existing_cast boolean NOT NULL DEFAULT true,
        verification_note text,
        verified_by text,
        verified_at timestamp with time zone,
        revoked_at timestamp with time zone,
        revoked_by text,
        updated_at timestamp with time zone NOT NULL DEFAULT CURRENT_TIMESTAMP,
        updated_by text
    )
    """,
    "CREATE INDEX IF NOT EXISTS face_cast_eligible_sources_kind_idx ON public.face_cast_eligible_sources (source_kind, source_value)",
    """
    CREATE TABLE IF NOT EXISTS public.face_cast_settings (
        id integer PRIMARY KEY CHECK (id = 1),
        schedule_analysis_enabled boolean NOT NULL DEFAULT false,
        auto_apply_enabled boolean NOT NULL DEFAULT false,
        auto_mode text NOT NULL DEFAULT 'off' CHECK (auto_mode = ANY (ARRAY['off'::text, 'shadow'::text, 'auto'::text])),
        updated_at timestamp with time zone NOT NULL DEFAULT CURRENT_TIMESTAMP,
        updated_by text
    )
    """,
    """
    INSERT INTO public.face_cast_settings (id, schedule_analysis_enabled, auto_apply_enabled, auto_mode)
    VALUES (1, false, false, 'off')
    ON CONFLICT (id) DO NOTHING
    """,
    """
    CREATE TABLE IF NOT EXISTS public.face_cast_setting_events (
        event_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        actor text NOT NULL,
        before_settings jsonb NOT NULL DEFAULT '{}'::jsonb,
        after_settings jsonb NOT NULL DEFAULT '{}'::jsonb,
        reason text,
        created_at timestamp with time zone NOT NULL DEFAULT CURRENT_TIMESTAMP
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS public.face_cast_decisions_audit (
        decision_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        batch_id text NOT NULL,
        job_id text NOT NULL REFERENCES public.video_phash_jobs(id) ON DELETE CASCADE,
        video_id text NOT NULL REFERENCES public.videos(id) ON DELETE CASCADE,
        performer_id text NOT NULL,
        performer_name text NOT NULL,
        source_kind text NOT NULL DEFAULT 'queue',
        run_id text,
        mode text NOT NULL CHECK (mode = ANY (ARRAY['off'::text, 'shadow'::text, 'auto'::text])),
        outcome text NOT NULL CHECK (outcome = ANY (ARRAY[
            'shadow_would_apply'::text,
            'applied'::text,
            'blocked'::text,
            'already_in_cast'::text,
            'reverted'::text,
            'revert_conflict'::text,
            'failed'::text
        ])),
        reason text NOT NULL,
        rule_version text NOT NULL DEFAULT 'face-cast-v1',
        cast_before jsonb NOT NULL DEFAULT '[]'::jsonb,
        cast_after jsonb,
        added_names jsonb NOT NULL DEFAULT '[]'::jsonb,
        cast_action text,
        confirming_source text,
        source_revision text,
        phash_fingerprint text,
        model_version text,
        decided_by text NOT NULL,
        created_at timestamp with time zone NOT NULL DEFAULT CURRENT_TIMESTAMP,
        reverted_at timestamp with time zone,
        reverted_by text,
        revert_note text
    )
    """,
    "CREATE UNIQUE INDEX IF NOT EXISTS face_cast_decisions_audit_job_performer_mode_idx ON public.face_cast_decisions_audit (job_id, performer_id, mode)",
    "CREATE INDEX IF NOT EXISTS face_cast_decisions_audit_recent_idx ON public.face_cast_decisions_audit (created_at DESC, decision_id DESC)",
    "CREATE INDEX IF NOT EXISTS face_cast_decisions_audit_source_idx ON public.face_cast_decisions_audit (source_kind, created_at DESC)",
    "CREATE INDEX IF NOT EXISTS face_cast_decisions_audit_batch_idx ON public.face_cast_decisions_audit (batch_id)",
    "CREATE INDEX IF NOT EXISTS face_cast_decisions_audit_video_idx ON public.face_cast_decisions_audit (video_id, created_at DESC)",
    "CREATE INDEX IF NOT EXISTS face_cast_decisions_audit_outcome_idx ON public.face_cast_decisions_audit (outcome, created_at DESC)",
)


def apply(conn: Any, **_kwargs) -> None:
    for statement in STATEMENTS:
        conn.execute(statement)


migration = Migration(
    version=49,
    name="0049_phash_schedule_face_auto_cast",
    description="Scheduled pHash face-analysis provenance, opt-in eligibility, and reversible auto-cast audit",
    apply_fn=apply,
)
