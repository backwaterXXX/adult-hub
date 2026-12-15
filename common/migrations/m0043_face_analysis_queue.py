"""A waiting room for face analysis, so a slow detector cannot hold pHash open.

Stage 5.5 gave detection its own process but the worker still waited for the
result: a film whose frames took forty seconds to score kept the pHash queue busy
for forty seconds after the fingerprint was already stored. Person analysis is not
part of a fingerprint, and a backfill would turn that wait into the bottleneck.

One row per pHash job names the frames an extraction left behind; a separate
worker claims it, scores it and deletes the directory. Nothing else changes: the
decision, the evidence and the proposal are written by the same code that wrote
them before.
"""

from __future__ import annotations

from common.migrations.base import Migration


def apply(conn, **_kwargs) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS public.video_face_analysis_jobs (
            job_id text PRIMARY KEY,
            video_id text NOT NULL REFERENCES public.videos(id) ON DELETE CASCADE,
            frames_dir text NOT NULL,
            state text NOT NULL DEFAULT 'queued'
                CHECK (state = ANY (ARRAY['queued'::text, 'processing'::text, 'done'::text,
                                           'failed'::text, 'skipped'::text])),
            attempts integer NOT NULL DEFAULT 0,
            model_version text,
            level text,
            reason text,
            error text,
            created_at timestamp with time zone NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at timestamp with time zone NOT NULL DEFAULT CURRENT_TIMESTAMP,
            started_at timestamp with time zone,
            finished_at timestamp with time zone
        )
        """
    )
    # One index serves both the claim and the operator's question "what is left".
    conn.execute(
        "CREATE INDEX IF NOT EXISTS video_face_analysis_jobs_queue"
        " ON public.video_face_analysis_jobs (state, created_at)"
    )


migration = Migration(
    version=43,
    name="0043_face_analysis_queue",
    description="Queue face analysis so pHash never waits for a detector",
    apply_fn=apply,
)
