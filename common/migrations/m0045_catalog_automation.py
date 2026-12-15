"""Give the catalog automation a place to think, remember and be undone.

Four tables, each with one job:

``automation_rules``
    the registry: one row per rule id, its class of decision, the reason a person
    can read, the version that invalidates earlier outcomes, and the switch that
    turns it off. Seeded by ``common.automation.ensure_rules`` from the same
    registry the code uses, so a half-restored database cannot lose it.
``automation_proposal_state``
    one row per proposal: what the last evaluation concluded and the hash of the
    inputs it saw. This is what keeps a pass from repeating an analysis whose
    answer cannot have changed.
``automation_decisions``
    the history: decision, outcome, whether data actually changed, whether a cast
    appeared for the first time, what the write left behind, and whether it was
    reverted. A decision without a change and a change without a decision stay
    distinguishable.
``processing_state``
    the incremental ledger: per film and stage, the input version, the algorithm
    version, the last outcome and when a retry is due. A stage that reached a
    conclusion is not asked again until its inputs or its code change.

``performer_merge_journal`` also gains ``undo_report``: the last undo of a merge
keeps its conflict report next to the journal row, so "what did the undo touch,
and what did it refuse to touch" survives the command that produced it.
"""

from __future__ import annotations

from typing import Any

from common.migrations.base import Migration

STATEMENTS = (
    """
    CREATE TABLE IF NOT EXISTS public.automation_rules (
        rule_id text PRIMARY KEY,
        decision text NOT NULL,
        title text NOT NULL,
        reason text NOT NULL,
        rule_version integer NOT NULL DEFAULT 1,
        enabled boolean NOT NULL DEFAULT true,
        created_at timestamp with time zone NOT NULL DEFAULT CURRENT_TIMESTAMP,
        updated_at timestamp with time zone NOT NULL DEFAULT CURRENT_TIMESTAMP,
        CONSTRAINT automation_rules_decision_ck
            CHECK (decision = ANY (ARRAY['auto_apply','defer','review','reject']::text[])),
        CONSTRAINT automation_rules_rule_id_ck CHECK (btrim(rule_id) <> ''::text),
        CONSTRAINT automation_rules_version_ck CHECK (rule_version >= 1)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS public.automation_proposal_state (
        proposal_id text PRIMARY KEY
            REFERENCES public.video_proposals(proposal_id) ON DELETE CASCADE,
        rule_id text NOT NULL,
        decision text NOT NULL,
        evaluated_hash text NOT NULL,
        evaluated_at timestamp with time zone NOT NULL DEFAULT CURRENT_TIMESTAMP,
        defer_count integer NOT NULL DEFAULT 0,
        next_attempt_at timestamp with time zone,
        details jsonb NOT NULL DEFAULT '{}'::jsonb,
        CONSTRAINT automation_proposal_state_decision_ck
            CHECK (decision = ANY (ARRAY['auto_apply','defer','review','reject']::text[])),
        CONSTRAINT automation_proposal_state_defer_ck CHECK (defer_count >= 0),
        CONSTRAINT automation_proposal_state_details_ck
            CHECK (jsonb_typeof(details) = 'object'::text)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS public.automation_decisions (
        decision_id bigint GENERATED ALWAYS AS IDENTITY,
        proposal_id text REFERENCES public.video_proposals(proposal_id) ON DELETE CASCADE,
        video_id text,
        kind text NOT NULL,
        rule_id text NOT NULL,
        rule_version integer NOT NULL DEFAULT 1,
        decision text NOT NULL,
        outcome text NOT NULL,
        reason text NOT NULL,
        changed boolean NOT NULL DEFAULT false,
        cast_first boolean NOT NULL DEFAULT false,
        cast_widened boolean NOT NULL DEFAULT false,
        details jsonb NOT NULL DEFAULT '{}'::jsonb,
        actor text NOT NULL,
        at timestamp with time zone NOT NULL DEFAULT CURRENT_TIMESTAMP,
        reverted_at timestamp with time zone,
        reverted_by text,
        CONSTRAINT automation_decisions_pkey PRIMARY KEY (decision_id),
        CONSTRAINT automation_decisions_decision_ck
            CHECK (decision = ANY (ARRAY['auto_apply','defer','review','reject']::text[])),
        CONSTRAINT automation_decisions_outcome_ck
            CHECK (outcome = ANY (ARRAY['applied','closed','deferred','queued_for_review',
                                        'rejected','reverted','failed']::text[])),
        CONSTRAINT automation_decisions_details_ck
            CHECK (jsonb_typeof(details) = 'object'::text)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS public.processing_state (
        video_id text NOT NULL REFERENCES public.videos(id) ON DELETE CASCADE,
        stage text NOT NULL,
        input_version text NOT NULL,
        algorithm_version text NOT NULL,
        outcome text NOT NULL,
        reason text,
        attempt_count integer NOT NULL DEFAULT 0,
        error_streak integer NOT NULL DEFAULT 0,
        last_attempt_at timestamp with time zone NOT NULL DEFAULT CURRENT_TIMESTAMP,
        next_attempt_at timestamp with time zone,
        updated_at timestamp with time zone NOT NULL DEFAULT CURRENT_TIMESTAMP,
        CONSTRAINT processing_state_pkey PRIMARY KEY (video_id, stage),
        CONSTRAINT processing_state_outcome_ck
            CHECK (outcome = ANY (ARRAY['done','no_match','error','skipped']::text[])),
        CONSTRAINT processing_state_attempts_ck CHECK (attempt_count >= 0 AND error_streak >= 0)
    )
    """,
    "CREATE INDEX IF NOT EXISTS automation_decisions_recent"
    " ON public.automation_decisions (at DESC, decision_id DESC)",
    "CREATE INDEX IF NOT EXISTS automation_decisions_rule"
    " ON public.automation_decisions (rule_id, at DESC)",
    "CREATE INDEX IF NOT EXISTS automation_decisions_video"
    " ON public.automation_decisions (video_id, at DESC)",
    "CREATE INDEX IF NOT EXISTS automation_decisions_open_reverts"
    " ON public.automation_decisions (at DESC) WHERE changed AND reverted_at IS NULL",
    "CREATE INDEX IF NOT EXISTS automation_proposal_state_due"
    " ON public.automation_proposal_state (decision, next_attempt_at)",
    "CREATE INDEX IF NOT EXISTS processing_state_due"
    " ON public.processing_state (stage, next_attempt_at)",
    "CREATE INDEX IF NOT EXISTS processing_state_outcome"
    " ON public.processing_state (stage, outcome)",
    "ALTER TABLE public.performer_merge_journal"
    " ADD COLUMN IF NOT EXISTS undo_report jsonb",
)


def apply(conn: Any, **_kwargs) -> None:
    for statement in STATEMENTS:
        conn.execute(statement)


migration = Migration(
    version=45,
    name="0045_catalog_automation",
    description="Rules, decision history, evaluation memory and the incremental ledger",
    apply_fn=apply,
)
