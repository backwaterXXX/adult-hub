"""Keep the face a match compared, beside the decision it produced.

A biometric decision is a claim about a face that lived in a temporary directory
for the length of one pHash job. The decision table stores the numbers; this table
stores the crop the numbers came from, so the person approving a proposal can see
what the detector saw instead of trusting a cosine. One crop per job: a rerun
replaces it, and deleting the decision cascade-deletes it.

``video_cast_proposals`` also gains the id of the job whose decision produced it,
which is the link the review screen follows to the crop.
"""

from __future__ import annotations

from common.migrations.base import Migration


def apply(conn, **_kwargs) -> None:
    conn.execute("""
        CREATE TABLE IF NOT EXISTS public.video_face_evidence (
            job_id text NOT NULL,
            video_id text NOT NULL,
            timestamp_seconds real NOT NULL,
            box_min_side integer NOT NULL,
            detector_score real,
            image_bytes bytea NOT NULL,
            image_sha256 text NOT NULL,
            model_version text,
            created_at timestamp with time zone NOT NULL DEFAULT CURRENT_TIMESTAMP,
            CONSTRAINT video_face_evidence_pkey PRIMARY KEY (job_id),
            CONSTRAINT video_face_evidence_timestamp_ck CHECK (timestamp_seconds >= 0),
            CONSTRAINT video_face_evidence_box_ck CHECK (box_min_side >= 0),
            CONSTRAINT video_face_evidence_image_ck
                CHECK (octet_length(image_bytes) BETWEEN 1 AND 200000),
            CONSTRAINT video_face_evidence_sha_ck CHECK (image_sha256 ~ '^[0-9a-f]{64}$'),
            CONSTRAINT video_face_evidence_job_fkey
                FOREIGN KEY (job_id) REFERENCES public.video_phash_jobs (id) ON DELETE CASCADE
        )
    """)
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_video_face_evidence_video "
        "ON public.video_face_evidence (video_id, created_at DESC)"
    )
    conn.execute(
        "ALTER TABLE public.video_cast_proposals "
        "ADD COLUMN IF NOT EXISTS decision_job_id text"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_video_cast_proposals_job "
        "ON public.video_cast_proposals (decision_job_id) "
        "WHERE decision_job_id IS NOT NULL"
    )


migration = Migration(
    version=40,
    name="0040_face_match_evidence",
    description="Keep the cropped face behind a biometric decision",
    apply_fn=apply,
)
