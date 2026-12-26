"""Say which run left a face ledger row, and let a retry wait without holding a lock.

Two things the night scan of 25.12 could not answer, both because the schema did not
ask them.

**Which attempt wrote this row?** ``video_face_decisions`` is keyed on ``job_id`` and
``video_face_evidence`` on ``(job_id, run_number)``, so a re-run of one task replaces or
joins the history of the task and leaves no mark of its own. A second run whose writes
all raised therefore still "saw" a decision and moments when it read its ledger back,
reported ``done``, deleted the frames that held the only real evidence, and queued a
proposal that named a performer from a run nobody was looking at. ``run_token`` is that
mark: minted per run (``common.face_run_attribution``), stamped on the decision and on
every moment, and asked for on the way back. Rows written before this migration carry
``NULL`` - they are history, and no current run may read them as its own.

**When may this row be tried again?** ``common.face_only_analysis.retry_or_exhaust`` had
no column to defer to, so it slept while the caller still held the queue row it had just
re-queued: the retry delay was paid in a row lock, and a worker killed during that sleep
left the row in ``processing`` for the recovery pass to notice an hour later.
``available_at`` lets the deferral live in the table instead - the row is ``queued``,
nobody holds it, and ``claim_next`` skips it until the backoff has passed.

``run_token`` is nullable and no existing writer is touched: ``NULL`` keeps the meaning it
had before, "this row does not claim a run", so history written before this migration
stays readable and simply cannot be mistaken for the current attempt.

``down`` is the mirror image and refuses to guess about data: the deferred-retry column
can always go (a row that waits is a row that is simply not claimed yet), and the ledger
rollback is migration 0059's problem, not this one's.
"""

from __future__ import annotations

from common.migrations.base import Migration

#: ``run_token`` shape, kept identical to ``common.face_run_attribution``.
RUN_TOKEN_CHECK = r"^[0-9a-f]{8}[0-9a-f]{8,32}$"

LEDGER_TABLES: tuple[str, ...] = ("video_face_decisions", "video_face_evidence")

QUEUE_TABLE = "video_face_analysis_jobs"


def _ledger_statements(table: str) -> tuple[str, ...]:
    return (
        f"ALTER TABLE public.{table} ADD COLUMN IF NOT EXISTS run_token text",
        f"ALTER TABLE public.{table} DROP CONSTRAINT IF EXISTS {table}_run_token_ck",
        f"ALTER TABLE public.{table} ADD CONSTRAINT {table}_run_token_ck"
        f" CHECK (run_token IS NULL OR run_token ~ '{RUN_TOKEN_CHECK}')",
    )


def apply(conn, **_kwargs) -> None:
    for table in LEDGER_TABLES:
        for statement in _ledger_statements(table):
            conn.execute(statement)
    # Same shape and same default as ``video_phash_jobs.available_at``, the queue this one
    # was modelled on: a fresh row is immediately claimable, and a deferred retry moves
    # the stamp forward instead of moving the row out of the queue. No new index - the
    # claim reads ``state = 'queued'`` ordered by ``created_at``, which the existing
    # ``video_face_analysis_jobs_queue`` index already covers.
    conn.execute(f"ALTER TABLE public.{QUEUE_TABLE} ADD COLUMN IF NOT EXISTS available_at"
                 " timestamptz NOT NULL DEFAULT CURRENT_TIMESTAMP")


def down(conn, **_kwargs) -> None:
    for table in LEDGER_TABLES:
        conn.execute(f"ALTER TABLE public.{table} DROP CONSTRAINT IF EXISTS"
                     f" {table}_run_token_ck")
        conn.execute(f"ALTER TABLE public.{table} DROP COLUMN IF EXISTS run_token")
    conn.execute(f"ALTER TABLE public.{QUEUE_TABLE} DROP COLUMN IF EXISTS available_at")


migration = Migration(
    version=60,
    name="0060_face_run_attribution",
    description="Attribute every face ledger row to the run that wrote it,"
                " and defer a retry in the queue instead of in a lock",
    apply_fn=apply,
    revert_fn=down,
)
