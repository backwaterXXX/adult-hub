"""One proposal table for every source of cast evidence, with its own history.

OCR, pHash, StashDB, duplicates, titles, experimental matchers and hand edits all
say the same thing - "this performer is probably in this film" - and each one used
to carry its own bookkeeping. They now write rows here, marked with the source
that produced them, and a review changes the status instead of overwriting the
evidence. Every change is appended to the events table so a decision can be
traced and reverted.
"""

from __future__ import annotations

from common.migrations.base import Migration

SOURCES = ("ocr", "phash", "stashdb", "duplicate", "title", "experiment", "manual")
STATUSES = ("pending", "approved", "rejected", "withdrawn")


def _sql_array(values: tuple[str, ...]) -> str:
    return "ARRAY[" + ", ".join(f"'{value}'::text" for value in values) + "]"


def apply(conn, **_kwargs) -> None:
    conn.execute(f"""
        CREATE TABLE IF NOT EXISTS public.video_cast_proposals (
            proposal_id text NOT NULL,
            video_id text NOT NULL,
            performer_id text,
            performer_name text NOT NULL,
            source text NOT NULL,
            status text NOT NULL DEFAULT 'pending',
            confidence real,
            evidence jsonb NOT NULL DEFAULT '{{}}'::jsonb,
            note text,
            created_at timestamp with time zone NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at timestamp with time zone NOT NULL DEFAULT CURRENT_TIMESTAMP,
            decided_at timestamp with time zone,
            decided_by text,
            CONSTRAINT video_cast_proposals_pkey PRIMARY KEY (proposal_id),
            CONSTRAINT video_cast_proposals_source_ck CHECK (source = ANY ({_sql_array(SOURCES)})),
            CONSTRAINT video_cast_proposals_status_ck CHECK (status = ANY ({_sql_array(STATUSES)})),
            CONSTRAINT video_cast_proposals_name_ck CHECK (btrim(performer_name) <> ''),
            CONSTRAINT video_cast_proposals_confidence_ck
                CHECK (confidence IS NULL OR (confidence >= 0 AND confidence <= 1)),
            CONSTRAINT video_cast_proposals_decided_ck
                CHECK (status IN ('pending', 'withdrawn') OR decided_at IS NOT NULL),
            CONSTRAINT video_cast_proposals_evidence_ck CHECK (jsonb_typeof(evidence) = 'object')
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS public.video_cast_proposal_events (
            event_id bigserial NOT NULL,
            proposal_id text NOT NULL,
            action text NOT NULL,
            from_status text,
            to_status text NOT NULL,
            actor text,
            note text,
            created_at timestamp with time zone NOT NULL DEFAULT CURRENT_TIMESTAMP,
            CONSTRAINT video_cast_proposal_events_pkey PRIMARY KEY (event_id),
            CONSTRAINT video_cast_proposal_events_action_ck
                CHECK (action = ANY (ARRAY['created'::text, 'approved'::text,
                                           'rejected'::text, 'reverted'::text,
                                           'withdrawn'::text])),
            CONSTRAINT video_cast_proposal_events_to_status_ck
                CHECK (to_status = ANY (ARRAY['pending'::text, 'approved'::text,
                                              'rejected'::text, 'withdrawn'::text])),
            CONSTRAINT video_cast_proposal_events_proposal_fkey
                FOREIGN KEY (proposal_id) REFERENCES public.video_cast_proposals (proposal_id)
                ON DELETE CASCADE
        )
    """)
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_video_cast_proposals_evidence "
        "ON public.video_cast_proposals "
        "(video_id, source, coalesce(performer_id, ''), lower(performer_name))"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_video_cast_proposals_video "
        "ON public.video_cast_proposals (video_id, status)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_video_cast_proposals_source "
        "ON public.video_cast_proposals (source, status, created_at DESC)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_video_cast_proposal_events_proposal "
        "ON public.video_cast_proposal_events (proposal_id, created_at DESC)"
    )


migration = Migration(
    version=38,
    name="0038_video_cast_proposals",
    description="One proposal table for every cast source, with review history",
    apply_fn=apply,
)
