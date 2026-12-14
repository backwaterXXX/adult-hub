"""Store the shadow face decision taken for each pHash job."""

from __future__ import annotations

from common.migrations.base import Migration


def apply(conn, **_kwargs) -> None:
    conn.execute("""
        CREATE TABLE IF NOT EXISTS public.video_face_decisions (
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
            created_at timestamp with time zone NOT NULL DEFAULT CURRENT_TIMESTAMP,
            CONSTRAINT video_face_decisions_pkey PRIMARY KEY (job_id),
            CONSTRAINT video_face_decisions_level_ck
                CHECK (level = ANY (ARRAY['auto'::text, 'candidate'::text, 'no_result'::text])),
            CONSTRAINT video_face_decisions_reason_ck CHECK (btrim(reason) <> ''),
            CONSTRAINT video_face_decisions_threshold_ck CHECK (threshold > 0 AND threshold <= 1),
            CONSTRAINT video_face_decisions_margin_ck
                CHECK (required_margin >= 0 AND required_margin <= 1),
            CONSTRAINT video_face_decisions_support_ck CHECK (support >= 0),
            CONSTRAINT video_face_decisions_frames_ck
                CHECK (frames_in >= 0 AND frames_without_face >= 0 AND frames_multiple_faces >= 0
                       AND frames_small_face >= 0 AND frames_invalid >= 0 AND faces_usable >= 0),
            CONSTRAINT video_face_decisions_score_ck
                CHECK (score IS NULL OR (score >= -1 AND score <= 1)),
            CONSTRAINT video_face_decisions_job_fkey
                FOREIGN KEY (job_id) REFERENCES public.video_phash_jobs(id) ON DELETE CASCADE
        )
    """)
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_video_face_decisions_video "
        "ON public.video_face_decisions (video_id, created_at DESC)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_video_face_decisions_level "
        "ON public.video_face_decisions (level, created_at DESC)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_video_face_decisions_performer "
        "ON public.video_face_decisions (performer_id, created_at DESC) "
        "WHERE performer_id IS NOT NULL"
    )


migration = Migration(
    version=36,
    name="0036_video_face_decisions",
    description="Keep the shadow face match decision taken for each pHash job",
    apply_fn=apply,
)
