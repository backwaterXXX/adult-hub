"""Let a face ledger name the task it came from, even when that task is face-only.

``video_face_decisions.job_id`` and ``video_face_evidence.job_id`` each carried one
foreign key to ``video_phash_jobs(id) ON DELETE CASCADE``. That parent is right for
the analysis the pHash worker files, because its row id *is* the pHash job id. It is
wrong for a face-only run: ``face_only_analysis.face_only_job_id`` mints ``fo-…`` ids
and files them in ``video_face_analysis_jobs`` only - deliberately, because
inventing a ``video_phash_jobs`` row for a look that must never write a fingerprint
would put a fake task in the fingerprint queue's own table.

The night scan of 25.12 measured the consequence: every one of the eight ledger
writes of the face-only pass died with ``ForeignKeyViolation`` (four passes, decision
plus evidence), 0 of 215 decision rows carried a ``fo-`` job id, and the frame
directories were deleted with the moments inside them while the queue row reported
``done``. The proposal table has no such key, so exactly one half of the pair survived
- a claim naming a performer with no stored moment behind it.

Both parents are therefore named in both ledgers:

* ``phash_job_id`` - the fingerprint task, ``ON DELETE CASCADE``, which is what the
  single old key meant, kept under its own column so the pHash retention path is
  byte-for-byte the one it was (deleting a phash job still takes its ledgers);
* ``analysis_job_id`` - the face-analysis queue row, also ``ON DELETE CASCADE``, so a
  queue row that is deleted or cancelled takes its ledger with it instead of leaving
  biometric bytes owned by nothing.

``CHECK (num_nonnulls(phash_job_id, analysis_job_id) = 1)`` says one parent, and
``CHECK (coalesce(phash_job_id, analysis_job_id) = job_id)`` says it is the parent the
``job_id`` names: a ledger cannot be pointed at one task while filed under another.
An unknown id now has nowhere to be written, which is the point - the night's failure
was silent because the row it would have contradicted did not exist.

Existing rows are backfilled with ``phash_job_id = job_id``: under the key this
replaces, that value was guaranteed to reference a live ``video_phash_jobs`` row, so
the backfill cannot fail and no history is rewritten.
"""

from __future__ import annotations

from common.migrations.base import Migration

TABLES: tuple[str, ...] = ("video_face_evidence", "video_face_decisions")


def _statements(table: str) -> tuple[str, ...]:
    return (
        f"ALTER TABLE public.{table} ADD COLUMN IF NOT EXISTS phash_job_id text",
        f"ALTER TABLE public.{table} ADD COLUMN IF NOT EXISTS analysis_job_id text",
        # Only a row that names no parent yet is backfilled. A row the new writers
        # filed against a queue task already has its one parent, and giving it a
        # second one would be exactly the fabrication this table exists to prevent.
        f"UPDATE public.{table} SET phash_job_id = job_id"
        " WHERE phash_job_id IS NULL AND analysis_job_id IS NULL",
        f"ALTER TABLE public.{table} DROP CONSTRAINT IF EXISTS {table}_job_fkey",
        f"ALTER TABLE public.{table} DROP CONSTRAINT IF EXISTS {table}_phash_job_fkey",
        f"ALTER TABLE public.{table} ADD CONSTRAINT {table}_phash_job_fkey"
        f" FOREIGN KEY (phash_job_id) REFERENCES public.video_phash_jobs(id)"
        " ON DELETE CASCADE",
        f"ALTER TABLE public.{table} DROP CONSTRAINT IF EXISTS {table}_analysis_job_fkey",
        f"ALTER TABLE public.{table} ADD CONSTRAINT {table}_analysis_job_fkey"
        f" FOREIGN KEY (analysis_job_id) REFERENCES public.video_face_analysis_jobs(job_id)"
        " ON DELETE CASCADE",
        f"ALTER TABLE public.{table} DROP CONSTRAINT IF EXISTS {table}_parent_ck",
        f"ALTER TABLE public.{table} ADD CONSTRAINT {table}_parent_ck"
        " CHECK (num_nonnulls(phash_job_id, analysis_job_id) = 1)",
        f"ALTER TABLE public.{table} DROP CONSTRAINT IF EXISTS {table}_parent_job_ck",
        f"ALTER TABLE public.{table} ADD CONSTRAINT {table}_parent_job_ck"
        " CHECK (coalesce(phash_job_id, analysis_job_id) = job_id)",
        # Neither cascade parent is indexed by the primary key: ``job_id`` leads it,
        # ``analysis_job_id`` appears nowhere in an index. Without these, deleting one
        # queue row would scan the whole ledger to find what it owns.
        f"CREATE INDEX IF NOT EXISTS idx_{table}_phash_job ON public.{table} (phash_job_id)"
        " WHERE phash_job_id IS NOT NULL",
        f"CREATE INDEX IF NOT EXISTS idx_{table}_analysis_job ON public.{table} (analysis_job_id)"
        " WHERE analysis_job_id IS NOT NULL",
    )


def apply(conn, **_kwargs) -> None:
    for table in TABLES:
        for statement in _statements(table):
            conn.execute(statement)


class RollbackNeedsConsent(RuntimeError):
    """Schema 58 cannot hold these rows, so rolling back means deleting them."""


def _has_parent_columns(conn) -> bool:
    """Whether this database is at 59 yet - a second revert must not error out."""
    row = conn.execute(
        "SELECT count(*) FROM information_schema.columns"
        " WHERE table_schema = 'public' AND table_name = ANY (%s)"
        "   AND column_name IN ('phash_job_id', 'analysis_job_id')",
        (list(TABLES),),
    ).fetchone()
    return bool(row and int(row[0] or 0) > 0)


def _face_only_jobs(conn) -> list[str]:
    """Ledger rows whose task is a queue row, which schema 58 has no parent for."""
    rows = conn.execute(
        "SELECT DISTINCT job_id FROM video_face_decisions WHERE phash_job_id IS NULL"
        " UNION SELECT DISTINCT job_id FROM video_face_evidence WHERE phash_job_id IS NULL"
    ).fetchall()
    return [str(row[0]) for row in rows]


def down(conn, *, drop_face_only_ledgers: bool = False, **_kwargs) -> None:
    """Restore the single ``job_id -> video_phash_jobs`` key of schema 58.

    The old key is the whole point of the rollback and the whole limit of it: a
    ``fo-…`` ledger row has no fingerprint job to name, so the constraint this restores
    cannot hold it. Rather than fail with a bare ``ForeignKeyViolation`` halfway through a
    half-rewritten table, the rollback counts those rows first and refuses unless an
    operator says the word - deleting a face-only ledger is deleting the only durable
    record that a face-only run ever measured that film.

    The proposals those rows supported go with them. Leaving a claim that names a
    performer above a film whose evidence has just been dropped is the exact state the
    night scan produced by accident; a rollback must not produce it on purpose.
    """
    face_only = _face_only_jobs(conn) if _has_parent_columns(conn) else []
    if face_only and not drop_face_only_ledgers:
        raise RollbackNeedsConsent(
            f"Rolling back to schema 58 would delete the face-only ledger of"
            f" {len(face_only)} job(s) (e.g. {face_only[:3]}), which the single"
            " video_phash_jobs key cannot hold; rerun with"
            " drop_face_only_ledgers=True after the review queue for those films"
            " has been settled")
    if face_only:
        placeholders = ", ".join(["%s"] * len(face_only))
        conn.execute("DELETE FROM video_face_evidence WHERE job_id IN ("
                     + placeholders + ")", tuple(face_only))
        conn.execute("DELETE FROM video_face_decisions WHERE job_id IN ("
                     + placeholders + ")", tuple(face_only))
        conn.execute("DELETE FROM video_cast_proposals WHERE decision_job_id IN ("
                     + placeholders + ")", tuple(face_only))
        conn.execute("DELETE FROM video_proposals WHERE kind = 'cast'"
                     " AND source_ref IN (" + placeholders + ")", tuple(face_only))
    for table in TABLES:
        for statement in (
            f"ALTER TABLE public.{table} DROP CONSTRAINT IF EXISTS {table}_parent_ck",
            f"ALTER TABLE public.{table} DROP CONSTRAINT IF EXISTS {table}_parent_job_ck",
            f"DROP INDEX IF EXISTS public.idx_{table}_phash_job",
            f"DROP INDEX IF EXISTS public.idx_{table}_analysis_job",
            f"ALTER TABLE public.{table} DROP CONSTRAINT IF EXISTS {table}_phash_job_fkey",
            f"ALTER TABLE public.{table} DROP CONSTRAINT IF EXISTS {table}_analysis_job_fkey",
            f"ALTER TABLE public.{table} DROP COLUMN IF EXISTS phash_job_id",
            f"ALTER TABLE public.{table} DROP COLUMN IF EXISTS analysis_job_id",
            # Rebuilt after the columns are gone: a validated foreign key on ``job_id``
            # is what schema 58 promised, and every surviving row names a live job.
            f"ALTER TABLE public.{table} DROP CONSTRAINT IF EXISTS {table}_job_fkey",
            f"ALTER TABLE public.{table} ADD CONSTRAINT {table}_job_fkey"
            " FOREIGN KEY (job_id) REFERENCES public.video_phash_jobs(id)"
            " ON DELETE CASCADE",
        ):
            conn.execute(statement)


migration = Migration(
    version=59,
    name="0059_face_ledger_job_identity",
    description="Name the real parent task of every face decision and evidence row",
    apply_fn=apply,
    revert_fn=down,
)
