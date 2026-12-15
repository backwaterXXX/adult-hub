"""Keep what a performer merge replaced, so one bad pair can be undone.

``tools/report_face_pipeline.py`` shows how many films a name change reaches; the
merge tools themselves were the one destructive step with no way back except a
whole-database restore, which also discards every analysis, decision and proposal
stored after the dump.

This table stores the previous state of everything a merge touches - the cast of
each changed film, the photo and biography rows of the names involved, and the
alias rows - written in the same transaction as the merge. ``common.
performer_merge_journal.undo_merge`` puts it back, and the row keeps the merge id,
the actor and when it was undone.
"""

from __future__ import annotations

from common.migrations.base import Migration


def apply(conn, **_kwargs) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS public.performer_merge_journal (
            merge_id text PRIMARY KEY,
            plan_id text,
            alias text NOT NULL,
            canonical text NOT NULL,
            actor text,
            payload jsonb NOT NULL CHECK (jsonb_typeof(payload) = 'object'),
            created_at timestamp with time zone NOT NULL DEFAULT CURRENT_TIMESTAMP,
            undone_at timestamp with time zone,
            undone_by text
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS performer_merge_journal_recent"
        " ON public.performer_merge_journal (created_at DESC)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS performer_merge_journal_pending"
        " ON public.performer_merge_journal (created_at DESC)"
        " WHERE undone_at IS NULL"
    )


migration = Migration(
    version=44,
    name="0044_performer_merge_journal",
    description="Record what a performer merge replaced so it can be undone",
    apply_fn=apply,
)
