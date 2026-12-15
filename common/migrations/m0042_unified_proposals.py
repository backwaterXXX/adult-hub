"""One queue for everything a source claims about a film.

Four tables answered the same question in four shapes: cast claims, performer-name
matches, scene metadata and duplicate pairs. A reviewer could not ask "what is
waiting" in one place, one of those queues kept no record of who decided, and every
new source needed its own schema.

This migration adds the shared shape without touching any of them: proposals carry
their differences in ``payload``, a registry says what each kind means and whether a
human must decide it, and one events table records every status change with actor
and time. Existing tables keep working; Stage 6.2 starts reading from here.
"""

from __future__ import annotations

from common.migrations.base import Migration
from common.proposals import ensure_kinds



def apply(conn, **_kwargs) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS public.video_proposals (
            proposal_id text PRIMARY KEY,
            kind text NOT NULL,
            video_id text REFERENCES public.videos(id) ON DELETE CASCADE,
            performer_id text,
            source text NOT NULL,
            source_ref text,
            payload jsonb NOT NULL DEFAULT '{}'::jsonb,
            evidence jsonb NOT NULL DEFAULT '{}'::jsonb,
            confidence real,
            status text NOT NULL DEFAULT 'pending'
                CHECK (status = ANY (ARRAY['pending'::text, 'approved'::text, 'rejected'::text,
                                           'skipped'::text, 'withdrawn'::text, 'superseded'::text])),
            dedupe_key text NOT NULL,
            created_at timestamp with time zone NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at timestamp with time zone NOT NULL DEFAULT CURRENT_TIMESTAMP,
            decided_at timestamp with time zone,
            decided_by text,
            applied_at timestamp with time zone,
            applied_by text,
            superseded_by text REFERENCES public.video_proposals(proposal_id)
        )
        """
    )
    # One live proposal per claim: a re-run refreshes the pending row instead of
    # stacking a second one beside it, and a superseded claim stays readable.
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS video_proposals_live_claim"
        " ON public.video_proposals (dedupe_key) WHERE status = 'pending'"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS video_proposals_queue"
        " ON public.video_proposals (kind, status, created_at DESC)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS video_proposals_video"
        " ON public.video_proposals (video_id, created_at DESC)"
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS public.video_proposal_events (
            event_id bigserial PRIMARY KEY,
            proposal_id text NOT NULL
                REFERENCES public.video_proposals(proposal_id) ON DELETE CASCADE,
            action text NOT NULL,
            from_status text,
            to_status text NOT NULL,
            actor text,
            note text,
            at timestamp with time zone NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS video_proposal_events_proposal"
        " ON public.video_proposal_events (proposal_id, event_id)"
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS public.proposal_kinds (
            kind text PRIMARY KEY,
            subject text NOT NULL,
            apply_path text NOT NULL,
            human_only boolean NOT NULL DEFAULT true,
            payload_version integer NOT NULL DEFAULT 1
        )
        """
    )
    ensure_kinds(conn)


migration = Migration(
    version=42,
    name="0042_unified_proposals",
    description="Share one proposal queue across sources",
    apply_fn=apply,
)
