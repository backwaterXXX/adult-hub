"""Which task a face-analysis job id belongs to - asked before a ledger is written.

A face decision or a face evidence moment names the task that measured it, and since
0.8.20 there are two kinds of task: the analysis a pHash run files (whose row id *is*
the ``video_phash_jobs`` id) and a face-only run (a ``fo-…`` row that lives only in
``video_face_analysis_jobs``, because a look at a finished film must never mint a
fingerprint job). The night scan of 25.12 showed what happens when the ledger asks the
question implicitly through one foreign key: eight ``ForeignKeyViolation`` warnings, no
decision rows, no moments, and a queue row that still said ``done``.

So the question is asked out loud here, in one place, and both ledgers and the review
proposal read the same answer. Preferring the phash registry when a row is in both is
deliberate: it is the parent the single key had before, so a fingerprint job's retention
- delete the job, the ledger goes with it - is unchanged.

Nothing in this module writes.
"""

from __future__ import annotations

from typing import Any

PHASH_REGISTRY = "phash"
ANALYSIS_REGISTRY = "analysis"

REGISTRIES: tuple[str, ...] = (PHASH_REGISTRY, ANALYSIS_REGISTRY)

# The column that carries the parent in ``video_face_decisions`` and
# ``video_face_evidence``; the CHECK constraints of migration 0059 allow exactly one.
PARENT_COLUMN: dict[str, str] = {
    PHASH_REGISTRY: "phash_job_id",
    ANALYSIS_REGISTRY: "analysis_job_id",
}

# One round trip answers both membership questions, so a writer that needs the parent
# and the film cannot read half of each from two different snapshots.
_MEMBERSHIP_SQL = """
SELECT p.video_id IS NOT NULL, a.video_id IS NOT NULL, p.video_id, a.video_id
FROM (SELECT %s::text AS job_id) AS asked
LEFT JOIN video_phash_jobs p ON p.id = asked.job_id
LEFT JOIN video_face_analysis_jobs a ON a.job_id = asked.job_id
"""


class UnknownFaceJob(ValueError):
    """No task registry holds this job id, so no ledger may point at it."""


def resolve(conn, job_id: str) -> dict[str, Any]:
    """The owning task of *job_id*: registry, parent column and the film it names."""
    job = str(job_id or "").strip()
    if not job:
        raise UnknownFaceJob("A face ledger needs the job id it belongs to")
    row = conn.execute(_MEMBERSHIP_SQL, (job,)).fetchone()
    in_phash = bool(row[0]) if row else False
    in_analysis = bool(row[1]) if row else False
    if not in_phash and not in_analysis:
        raise UnknownFaceJob(
            f"Face job {job} is in neither video_phash_jobs nor video_face_analysis_jobs;"
            " its decision and evidence have no parent to be written under")
    # A queued phash analysis is filed under the fingerprint job's own id, and that was
    # the only parent these tables had: keeping it first is what leaves pHash retention
    # exactly as it was.
    registry = PHASH_REGISTRY if in_phash else ANALYSIS_REGISTRY
    film = row[2] if registry == PHASH_REGISTRY else row[3]
    return {
        "job_id": job,
        "registry": registry,
        "parent_column": PARENT_COLUMN[registry],
        "phash_job_id": job if registry == PHASH_REGISTRY else None,
        "analysis_job_id": job if registry == ANALYSIS_REGISTRY else None,
        "video_id": None if film is None else str(film),
    }


def require_registry(conn, job_id: str) -> str:
    """The registry that owns *job_id*, refusing a task that is nowhere."""
    return resolve(conn, job_id)["registry"]


def parent_pair(conn, job_id: str) -> tuple[Any, Any]:
    """``(phash_job_id, analysis_job_id)`` for an INSERT: the id once, the other NULL."""
    parents = resolve(conn, job_id)
    return parents["phash_job_id"], parents["analysis_job_id"]
