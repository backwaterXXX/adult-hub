-- Canonical baseline schema for Adult Hub, state after the 0.6.0 squash.
--
-- This single script replaces the historical chain (legacy v1-v8, post-baseline
-- v10-v77 and the interim forward upgrades); those modules no longer exist and
-- a 0.6.0 database records exactly one row in schema_migrations (version 1,
-- name 0001_baseline). Databases still carrying older history are refused by
-- the runner instead of being upgraded in place.
--
-- Applied by common/migrations/m0001_baseline.py to a fresh database only.
-- Generated with:
--   pg_dump --schema-only --no-owner --no-privileges --no-tablespaces
-- from a database built by the full historical chain, then stripped of the
-- pg_dump preamble and the schema_migrations bookkeeping table.
-- A new schema change is a numbered migration plus the same end-state added
-- here; tests/test_migrations.py fails if this script stops matching the
-- tables the runner manages.
--
-- One deliberate deviation from raw pg_dump output: functions are declared
-- CREATE OR REPLACE, because recreate_database() drops tables and their
-- triggers but not schema-level functions, and it must stay re-runnable.

CREATE OR REPLACE FUNCTION public.adult_hub_is_text_array(value jsonb) RETURNS boolean
    LANGUAGE sql IMMUTABLE
    AS $$
            SELECT CASE WHEN jsonb_typeof(value) IS DISTINCT FROM 'array' THEN false
                ELSE NOT EXISTS (
                    SELECT 1 FROM jsonb_array_elements(value) item
                    WHERE jsonb_typeof(item) <> 'string'
                ) END
        $$;

CREATE OR REPLACE FUNCTION public.adult_hub_sync_video_performers() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
        BEGIN
            DELETE FROM video_performers WHERE video_id = NEW.id;
            INSERT INTO video_performers (video_id, performer_name, position)
            SELECT NEW.id, performer_name,
                   (row_number() OVER (ORDER BY first_position) - 1)::integer
            FROM (
                SELECT elem #>> '{}' AS performer_name, min(ordinality) AS first_position
            FROM jsonb_array_elements(COALESCE(NEW.performers, '[]'::jsonb))
                    WITH ORDINALITY AS item(elem, ordinality)
                WHERE jsonb_typeof(elem) = 'string' AND btrim(elem #>> '{}') <> ''
                GROUP BY elem #>> '{}'
            ) credits
            ORDER BY first_position;
            RETURN NEW;
        END $$;

CREATE OR REPLACE FUNCTION public.archive_video_visual_row() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
    BEGIN
      -- Monthly maintenance clears old contact sheets. Skip the archive copy in
      -- that path so retention actually frees storage instead of duplicating it.
      IF TG_OP = 'UPDATE' AND TG_TABLE_NAME = 'video_visual_signatures' THEN
        IF NEW.contact_sheet IS NULL AND OLD.contact_sheet IS NOT NULL
           AND NEW.signature IS NOT DISTINCT FROM OLD.signature
           AND NEW.source_key IS NOT DISTINCT FROM OLD.source_key
           AND NEW.algorithm_version IS NOT DISTINCT FROM OLD.algorithm_version
           AND current_setting('adult_hub.suppress_visual_archive', true) = 'on' THEN
          RETURN NEW;
        END IF;
      END IF;
      IF TG_TABLE_NAME = 'video_visual_signatures' THEN
        INSERT INTO video_visual_history(kind,record,image)
          VALUES ('signature', to_jsonb(OLD) - 'contact_sheet', OLD.contact_sheet);
      ELSE
        INSERT INTO video_visual_history(kind,record,image)
          VALUES ('comparison', to_jsonb(OLD) - 'frame_sheet', OLD.frame_sheet);
      END IF;
      IF TG_OP = 'DELETE' THEN RETURN OLD; END IF;
      RETURN NEW;
    END; $$;

CREATE OR REPLACE FUNCTION public.reject_unverified_short_video_duration() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
        BEGIN
            IF TG_OP = 'INSERT' THEN
                IF NEW.duration IS NULL OR NEW.duration < 420 THEN
                    RAISE EXCEPTION 'video duration must be known and at least 420 seconds'
                        USING ERRCODE = 'check_violation';
                END IF;
            ELSIF NEW.duration IS DISTINCT FROM OLD.duration THEN
                IF NEW.duration IS NULL OR NEW.duration < 420 THEN
                    RAISE EXCEPTION 'video duration must be known and at least 420 seconds'
                        USING ERRCODE = 'check_violation';
                END IF;
            END IF;
            RETURN NEW;
        END;
        $$;

CREATE TABLE public.admin_action_events (
    id bigint NOT NULL,
    actor_type text DEFAULT 'shared_admin'::text NOT NULL,
    method text NOT NULL,
    route text NOT NULL,
    status_code integer NOT NULL,
    outcome text NOT NULL,
    correlation_id text,
    created_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL,
    CONSTRAINT admin_action_events_actor_type_check CHECK ((actor_type = 'shared_admin'::text)),
    CONSTRAINT admin_action_events_correlation_id_check CHECK (((correlation_id IS NULL) OR (correlation_id ~ '^[a-f0-9]{32}$'::text))),
    CONSTRAINT admin_action_events_method_check CHECK ((method = ANY (ARRAY['POST'::text, 'PUT'::text, 'PATCH'::text, 'DELETE'::text]))),
    CONSTRAINT admin_action_events_outcome_check CHECK ((outcome = ANY (ARRAY['completed'::text, 'accepted'::text]))),
    CONSTRAINT admin_action_events_route_check CHECK (((length(route) >= 1) AND (length(route) <= 256))),
    CONSTRAINT admin_action_events_status_code_check CHECK (((status_code >= 100) AND (status_code <= 599)))
);

CREATE SEQUENCE public.admin_action_events_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;

ALTER SEQUENCE public.admin_action_events_id_seq OWNED BY public.admin_action_events.id;

CREATE TABLE public.admin_audit_events (
    id bigint NOT NULL,
    event_key text NOT NULL,
    actor_type text DEFAULT 'shared_admin'::text NOT NULL,
    event_type text NOT NULL,
    object_type text NOT NULL,
    object_id text NOT NULL,
    job_id text,
    changes jsonb NOT NULL,
    truncated boolean DEFAULT false NOT NULL,
    created_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL,
    CONSTRAINT admin_audit_events_actor_type_check CHECK ((actor_type = 'shared_admin'::text)),
    CONSTRAINT admin_audit_events_changes_check CHECK ((jsonb_typeof(changes) = 'object'::text)),
    CONSTRAINT admin_audit_events_event_type_check CHECK ((event_type = ANY (ARRAY['metadata_update'::text, 'source_settings_update'::text, 'admin_operation_queued'::text, 'schedule_created'::text, 'schedule_enabled'::text, 'performer_profile_update'::text]))),
    CONSTRAINT admin_audit_events_object_type_check CHECK ((object_type = ANY (ARRAY['video'::text, 'source_configuration'::text, 'operation_plan'::text, 'schedule'::text, 'performer'::text])))
);

CREATE SEQUENCE public.admin_audit_events_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;

ALTER SEQUENCE public.admin_audit_events_id_seq OWNED BY public.admin_audit_events.id;

CREATE TABLE public.admin_audit_items (
    id bigint NOT NULL,
    job_id text NOT NULL,
    video_id text,
    kind text NOT NULL,
    status text NOT NULL,
    evidence text DEFAULT ''::text NOT NULL,
    checked_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL,
    details jsonb DEFAULT '{}'::jsonb NOT NULL,
    CONSTRAINT admin_audit_items_kind_check CHECK ((kind = ANY (ARRAY['missing_stream'::text, 'catalog_reference_without_video'::text, 'unknown_mapping'::text, 'orphan_file'::text, 'missing_artwork'::text, 'missing_metadata'::text]))),
    CONSTRAINT admin_audit_items_status_check CHECK ((status = ANY (ARRAY['open'::text, 'resolved'::text])))
);

ALTER TABLE public.admin_audit_items ALTER COLUMN id ADD GENERATED ALWAYS AS IDENTITY (
    SEQUENCE NAME public.admin_audit_items_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1
);

CREATE TABLE public.admin_operation_plans (
    plan_id text NOT NULL,
    operation_type text NOT NULL,
    state text NOT NULL,
    scope jsonb NOT NULL,
    revisions jsonb NOT NULL,
    preview jsonb NOT NULL,
    result jsonb,
    created_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL,
    expires_at timestamp with time zone NOT NULL,
    consumed_at timestamp with time zone,
    CONSTRAINT admin_operation_plans_state_check CHECK ((state = ANY (ARRAY['previewed'::text, 'queued'::text, 'expired'::text])))
);

CREATE TABLE public.admin_orphan_quarantine (
    operation_id text NOT NULL,
    audit_id text NOT NULL,
    job_id text,
    state text NOT NULL,
    files jsonb NOT NULL,
    created_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL,
    updated_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL,
    CONSTRAINT admin_orphan_quarantine_state_check CHECK ((state = ANY (ARRAY['moving'::text, 'active'::text, 'restoring'::text, 'restored'::text, 'failed'::text])))
);

CREATE TABLE public.admin_quality_acknowledgements (
    id bigint NOT NULL,
    video_id text NOT NULL,
    kind text NOT NULL,
    finding_fingerprint text NOT NULL,
    source_audit_id text NOT NULL,
    source_finding_id bigint NOT NULL,
    note text NOT NULL,
    state text DEFAULT 'active'::text NOT NULL,
    created_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL,
    updated_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL,
    CONSTRAINT admin_quality_acknowledgements_finding_fingerprint_check CHECK ((finding_fingerprint ~ '^[0-9a-f]{32}$'::text)),
    CONSTRAINT admin_quality_acknowledgements_kind_check CHECK ((kind = ANY (ARRAY['missing_metadata'::text, 'missing_artwork'::text]))),
    CONSTRAINT admin_quality_acknowledgements_note_check CHECK (((length(note) >= 1) AND (length(note) <= 500))),
    CONSTRAINT admin_quality_acknowledgements_state_check CHECK ((state = ANY (ARRAY['active'::text, 'reopened'::text])))
);

ALTER TABLE public.admin_quality_acknowledgements ALTER COLUMN id ADD GENERATED ALWAYS AS IDENTITY (
    SEQUENCE NAME public.admin_quality_acknowledgements_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1
);

CREATE TABLE public.admin_schedules (
    id text NOT NULL,
    name text NOT NULL,
    action text NOT NULL,
    payload text DEFAULT '{}'::text NOT NULL,
    schedule_type text NOT NULL,
    interval_minutes integer,
    daily_at text,
    cron_expression text,
    timezone text DEFAULT 'Europe/Warsaw'::text NOT NULL,
    enabled boolean DEFAULT true NOT NULL,
    revision integer DEFAULT 1 NOT NULL,
    next_run_at timestamp with time zone,
    last_run_at timestamp with time zone,
    last_job_id text,
    last_result text,
    created_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL,
    updated_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL,
    CONSTRAINT admin_schedules_action_check CHECK ((action = ANY (ARRAY['availability_check'::text, 'availability_sweep'::text, 'consistency_audit'::text, 'metadata_quality_audit'::text, 'catalog_full_audit'::text, 'backup_create'::text, 'duplicate_reconcile'::text]))),
    CONSTRAINT admin_schedules_check CHECK ((((schedule_type = 'interval'::text) AND (interval_minutes IS NOT NULL) AND (interval_minutes >= 15) AND (interval_minutes <= 43200) AND (daily_at IS NULL) AND (cron_expression IS NULL)) OR ((schedule_type = 'daily'::text) AND (interval_minutes IS NULL) AND (daily_at IS NOT NULL) AND (daily_at ~ '^([01][0-9]|2[0-3]):[0-5][0-9]$'::text) AND (cron_expression IS NULL)) OR ((schedule_type = 'cron'::text) AND (interval_minutes IS NULL) AND (daily_at IS NULL) AND (cron_expression IS NOT NULL) AND (length(cron_expression) >= 1) AND (length(cron_expression) <= 100)))),
    CONSTRAINT admin_schedules_schedule_type_check CHECK ((schedule_type = ANY (ARRAY['interval'::text, 'daily'::text, 'cron'::text]))),
    CONSTRAINT admin_schedules_timezone_check CHECK ((timezone = 'Europe/Warsaw'::text))
);

CREATE TABLE public.system_schedule_stages (
    schedule_id text NOT NULL,
    id text NOT NULL,
    enabled boolean DEFAULT true NOT NULL,
    revision integer DEFAULT 1 NOT NULL,
    last_result text,
    last_error text,
    last_run_at timestamp with time zone,
    last_finished_at timestamp with time zone,
    updated_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL,
    CONSTRAINT system_schedule_stages_last_result_check CHECK ((last_result = ANY (ARRAY['queued'::text, 'running'::text, 'done'::text, 'failed'::text]))),
    CONSTRAINT system_schedule_stages_revision_check CHECK ((revision >= 1))
);

CREATE TABLE public.system_schedules (
    id text NOT NULL,
    name text NOT NULL,
    cron_expression text,
    legacy_interval_minutes integer,
    legacy_daily_at text,
    needs_conversion boolean DEFAULT false NOT NULL,
    enabled boolean DEFAULT true NOT NULL,
    revision integer DEFAULT 1 NOT NULL,
    next_run_at timestamp with time zone,
    last_run_at timestamp with time zone,
    last_finished_at timestamp with time zone,
    last_job_id text,
    last_result text,
    updated_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL,
    CONSTRAINT system_schedules_id_check CHECK ((id = ANY (ARRAY['library-sync'::text, 'database-backup'::text, 'artwork-generation'::text, 'scene-fingerprints'::text, 'phash-generation'::text, 'catalog-audit'::text, 'catalog-automation'::text, 'backup-restore-test'::text]))),
    CONSTRAINT system_schedules_revision_check CHECK ((revision >= 1)),
    CONSTRAINT system_schedules_check CHECK ((((cron_expression IS NOT NULL) AND (length(cron_expression) >= 1) AND (length(cron_expression) <= 100) AND (legacy_interval_minutes IS NULL) AND (legacy_daily_at IS NULL) AND (needs_conversion = false)) OR ((cron_expression IS NULL) AND (needs_conversion = true) AND (((legacy_interval_minutes IS NOT NULL) AND (legacy_interval_minutes >= 15) AND (legacy_interval_minutes <= 43200) AND (legacy_daily_at IS NULL)) OR ((legacy_interval_minutes IS NULL) AND (legacy_daily_at IS NOT NULL) AND (legacy_daily_at ~ '^([01][0-9]|2[0-3]):[0-5][0-9]$'::text))))))
);

CREATE TABLE IF NOT EXISTS public.client_users (
    id text NOT NULL,
    username text NOT NULL,
    password_hash text NOT NULL,
    is_admin boolean DEFAULT false NOT NULL,
    is_active boolean DEFAULT true NOT NULL,
    created_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL,
    updated_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL,
    CONSTRAINT client_users_pkey PRIMARY KEY (id)
);

CREATE TABLE IF NOT EXISTS public.client_user_watch_progress (
    user_id text NOT NULL,
    video_id text NOT NULL,
    position_seconds integer DEFAULT 0 NOT NULL,
    duration_seconds integer DEFAULT 0 NOT NULL,
    played_percentage double precision DEFAULT 0.0 NOT NULL,
    is_played boolean DEFAULT false NOT NULL,
    last_watched_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL,
    created_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL,
    updated_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL,
    CONSTRAINT client_user_watch_progress_pkey PRIMARY KEY (user_id, video_id),
    CONSTRAINT client_user_watch_progress_position_seconds_check CHECK ((position_seconds >= 0)),
    CONSTRAINT client_user_watch_progress_duration_seconds_check CHECK ((duration_seconds >= 0)),
    CONSTRAINT client_user_watch_progress_played_percentage_check CHECK (((played_percentage >= (0)::double precision) AND (played_percentage <= (100)::double precision))),
    CONSTRAINT client_user_watch_progress_user_id_fkey FOREIGN KEY (user_id) REFERENCES public.client_users(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS public.client_user_favorites (
    user_id text NOT NULL,
    video_id text NOT NULL,
    created_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL,
    CONSTRAINT client_user_favorites_pkey PRIMARY KEY (user_id, video_id),
    CONSTRAINT client_user_favorites_user_id_fkey FOREIGN KEY (user_id) REFERENCES public.client_users(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS public.client_user_hidden_videos (
    user_id text NOT NULL REFERENCES public.client_users(id) ON DELETE CASCADE,
    video_id text NOT NULL,
    PRIMARY KEY (user_id, video_id)
);

CREATE TABLE IF NOT EXISTS public.client_sessions (
    id text NOT NULL,
    user_id text NOT NULL,
    device_id text NOT NULL,
    device_name text DEFAULT '' NOT NULL,
    access_token_hash text NOT NULL,
    refresh_token_hash text NOT NULL,
    previous_refresh_token_hash text,
    access_expires_at timestamp with time zone NOT NULL,
    refresh_expires_at timestamp with time zone NOT NULL,
    revoked_at timestamp with time zone,
    created_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL,
    updated_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL,
    CONSTRAINT client_sessions_pkey PRIMARY KEY (id),
    CONSTRAINT client_sessions_user_id_fkey FOREIGN KEY (user_id) REFERENCES public.client_users(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS public.client_session_spent_tokens (
    session_id text NOT NULL,
    token_hash text NOT NULL,
    spent_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL,
    CONSTRAINT client_session_spent_tokens_pkey PRIMARY KEY (token_hash),
    CONSTRAINT client_session_spent_tokens_session_fkey FOREIGN KEY (session_id) REFERENCES public.client_sessions(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS public.client_playback_receivers (
    session_id text PRIMARY KEY REFERENCES public.client_sessions(id) ON DELETE CASCADE,
    name text NOT NULL,
    available_until timestamptz NOT NULL,
    busy boolean NOT NULL DEFAULT false,
    request_id uuid UNIQUE,
    sender_id text REFERENCES public.client_sessions(id) ON DELETE SET NULL,
    video_id text,
    position_seconds integer,
    request_expires_at timestamptz,
    status text CHECK (status IN ('pending', 'claimed', 'started', 'failed'))
);

CREATE TABLE IF NOT EXISTS public.client_pairing_sessions (
    id text NOT NULL,
    pairing_code text NOT NULL,
    normalized_code text NOT NULL,
    secret_hash text NOT NULL,
    device_name text DEFAULT '' NOT NULL,
    device_id text DEFAULT '' NOT NULL,
    user_id text,
    status text DEFAULT 'pending' NOT NULL,
    poll_attempts integer DEFAULT 0 NOT NULL,
    expires_at timestamp with time zone NOT NULL,
    created_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL,
    approved_at timestamp with time zone,
    exchanged_at timestamp with time zone,
    client_ip text DEFAULT '' NOT NULL,
    CONSTRAINT client_pairing_sessions_pkey PRIMARY KEY (id),
    CONSTRAINT client_pairing_sessions_status_check CHECK (status IN ('pending', 'approved', 'exchanged', 'expired', 'revoked')),
    CONSTRAINT client_pairing_sessions_user_id_fkey FOREIGN KEY (user_id) REFERENCES public.client_users(id) ON DELETE SET NULL
);

CREATE TABLE IF NOT EXISTS public.client_auth_rate_limits (
    rate_key text NOT NULL,
    window_epoch bigint NOT NULL,
    attempts integer DEFAULT 1 NOT NULL,
    CONSTRAINT client_auth_rate_limits_pkey PRIMARY KEY (rate_key, window_epoch)
);

CREATE TABLE public.dead_streams (
    video_id text NOT NULL,
    reason text,
    detected_at timestamp with time zone
);

CREATE TABLE public.diagnostic_reports (
    report_id text NOT NULL,
    ended_at timestamp with time zone NOT NULL,
    report_json text NOT NULL
);

CREATE TABLE public.diagnostic_settings (
    key text NOT NULL,
    value text NOT NULL
);

CREATE TABLE public.external_metadata_attempts (
    entity_type text NOT NULL,
    entity_key text NOT NULL,
    source text NOT NULL,
    outcome text NOT NULL,
    attempt_count integer DEFAULT 1 NOT NULL,
    error_streak integer DEFAULT 0 NOT NULL,
    last_attempt_at timestamp with time zone NOT NULL,
    next_attempt_at timestamp with time zone NOT NULL,
    last_error_code text DEFAULT ''::text NOT NULL,
    updated_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL,
    last_error_detail text DEFAULT ''::text NOT NULL,
    CONSTRAINT external_metadata_attempts_attempt_count_check CHECK ((attempt_count > 0)),
    CONSTRAINT external_metadata_attempts_entity_type_check CHECK ((entity_type = ANY (ARRAY['video'::text, 'performer'::text]))),
    CONSTRAINT external_metadata_attempts_error_streak_check CHECK ((error_streak >= 0)),
    CONSTRAINT external_metadata_attempts_outcome_check CHECK ((outcome = ANY (ARRAY['found'::text, 'no_match'::text, 'error'::text])))
);

CREATE TABLE public.meta (
    key text NOT NULL,
    value text
);

CREATE TABLE public.metadata_review_proposals (
    id bigint NOT NULL,
    video_id text NOT NULL,
    candidate_fingerprint text NOT NULL,
    changes jsonb NOT NULL,
    source text DEFAULT ''::text NOT NULL,
    external_id text DEFAULT ''::text NOT NULL,
    source_url text DEFAULT ''::text NOT NULL,
    confidence double precision DEFAULT 0 NOT NULL,
    expected_revision integer DEFAULT 0 NOT NULL,
    expected_source_fingerprint text DEFAULT ''::text NOT NULL,
    status text DEFAULT 'pending'::text NOT NULL,
    created_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL,
    reviewed_at timestamp with time zone,
    attempt_count integer DEFAULT 0 NOT NULL,
    last_attempt_at timestamp with time zone,
    next_attempt_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL,
    last_error text DEFAULT ''::text NOT NULL,
    deferred_at timestamp with time zone,
    deferred_by text,
    policy_token text DEFAULT ''::text NOT NULL,
    policy_reason text DEFAULT ''::text NOT NULL,
    policy_batch_id text,
    policy_checked_at timestamp with time zone,
    policy_history jsonb DEFAULT '[]'::jsonb NOT NULL,
    CONSTRAINT metadata_review_proposals_status_check CHECK ((status = ANY (ARRAY['pending'::text, 'accepted'::text, 'rejected'::text, 'deferred'::text]))),
    CONSTRAINT metadata_review_proposals_policy_history_check CHECK ((jsonb_typeof(policy_history) = 'array'::text))
);

CREATE SEQUENCE public.metadata_review_proposals_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;

ALTER SEQUENCE public.metadata_review_proposals_id_seq OWNED BY public.metadata_review_proposals.id;

CREATE TABLE public.performer_aliases (
    alias text NOT NULL,
    canonical text NOT NULL
);

CREATE TABLE public.performer_bio_migration_issues (
    name text NOT NULL,
    original_aliases text NOT NULL
);

CREATE TABLE public.performer_bios (
    name text NOT NULL,
    bio text DEFAULT ''::text,
    birth text DEFAULT ''::text,
    aliases jsonb DEFAULT '[]'::jsonb NOT NULL,
    updated_at timestamp with time zone,
    nationality text DEFAULT ''::text,
    stashdb_url text DEFAULT ''::text,
    pbc_url text DEFAULT ''::text,
    CONSTRAINT performer_bios_aliases_array_ck CHECK (public.adult_hub_is_text_array(aliases))
);

CREATE TABLE public.performer_catalog (
    id text NOT NULL,
    source text NOT NULL,
    source_id text NOT NULL,
    name text NOT NULL,
    updated_at timestamp with time zone,
    active boolean DEFAULT true NOT NULL,
    image_url text DEFAULT ''::text NOT NULL
);

CREATE TABLE public.performer_catalog_aliases (
    id bigint NOT NULL,
    performer_id text NOT NULL,
    alias text NOT NULL,
    normalized text NOT NULL,
    origin text NOT NULL,
    approved boolean DEFAULT true NOT NULL
);

CREATE SEQUENCE public.performer_catalog_aliases_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;

ALTER SEQUENCE public.performer_catalog_aliases_id_seq OWNED BY public.performer_catalog_aliases.id;

CREATE TABLE public.performer_photos (
    name text NOT NULL,
    thumb text DEFAULT ''::text,
    updated_at timestamp with time zone
);

CREATE TABLE public.video_cast_proposals (
    proposal_id text NOT NULL,
    video_id text NOT NULL,
    performer_id text,
    performer_name text NOT NULL,
    source text NOT NULL,
    status text DEFAULT 'pending'::text NOT NULL,
    confidence real,
    evidence jsonb DEFAULT '{}'::jsonb NOT NULL,
    note text,
    created_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL,
    updated_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL,
    decided_at timestamp with time zone,
    decided_by text,
    applied_at timestamp with time zone,
    applied_by text,
    decision_job_id text,
    CONSTRAINT video_cast_proposals_confidence_ck CHECK (((confidence IS NULL) OR ((confidence >= (0)::double precision) AND (confidence <= (1)::double precision)))),
    CONSTRAINT video_cast_proposals_decided_ck CHECK (((status = ANY (ARRAY['pending'::text, 'withdrawn'::text])) OR (decided_at IS NOT NULL))),
    CONSTRAINT video_cast_proposals_evidence_ck CHECK ((jsonb_typeof(evidence) = 'object'::text)),
    CONSTRAINT video_cast_proposals_name_ck CHECK ((btrim(performer_name) <> ''::text)),
    CONSTRAINT video_cast_proposals_source_ck CHECK ((source = ANY (ARRAY['ocr'::text, 'phash'::text, 'stashdb'::text, 'duplicate'::text, 'title'::text, 'experiment'::text, 'manual'::text]))),
    CONSTRAINT video_cast_proposals_status_ck CHECK ((status = ANY (ARRAY['pending'::text, 'approved'::text, 'rejected'::text, 'withdrawn'::text, 'skipped'::text])))
);

CREATE TABLE public.video_cast_proposal_events (
    event_id bigint NOT NULL,
    proposal_id text NOT NULL,
    action text NOT NULL,
    from_status text,
    to_status text NOT NULL,
    actor text,
    note text,
    created_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL,
    CONSTRAINT video_cast_proposal_events_action_ck CHECK ((action = ANY (ARRAY['created'::text, 'approved'::text, 'rejected'::text, 'reverted'::text, 'withdrawn'::text, 'skipped'::text]))),
    CONSTRAINT video_cast_proposal_events_to_status_ck CHECK ((to_status = ANY (ARRAY['pending'::text, 'approved'::text, 'rejected'::text, 'withdrawn'::text, 'skipped'::text])))
);

CREATE SEQUENCE public.video_cast_proposal_events_event_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;

ALTER SEQUENCE public.video_cast_proposal_events_event_id_seq OWNED BY public.video_cast_proposal_events.event_id;

CREATE TABLE public.proposal_kinds (
    kind text NOT NULL,
    subject text NOT NULL,
    apply_path text NOT NULL,
    human_only boolean DEFAULT true NOT NULL,
    payload_version integer DEFAULT 1 NOT NULL
);

CREATE TABLE public.video_proposal_events (
    event_id bigint NOT NULL,
    proposal_id text NOT NULL,
    action text NOT NULL,
    from_status text,
    to_status text NOT NULL,
    actor text,
    note text,
    at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL
);

CREATE SEQUENCE public.video_proposal_events_event_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;

ALTER SEQUENCE public.video_proposal_events_event_id_seq OWNED BY public.video_proposal_events.event_id;

CREATE TABLE public.video_proposals (
    proposal_id text NOT NULL,
    kind text NOT NULL,
    video_id text,
    performer_id text,
    source text NOT NULL,
    source_ref text,
    payload jsonb DEFAULT '{}'::jsonb NOT NULL,
    evidence jsonb DEFAULT '{}'::jsonb NOT NULL,
    confidence real,
    status text DEFAULT 'pending'::text NOT NULL,
    dedupe_key text NOT NULL,
    created_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL,
    updated_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL,
    decided_at timestamp with time zone,
    decided_by text,
    applied_at timestamp with time zone,
    applied_by text,
    superseded_by text,
    CONSTRAINT video_proposals_status_ck CHECK ((status = ANY (ARRAY['pending'::text, 'approved'::text, 'rejected'::text, 'skipped'::text, 'withdrawn'::text, 'superseded'::text])))
);

CREATE TABLE public.video_face_analysis_jobs (
    job_id text NOT NULL,
    video_id text NOT NULL,
    frames_dir text NOT NULL,
    state text DEFAULT 'queued'::text NOT NULL,
    attempts integer DEFAULT 0 NOT NULL,
    model_version text,
    level text,
    reason text,
    error text,
    created_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL,
    updated_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL,
    started_at timestamp with time zone,
    finished_at timestamp with time zone,
    source_kind text DEFAULT 'queue'::text NOT NULL,
    run_id text,
    trigger_mode text DEFAULT 'queue'::text NOT NULL,
    available_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL,
    CONSTRAINT video_face_analysis_jobs_state_ck CHECK ((state = ANY (ARRAY['queued'::text, 'processing'::text, 'done'::text, 'failed'::text, 'skipped'::text])))
);

CREATE TABLE public.performer_merge_journal (
    merge_id text NOT NULL,
    plan_id text,
    alias text NOT NULL,
    canonical text NOT NULL,
    actor text,
    payload jsonb NOT NULL,
    created_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL,
    undone_at timestamp with time zone,
    undone_by text,
    undo_report jsonb,
    CONSTRAINT performer_merge_journal_payload_ck CHECK ((jsonb_typeof(payload) = 'object'::text))
);

CREATE TABLE public.performer_identity_links (
    link_id bigint NOT NULL,
    left_performer_id text NOT NULL,
    right_performer_id text NOT NULL,
    provider_pair text NOT NULL,
    evidence_kind text NOT NULL,
    polarity text DEFAULT 'supports' NOT NULL,
    status text DEFAULT 'proposed' NOT NULL,
    origin_table text NOT NULL,
    origin_key text NOT NULL,
    assertion_sha256 text NOT NULL,
    actor text,
    note text DEFAULT ''::text NOT NULL,
    confirmed_at timestamp with time zone,
    retracted_at timestamp with time zone,
    created_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL,
    CONSTRAINT performer_identity_links_pkey PRIMARY KEY (link_id),
    CONSTRAINT performer_identity_links_pair_ck CHECK ((left_performer_id < right_performer_id)),
    CONSTRAINT performer_identity_links_provider_pair_ck CHECK ((provider_pair ~ '^[a-z]+\|[a-z]+$'::text)),
    CONSTRAINT performer_identity_links_evidence_ck CHECK ((evidence_kind = ANY (ARRAY['scene_co_credit'::text, 'profile_backlink_id'::text, 'operator_decision'::text, 'shared_provider_person_ref'::text]))),
    CONSTRAINT performer_identity_links_polarity_ck CHECK ((polarity = ANY (ARRAY['supports'::text, 'contradicts'::text]))),
    CONSTRAINT performer_identity_links_status_ck CHECK ((status = ANY (ARRAY['proposed'::text, 'confirmed'::text, 'retracted'::text]))),
    CONSTRAINT performer_identity_links_origin_ck CHECK ((btrim(origin_table) <> ''::text AND btrim(origin_key) <> ''::text)),
    CONSTRAINT performer_identity_links_sha_ck CHECK ((assertion_sha256 ~ '^[0-9a-f]{64}$'::text)),
    CONSTRAINT performer_identity_links_confirm_ck CHECK ((((status = 'confirmed'::text) AND (confirmed_at IS NOT NULL) AND (btrim(coalesce(actor, ''::text)) <> ''::text)) OR (status <> 'confirmed'::text))),
    CONSTRAINT performer_identity_links_retract_ck CHECK ((((status = 'retracted'::text) AND (retracted_at IS NOT NULL)) OR (status <> 'retracted'::text)))
);

ALTER TABLE ONLY public.performer_identity_links ALTER COLUMN link_id ADD GENERATED ALWAYS AS IDENTITY (
    SEQUENCE NAME public.performer_identity_links_link_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1
);

CREATE UNIQUE INDEX performer_identity_links_live_pair ON public.performer_identity_links USING btree (left_performer_id, right_performer_id, polarity) WHERE (status <> 'retracted'::text);
CREATE INDEX performer_identity_links_left ON public.performer_identity_links USING btree (left_performer_id);
CREATE INDEX performer_identity_links_right ON public.performer_identity_links USING btree (right_performer_id);

CREATE TABLE public.video_face_decisions (
    job_id text NOT NULL,
    video_id text NOT NULL,
    model_version text NOT NULL,
    threshold real NOT NULL,
    required_margin real NOT NULL,
    level text NOT NULL,
    reason text NOT NULL,
    performer_id text,
    score real,
    score_margin real,
    support smallint NOT NULL,
    frames_in smallint NOT NULL,
    frames_without_face smallint NOT NULL,
    frames_multiple_faces smallint NOT NULL,
    frames_small_face smallint NOT NULL,
    frames_invalid smallint NOT NULL,
    faces_usable smallint NOT NULL,
    created_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL,
    auto_gate text,
    auto_gate_reason text,
    phash_job_id text,
    analysis_job_id text,
    run_token text,
    CONSTRAINT video_face_decisions_auto_gate_ck CHECK (((auto_gate IS NULL) OR (auto_gate = ANY (ARRAY['would_apply'::text, 'already_in_cast'::text, 'blocked'::text, 'failed'::text])))),
    CONSTRAINT video_face_decisions_auto_gate_reason_ck CHECK (((auto_gate_reason IS NULL) OR (auto_gate_reason ~ '^[a-z0-9_]{1,64}$'::text))),
    CONSTRAINT video_face_decisions_level_ck CHECK ((level = ANY (ARRAY['auto'::text, 'candidate'::text, 'no_result'::text]))),
    CONSTRAINT video_face_decisions_reason_ck CHECK ((btrim(reason) <> ''::text)),
    CONSTRAINT video_face_decisions_threshold_ck CHECK (((threshold > (0)::double precision) AND (threshold <= (1)::double precision))),
    CONSTRAINT video_face_decisions_margin_ck CHECK (((required_margin >= (0)::double precision) AND (required_margin <= (1)::double precision))),
    CONSTRAINT video_face_decisions_support_ck CHECK ((support >= 0)),
    CONSTRAINT video_face_decisions_frames_ck CHECK (((frames_in >= 0) AND (frames_without_face >= 0) AND (frames_multiple_faces >= 0) AND (frames_small_face >= 0) AND (frames_invalid >= 0) AND (faces_usable >= 0))),
    CONSTRAINT video_face_decisions_score_ck CHECK (((score IS NULL) OR (score >= ('-1'::integer)::double precision AND score <= (1)::double precision))),
    CONSTRAINT video_face_decisions_parent_ck CHECK ((num_nonnulls(phash_job_id, analysis_job_id) = 1)),
    CONSTRAINT video_face_decisions_parent_job_ck CHECK ((coalesce(phash_job_id, analysis_job_id) = job_id)),
    CONSTRAINT video_face_decisions_run_token_ck CHECK (((run_token IS NULL) OR (run_token ~ '^[0-9a-f]{8}[0-9a-f]{8,32}$'::text)))
);

CREATE TABLE public.performer_lookalike_audits (
    audit_key text DEFAULT 'latest'::text NOT NULL,
    CONSTRAINT performer_lookalike_audits_pkey PRIMARY KEY (audit_key),
    computed_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL,
    gallery_count integer NOT NULL,
    group_count integer NOT NULL,
    member_count integer NOT NULL,
    centroid_threshold real NOT NULL,
    individual_threshold real NOT NULL,
    CONSTRAINT performer_lookalike_audits_gallery_count_ck CHECK ((gallery_count >= 0)),
    CONSTRAINT performer_lookalike_audits_group_count_ck CHECK ((group_count >= 0)),
    CONSTRAINT performer_lookalike_audits_key_ck CHECK ((audit_key = 'latest'::text)),
    CONSTRAINT performer_lookalike_audits_member_count_ck CHECK ((member_count >= 0))
);

CREATE TABLE public.performer_lookalike_exclusions (
    performer_id text NOT NULL,
    group_label text NOT NULL,
    reasons text[] DEFAULT '{}'::text[] NOT NULL,
    CONSTRAINT performer_lookalike_exclusions_group_ck CHECK ((btrim(group_label) <> ''::text))
);

CREATE TABLE public.performer_reference_images (
    performer_id text NOT NULL,
    source text NOT NULL,
    source_person_id text NOT NULL,
    source_image_key text NOT NULL,
    source_url text NOT NULL,
    content_sha256 text,
    local_path text,
    face_count smallint,
    processed_model_version text,
    processed_at timestamp with time zone,
    active boolean DEFAULT true NOT NULL,
    last_seen_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL,
    created_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL,
    updated_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL,
    CONSTRAINT performer_reference_images_source_ck CHECK ((source = ANY (ARRAY['stashdb'::text, 'theporndb'::text]))),
    CONSTRAINT performer_reference_images_source_person_ck CHECK ((btrim(source_person_id) <> ''::text)),
    CONSTRAINT performer_reference_images_key_ck CHECK ((source_image_key ~ '^[0-9a-f]{64}$'::text)),
    CONSTRAINT performer_reference_images_url_ck CHECK ((source_url ~ '^https://'::text)),
    CONSTRAINT performer_reference_images_content_sha256_ck CHECK (((content_sha256 IS NULL) OR (content_sha256 ~ '^[0-9a-f]{64}$'::text))),
    CONSTRAINT performer_reference_images_face_count_ck CHECK (((face_count IS NULL) OR (face_count >= 0))),
    CONSTRAINT performer_reference_images_processed_model_ck CHECK (((processed_model_version IS NULL) OR (btrim(processed_model_version) <> ''::text)))
);

CREATE TABLE public.performer_reference_galleries (
    performer_id text NOT NULL,
    model_version text NOT NULL,
    status text NOT NULL,
    centroid bytea,
    embedding_dimensions smallint,
    reference_image_count integer NOT NULL,
    unique_image_count integer NOT NULL,
    single_face_count integer NOT NULL,
    accepted_reference_count integer NOT NULL,
    excluded_reference_count integer NOT NULL,
    consensus_threshold real NOT NULL,
    minimum_support smallint NOT NULL,
    minimum_coverage real NOT NULL,
    source_counts jsonb DEFAULT '{}'::jsonb NOT NULL,
    reference_set_updated_at timestamp with time zone NOT NULL,
    retry_after timestamp with time zone,
    last_failure text,
    built_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL,
    CONSTRAINT performer_reference_galleries_status_ck CHECK ((status = ANY (ARRAY['ready'::text, 'no_vector'::text, 'incomplete'::text]))),
    CONSTRAINT performer_reference_galleries_dimensions_ck CHECK (((embedding_dimensions IS NULL) OR (embedding_dimensions > 0))),
    CONSTRAINT performer_reference_galleries_centroid_ck CHECK (centroid IS NULL OR (embedding_dimensions IS NOT NULL AND octet_length(centroid) = embedding_dimensions * 4)),
    CONSTRAINT performer_reference_galleries_counts_ck CHECK (((reference_image_count >= 0) AND (unique_image_count >= 0) AND (single_face_count >= 0) AND (accepted_reference_count >= 0) AND (excluded_reference_count >= 0))),
    CONSTRAINT performer_reference_galleries_threshold_ck CHECK (((consensus_threshold >= 0) AND (consensus_threshold <= 1) AND (minimum_coverage > 0) AND (minimum_coverage <= 1) AND (minimum_support >= 0))),
    CONSTRAINT performer_reference_galleries_status_vector_ck CHECK ((((status = 'ready'::text) AND (centroid IS NOT NULL) AND (accepted_reference_count >= 3)) OR ((status = ANY (ARRAY['no_vector'::text, 'incomplete'::text])) AND (centroid IS NULL)))),
    CONSTRAINT performer_reference_galleries_sources_ck CHECK ((jsonb_typeof(source_counts) = 'object'::text))
);

CREATE TABLE public.performer_reference_embeddings (
    performer_id text NOT NULL,
    model_version text NOT NULL,
    content_sha256 text NOT NULL,
    embedding bytea NOT NULL,
    embedding_dimensions smallint NOT NULL,
    detector_score real NOT NULL,
    supporting_references smallint NOT NULL,
    created_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL,
    updated_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL,
    CONSTRAINT performer_reference_embeddings_sha_ck CHECK ((content_sha256 ~ '^[0-9a-f]{64}$'::text)),
    CONSTRAINT performer_reference_embeddings_model_ck CHECK ((btrim(model_version) <> ''::text)),
    CONSTRAINT performer_reference_embeddings_dimensions_ck CHECK (((embedding_dimensions > 0) AND (octet_length(embedding) = (embedding_dimensions * 4)))),
    CONSTRAINT performer_reference_embeddings_detector_score_ck CHECK (((detector_score >= 0) AND (detector_score <= 1))),
    CONSTRAINT performer_reference_embeddings_support_ck CHECK ((supporting_references >= 0))
);

CREATE TABLE public.performer_profile_overrides (
    name text NOT NULL,
    fields jsonb DEFAULT '{}'::jsonb NOT NULL,
    revision integer DEFAULT 1 NOT NULL,
    updated_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL,
    CONSTRAINT performer_profile_overrides_fields_check CHECK ((jsonb_typeof(fields) = 'object'::text)),
    CONSTRAINT performer_profile_overrides_revision_check CHECK ((revision >= 1))
);

CREATE TABLE public.stream_cache (
    cache_key text NOT NULL,
    stream_url text NOT NULL,
    expire_at timestamp with time zone NOT NULL,
    last_accessed timestamp with time zone NOT NULL
);

CREATE TABLE public.synced_files (
    file_path text NOT NULL,
    video_id text,
    category text,
    created_at timestamp with time zone,
    artwork_source text DEFAULT 'unknown' NOT NULL,
    artwork_sha256 text,
    artwork_width integer,
    artwork_height integer
);

CREATE TABLE public.resolver_usage_daily (
    day date NOT NULL,
    kind text NOT NULL,
    video_id text NOT NULL,
    client_ip text NOT NULL,
    user_agent text NOT NULL,
    status integer NOT NULL,
    requests bigint NOT NULL,
    bytes_sent bigint NOT NULL,
    last_seen timestamp with time zone NOT NULL,
    device_id text DEFAULT ''::text NOT NULL,
    CONSTRAINT resolver_usage_daily_pkey PRIMARY KEY (day, kind, video_id, client_ip, user_agent, status, device_id)
);

CREATE TABLE public.resolver_usage_events (
    id bigint NOT NULL,
    ts timestamp with time zone DEFAULT now() NOT NULL,
    kind text NOT NULL,
    video_id text NOT NULL,
    client_ip text,
    user_agent text,
    status integer NOT NULL,
    bytes_sent bigint DEFAULT 0 NOT NULL,
    detail text,
    device_id text DEFAULT ''::text NOT NULL,
    start_ms integer,
    playback_session_id text
);

CREATE TABLE public.resolver_playback_quality_events (
    ts timestamp with time zone DEFAULT now() NOT NULL,
    session_id text NOT NULL,
    device_id text DEFAULT ''::text NOT NULL,
    client_ip text,
    user_agent text,
    started boolean DEFAULT false NOT NULL,
    first_frame_ms integer,
    rebuffer_count integer DEFAULT 0 NOT NULL,
    rebuffer_duration_ms bigint DEFAULT 0 NOT NULL,
    seek_resume_count integer DEFAULT 0 NOT NULL,
    seek_resume_avg_ms integer,
    seek_instant_count integer DEFAULT 0 NOT NULL,
    dropped_frames integer DEFAULT 0 NOT NULL,
    retry_count integer DEFAULT 0 NOT NULL,
    video_id text,
    client_platform text,
    playback_duration_ms bigint,
    post_cancel_bytes bigint,
    error_category text,
    buffer_profile text,
    bitrate_bps bigint,
    CONSTRAINT resolver_playback_quality_events_pkey PRIMARY KEY (device_id, session_id)
);

CREATE TABLE public.resolver_playback_progress_events (
    ts timestamp with time zone DEFAULT now() NOT NULL,
    session_id text NOT NULL,
    device_id text DEFAULT ''::text NOT NULL,
    report_seq integer NOT NULL,
    client_platform text,
    started boolean DEFAULT true NOT NULL,
    first_frame_ms integer,
    playback_duration_ms bigint,
    watched_duration_ms bigint,
    hidden_duration_ms bigint,
    rebuffer_count integer,
    rebuffer_duration_ms bigint,
    stall_open_ms bigint,
    stall_cause text,
    stall_seek_ms bigint,
    stall_hidden_ms bigint,
    seek_resume_count integer,
    seek_instant_count integer,
    dropped_frames integer,
    error_category text,
    CONSTRAINT resolver_playback_progress_events_pkey PRIMARY KEY (device_id, session_id, report_seq),
    CONSTRAINT resolver_playback_progress_events_report_seq_ck CHECK (report_seq > 0)
);

CREATE TABLE public.telegram_accounts (
    account_id text NOT NULL,
    label text DEFAULT ''::text NOT NULL,
    phone_mask text DEFAULT ''::text NOT NULL,
    enabled boolean DEFAULT true NOT NULL,
    session_file text NOT NULL,
    created_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL,
    updated_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL
);

CREATE TABLE public.telegram_account_channels (
    account_id text NOT NULL,
    channel_id text NOT NULL,
    access_status text DEFAULT 'unknown'::text NOT NULL,
    last_checked_at timestamp with time zone,
    error_detail text DEFAULT ''::text NOT NULL,
    reason_code text DEFAULT ''::text NOT NULL,
    recheck_required boolean DEFAULT false NOT NULL
);

CREATE TABLE public.telegram_channel_access (
    channel_id text NOT NULL,
    status text DEFAULT 'unknown'::text NOT NULL,
    reason_code text DEFAULT ''::text NOT NULL,
    reason_detail text DEFAULT ''::text NOT NULL,
    consecutive_full_denials integer DEFAULT 0 NOT NULL,
    first_denial_at timestamp with time zone,
    last_denial_at timestamp with time zone,
    last_confirmed_at timestamp with time zone,
    last_checked_at timestamp with time zone,
    next_retry_at timestamp with time zone,
    withdrawn_at timestamp with time zone,
    updated_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL,
    CONSTRAINT telegram_channel_access_status_check CHECK ((status = ANY (ARRAY['accessible'::text, 'hidden'::text, 'withdrawn'::text, 'unknown'::text])))
);

CREATE TABLE public.telegram_channel_state (
    channel_id text NOT NULL,
    last_min_duration integer,
    backfill_in_progress integer DEFAULT 0,
    backfill_cursor bigint,
    backfill_completed_at timestamp with time zone,
    updated_at timestamp with time zone,
    last_tags_whitelist text,
    last_tags_blacklist text,
    latest_watermark bigint,
    latest_cursor bigint,
    latest_head bigint
);

CREATE TABLE public.telegram_performer_proposals (
    id bigint NOT NULL,
    video_id text NOT NULL,
    candidate text NOT NULL,
    normalized text NOT NULL,
    matched_text text DEFAULT ''::text NOT NULL,
    source_field text DEFAULT ''::text NOT NULL,
    reason text DEFAULT ''::text NOT NULL,
    status text DEFAULT 'pending'::text NOT NULL,
    performer_id text,
    created_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL,
    deferred_at timestamp with time zone,
    deferred_by text,
    policy_token text DEFAULT ''::text NOT NULL,
    policy_reason text DEFAULT ''::text NOT NULL,
    policy_batch_id text,
    policy_checked_at timestamp with time zone,
    policy_history jsonb DEFAULT '[]'::jsonb NOT NULL,
    CONSTRAINT telegram_performer_proposals_status_check CHECK ((status = ANY (ARRAY['pending'::text, 'approved'::text, 'rejected'::text, 'deferred'::text]))),
    CONSTRAINT telegram_performer_proposals_policy_history_check CHECK ((jsonb_typeof(policy_history) = 'array'::text))
);

CREATE SEQUENCE public.telegram_performer_proposals_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;

ALTER SEQUENCE public.telegram_performer_proposals_id_seq OWNED BY public.telegram_performer_proposals.id;

CREATE SEQUENCE public.resolver_usage_events_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;

ALTER SEQUENCE public.resolver_usage_events_id_seq OWNED BY public.resolver_usage_events.id;

CREATE TABLE public.telegram_performer_rebuild_backup (
    run_id uuid NOT NULL,
    video_id text NOT NULL,
    old_performers jsonb NOT NULL,
    new_performers jsonb NOT NULL,
    created_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL
);

CREATE TABLE public.telegram_unavailable_quarantine (
    video_id text NOT NULL,
    channel_id text NOT NULL,
    message_id bigint NOT NULL,
    file_unique_id text NOT NULL,
    status text NOT NULL,
    miss_count integer DEFAULT 1 NOT NULL,
    last_checked_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL,
    files jsonb DEFAULT '[]'::jsonb NOT NULL,
    last_error text DEFAULT ''::text NOT NULL,
    CONSTRAINT telegram_unavailable_quarantine_status_check CHECK ((status = ANY (ARRAY['suspect'::text, 'quarantined'::text, 'failed'::text])))
);

CREATE TABLE public.video_availability_checks (
    id bigint NOT NULL,
    job_id text NOT NULL,
    video_id text NOT NULL,
    status text NOT NULL,
    checked_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL,
    evidence text DEFAULT ''::text NOT NULL,
    CONSTRAINT video_availability_checks_status_check CHECK ((status = ANY (ARRAY['available'::text, 'unavailable'::text, 'transient_error'::text, 'unknown'::text])))
);

ALTER TABLE public.video_availability_checks ALTER COLUMN id ADD GENERATED ALWAYS AS IDENTITY (
    SEQUENCE NAME public.video_availability_checks_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1
);

CREATE TABLE public.video_categories (
    video_id text NOT NULL,
    category text NOT NULL
);

CREATE TABLE public.video_duplicate_decisions (
    loser_id text NOT NULL,
    keeper_id text NOT NULL,
    operation_id text NOT NULL,
    state text NOT NULL,
    created_at timestamp with time zone NOT NULL,
    snapshot text,
    rules_version integer,
    evidence text DEFAULT ''::text NOT NULL
);

CREATE TABLE public.video_duplicate_dismissals (
    left_id text NOT NULL,
    right_id text NOT NULL,
    active integer DEFAULT 1 NOT NULL,
    operation_id text NOT NULL,
    created_at timestamp with time zone NOT NULL
);

CREATE TABLE public.video_duplicate_jobs (
    id text NOT NULL,
    action text NOT NULL,
    state text NOT NULL,
    payload text NOT NULL,
    result text,
    created_at timestamp with time zone NOT NULL,
    updated_at timestamp with time zone NOT NULL,
    lease_token text,
    dedupe_key text,
    attempts integer DEFAULT 0 NOT NULL,
    CONSTRAINT video_duplicate_jobs_processing_lease_check
        CHECK (state <> 'processing'::text OR lease_token IS NOT NULL)
);

CREATE INDEX IF NOT EXISTS idx_video_duplicate_jobs_dedupe
    ON public.video_duplicate_jobs (action, dedupe_key)
    WHERE state IN ('queued', 'processing');

CREATE OR REPLACE FUNCTION public.ensure_video_duplicate_job_lease()
    RETURNS trigger
    LANGUAGE plpgsql
    AS $$
        BEGIN
            IF NEW.state = 'processing'
               AND (NEW.lease_token IS NULL OR NEW.lease_token = '') THEN
                NEW.lease_token := md5(random()::text || clock_timestamp()::text);
            END IF;
            RETURN NEW;
        END;
    $$;

CREATE TRIGGER video_duplicate_jobs_ensure_lease
    BEFORE INSERT OR UPDATE ON public.video_duplicate_jobs
    FOR EACH ROW EXECUTE FUNCTION public.ensure_video_duplicate_job_lease();

CREATE TABLE public.video_fingerprints (
    video_id text NOT NULL,
    algorithm text NOT NULL,
    fingerprint text NOT NULL,
    computed_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL,
    media_probe_status text,
    media_probe_bytes integer,
    media_probe_data jsonb,
    media_probe_updated_at timestamp with time zone,
    CONSTRAINT video_fingerprints_algorithm_check CHECK ((algorithm = ANY (ARRAY['OSHASH'::text, 'PHASH'::text]))),
    CONSTRAINT video_fingerprints_fingerprint_check CHECK ((fingerprint ~ '^[0-9a-f]{16}$'::text)),
    CONSTRAINT video_fingerprints_media_probe_bytes_check CHECK (((media_probe_bytes IS NULL) OR (media_probe_bytes >= 0))),
    CONSTRAINT video_fingerprints_media_probe_status_check CHECK (((media_probe_status IS NULL) OR (media_probe_status = ANY (ARRAY['complete'::text, 'partial'::text, 'unavailable'::text]))))
);

CREATE TABLE public.video_metadata_enrichment_guards (
    video_id text NOT NULL,
    field text NOT NULL,
    batch_id text NOT NULL,
    applied_value jsonb NOT NULL,
    created_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL,
    CONSTRAINT video_metadata_enrichment_guards_applied_value_check CHECK ((jsonb_typeof(applied_value) = ANY (ARRAY['string'::text, 'array'::text]))),
    CONSTRAINT video_metadata_enrichment_guards_batch_id_check CHECK ((batch_id <> ''::text)),
    CONSTRAINT video_metadata_enrichment_guards_field_check CHECK ((field = ANY (ARRAY['title'::text, 'studio'::text, 'date_released'::text, 'plot'::text, 'categories'::text, 'tags'::text])))
);

CREATE TABLE public.video_metadata_migration_issues (
    video_id text NOT NULL,
    field_name text NOT NULL,
    original_value text NOT NULL
);

CREATE TABLE public.video_metadata_overrides (
    video_id text NOT NULL,
    fields jsonb DEFAULT '{}'::jsonb NOT NULL,
    revision bigint DEFAULT 1 NOT NULL,
    updated_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL,
    CONSTRAINT video_metadata_overrides_revision_check CHECK ((revision > 0))
);

CREATE TABLE public.video_performer_migration_issues (
    video_id text NOT NULL,
    performer_key text NOT NULL,
    occurrences integer NOT NULL,
    source_names jsonb NOT NULL,
    source_positions integer[] NOT NULL,
    CONSTRAINT video_performer_migration_issues_occurrences_check CHECK ((occurrences > 1)),
    CONSTRAINT video_performer_migration_issues_source_names_check CHECK (public.adult_hub_is_text_array(source_names))
);

CREATE TABLE public.video_performers (
    video_id text NOT NULL,
    performer_name text NOT NULL,
    "position" integer NOT NULL,
    CONSTRAINT video_performers_performer_name_check CHECK ((btrim(performer_name) <> ''::text)),
    CONSTRAINT video_performers_position_check CHECK (("position" >= 0))
);

CREATE TABLE public.video_phash_jobs (
    id text NOT NULL,
    video_id text NOT NULL,
    algorithm_version text NOT NULL,
    decoder_profile text NOT NULL,
    duration_us bigint NOT NULL,
    submitted_by_user_id text NOT NULL,
    state text NOT NULL,
    attempts integer DEFAULT 0 NOT NULL,
    available_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL,
    lease_token text,
    lease_until timestamp with time zone,
    fingerprint text,
    bytes_read bigint,
    error_code text,
    error_detail text DEFAULT ''::text NOT NULL,
    created_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL,
    updated_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL,
    finished_at timestamp with time zone,
    priority integer DEFAULT 100 NOT NULL,
    processing_started_at timestamp with time zone,
    processing_duration_ms bigint DEFAULT 0 NOT NULL,
    job_kind text DEFAULT 'combined'::text NOT NULL,
    source_kind text DEFAULT 'queue'::text NOT NULL,
    run_id text,
    CONSTRAINT video_phash_jobs_kind_check CHECK ((job_kind = ANY (ARRAY['combined'::text, 'phash'::text, 'thumbnail'::text]))),
    CONSTRAINT video_phash_jobs_attempts_check CHECK ((attempts >= 0)),
    CONSTRAINT video_phash_jobs_bytes_read_check CHECK (((bytes_read IS NULL) OR (bytes_read >= 0))),
    CONSTRAINT video_phash_jobs_check CHECK (((state = 'processing'::text) = ((lease_token IS NOT NULL) AND (lease_until IS NOT NULL)))),
    CONSTRAINT video_phash_jobs_duration_us_check CHECK (((duration_us >= 1) AND (duration_us <= '86400000000'::bigint))),
    CONSTRAINT video_phash_jobs_fingerprint_check CHECK (((fingerprint IS NULL) OR (fingerprint ~ '^[0-9a-f]{16}$'::text))),
    CONSTRAINT video_phash_jobs_processing_duration_ms_check CHECK ((processing_duration_ms >= 0)),
    CONSTRAINT video_phash_jobs_state_check CHECK ((state = ANY (ARRAY['queued'::text, 'processing'::text, 'done'::text, 'failed'::text, 'cancelled'::text])))
);

CREATE TABLE public.video_phash_provenance (
    video_id text NOT NULL,
    fingerprint text NOT NULL,
    generator_version text NOT NULL,
    decoder_profile text NOT NULL,
    submitted_by_user_id text NOT NULL,
    submitted_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL,
    CONSTRAINT video_phash_provenance_fingerprint_check CHECK ((fingerprint ~ '^[0-9a-f]{16}$'::text))
);

CREATE TABLE public.video_face_evidence (
    job_id text NOT NULL,
    video_id text NOT NULL,
    timestamp_seconds real,
    box_min_side integer DEFAULT 0,
    detector_score real,
    image_bytes bytea,
    image_sha256 text,
    model_version text,
    created_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL,
    run_number integer DEFAULT 1 NOT NULL,
    moment_ordinal smallint DEFAULT 1 NOT NULL,
    phash_job_id text,
    analysis_job_id text,
    run_token text,
    CONSTRAINT video_face_evidence_box_ck CHECK ((box_min_side >= 0)),
    CONSTRAINT video_face_evidence_image_ck CHECK (((octet_length(image_bytes) >= 1) AND (octet_length(image_bytes) <= 200000))),
    CONSTRAINT video_face_evidence_sha_ck CHECK (((image_sha256 IS NULL) OR (image_sha256 ~ '^[0-9a-f]{64}$'::text))),
    CONSTRAINT video_face_evidence_timestamp_ck CHECK ((timestamp_seconds IS NULL) OR (timestamp_seconds >= (0)::double precision)),
    CONSTRAINT video_face_evidence_run_ck CHECK ((run_number >= 1) AND (run_number <= 100000)),
    CONSTRAINT video_face_evidence_ordinal_ck CHECK (((moment_ordinal >= 0) AND (moment_ordinal <= 32))),
    CONSTRAINT video_face_evidence_shape_ck CHECK ((((moment_ordinal = 0) AND (timestamp_seconds IS NULL) AND (image_bytes IS NULL) AND (image_sha256 IS NULL)) OR ((moment_ordinal >= 1) AND (timestamp_seconds IS NOT NULL)))),
    CONSTRAINT video_face_evidence_parent_ck CHECK ((num_nonnulls(phash_job_id, analysis_job_id) = 1)),
    CONSTRAINT video_face_evidence_parent_job_ck CHECK ((coalesce(phash_job_id, analysis_job_id) = job_id)),
    CONSTRAINT video_face_evidence_run_token_ck CHECK (((run_token IS NULL) OR (run_token ~ '^[0-9a-f]{8}[0-9a-f]{8,32}$'::text)))
);

CREATE TABLE public.video_phash_thumbnails (
    video_id text NOT NULL,
    image_bytes bytea NOT NULL,
    updated_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL
);

CREATE TABLE public.video_sources (
    id bigint NOT NULL,
    video_id text NOT NULL,
    source_id text NOT NULL,
    provider text NOT NULL,
    provider_ref text,
    source_url text,
    channel_id text,
    priority integer DEFAULT 1,
    is_active integer DEFAULT 1,
    created_at timestamp with time zone NOT NULL
);

ALTER TABLE public.video_sources ALTER COLUMN id ADD GENERATED ALWAYS AS IDENTITY (
    SEQUENCE NAME public.video_sources_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1
);

CREATE TABLE public.video_visual_comparisons (
    id text NOT NULL,
    left_id text NOT NULL,
    right_id text NOT NULL,
    algorithm_version text NOT NULL,
    left_source_key text NOT NULL,
    right_source_key text NOT NULL,
    state text NOT NULL,
    evidence jsonb DEFAULT '{}'::jsonb NOT NULL,
    frame_sheet bytea,
    created_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL,
    updated_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL,
    expires_at bigint,
    CONSTRAINT video_visual_comparisons_check CHECK ((left_id < right_id)),
    CONSTRAINT video_visual_comparisons_state_check CHECK ((state = ANY (ARRAY['queued'::text, 'processing'::text, 'confirmed'::text, 'review'::text, 'different'::text, 'inconclusive'::text, 'failed'::text])))
);

CREATE TABLE public.video_visual_history (
    id bigint NOT NULL,
    kind text NOT NULL,
    record jsonb NOT NULL,
    image bytea,
    archived_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL
);

CREATE SEQUENCE public.video_visual_history_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;

ALTER SEQUENCE public.video_visual_history_id_seq OWNED BY public.video_visual_history.id;

CREATE TABLE public.video_visual_jobs (
    id text NOT NULL,
    dedupe_key text NOT NULL,
    kind text NOT NULL,
    video_id text,
    left_id text,
    right_id text,
    source_key text DEFAULT ''::text NOT NULL,
    right_source_key text DEFAULT ''::text NOT NULL,
    algorithm_version text NOT NULL,
    state text NOT NULL,
    priority smallint DEFAULT 20 NOT NULL,
    attempts integer DEFAULT 0 NOT NULL,
    available_at bigint DEFAULT (EXTRACT(epoch FROM CURRENT_TIMESTAMP))::bigint NOT NULL,
    lease_token text,
    lease_until bigint,
    error_code text,
    error_detail text DEFAULT ''::text NOT NULL,
    created_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL,
    updated_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL,
    finished_at bigint,
    CONSTRAINT video_visual_jobs_attempts_check CHECK ((attempts >= 0)),
    CONSTRAINT video_visual_jobs_check CHECK ((((kind = 'signature'::text) AND (video_id IS NOT NULL) AND (left_id IS NULL) AND (right_id IS NULL)) OR ((kind = 'verify_pair'::text) AND (video_id IS NULL) AND (left_id IS NOT NULL) AND (right_id IS NOT NULL) AND (left_id < right_id)))),
    CONSTRAINT video_visual_jobs_check1 CHECK (((state = 'processing'::text) = ((lease_token IS NOT NULL) AND (lease_until IS NOT NULL)))),
    CONSTRAINT video_visual_jobs_kind_check CHECK ((kind = ANY (ARRAY['signature'::text, 'verify_pair'::text]))),
    CONSTRAINT video_visual_jobs_priority_check CHECK (((priority >= 0) AND (priority <= 100))),
    CONSTRAINT video_visual_jobs_state_check CHECK ((state = ANY (ARRAY['queued'::text, 'processing'::text, 'done'::text, 'failed'::text, 'cancelled'::text])))
);

CREATE TABLE public.video_visual_signatures (
    video_id text NOT NULL,
    algorithm_version text NOT NULL,
    source_key text NOT NULL,
    duration_seconds double precision NOT NULL,
    signature jsonb NOT NULL,
    contact_sheet bytea,
    created_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL,
    updated_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL
);

CREATE TABLE public.video_visual_state (
    id smallint NOT NULL,
    algorithm_version text NOT NULL,
    report_started_at bigint NOT NULL,
    automatic_enabled_at bigint,
    pair_cursor bigint DEFAULT 0 NOT NULL,
    updated_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL,
    CONSTRAINT video_visual_state_id_check CHECK ((id = 1))
);

CREATE TABLE public.videos (
    id text NOT NULL,
    provider text,
    title text,
    slug text,
    duration integer,
    thumbnail text,
    performers jsonb,
    categories jsonb DEFAULT '[]'::jsonb NOT NULL,
    tags jsonb DEFAULT '[]'::jsonb NOT NULL,
    embed_host text,
    playable integer,
    studio text,
    channel_name text,
    performers_checked_at timestamp with time zone,
    performers_audited_at timestamp with time zone,
    plot text,
    date_released text,
    scene_matched_at timestamp with time zone,
    first_seen timestamp with time zone,
    last_seen timestamp with time zone,
    source_text text DEFAULT ''::text NOT NULL,
    source_filename text DEFAULT ''::text NOT NULL,
    scene_match_source text,
    scene_match_external_id text,
    scene_match_url text,
    scene_match_confidence double precision,
    performer_resolution jsonb,
    file_size_bytes bigint,
    video_codec text,
    bitrate_kbps integer GENERATED ALWAYS AS (
        CASE
            WHEN ((duration > 0) AND (file_size_bytes > 0)) THEN (round((((file_size_bytes)::numeric * 8.0) / (duration)::numeric) / 1000.0))::integer
            ELSE NULL::integer
        END) STORED,
    width integer,
    height integer,
    quality_tier text GENERATED ALWAYS AS (
        CASE
            WHEN ((height >= 2000) OR ((duration > 0) AND (file_size_bytes > 0) AND (round((((file_size_bytes)::numeric * 8.0) / (duration)::numeric) / 1000.0)::integer >= 10000))) THEN 'high'::text
            WHEN ((height >= 700) OR ((duration > 0) AND (file_size_bytes > 0) AND (round((((file_size_bytes)::numeric * 8.0) / (duration)::numeric) / 1000.0)::integer >= 2500))) THEN 'medium'::text
            WHEN ((height IS NOT NULL) OR ((duration > 0) AND (file_size_bytes > 0))) THEN 'low'::text
            ELSE NULL::text
        END) STORED,
    title_sort text,
    CONSTRAINT videos_categories_array_ck CHECK (((categories IS NULL) OR public.adult_hub_is_text_array(categories))),
    CONSTRAINT videos_file_size_bytes_check CHECK (((file_size_bytes IS NULL) OR (file_size_bytes >= 0))),
    CONSTRAINT videos_minimum_duration_seconds CHECK (((duration IS NULL) OR (duration <= 0) OR (duration >= 420))),
    CONSTRAINT videos_performers_array_ck CHECK (((performers IS NULL) OR public.adult_hub_is_text_array(performers))),
    CONSTRAINT videos_tags_array_ck CHECK (((tags IS NULL) OR public.adult_hub_is_text_array(tags)))
);

ALTER TABLE ONLY public.admin_action_events ALTER COLUMN id SET DEFAULT nextval('public.admin_action_events_id_seq'::regclass);

ALTER TABLE ONLY public.admin_audit_events ALTER COLUMN id SET DEFAULT nextval('public.admin_audit_events_id_seq'::regclass);

ALTER TABLE ONLY public.metadata_review_proposals ALTER COLUMN id SET DEFAULT nextval('public.metadata_review_proposals_id_seq'::regclass);

ALTER TABLE ONLY public.performer_catalog_aliases ALTER COLUMN id SET DEFAULT nextval('public.performer_catalog_aliases_id_seq'::regclass);

ALTER TABLE ONLY public.video_cast_proposal_events ALTER COLUMN event_id SET DEFAULT nextval('public.video_cast_proposal_events_event_id_seq'::regclass);

ALTER TABLE ONLY public.video_proposal_events ALTER COLUMN event_id SET DEFAULT nextval('public.video_proposal_events_event_id_seq'::regclass);

ALTER TABLE ONLY public.resolver_usage_events ALTER COLUMN id SET DEFAULT nextval('public.resolver_usage_events_id_seq'::regclass);

ALTER TABLE ONLY public.telegram_performer_proposals ALTER COLUMN id SET DEFAULT nextval('public.telegram_performer_proposals_id_seq'::regclass);

ALTER TABLE ONLY public.video_visual_history ALTER COLUMN id SET DEFAULT nextval('public.video_visual_history_id_seq'::regclass);

ALTER TABLE ONLY public.admin_action_events
    ADD CONSTRAINT admin_action_events_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.video_cast_proposal_events
    ADD CONSTRAINT video_cast_proposal_events_pkey PRIMARY KEY (event_id);

ALTER TABLE ONLY public.video_cast_proposals
    ADD CONSTRAINT video_cast_proposals_pkey PRIMARY KEY (proposal_id);

ALTER TABLE ONLY public.video_cast_proposal_events
    ADD CONSTRAINT video_cast_proposal_events_proposal_fkey FOREIGN KEY (proposal_id)
    REFERENCES public.video_cast_proposals(proposal_id) ON DELETE CASCADE;

ALTER TABLE ONLY public.admin_audit_events
    ADD CONSTRAINT admin_audit_events_event_key_key UNIQUE (event_key);

ALTER TABLE ONLY public.admin_audit_events
    ADD CONSTRAINT admin_audit_events_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.admin_audit_items
    ADD CONSTRAINT admin_audit_items_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.admin_operation_plans
    ADD CONSTRAINT admin_operation_plans_pkey PRIMARY KEY (plan_id);

ALTER TABLE ONLY public.admin_orphan_quarantine
    ADD CONSTRAINT admin_orphan_quarantine_pkey PRIMARY KEY (operation_id);

ALTER TABLE ONLY public.admin_quality_acknowledgements
    ADD CONSTRAINT admin_quality_acknowledgement_video_id_kind_finding_fingerp_key UNIQUE (video_id, kind, finding_fingerprint);

ALTER TABLE ONLY public.admin_quality_acknowledgements
    ADD CONSTRAINT admin_quality_acknowledgements_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.admin_schedules
    ADD CONSTRAINT admin_schedules_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.system_schedule_stages
    ADD CONSTRAINT system_schedule_stages_pkey PRIMARY KEY (schedule_id, id);

ALTER TABLE ONLY public.system_schedules
    ADD CONSTRAINT system_schedules_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.dead_streams
    ADD CONSTRAINT dead_streams_pkey PRIMARY KEY (video_id);

ALTER TABLE ONLY public.diagnostic_reports
    ADD CONSTRAINT diagnostic_reports_pkey PRIMARY KEY (report_id);

ALTER TABLE ONLY public.diagnostic_settings
    ADD CONSTRAINT diagnostic_settings_pkey PRIMARY KEY (key);

ALTER TABLE ONLY public.external_metadata_attempts
    ADD CONSTRAINT external_metadata_attempts_pkey PRIMARY KEY (entity_type, entity_key, source);

ALTER TABLE ONLY public.meta
    ADD CONSTRAINT meta_pkey PRIMARY KEY (key);

ALTER TABLE ONLY public.metadata_review_proposals
    ADD CONSTRAINT metadata_review_proposals_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.metadata_review_proposals
    ADD CONSTRAINT metadata_review_proposals_video_id_candidate_fingerprint_key UNIQUE (video_id, candidate_fingerprint);

ALTER TABLE ONLY public.performer_aliases
    ADD CONSTRAINT performer_aliases_pkey PRIMARY KEY (alias);

ALTER TABLE ONLY public.performer_bio_migration_issues
    ADD CONSTRAINT performer_bio_migration_issues_pkey PRIMARY KEY (name);

ALTER TABLE ONLY public.performer_bios
    ADD CONSTRAINT performer_bios_pkey PRIMARY KEY (name);

ALTER TABLE ONLY public.performer_catalog_aliases
    ADD CONSTRAINT performer_catalog_aliases_performer_id_normalized_origin_key UNIQUE (performer_id, normalized, origin);

ALTER TABLE ONLY public.performer_catalog_aliases
    ADD CONSTRAINT performer_catalog_aliases_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.resolver_usage_events
    ADD CONSTRAINT resolver_usage_events_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.performer_catalog
    ADD CONSTRAINT performer_catalog_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.performer_catalog
    ADD CONSTRAINT performer_catalog_source_source_id_key UNIQUE (source, source_id);

ALTER TABLE ONLY public.performer_photos
    ADD CONSTRAINT performer_photos_pkey PRIMARY KEY (name);

ALTER TABLE ONLY public.performer_reference_images
    ADD CONSTRAINT performer_reference_images_pkey PRIMARY KEY (performer_id, source, source_person_id, source_image_key);

ALTER TABLE ONLY public.performer_reference_images
    ADD CONSTRAINT performer_reference_images_performer_id_fkey FOREIGN KEY (performer_id) REFERENCES public.performer_catalog(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.performer_reference_galleries
    ADD CONSTRAINT performer_reference_galleries_pkey PRIMARY KEY (performer_id);

ALTER TABLE ONLY public.performer_reference_galleries
    ADD CONSTRAINT performer_reference_galleries_performer_id_fkey FOREIGN KEY (performer_id) REFERENCES public.performer_catalog(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.performer_reference_embeddings
    ADD CONSTRAINT performer_reference_embeddings_pkey PRIMARY KEY (performer_id, model_version, content_sha256);

ALTER TABLE ONLY public.performer_reference_embeddings
    ADD CONSTRAINT performer_reference_embeddings_performer_id_fkey FOREIGN KEY (performer_id) REFERENCES public.performer_catalog(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.performer_profile_overrides
    ADD CONSTRAINT performer_profile_overrides_pkey PRIMARY KEY (name);

ALTER TABLE ONLY public.stream_cache
    ADD CONSTRAINT stream_cache_pkey PRIMARY KEY (cache_key);

ALTER TABLE ONLY public.synced_files
    ADD CONSTRAINT synced_files_pkey PRIMARY KEY (file_path);

ALTER TABLE ONLY public.telegram_accounts
    ADD CONSTRAINT telegram_accounts_pkey PRIMARY KEY (account_id);

ALTER TABLE ONLY public.telegram_account_channels
    ADD CONSTRAINT telegram_account_channels_pkey PRIMARY KEY (account_id, channel_id);

ALTER TABLE ONLY public.telegram_channel_access
    ADD CONSTRAINT telegram_channel_access_pkey PRIMARY KEY (channel_id);

ALTER TABLE ONLY public.telegram_channel_state
    ADD CONSTRAINT telegram_channel_state_pkey PRIMARY KEY (channel_id);

ALTER TABLE ONLY public.telegram_performer_proposals
    ADD CONSTRAINT telegram_performer_proposals_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.telegram_performer_proposals
    ADD CONSTRAINT telegram_performer_proposals_video_id_normalized_key UNIQUE (video_id, normalized);

ALTER TABLE ONLY public.telegram_performer_rebuild_backup
    ADD CONSTRAINT telegram_performer_rebuild_backup_pkey PRIMARY KEY (run_id, video_id);

ALTER TABLE ONLY public.telegram_unavailable_quarantine
    ADD CONSTRAINT telegram_unavailable_quarantine_pkey PRIMARY KEY (video_id);

ALTER TABLE ONLY public.video_availability_checks
    ADD CONSTRAINT video_availability_checks_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.video_categories
    ADD CONSTRAINT video_categories_pkey PRIMARY KEY (video_id, category);

ALTER TABLE ONLY public.video_duplicate_decisions
    ADD CONSTRAINT video_duplicate_decisions_pkey PRIMARY KEY (loser_id);

ALTER TABLE ONLY public.video_duplicate_dismissals
    ADD CONSTRAINT video_duplicate_dismissals_pkey PRIMARY KEY (left_id, right_id);

ALTER TABLE ONLY public.video_duplicate_jobs
    ADD CONSTRAINT video_duplicate_jobs_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.video_fingerprints
    ADD CONSTRAINT video_fingerprints_pkey PRIMARY KEY (video_id, algorithm);

ALTER TABLE ONLY public.video_metadata_enrichment_guards
    ADD CONSTRAINT video_metadata_enrichment_guards_pkey PRIMARY KEY (video_id, field);

ALTER TABLE ONLY public.video_metadata_migration_issues
    ADD CONSTRAINT video_metadata_migration_issues_pkey PRIMARY KEY (video_id, field_name);

ALTER TABLE ONLY public.video_metadata_overrides
    ADD CONSTRAINT video_metadata_overrides_pkey PRIMARY KEY (video_id);

ALTER TABLE ONLY public.video_performer_migration_issues
    ADD CONSTRAINT video_performer_migration_issues_pkey PRIMARY KEY (video_id, performer_key);

ALTER TABLE ONLY public.video_performers
    ADD CONSTRAINT video_performers_pkey PRIMARY KEY (video_id, performer_name);

ALTER TABLE ONLY public.video_performers
    ADD CONSTRAINT video_performers_video_id_position_key UNIQUE (video_id, "position");

ALTER TABLE ONLY public.video_phash_jobs
    ADD CONSTRAINT video_phash_jobs_pkey PRIMARY KEY (id);

CREATE UNIQUE INDEX video_phash_jobs_identity_kind_idx ON public.video_phash_jobs USING btree (video_id, algorithm_version, decoder_profile, job_kind);

ALTER TABLE ONLY public.video_phash_provenance
    ADD CONSTRAINT video_phash_provenance_pkey PRIMARY KEY (video_id);

ALTER TABLE ONLY public.video_phash_thumbnails
    ADD CONSTRAINT video_phash_thumbnails_pkey PRIMARY KEY (video_id);
ALTER TABLE ONLY public.video_face_evidence
    ADD CONSTRAINT video_face_evidence_pkey PRIMARY KEY (job_id, run_number, moment_ordinal);
ALTER TABLE ONLY public.video_face_evidence
    ADD CONSTRAINT video_face_evidence_phash_job_fkey FOREIGN KEY (phash_job_id) REFERENCES public.video_phash_jobs(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.video_sources
    ADD CONSTRAINT video_sources_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.video_sources
    ADD CONSTRAINT video_sources_source_id_key UNIQUE (source_id);

ALTER TABLE ONLY public.video_visual_comparisons
    ADD CONSTRAINT video_visual_comparisons_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.video_visual_history
    ADD CONSTRAINT video_visual_history_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.video_visual_jobs
    ADD CONSTRAINT video_visual_jobs_dedupe_key_key UNIQUE (dedupe_key);

ALTER TABLE ONLY public.video_visual_jobs
    ADD CONSTRAINT video_visual_jobs_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.video_visual_signatures
    ADD CONSTRAINT video_visual_signatures_pkey PRIMARY KEY (video_id);

ALTER TABLE ONLY public.video_visual_state
    ADD CONSTRAINT video_visual_state_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.videos
    ADD CONSTRAINT videos_pkey PRIMARY KEY (id);

CREATE INDEX idx_admin_action_events_created ON public.admin_action_events USING btree (created_at DESC, id DESC);

CREATE INDEX idx_admin_audit_events_created ON public.admin_audit_events USING btree (created_at DESC, id DESC);

CREATE INDEX idx_admin_audit_events_object ON public.admin_audit_events USING btree (object_type, object_id, created_at DESC);

CREATE INDEX idx_admin_audit_items_job ON public.admin_audit_items USING btree (job_id, id);

CREATE INDEX idx_admin_audit_items_kind ON public.admin_audit_items USING btree (kind, status, checked_at DESC);

CREATE INDEX idx_admin_audit_items_quality ON public.admin_audit_items USING btree (job_id, kind, status, id);

CREATE INDEX idx_admin_operation_plans_expiry ON public.admin_operation_plans USING btree (expires_at);

CREATE INDEX idx_admin_operation_plans_state ON public.admin_operation_plans USING btree (state, created_at DESC);

CREATE INDEX idx_admin_orphan_quarantine_history_retention ON public.admin_orphan_quarantine USING btree (created_at, operation_id) WHERE (state = 'restored'::text);

CREATE INDEX idx_admin_orphan_quarantine_state ON public.admin_orphan_quarantine USING btree (state, updated_at DESC);

CREATE INDEX idx_admin_quality_ack_video ON public.admin_quality_acknowledgements USING btree (video_id, kind, updated_at DESC);

CREATE INDEX idx_admin_schedules_due ON public.admin_schedules USING btree (next_run_at) WHERE (enabled = true);

CREATE INDEX idx_system_schedules_due ON public.system_schedules USING btree (next_run_at) WHERE (enabled = true);

CREATE UNIQUE INDEX IF NOT EXISTS idx_client_users_username ON public.client_users USING btree (lower(username));

CREATE UNIQUE INDEX IF NOT EXISTS idx_client_users_single_owner ON public.client_users USING btree (is_admin) WHERE (is_admin = true);

CREATE INDEX IF NOT EXISTS idx_client_user_watch_progress_video_id ON public.client_user_watch_progress USING btree (video_id);

CREATE INDEX IF NOT EXISTS idx_client_user_watch_progress_recent ON public.client_user_watch_progress USING btree (user_id, last_watched_at DESC);

CREATE INDEX IF NOT EXISTS idx_client_user_favorites_video_id ON public.client_user_favorites USING btree (video_id);

CREATE INDEX IF NOT EXISTS idx_client_user_favorites_created ON public.client_user_favorites USING btree (user_id, created_at DESC);

CREATE INDEX IF NOT EXISTS idx_client_sessions_access_hash ON public.client_sessions USING btree (access_token_hash);

CREATE INDEX IF NOT EXISTS idx_client_sessions_refresh_hash ON public.client_sessions USING btree (refresh_token_hash);

CREATE INDEX IF NOT EXISTS idx_client_sessions_prev_refresh ON public.client_sessions USING btree (previous_refresh_token_hash);

CREATE INDEX IF NOT EXISTS idx_client_sessions_user_device ON public.client_sessions USING btree (user_id, device_id);

CREATE INDEX IF NOT EXISTS idx_client_session_spent_session ON public.client_session_spent_tokens USING btree (session_id);

CREATE UNIQUE INDEX IF NOT EXISTS idx_client_pairing_live_code ON public.client_pairing_sessions USING btree (normalized_code) WHERE (status = ANY (ARRAY['pending'::text, 'approved'::text]));

CREATE INDEX IF NOT EXISTS idx_client_pairing_secret ON public.client_pairing_sessions USING btree (secret_hash);

CREATE INDEX IF NOT EXISTS idx_client_pairing_expires ON public.client_pairing_sessions USING btree (expires_at);

CREATE INDEX IF NOT EXISTS idx_client_auth_rate_limits_window ON public.client_auth_rate_limits USING btree (window_epoch);

CREATE INDEX idx_diagnostic_reports_ended ON public.diagnostic_reports USING btree (ended_at DESC);

CREATE INDEX idx_external_metadata_attempts_due ON public.external_metadata_attempts USING btree (entity_type, source, next_attempt_at, entity_key);

CREATE INDEX idx_external_metadata_attempts_history_retention ON public.external_metadata_attempts USING btree (updated_at, entity_type, entity_key, source);

CREATE INDEX idx_metadata_review_pending ON public.metadata_review_proposals USING btree (created_at, id) WHERE (status = 'pending'::text);
CREATE INDEX idx_metadata_review_retry ON public.metadata_review_proposals USING btree (next_attempt_at, id) WHERE (status = 'pending'::text);

CREATE INDEX idx_metadata_review_video ON public.metadata_review_proposals USING btree (video_id, status, created_at DESC);

CREATE INDEX idx_metadata_review_deferred ON public.metadata_review_proposals USING btree (policy_batch_id, deferred_at DESC) WHERE (status = 'deferred'::text);

CREATE INDEX idx_metadata_review_policy_check ON public.metadata_review_proposals USING btree (policy_checked_at, id) WHERE (status = 'deferred'::text);

CREATE INDEX idx_performer_alias_lower_alias ON public.performer_catalog_aliases USING btree (lower(alias)) WHERE approved;

CREATE INDEX idx_performer_alias_normalized ON public.performer_catalog_aliases USING btree (normalized);

CREATE INDEX idx_performer_catalog_lower_name ON public.performer_catalog USING btree (lower(name));

CREATE INDEX idx_performer_aliases_canonical_lower ON public.performer_aliases USING btree (lower(canonical));

CREATE INDEX idx_performer_photos_lower_name ON public.performer_photos USING btree (lower(name));

CREATE INDEX idx_performer_reference_images_active ON public.performer_reference_images USING btree (performer_id, source) WHERE active;

CREATE INDEX idx_performer_reference_images_content_sha256 ON public.performer_reference_images USING btree (content_sha256) WHERE (content_sha256 IS NOT NULL);

CREATE INDEX idx_performer_reference_images_source_person ON public.performer_reference_images USING btree (source, source_person_id) WHERE active;

CREATE INDEX idx_performer_reference_embeddings_model ON public.performer_reference_embeddings USING btree (performer_id, model_version);

CREATE INDEX idx_sf_video_id ON public.synced_files USING btree (video_id);

CREATE INDEX idx_stream_cache_expire ON public.stream_cache USING btree (expire_at);

CREATE INDEX idx_stream_cache_lru ON public.stream_cache USING btree (last_accessed);

CREATE INDEX idx_telegram_account_channels_lookup ON public.telegram_account_channels USING btree (channel_id, access_status);

CREATE INDEX idx_telegram_channel_access_status ON public.telegram_channel_access USING btree (status, next_retry_at);

CREATE INDEX idx_telegram_performer_proposals_status ON public.telegram_performer_proposals USING btree (status, created_at);

CREATE INDEX idx_telegram_performer_proposals_deferred ON public.telegram_performer_proposals USING btree (policy_batch_id, deferred_at DESC) WHERE (status = 'deferred'::text);

CREATE INDEX idx_telegram_performer_proposals_policy_check ON public.telegram_performer_proposals USING btree (policy_checked_at, id) WHERE (status = 'deferred'::text);

CREATE INDEX idx_telegram_unavailable_channel_check ON public.telegram_unavailable_quarantine USING btree (channel_id, last_checked_at);

CREATE INDEX idx_vc_category ON public.video_categories USING btree (category);

CREATE INDEX idx_vc_video_id ON public.video_categories USING btree (video_id);

CREATE INDEX idx_vdj_queue ON public.video_duplicate_jobs USING btree (action, state, created_at);

CREATE INDEX idx_video_availability_history_retention ON public.video_availability_checks USING btree (checked_at, id);

CREATE UNIQUE INDEX idx_video_availability_job_item ON public.video_availability_checks USING btree (job_id, video_id);

CREATE INDEX idx_video_availability_latest ON public.video_availability_checks USING btree (video_id, checked_at DESC, id DESC);

CREATE INDEX idx_video_duplicate_decisions_history_retention ON public.video_duplicate_decisions USING btree (created_at, loser_id) WHERE (state = 'undone'::text);

CREATE INDEX idx_video_duplicate_decisions_keeper_id ON public.video_duplicate_decisions USING btree (keeper_id);

CREATE INDEX idx_video_duplicate_decisions_operation_state ON public.video_duplicate_decisions USING btree (operation_id, state);

CREATE INDEX idx_video_duplicate_dismissals_history_retention ON public.video_duplicate_dismissals USING btree (created_at, left_id, right_id) WHERE (active = 0);

CREATE INDEX idx_video_duplicate_dismissals_right_id ON public.video_duplicate_dismissals USING btree (right_id);

CREATE INDEX idx_video_duplicate_jobs_history_retention ON public.video_duplicate_jobs USING btree (created_at, id) WHERE (state = ANY (ARRAY['done'::text, 'failed'::text, 'cancelled'::text]));

CREATE INDEX idx_video_fingerprints_algorithm ON public.video_fingerprints USING btree (algorithm, fingerprint);

CREATE INDEX idx_video_metadata_enrichment_guards_batch ON public.video_metadata_enrichment_guards USING btree (batch_id, video_id);

CREATE INDEX idx_video_metadata_overrides_updated ON public.video_metadata_overrides USING btree (updated_at DESC);

CREATE INDEX idx_video_performers_name ON public.video_performers USING btree (performer_name, video_id);

CREATE INDEX idx_videos_last_seen ON public.videos USING btree (last_seen);

CREATE INDEX idx_videos_provider ON public.videos USING btree (provider);


--
-- Name: idx_videos_client_latest; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_videos_client_latest ON public.videos USING btree (first_seen DESC NULLS LAST, id);

--
-- Name: idx_videos_client_duration; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_videos_client_duration ON public.videos USING btree (duration DESC NULLS LAST, id);

--
-- Name: idx_videos_bitrate; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_videos_bitrate ON public.videos USING btree (bitrate_kbps) WHERE (bitrate_kbps IS NOT NULL);

--
-- Name: idx_videos_quality_tier; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_videos_quality_tier ON public.videos USING btree (quality_tier) WHERE (quality_tier IS NOT NULL);

--
-- Name: idx_videos_channel_name; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_videos_channel_name ON public.videos USING btree (lower(btrim(COALESCE(channel_name, ''::text))));

CREATE INDEX idx_vs_source_id ON public.video_sources USING btree (source_id);

CREATE INDEX idx_vs_video_id ON public.video_sources USING btree (video_id, is_active, priority);

CREATE INDEX video_phash_jobs_ready_idx ON public.video_phash_jobs USING btree (available_at, created_at, id) WHERE (state = 'queued'::text);

CREATE UNIQUE INDEX video_phash_jobs_single_active_idx ON public.video_phash_jobs USING btree ((1)) WHERE (state = 'processing'::text);

CREATE INDEX video_visual_comparisons_state_idx ON public.video_visual_comparisons USING btree (state, updated_at DESC);

CREATE INDEX video_visual_jobs_ready_idx ON public.video_visual_jobs USING btree (available_at, created_at, id) WHERE (state = 'queued'::text);

CREATE UNIQUE INDEX video_visual_jobs_single_active_idx ON public.video_visual_jobs USING btree ((1)) WHERE (state = 'processing'::text);

CREATE INDEX video_visual_signatures_duration_idx ON public.video_visual_signatures USING btree (duration_seconds, video_id);

CREATE TRIGGER archive_visual_comparison BEFORE DELETE OR UPDATE OF evidence, frame_sheet, left_source_key, right_source_key ON public.video_visual_comparisons FOR EACH ROW EXECUTE FUNCTION public.archive_video_visual_row();

CREATE TRIGGER archive_visual_signature BEFORE DELETE OR UPDATE OF source_key, algorithm_version, signature, contact_sheet ON public.video_visual_signatures FOR EACH ROW EXECUTE FUNCTION public.archive_video_visual_row();

CREATE TRIGGER videos_minimum_duration_insert BEFORE INSERT ON public.videos FOR EACH ROW EXECUTE FUNCTION public.reject_unverified_short_video_duration();

CREATE TRIGGER videos_minimum_duration_update BEFORE UPDATE OF duration ON public.videos FOR EACH ROW EXECUTE FUNCTION public.reject_unverified_short_video_duration();

CREATE TRIGGER videos_sync_video_performers AFTER INSERT OR UPDATE OF performers ON public.videos FOR EACH ROW EXECUTE FUNCTION public.adult_hub_sync_video_performers();

ALTER TABLE ONLY public.admin_audit_events
    ADD CONSTRAINT admin_audit_events_job_id_fkey FOREIGN KEY (job_id) REFERENCES public.video_duplicate_jobs(id) ON DELETE SET NULL;

ALTER TABLE ONLY public.admin_audit_items
    ADD CONSTRAINT admin_audit_items_job_id_fkey FOREIGN KEY (job_id) REFERENCES public.video_duplicate_jobs(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.admin_orphan_quarantine
    ADD CONSTRAINT admin_orphan_quarantine_audit_id_fkey FOREIGN KEY (audit_id) REFERENCES public.video_duplicate_jobs(id) ON DELETE RESTRICT;

ALTER TABLE ONLY public.admin_orphan_quarantine
    ADD CONSTRAINT admin_orphan_quarantine_job_id_fkey FOREIGN KEY (job_id) REFERENCES public.video_duplicate_jobs(id) ON DELETE SET NULL;

ALTER TABLE ONLY public.metadata_review_proposals
    ADD CONSTRAINT metadata_review_proposals_video_id_fkey FOREIGN KEY (video_id) REFERENCES public.videos(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.performer_catalog_aliases
    ADD CONSTRAINT performer_catalog_aliases_performer_id_fkey FOREIGN KEY (performer_id) REFERENCES public.performer_catalog(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.system_schedule_stages
    ADD CONSTRAINT system_schedule_stages_schedule_id_fkey FOREIGN KEY (schedule_id) REFERENCES public.system_schedules(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.telegram_performer_proposals
    ADD CONSTRAINT telegram_performer_proposals_performer_id_fkey FOREIGN KEY (performer_id) REFERENCES public.performer_catalog(id);

ALTER TABLE ONLY public.telegram_performer_proposals
    ADD CONSTRAINT telegram_performer_proposals_video_id_fkey FOREIGN KEY (video_id) REFERENCES public.videos(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.telegram_unavailable_quarantine
    ADD CONSTRAINT telegram_unavailable_quarantine_video_id_fkey FOREIGN KEY (video_id) REFERENCES public.videos(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.video_availability_checks
    ADD CONSTRAINT video_availability_checks_job_id_fkey FOREIGN KEY (job_id) REFERENCES public.video_duplicate_jobs(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.video_availability_checks
    ADD CONSTRAINT video_availability_checks_video_id_fkey FOREIGN KEY (video_id) REFERENCES public.videos(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.video_categories
    ADD CONSTRAINT video_categories_video_fk FOREIGN KEY (video_id) REFERENCES public.videos(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.video_fingerprints
    ADD CONSTRAINT video_fingerprints_video_id_fkey FOREIGN KEY (video_id) REFERENCES public.videos(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.video_metadata_enrichment_guards
    ADD CONSTRAINT video_metadata_enrichment_guards_video_id_fkey FOREIGN KEY (video_id) REFERENCES public.videos(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.video_metadata_migration_issues
    ADD CONSTRAINT video_metadata_migration_issues_video_id_fkey FOREIGN KEY (video_id) REFERENCES public.videos(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.video_metadata_overrides
    ADD CONSTRAINT video_metadata_overrides_video_id_fkey FOREIGN KEY (video_id) REFERENCES public.videos(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.video_performer_migration_issues
    ADD CONSTRAINT video_performer_migration_issues_video_id_fkey FOREIGN KEY (video_id) REFERENCES public.videos(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.video_performers
    ADD CONSTRAINT video_performers_video_id_fkey FOREIGN KEY (video_id) REFERENCES public.videos(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.video_phash_jobs
    ADD CONSTRAINT video_phash_jobs_video_id_fkey FOREIGN KEY (video_id) REFERENCES public.videos(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.video_phash_provenance
    ADD CONSTRAINT video_phash_provenance_video_id_fkey FOREIGN KEY (video_id) REFERENCES public.videos(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.video_phash_thumbnails
    ADD CONSTRAINT video_phash_thumbnails_video_id_fkey FOREIGN KEY (video_id) REFERENCES public.videos(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.video_visual_comparisons
    ADD CONSTRAINT video_visual_comparisons_left_id_fkey FOREIGN KEY (left_id) REFERENCES public.videos(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.video_visual_comparisons
    ADD CONSTRAINT video_visual_comparisons_right_id_fkey FOREIGN KEY (right_id) REFERENCES public.videos(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.video_visual_jobs
    ADD CONSTRAINT video_visual_jobs_left_id_fkey FOREIGN KEY (left_id) REFERENCES public.videos(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.video_visual_jobs
    ADD CONSTRAINT video_visual_jobs_right_id_fkey FOREIGN KEY (right_id) REFERENCES public.videos(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.video_visual_jobs
    ADD CONSTRAINT video_visual_jobs_video_id_fkey FOREIGN KEY (video_id) REFERENCES public.videos(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.video_visual_signatures
    ADD CONSTRAINT video_visual_signatures_video_id_fkey FOREIGN KEY (video_id) REFERENCES public.videos(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.telegram_account_channels
    ADD CONSTRAINT telegram_account_channels_account_id_fkey FOREIGN KEY (account_id) REFERENCES public.telegram_accounts(account_id) ON DELETE CASCADE;

-- Seed data that used to arrive with migration 0055: the duplicate
-- reconciliation schedule exists but stays disabled, so automatic merges remain
-- an explicit operator choice. ON CONFLICT keeps a re-run harmless.
INSERT INTO public.admin_schedules (id,name,action,payload,schedule_type,interval_minutes,timezone,enabled,revision,next_run_at)
VALUES ('duplicate-reconcile','Duplicate reconciliation','duplicate_reconcile','{}','interval',15,'Europe/Warsaw',FALSE,1,NULL)
ON CONFLICT (id) DO NOTHING;

CREATE TABLE IF NOT EXISTS public.performer_stats (
    canonical_id text NOT NULL,
    canonical_name text NOT NULL,
    search_names text[] DEFAULT '{}'::text[] NOT NULL,
    video_count integer NOT NULL,
    has_photo boolean DEFAULT false NOT NULL
);

CREATE TABLE IF NOT EXISTS public.performer_stats_meta (
    id boolean DEFAULT true NOT NULL,
    config_fingerprint text NOT NULL,
    refreshed_at timestamp with time zone DEFAULT now() NOT NULL,
    row_count integer DEFAULT 0 NOT NULL
);

ALTER TABLE ONLY public.performer_stats
    ADD CONSTRAINT performer_stats_pkey PRIMARY KEY (canonical_id);

ALTER TABLE ONLY public.performer_stats_meta
    ADD CONSTRAINT performer_stats_meta_pkey PRIMARY KEY (id);

CREATE INDEX IF NOT EXISTS idx_performer_stats_name ON public.performer_stats USING btree (canonical_name);

CREATE INDEX IF NOT EXISTS idx_performer_stats_video_count ON public.performer_stats USING btree (video_count DESC, canonical_name, canonical_id);

CREATE UNIQUE INDEX IF NOT EXISTS uq_admin_audit_items_open_video
    ON public.admin_audit_items USING btree (kind, video_id)
    WHERE ((status = 'open'::text) AND (video_id IS NOT NULL));

--
-- Catalog read path (migrations 0010, 0011 and 0018)
--
CREATE EXTENSION IF NOT EXISTS pg_trgm;
CREATE INDEX IF NOT EXISTS idx_videos_title_trgm ON public.videos USING gin (title gin_trgm_ops);
CREATE INDEX IF NOT EXISTS idx_videos_studio_trgm ON public.videos USING gin (studio gin_trgm_ops);
CREATE INDEX IF NOT EXISTS idx_videos_plot_trgm ON public.videos USING gin (plot gin_trgm_ops);
CREATE INDEX IF NOT EXISTS idx_client_user_favorites_user_video ON public.client_user_favorites USING btree (user_id, video_id);
CREATE INDEX IF NOT EXISTS idx_video_performers_name_lower ON public.video_performers (lower(performer_name), video_id);
CREATE INDEX IF NOT EXISTS idx_video_categories_category_lower ON public.video_categories (lower(category), video_id);
CREATE INDEX IF NOT EXISTS idx_videos_title_sort ON public.videos (title_sort, id);
CREATE INDEX IF NOT EXISTS idx_videos_title_sort_desc ON public.videos (title_sort DESC, id ASC);

CREATE EXTENSION IF NOT EXISTS unaccent WITH SCHEMA public;
CREATE OR REPLACE FUNCTION public.catalog_search_normalize(value text)
RETURNS text LANGUAGE sql IMMUTABLE STRICT PARALLEL SAFE AS $$
    SELECT lower(public.unaccent('public.unaccent'::regdictionary, normalize(value)))
$$;
CREATE INDEX IF NOT EXISTS idx_videos_source_text_trgm ON public.videos USING gin (source_text gin_trgm_ops);

CREATE INDEX IF NOT EXISTS idx_videos_source_filename_trgm ON public.videos USING gin (source_filename gin_trgm_ops);

CREATE INDEX IF NOT EXISTS idx_videos_channel_name_trgm ON public.videos USING gin (channel_name gin_trgm_ops);

CREATE INDEX IF NOT EXISTS idx_videos_normalized_title_trgm
    ON public.videos USING gin (public.catalog_search_normalize(title) gin_trgm_ops);

CREATE INDEX IF NOT EXISTS idx_performer_catalog_normalized_name_trgm
    ON public.performer_catalog USING gin (public.catalog_search_normalize(name) gin_trgm_ops);

CREATE INDEX IF NOT EXISTS idx_performer_aliases_normalized_trgm
    ON public.performer_catalog_aliases USING gin (public.catalog_search_normalize(alias) gin_trgm_ops)
    WHERE approved;

CREATE OR REPLACE FUNCTION public.set_video_title_sort() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
        BEGIN
            NEW.title_sort := lower(COALESCE(
                (SELECT o.fields ->> 'title' FROM public.video_metadata_overrides o
                 WHERE o.video_id = NEW.id AND o.fields ? 'title'),
                NEW.title,
                ''));
            RETURN NEW;
        END;
    $$;

CREATE OR REPLACE FUNCTION public.refresh_video_title_sort() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
        BEGIN
            IF TG_OP = 'DELETE' THEN
                UPDATE public.videos SET title_sort = lower(COALESCE(title, ''))
                WHERE id = OLD.video_id;
                RETURN OLD;
            END IF;
            UPDATE public.videos
            SET title_sort = lower(COALESCE(NEW.fields ->> 'title', title, ''))
            WHERE id = NEW.video_id;
            RETURN NEW;
        END;
    $$;

CREATE TRIGGER videos_refresh_title_sort BEFORE INSERT OR UPDATE OF title
    ON public.videos FOR EACH ROW EXECUTE FUNCTION public.set_video_title_sort();
CREATE TRIGGER video_metadata_overrides_refresh_title_sort
    AFTER INSERT OR UPDATE OF fields OR DELETE ON public.video_metadata_overrides
    FOR EACH ROW EXECUTE FUNCTION public.refresh_video_title_sort();

CREATE INDEX resolver_usage_events_ts_idx ON public.resolver_usage_events USING btree (ts);

CREATE INDEX resolver_usage_events_kind_ts_idx ON public.resolver_usage_events USING btree (kind, ts);
CREATE INDEX resolver_usage_events_session_idx ON public.resolver_usage_events USING btree (playback_session_id) WHERE (playback_session_id IS NOT NULL);
CREATE INDEX resolver_playback_quality_events_ts_idx ON public.resolver_playback_quality_events USING btree (ts);
CREATE INDEX resolver_playback_quality_events_video_ts_idx ON public.resolver_playback_quality_events USING btree (video_id, ts DESC);
CREATE INDEX resolver_playback_progress_events_ts_idx ON public.resolver_playback_progress_events USING btree (ts);
CREATE INDEX resolver_playback_progress_events_session_seq_idx ON public.resolver_playback_progress_events USING btree (device_id, session_id, report_seq DESC);
CREATE UNIQUE INDEX uq_video_cast_proposals_evidence ON public.video_cast_proposals USING btree (video_id, source, COALESCE(performer_id, ''::text), lower(performer_name));

CREATE INDEX idx_video_cast_proposals_source ON public.video_cast_proposals USING btree (source, status, created_at DESC);

CREATE INDEX idx_video_cast_proposals_video ON public.video_cast_proposals USING btree (video_id, status);

CREATE INDEX idx_video_cast_proposals_unapplied ON public.video_cast_proposals USING btree (video_id) WHERE ((status = 'approved'::text) AND (applied_at IS NULL));

CREATE INDEX idx_video_cast_proposals_job ON public.video_cast_proposals USING btree (decision_job_id) WHERE (decision_job_id IS NOT NULL);

CREATE INDEX idx_video_face_evidence_video ON public.video_face_evidence USING btree (video_id, created_at DESC);

CREATE INDEX idx_video_face_evidence_moments ON public.video_face_evidence USING btree (job_id, run_number, timestamp_seconds);

CREATE INDEX idx_video_face_evidence_video_run ON public.video_face_evidence USING btree (video_id, run_number DESC, moment_ordinal);

CREATE INDEX idx_video_cast_proposal_events_proposal ON public.video_cast_proposal_events USING btree (proposal_id, created_at DESC);

CREATE INDEX idx_video_face_decisions_level ON public.video_face_decisions USING btree (level, created_at DESC);
CREATE INDEX idx_video_face_decisions_performer ON public.video_face_decisions USING btree (performer_id, created_at DESC) WHERE (performer_id IS NOT NULL);
CREATE INDEX idx_video_face_decisions_video ON public.video_face_decisions USING btree (video_id, created_at DESC);
CREATE INDEX video_face_decisions_auto_gate_idx ON public.video_face_decisions USING btree (auto_gate, created_at DESC) WHERE (auto_gate IS NOT NULL);

ALTER TABLE ONLY public.video_face_decisions
    ADD CONSTRAINT video_face_decisions_pkey PRIMARY KEY (job_id);
ALTER TABLE ONLY public.video_face_analysis_jobs
    ADD CONSTRAINT video_face_analysis_jobs_pkey PRIMARY KEY (job_id);

ALTER TABLE ONLY public.video_face_analysis_jobs
    ADD CONSTRAINT video_face_analysis_jobs_video_id_fkey FOREIGN KEY (video_id) REFERENCES public.videos(id) ON DELETE CASCADE;

-- The face ledgers hang off whichever task measured the film: the fingerprint job, or
-- this queue row for a face-only analysis. They are declared here because the queue's
-- primary key is added here.
ALTER TABLE ONLY public.video_face_evidence
    ADD CONSTRAINT video_face_evidence_analysis_job_fkey FOREIGN KEY (analysis_job_id)
    REFERENCES public.video_face_analysis_jobs(job_id) ON DELETE CASCADE;
ALTER TABLE ONLY public.video_face_decisions
    ADD CONSTRAINT video_face_decisions_analysis_job_fkey FOREIGN KEY (analysis_job_id)
    REFERENCES public.video_face_analysis_jobs(job_id) ON DELETE CASCADE;
CREATE INDEX idx_video_face_evidence_analysis_job ON public.video_face_evidence
    USING btree (analysis_job_id) WHERE (analysis_job_id IS NOT NULL);
CREATE INDEX idx_video_face_decisions_analysis_job ON public.video_face_decisions
    USING btree (analysis_job_id) WHERE (analysis_job_id IS NOT NULL);
-- Neither cascade parent is covered by the primary key, which leads with ``job_id``, so
-- each parent gets its own partial index: deleting one task must not scan the ledger.
CREATE INDEX idx_video_face_evidence_phash_job ON public.video_face_evidence
    USING btree (phash_job_id) WHERE (phash_job_id IS NOT NULL);
CREATE INDEX idx_video_face_decisions_phash_job ON public.video_face_decisions
    USING btree (phash_job_id) WHERE (phash_job_id IS NOT NULL);

CREATE INDEX video_face_analysis_jobs_queue ON public.video_face_analysis_jobs USING btree (state, created_at);

ALTER TABLE ONLY public.video_face_decisions
    ADD CONSTRAINT video_face_decisions_phash_job_fkey FOREIGN KEY (phash_job_id) REFERENCES public.video_phash_jobs(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.proposal_kinds
    ADD CONSTRAINT proposal_kinds_pkey PRIMARY KEY (kind);

ALTER TABLE ONLY public.video_proposals
    ADD CONSTRAINT video_proposals_pkey PRIMARY KEY (proposal_id);

ALTER TABLE ONLY public.video_proposals
    ADD CONSTRAINT video_proposals_video_id_fkey FOREIGN KEY (video_id) REFERENCES public.videos(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.video_proposals
    ADD CONSTRAINT video_proposals_superseded_by_fkey FOREIGN KEY (superseded_by) REFERENCES public.video_proposals(proposal_id);

ALTER TABLE ONLY public.video_proposal_events
    ADD CONSTRAINT video_proposal_events_pkey PRIMARY KEY (event_id);

ALTER TABLE ONLY public.video_proposal_events
    ADD CONSTRAINT video_proposal_events_proposal_id_fkey FOREIGN KEY (proposal_id) REFERENCES public.video_proposals(proposal_id) ON DELETE CASCADE;

CREATE UNIQUE INDEX video_proposals_live_claim ON public.video_proposals USING btree (dedupe_key) WHERE (status = 'pending'::text);

CREATE INDEX video_proposals_queue ON public.video_proposals USING btree (kind, status, created_at DESC);

CREATE INDEX video_proposals_video ON public.video_proposals USING btree (video_id, created_at DESC);

CREATE INDEX video_proposal_events_proposal ON public.video_proposal_events USING btree (proposal_id, event_id);

-- Catalog automation (migration 0045): rules, decision history, evaluation
-- memory and the incremental per-film processing ledger.
CREATE TABLE public.automation_rules (
    rule_id text NOT NULL,
    decision text NOT NULL,
    title text NOT NULL,
    reason text NOT NULL,
    rule_version integer DEFAULT 1 NOT NULL,
    enabled boolean DEFAULT true NOT NULL,
    created_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL,
    updated_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL,
    CONSTRAINT automation_rules_decision_ck CHECK ((decision = ANY (ARRAY['auto_apply'::text, 'defer'::text, 'review'::text, 'reject'::text]))),
    CONSTRAINT automation_rules_rule_id_ck CHECK ((btrim(rule_id) <> ''::text)),
    CONSTRAINT automation_rules_version_ck CHECK ((rule_version >= 1))
);

CREATE TABLE public.automation_proposal_state (
    proposal_id text NOT NULL,
    rule_id text NOT NULL,
    decision text NOT NULL,
    evaluated_hash text NOT NULL,
    evaluated_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL,
    defer_count integer DEFAULT 0 NOT NULL,
    next_attempt_at timestamp with time zone,
    details jsonb DEFAULT '{}'::jsonb NOT NULL,
    payload_hash text,
    rules_epoch bigint,
    CONSTRAINT automation_proposal_state_decision_ck CHECK ((decision = ANY (ARRAY['auto_apply'::text, 'defer'::text, 'review'::text, 'reject'::text]))),
    CONSTRAINT automation_proposal_state_defer_ck CHECK ((defer_count >= 0)),
    CONSTRAINT automation_proposal_state_details_ck CHECK ((jsonb_typeof(details) = 'object'::text))
);

CREATE TABLE public.automation_decisions (
    decision_id bigint NOT NULL,
    proposal_id text,
    video_id text,
    kind text NOT NULL,
    rule_id text NOT NULL,
    rule_version integer DEFAULT 1 NOT NULL,
    decision text NOT NULL,
    outcome text NOT NULL,
    reason text NOT NULL,
    changed boolean DEFAULT false NOT NULL,
    cast_first boolean DEFAULT false NOT NULL,
    cast_widened boolean DEFAULT false NOT NULL,
    details jsonb DEFAULT '{}'::jsonb NOT NULL,
    actor text NOT NULL,
    at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL,
    reverted_at timestamp with time zone,
    reverted_by text,
    CONSTRAINT automation_decisions_decision_ck CHECK ((decision = ANY (ARRAY['auto_apply'::text, 'defer'::text, 'review'::text, 'reject'::text]))),
    CONSTRAINT automation_decisions_details_ck CHECK ((jsonb_typeof(details) = 'object'::text)),
    CONSTRAINT automation_decisions_outcome_ck CHECK ((outcome = ANY (ARRAY['applied'::text, 'closed'::text, 'deferred'::text, 'queued_for_review'::text, 'rejected'::text, 'reverted'::text, 'failed'::text])))
);

ALTER TABLE public.automation_decisions ALTER COLUMN decision_id ADD GENERATED ALWAYS AS IDENTITY (
    SEQUENCE NAME public.automation_decisions_decision_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1
);

CREATE TABLE public.processing_state (
    video_id text NOT NULL,
    stage text NOT NULL,
    input_version text NOT NULL,
    algorithm_version text NOT NULL,
    outcome text NOT NULL,
    reason text,
    attempt_count integer DEFAULT 0 NOT NULL,
    error_streak integer DEFAULT 0 NOT NULL,
    last_attempt_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL,
    next_attempt_at timestamp with time zone,
    updated_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL,
    CONSTRAINT processing_state_attempts_ck CHECK (((attempt_count >= 0) AND (error_streak >= 0))),
    CONSTRAINT processing_state_outcome_ck CHECK ((outcome = ANY (ARRAY['done'::text, 'no_match'::text, 'error'::text, 'skipped'::text])))
);

ALTER TABLE ONLY public.automation_decisions
    ADD CONSTRAINT automation_decisions_pkey PRIMARY KEY (decision_id);

ALTER TABLE ONLY public.automation_proposal_state
    ADD CONSTRAINT automation_proposal_state_pkey PRIMARY KEY (proposal_id);

ALTER TABLE ONLY public.automation_rules
    ADD CONSTRAINT automation_rules_pkey PRIMARY KEY (rule_id);

ALTER TABLE ONLY public.processing_state
    ADD CONSTRAINT processing_state_pkey PRIMARY KEY (video_id, stage);

ALTER TABLE ONLY public.automation_decisions
    ADD CONSTRAINT automation_decisions_proposal_id_fkey FOREIGN KEY (proposal_id) REFERENCES public.video_proposals(proposal_id) ON DELETE CASCADE;

ALTER TABLE ONLY public.automation_proposal_state
    ADD CONSTRAINT automation_proposal_state_proposal_id_fkey FOREIGN KEY (proposal_id) REFERENCES public.video_proposals(proposal_id) ON DELETE CASCADE;

ALTER TABLE ONLY public.processing_state
    ADD CONSTRAINT processing_state_video_id_fkey FOREIGN KEY (video_id) REFERENCES public.videos(id) ON DELETE CASCADE;

CREATE INDEX automation_decisions_open_reverts ON public.automation_decisions USING btree (at DESC) WHERE (changed AND (reverted_at IS NULL));

CREATE INDEX automation_decisions_recent ON public.automation_decisions USING btree (at DESC, decision_id DESC);

CREATE INDEX automation_decisions_rule ON public.automation_decisions USING btree (rule_id, at DESC);

CREATE INDEX automation_decisions_video ON public.automation_decisions USING btree (video_id, at DESC);

CREATE INDEX automation_proposal_state_due ON public.automation_proposal_state USING btree (decision, next_attempt_at);

CREATE INDEX processing_state_due ON public.processing_state USING btree (stage, next_attempt_at);

CREATE INDEX processing_state_outcome ON public.processing_state USING btree (stage, outcome);

CREATE TABLE public.face_cast_eligible_performers (
    performer_id text NOT NULL,
    opt_in_enabled boolean DEFAULT false NOT NULL,
    adult_verified boolean DEFAULT false NOT NULL,
    verification_note text,
    verified_by text,
    verified_at timestamp with time zone,
    revoked_at timestamp with time zone,
    revoked_by text,
    updated_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL,
    updated_by text
);

CREATE TABLE public.face_cast_eligible_sources (
    source_key text NOT NULL,
    source_kind text NOT NULL,
    source_value text NOT NULL,
    opt_in_enabled boolean DEFAULT false NOT NULL,
    adult_verified boolean DEFAULT false NOT NULL,
    allow_without_existing_cast boolean DEFAULT true NOT NULL,
    verification_note text,
    verified_by text,
    verified_at timestamp with time zone,
    revoked_at timestamp with time zone,
    revoked_by text,
    updated_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL,
    updated_by text,
    CONSTRAINT face_cast_eligible_sources_source_kind_check CHECK ((source_kind = ANY (ARRAY['channel'::text, 'video'::text])))
);

CREATE TABLE public.face_cast_settings (
    id integer NOT NULL,
    schedule_analysis_enabled boolean DEFAULT false NOT NULL,
    auto_apply_enabled boolean DEFAULT false NOT NULL,
    auto_mode text DEFAULT 'off'::text NOT NULL,
    pilot_enabled boolean DEFAULT false NOT NULL,
    pilot_max_applies integer,
    pilot_applied_count integer DEFAULT 0 NOT NULL,
    updated_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL,
    updated_by text,
    CONSTRAINT face_cast_settings_id_check CHECK ((id = 1)),
    CONSTRAINT face_cast_settings_auto_mode_check CHECK ((auto_mode = ANY (ARRAY['off'::text, 'shadow'::text, 'auto'::text]))),
    CONSTRAINT face_cast_settings_pilot_max_applies_check CHECK (((pilot_max_applies IS NULL) OR (pilot_max_applies >= 0))),
    CONSTRAINT face_cast_settings_pilot_applied_count_check CHECK ((pilot_applied_count >= 0)),
    CONSTRAINT face_cast_settings_pilot_enabled_requires_cap_check CHECK (((NOT pilot_enabled) OR (pilot_max_applies IS NOT NULL)))
);

CREATE TABLE public.face_cast_setting_events (
    event_id bigint NOT NULL,
    actor text NOT NULL,
    before_settings jsonb DEFAULT '{}'::jsonb NOT NULL,
    after_settings jsonb DEFAULT '{}'::jsonb NOT NULL,
    reason text,
    created_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL
);

ALTER TABLE public.face_cast_setting_events ALTER COLUMN event_id ADD GENERATED ALWAYS AS IDENTITY (
    SEQUENCE NAME public.face_cast_setting_events_event_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1
);

CREATE TABLE public.face_cast_decisions_audit (
    decision_id bigint NOT NULL,
    batch_id text NOT NULL,
    job_id text NOT NULL,
    video_id text NOT NULL,
    performer_id text NOT NULL,
    performer_name text NOT NULL,
    source_kind text DEFAULT 'queue'::text NOT NULL,
    run_id text,
    mode text NOT NULL,
    outcome text NOT NULL,
    reason text NOT NULL,
    rule_version text DEFAULT 'face-cast-v1'::text NOT NULL,
    cast_before jsonb DEFAULT '[]'::jsonb NOT NULL,
    cast_after jsonb,
    added_names jsonb DEFAULT '[]'::jsonb NOT NULL,
    cast_action text,
    confirming_source text,
    source_revision text,
    phash_fingerprint text,
    model_version text,
    decided_by text NOT NULL,
    created_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL,
    reverted_at timestamp with time zone,
    reverted_by text,
    revert_note text,
    CONSTRAINT face_cast_decisions_audit_mode_check CHECK ((mode = ANY (ARRAY['off'::text, 'shadow'::text, 'auto'::text]))),
    CONSTRAINT face_cast_decisions_audit_outcome_check CHECK ((outcome = ANY (ARRAY['shadow_would_apply'::text, 'applied'::text, 'blocked'::text, 'already_in_cast'::text, 'reverted'::text, 'revert_conflict'::text, 'failed'::text])))
);

ALTER TABLE public.face_cast_decisions_audit ALTER COLUMN decision_id ADD GENERATED ALWAYS AS IDENTITY (
    SEQUENCE NAME public.face_cast_decisions_audit_decision_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1
);

ALTER TABLE ONLY public.face_cast_eligible_performers
    ADD CONSTRAINT face_cast_eligible_performers_pkey PRIMARY KEY (performer_id);

ALTER TABLE ONLY public.face_cast_eligible_performers
    ADD CONSTRAINT face_cast_eligible_performers_performer_id_fkey FOREIGN KEY (performer_id) REFERENCES public.performer_catalog(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.face_cast_eligible_sources
    ADD CONSTRAINT face_cast_eligible_sources_pkey PRIMARY KEY (source_key);

ALTER TABLE ONLY public.face_cast_settings
    ADD CONSTRAINT face_cast_settings_pkey PRIMARY KEY (id);

INSERT INTO public.face_cast_settings (id, schedule_analysis_enabled, auto_apply_enabled, auto_mode)
VALUES (1, false, false, 'off')
ON CONFLICT (id) DO NOTHING;

ALTER TABLE ONLY public.face_cast_setting_events
    ADD CONSTRAINT face_cast_setting_events_pkey PRIMARY KEY (event_id);

ALTER TABLE ONLY public.face_cast_decisions_audit
    ADD CONSTRAINT face_cast_decisions_audit_pkey PRIMARY KEY (decision_id);

ALTER TABLE ONLY public.face_cast_decisions_audit
    ADD CONSTRAINT face_cast_decisions_audit_video_id_fkey FOREIGN KEY (video_id) REFERENCES public.videos(id) ON DELETE CASCADE;

CREATE INDEX video_phash_jobs_source_idx ON public.video_phash_jobs USING btree (source_kind, created_at DESC);

CREATE INDEX video_face_analysis_jobs_source_idx ON public.video_face_analysis_jobs USING btree (source_kind, created_at DESC);

CREATE INDEX video_face_analysis_jobs_run_idx ON public.video_face_analysis_jobs USING btree (run_id, state) WHERE (run_id IS NOT NULL);

CREATE INDEX face_cast_eligible_sources_kind_idx ON public.face_cast_eligible_sources USING btree (source_kind, source_value);

CREATE UNIQUE INDEX face_cast_decisions_audit_job_performer_mode_idx ON public.face_cast_decisions_audit USING btree (job_id, performer_id, mode);

CREATE INDEX face_cast_decisions_audit_recent_idx ON public.face_cast_decisions_audit USING btree (created_at DESC, decision_id DESC);

CREATE INDEX face_cast_decisions_audit_source_idx ON public.face_cast_decisions_audit USING btree (source_kind, created_at DESC);

CREATE INDEX face_cast_decisions_audit_batch_idx ON public.face_cast_decisions_audit USING btree (batch_id);

CREATE INDEX face_cast_decisions_audit_video_idx ON public.face_cast_decisions_audit USING btree (video_id, created_at DESC);

CREATE INDEX face_cast_decisions_audit_outcome_idx ON public.face_cast_decisions_audit USING btree (outcome, created_at DESC);

CREATE TABLE public.face_cast_rejection_counters (
    reason text NOT NULL,
    count bigint DEFAULT 0 NOT NULL,
    updated_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL,
    CONSTRAINT face_cast_rejection_counters_reason_check CHECK ((reason ~ '^[a-z0-9_]{1,64}$'::text)),
    CONSTRAINT face_cast_rejection_counters_count_check CHECK ((count >= 0))
);

ALTER TABLE ONLY public.face_cast_rejection_counters
    ADD CONSTRAINT face_cast_rejection_counters_pkey PRIMARY KEY (reason);

CREATE TABLE public.backup_verification_history (
    id bigint GENERATED ALWAYS AS IDENTITY,
    filename text NOT NULL,
    version_token text NOT NULL,
    archive_size_bytes bigint NOT NULL,
    archive_sha256 text NOT NULL,
    checksum_status text NOT NULL,
    archive_status text NOT NULL,
    verified_ok boolean NOT NULL,
    failure_code text,
    trigger_source text DEFAULT 'manual'::text NOT NULL,
    verified_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL,
    CONSTRAINT backup_verification_history_pkey PRIMARY KEY (id)
);

CREATE TABLE public.backup_restore_test_history (
    id bigint GENERATED ALWAYS AS IDENTITY,
    job_id text NOT NULL,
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
    trigger_source text DEFAULT 'manual'::text NOT NULL,
    started_at timestamp with time zone NOT NULL,
    finished_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL,
    CONSTRAINT backup_restore_test_history_pkey PRIMARY KEY (id),
    CONSTRAINT backup_restore_test_history_job_id_key UNIQUE (job_id)
);

CREATE INDEX idx_backup_verification_history_file ON public.backup_verification_history USING btree (filename, verified_at DESC, id DESC);
CREATE INDEX idx_backup_restore_test_history_file ON public.backup_restore_test_history USING btree (filename, finished_at DESC, id DESC);
CREATE INDEX idx_backup_restore_test_history_outcome ON public.backup_restore_test_history USING btree (outcome, finished_at DESC);
