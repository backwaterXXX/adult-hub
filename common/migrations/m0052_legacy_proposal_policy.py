"""Migration 0052: distinguish policy-deferred legacy suggestions from decisions.

Both legacy proposal queues could only say ``pending``, human ``rejected`` or
human ``accepted``/``approved``.  A policy decision to leave an ordinary optional
suggestion in history is neither rejection nor acceptance, so this migration
adds a fourth state ``deferred`` and an explicit, auditable policy record on the
row.  The rows themselves, human decisions and existing payloads are untouched.
"""

from __future__ import annotations

from typing import Any

from common.migrations.base import Migration

_COLUMNS = (
    "deferred_at timestamp with time zone",
    "deferred_by text",
    "policy_token text NOT NULL DEFAULT ''::text",
    "policy_reason text NOT NULL DEFAULT ''::text",
    "policy_batch_id text",
    "policy_checked_at timestamp with time zone",
    "policy_history jsonb NOT NULL DEFAULT '[]'::jsonb",
)

STATEMENTS = (
    "ALTER TABLE public.metadata_review_proposals"
    " DROP CONSTRAINT IF EXISTS metadata_review_proposals_status_check",
    "ALTER TABLE public.metadata_review_proposals"
    " ADD CONSTRAINT metadata_review_proposals_status_check CHECK"
    " (status = ANY (ARRAY['pending'::text, 'accepted'::text, 'rejected'::text,"
    " 'deferred'::text]))",
    *[f"ALTER TABLE public.metadata_review_proposals ADD COLUMN IF NOT EXISTS {column}"
      for column in _COLUMNS],
    "ALTER TABLE public.metadata_review_proposals"
    " DROP CONSTRAINT IF EXISTS metadata_review_proposals_policy_history_check",
    "ALTER TABLE public.metadata_review_proposals"
    " ADD CONSTRAINT metadata_review_proposals_policy_history_check"
    " CHECK (jsonb_typeof(policy_history) = 'array'::text)",
    "CREATE INDEX IF NOT EXISTS idx_metadata_review_deferred"
    " ON public.metadata_review_proposals (policy_batch_id, deferred_at DESC)"
    " WHERE status = 'deferred'::text",
    "CREATE INDEX IF NOT EXISTS idx_metadata_review_policy_check"
    " ON public.metadata_review_proposals (policy_checked_at, id)"
    " WHERE status = 'deferred'::text",
    "ALTER TABLE public.telegram_performer_proposals"
    " DROP CONSTRAINT IF EXISTS telegram_performer_proposals_status_check",
    "ALTER TABLE public.telegram_performer_proposals"
    " ADD CONSTRAINT telegram_performer_proposals_status_check CHECK"
    " (status = ANY (ARRAY['pending'::text, 'approved'::text, 'rejected'::text,"
    " 'deferred'::text]))",
    *[f"ALTER TABLE public.telegram_performer_proposals ADD COLUMN IF NOT EXISTS {column}"
      for column in _COLUMNS],
    "ALTER TABLE public.telegram_performer_proposals"
    " DROP CONSTRAINT IF EXISTS telegram_performer_proposals_policy_history_check",
    "ALTER TABLE public.telegram_performer_proposals"
    " ADD CONSTRAINT telegram_performer_proposals_policy_history_check"
    " CHECK (jsonb_typeof(policy_history) = 'array'::text)",
    "CREATE INDEX IF NOT EXISTS idx_telegram_performer_proposals_deferred"
    " ON public.telegram_performer_proposals (policy_batch_id, deferred_at DESC)"
    " WHERE status = 'deferred'::text",
    "CREATE INDEX IF NOT EXISTS idx_telegram_performer_proposals_policy_check"
    " ON public.telegram_performer_proposals (policy_checked_at, id)"
    " WHERE status = 'deferred'::text",
)


def apply(conn: Any, **_kwargs) -> None:
    for statement in STATEMENTS:
        conn.execute(statement)


migration = Migration(
    version=52,
    name="0052_legacy_proposal_policy",
    description=(
        "Add a durable policy-deferred state and audit fields to the two legacy "
        "proposal queues"
    ),
    apply_fn=apply,
)
