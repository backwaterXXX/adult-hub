"""Migration 0025: claim-attempt counter for the durable jobs queue."""

from __future__ import annotations

from typing import Any

from common.migrations.base import Migration

# Each claim increments ``attempts``. A job abandoned by dead workers
# MAX_JOB_ATTEMPTS times fails with ``attempts_exhausted`` instead of
# wedging the single worker forever (see common.job_queue).
STATEMENTS = (
    "ALTER TABLE public.video_duplicate_jobs "
    "ADD COLUMN IF NOT EXISTS attempts integer NOT NULL DEFAULT 0",
)


def apply(conn: Any, **_kwargs) -> None:
    for statement in STATEMENTS:
        conn.execute(statement)


migration = Migration(
    version=25,
    name="0025_duplicate_job_attempts",
    description="Count job claims so recovery can cap retries of abandoned jobs",
    apply_fn=apply,
)
