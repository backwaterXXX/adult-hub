"""Migration 0017: durable Telegram channel access state and per-account recheck metadata."""

from __future__ import annotations

from typing import Any

from common.migrations.base import Migration

STATEMENTS = (
    "ALTER TABLE public.telegram_account_channels "
    "ADD COLUMN IF NOT EXISTS reason_code text DEFAULT ''::text NOT NULL",
    "ALTER TABLE public.telegram_account_channels "
    "ADD COLUMN IF NOT EXISTS recheck_required boolean DEFAULT false NOT NULL",
    """
    WITH normalized AS (
        SELECT
            ctid,
            account_id,
            CASE
                WHEN btrim(channel_id) LIKE '-100%' THEN substr(btrim(channel_id), 5)
                ELSE ltrim(btrim(channel_id), '-')
            END AS canon_id,
            last_checked_at
        FROM public.telegram_account_channels
    ),
    ranked AS (
        SELECT
            ctid,
            account_id,
            canon_id,
            row_number() OVER (
                PARTITION BY account_id, canon_id
                ORDER BY last_checked_at DESC NULLS LAST, ctid DESC
            ) AS rn
        FROM normalized
    )
    DELETE FROM public.telegram_account_channels t
    USING ranked r
    WHERE t.ctid = r.ctid AND r.rn > 1
    """,
    """
    UPDATE public.telegram_account_channels
    SET channel_id = CASE
        WHEN btrim(channel_id) LIKE '-100%' THEN substr(btrim(channel_id), 5)
        ELSE ltrim(btrim(channel_id), '-')
    END
    WHERE channel_id <> CASE
        WHEN btrim(channel_id) LIKE '-100%' THEN substr(btrim(channel_id), 5)
        ELSE ltrim(btrim(channel_id), '-')
    END
    """,
    """
    UPDATE public.telegram_account_channels
    SET
        access_status = 'unknown',
        recheck_required = true,
        reason_code = CASE
            WHEN reason_code = '' THEN 'legacy_unverified_denial'
            ELSE reason_code
        END
    WHERE access_status IN ('no_access', 'inaccessible')
    """,
    """
    CREATE TABLE IF NOT EXISTS public.telegram_channel_access (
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
        CONSTRAINT telegram_channel_access_status_check CHECK (
            status = ANY (ARRAY['accessible'::text, 'hidden'::text, 'withdrawn'::text, 'unknown'::text])
        )
    )
    """,
    """
    DO $$
    BEGIN
        IF NOT EXISTS (
            SELECT 1 FROM pg_constraint
            WHERE conname = 'telegram_channel_access_pkey'
              AND conrelid = 'public.telegram_channel_access'::regclass
        ) THEN
            ALTER TABLE ONLY public.telegram_channel_access
                ADD CONSTRAINT telegram_channel_access_pkey PRIMARY KEY (channel_id);
        END IF;
    END$$
    """,
    "CREATE INDEX IF NOT EXISTS idx_telegram_channel_access_status "
    "ON public.telegram_channel_access USING btree (status, next_retry_at)",
)


def apply(conn: Any, **_kwargs) -> None:
    for statement in STATEMENTS:
        conn.execute(statement)


migration = Migration(
    version=17,
    name="0017_telegram_channel_access_state",
    description="Persist canonical Telegram channel access state and mark legacy denials for recheck",
    apply_fn=apply,
)
