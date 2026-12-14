"""Remember when an approved claim actually reached the cast.

Approving a proposal records a decision; writing ``videos.performers`` is a
separate, deliberate step. These two columns keep the moment and the actor of
that step, so the review screen can tell "approved and written" from "approved
but still missing from the film", and a name removed by hand later stops looking
like an applied suggestion.
"""

from __future__ import annotations

from common.migrations.base import Migration


def apply(conn, **_kwargs) -> None:
    conn.execute(
        "ALTER TABLE public.video_cast_proposals "
        "ADD COLUMN IF NOT EXISTS applied_at timestamp with time zone"
    )
    conn.execute(
        "ALTER TABLE public.video_cast_proposals "
        "ADD COLUMN IF NOT EXISTS applied_by text"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_video_cast_proposals_unapplied "
        "ON public.video_cast_proposals (video_id) "
        "WHERE status = 'approved' AND applied_at IS NULL"
    )


migration = Migration(
    version=39,
    name="0039_cast_proposal_application",
    description="Trace when an approved cast proposal was written to the film",
    apply_fn=apply,
)
