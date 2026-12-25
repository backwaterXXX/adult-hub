"""Let one evidence row mean one moment of the film, instead of one crop per job.

``video_face_evidence`` was keyed on ``job_id`` alone, so a job could hold a single
row and a rerun replaced it. The consequence measured in the 25.12 reports: 90 rows
covered 90 films, at most one per film, while 40 stored decisions claimed support of
2 to 21 distinct moments. The moments were measured and thrown away with the frame
directory, so nothing durable could show a second, time-separated moment - and the
stored-only replay of the auto-cast gate passed its temporal check on an empty
timestamp list, which is a pass that proves nothing.

The row is therefore re-keyed to ``(job_id, run_number, moment_ordinal)``:

* ``run_number`` says which attempt of the job the ledger came from, so a rerun
  writes the next number instead of relabelling bytes that were measured earlier;
* ``moment_ordinal`` numbers the certified moments of one run, 1..N, and 0 is
  reserved for the run's own ledger row, which carries no moment. That row is what
  separates "measured, zero independent moments" from "never recorded anything":
  with no rows at all the answer is unknown, with a ledger row and no ordinal >= 1
  the answer is a measured zero.

``timestamp_seconds``, ``box_min_side``, ``image_bytes`` and ``image_sha256`` become
nullable so a moment can be recorded without storing a second picture: the run keeps
the one crop it kept before (the frame the score came from) and the remaining moments
are recorded as stamps plus, where the crop was in hand, the digest of bytes that were
already measured. No new face picture and no embedding is written by this change.

Old rows are untouched by the re-key beyond gaining the defaults ``run_number = 1``
and ``moment_ordinal = 1``, which is exactly what they are: one crop of one moment.
"""

from __future__ import annotations

from common.migrations.base import Migration

# A job analyses at most ``DEFAULT_ML_MAX_FRAMES`` frames, so the ordinal domain is
# bounded by the sampler and not by an arbitrary limit; the check keeps a runaway
# writer from inventing rows.
MAX_MOMENTS_PER_RUN = 32

_STATEMENTS: tuple[str, ...] = (
    "ALTER TABLE public.video_face_evidence "
    "ADD COLUMN IF NOT EXISTS run_number integer NOT NULL DEFAULT 1",
    "ALTER TABLE public.video_face_evidence "
    "ADD COLUMN IF NOT EXISTS moment_ordinal smallint NOT NULL DEFAULT 1",
    "ALTER TABLE public.video_face_evidence ALTER COLUMN timestamp_seconds DROP NOT NULL",
    "ALTER TABLE public.video_face_evidence ALTER COLUMN image_bytes DROP NOT NULL",
    "ALTER TABLE public.video_face_evidence ALTER COLUMN image_sha256 DROP NOT NULL",
    "ALTER TABLE public.video_face_evidence ALTER COLUMN box_min_side SET DEFAULT 0",
    # Both checks were written for columns that could not be NULL. Postgres lets a
    # NULL satisfy a check, so the behaviour is unchanged, but the constraint text is
    # restated so the upgraded database and a fresh install agree.
    "ALTER TABLE public.video_face_evidence "
    "DROP CONSTRAINT IF EXISTS video_face_evidence_timestamp_ck",
    "ALTER TABLE public.video_face_evidence "
    "ADD CONSTRAINT video_face_evidence_timestamp_ck "
    "CHECK (timestamp_seconds IS NULL OR timestamp_seconds >= 0)",
    "ALTER TABLE public.video_face_evidence "
    "DROP CONSTRAINT IF EXISTS video_face_evidence_sha_ck",
    "ALTER TABLE public.video_face_evidence "
    "ADD CONSTRAINT video_face_evidence_sha_ck "
    "CHECK (image_sha256 IS NULL OR image_sha256 ~ '^[0-9a-f]{64}$')",
    "ALTER TABLE public.video_face_evidence "
    "DROP CONSTRAINT IF EXISTS video_face_evidence_pkey",
    "ALTER TABLE public.video_face_evidence "
    "ADD CONSTRAINT video_face_evidence_pkey PRIMARY KEY (job_id, run_number, moment_ordinal)",
    "ALTER TABLE public.video_face_evidence "
    "DROP CONSTRAINT IF EXISTS video_face_evidence_run_ck",
    "ALTER TABLE public.video_face_evidence "
    "ADD CONSTRAINT video_face_evidence_run_ck CHECK (run_number BETWEEN 1 AND 100000)",
    "ALTER TABLE public.video_face_evidence "
    "DROP CONSTRAINT IF EXISTS video_face_evidence_ordinal_ck",
    "ALTER TABLE public.video_face_evidence "
    "ADD CONSTRAINT video_face_evidence_ordinal_ck "
    f"CHECK (moment_ordinal BETWEEN 0 AND {MAX_MOMENTS_PER_RUN})",
    # A row without bytes must still be a real statement about the film.
    "ALTER TABLE public.video_face_evidence "
    "DROP CONSTRAINT IF EXISTS video_face_evidence_shape_ck",
    "ALTER TABLE public.video_face_evidence "
    "ADD CONSTRAINT video_face_evidence_shape_ck CHECK ("
    "  (moment_ordinal = 0 AND timestamp_seconds IS NULL AND image_bytes IS NULL"
    "   AND image_sha256 IS NULL)"
    "  OR (moment_ordinal >= 1 AND timestamp_seconds IS NOT NULL)"
    "  )",
    "CREATE INDEX IF NOT EXISTS idx_video_face_evidence_moments "
    "ON public.video_face_evidence (job_id, run_number, timestamp_seconds)",
    # The review screen and the reports ask per film; the old index sorted on the
    # crop's creation time, which a rerun used to reset.
    "CREATE INDEX IF NOT EXISTS idx_video_face_evidence_video_run "
    "ON public.video_face_evidence (video_id, run_number DESC, moment_ordinal)",
)


def apply(conn, **_kwargs) -> None:
    for statement in _STATEMENTS:
        conn.execute(statement)


migration = Migration(
    version=58,
    name="0058_face_evidence_moments",
    description="Key face evidence on the moment it came from, not on the job",
    apply_fn=apply,
)
