"""Prioritise pHash jobs that likely prove a duplicate."""

from common.migrations.base import Migration


def apply(conn, **_kwargs):
    conn.execute(
        "ALTER TABLE public.video_phash_jobs ADD COLUMN IF NOT EXISTS priority integer NOT NULL DEFAULT 100"
    )
    # The transfer budget is the scarce resource: queued jobs whose video has
    # a same-fingerprint twin or a same-duration twin prove a duplicate as
    # soon as they complete, so they jump ahead of the generic backlog.
    conn.execute(
        """
        UPDATE video_phash_jobs j SET priority = 0
        WHERE j.priority > 0
          AND (
            EXISTS (SELECT 1 FROM video_fingerprints f
                    JOIN video_fingerprints f2 ON f2.fingerprint = f.fingerprint
                    WHERE f.video_id = j.video_id AND f2.video_id <> j.video_id)
            OR EXISTS (SELECT 1 FROM videos v
                        JOIN videos v2 ON v2.duration = v.duration
                        WHERE v.id = j.video_id AND v.duration >= 60 AND v2.id <> j.video_id)
          )
        """
    )


migration = Migration(
    version=33,
    name="0033_phash_job_priority",
    description="Prioritise pHash jobs for likely duplicates",
    apply_fn=apply,
)
