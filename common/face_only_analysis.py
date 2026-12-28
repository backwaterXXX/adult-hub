"""Face analysis for films whose fingerprint is already finished.

A stored pHash used to end the conversation about a film. ``phash_jobs.enqueue``
reports ``complete`` as soon as ``video_phash_provenance`` matches the current
``video_fingerprints`` row, the scheduled route takes the answer as "nothing to
do", and no frames are ever extracted - so the face matcher never sees the film
again. For the cohort measured in ``docs/local/raport-cover-priority-2512.md``
that is 48 films which are *not* missing a fingerprint: they are missing a look.

This module is that look. It files work in the queue the analysis worker already
reads (``video_face_analysis_jobs``), under its own source kind, so the film is
scored without touching the fingerprint it already has:

* nothing about an existing fingerprint is read-modify-written. The route never
  inserts, updates or deletes ``video_fingerprints``, ``video_phash_provenance``
  or ``video_phash_jobs`` - the end-to-end test snapshots those rows and compares
  them before and after a full run;
* one row per film and generator version, keyed by a deterministic job id, so a
  re-run renews its own row instead of stacking a second one, and an in-flight row
  is never taken over;
* the decision, the evidence and the proposal belong to the existing
  ``evaluate_face_shadow`` layer, reached through ``face_analysis_entry`` with the
  whole set of kept moments. Nothing here raises a candidate to ``auto``, writes a
  cast row or lowers a threshold, and the inline mode refuses to run at all when
  the operator has ``auto`` switched on.

Every limit the pHash route respects is respected here too, because the same
objects are used: the per-film byte budget and the shared daily Telegram ledger
(``common.telegram_transfer_budget``), the playback gate, the attempt ceiling of
``common.phash_jobs`` with the same delay ladder, and the frames-directory rules
of ``common.phash_schedule_face`` - which means the worker's own stale/orphan
purge reclaims anything this route abandons.

A film an active duplicate decision hides under a keeper of identical material is left
out of the scan before the batch is cut, because the catalog already answers for it: the
download would buy moments for a film no viewer can open. ``common.material_relation``
owns that verdict and nothing near it qualifies, so a similar film, another cut, a clip, a
retired keeper or a decision a person undid keeps its place in the queue. Films named with
``video_ids`` are read whatever the decision table says, so an operator can still ask about
one film on purpose.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import uuid
from typing import Any, Callable

from common import extraction_causes
from common.face_analysis_jobs import TERMINAL_STATES, abandon, finish
from common.phash_backfill import PHASH_ALGORITHM_VERSION, PHASH_DECODER_PROFILE
from common.phash_jobs import MAX_ATTEMPTS
from common.phash_schedule_face import drop_frames_dir, ml_frames_root
from common.queue_primitives import advisory_xact_lock

LOGGER = logging.getLogger(__name__)

FACE_ONLY_SOURCE = "face-only"
FACE_ONLY_TRIGGER = "face-only"
JOB_ID_PREFIX = "fo-"
JOB_ID_BITS = 32
ACTIVE_STATES = ("queued", "processing")
LIVE_PHASH_KINDS = ("phash", "combined")
# The same ladder as ``phash_jobs.finish_failure``: a retry that never waits is a
# retry that hammers whatever is already slow.
RETRY_DELAY_SECONDS = (30.0, 120.0)
# A prefix ``allowed_frames_path`` accepts, so the shared purge can find us.
FRAMES_PREFIX = "ml-frames-"
MAX_COHORT_SCAN = 5000

REASONS: dict[str, str] = {
    "ledger_unwritten": "the decision or the moments could not be stored",
    # A closed row whose ledger names no run of this job: the same loss as an unwritten
    # ledger wearing a ``done`` hat, so the report says which run it cannot attribute.
    "ledger_unattributed": "the row finished but its ledger names no run of this job",
    "eligible": "fingerprint complete, no kept moments, safe to look now",
    "not_telegram": "no videos row, a non-telegram provider or a missing stream route",
    "duration_unknown": "no duration to sample, so the frame positions cannot be derived",
    "marked_unavailable": "playable = 0, so the film cannot be read at all",
    "source_unavailable": "the latest availability check says the source is gone",
    "fingerprint_incomplete": "no finished pHash, so the scheduled route owns this film",
    "phash_job_active": "an active phash job holds this film; do not duplicate it",
    "cast_present": "the film already has cast; out of the analysis-only scope",
    "analysis_active": "a queued or processing analysis row holds this film",
    "analysis_done": "this film was already analysed by the face-only route",
    "decision_present": "a face decision exists already; the look is not missing",
    "attempts_exhausted": "the analysis row burned its attempts; a person must look",
    "no_frames_extracted": "extraction finished but kept no frame",
    "frames_root_unavailable": "the frames directory could not be created",
    "byte_budget_exhausted": "this film hit its own transfer allowance",
    "daily_transfer_budget_exhausted": "the shared daily Telegram allowance is spent",
    "playback_deferred": "a viewer was active; the film yielded and keeps its attempt",
    "duplicate": "an active face-only row already holds this film",
    "terminal_done": "a finished row exists; re-filing needs an explicit opt-in",
    "terminal_failed": "a failed row exists; re-filing needs an explicit opt-in",
    "terminal_skipped": "a skipped row exists; re-filing needs an explicit opt-in",
    "terminal_unknown": "the existing row refused the renewal",
    "queued": "frames kept and an analysis row filed for the worker",
    "extraction_failed": "the extractor reported a failure without a reason",
    "transfer_budget_unavailable": "the shared daily ledger could not be read",
    "timeout": "the extraction process exceeded its wall-clock budget",
    "generation_failed": "the extraction process failed and may be retried",
    "invalid_video": "the film could not be read as a stream",
    "incomplete_media_read": ("the bytes of the film's MP4 structure did not arrive; the read was too little, not wrong"),
    "auto_mode_enabled": "cast auto mode is on; this analysis-only route refused to run",
    "worker_disabled": "the analysis queue is off, so no worker would consume the rows",
    "disabled": "the face-only opt-in is off, so nothing was read or written",
    "cancelled": "the run was stopped between films",
}
# A failed extraction child says which part failed, from the closed vocabulary in
# ``common.extraction_causes``: nineteen bare ``generation_failed`` rows in the v0.8.20
# night batch could not be told apart. The keys stay in step with that module, and a
# token is the only part of a failure a report is allowed to carry.
REASONS.update({f"generation_failed:{cause}": f"the extraction failed - {text}"
                for cause, text in extraction_causes.CAUSES.items()
                if cause != extraction_causes.UNCLASSIFIED})
REASONS.update({
    "resolver_url_invalid": "the configured resolver address is not an http(s) URL",
    "resolver_url_unsupported": ("the configured resolver address carries credentials or a "
                                 "path this route cannot use"),
})


def generator_version(
    algorithm_version: str = PHASH_ALGORITHM_VERSION,
    decoder_profile: str = PHASH_DECODER_PROFILE,
) -> str:
    """The fingerprint identity ``phash_jobs.enqueue`` compares provenance against."""
    return f"{algorithm_version}:{decoder_profile}"


def face_only_job_id(video_id: str, version: str | None = None) -> str:
    """A deterministic row id for one film and one generator version.

    Deriving it instead of drawing a uuid is what makes a re-run idempotent: the
    second pass meets its own row at the primary key and renews it, so the queue
    never holds two live analyses for one film.
    """
    stamp = generator_version() if version is None else version
    digest = hashlib.sha256(f"face-only\0{video_id}\0{stamp}".encode("utf-8")).hexdigest()
    return JOB_ID_PREFIX + digest[:JOB_ID_BITS]


def range_cache_id(video_id: str, algorithm_version: str = PHASH_ALGORITHM_VERSION,
                   decoder_profile: str = PHASH_DECODER_PROFILE) -> str:
    """The range-cache identity the split phash job of this film used.

    ``resolver.phash_worker._compute`` names a non-combined job's cache after the
    film and the algorithm rather than after the job, so asking for the same string
    here is what makes already-fetched blocks local: a film fingerprinted inside
    the cache TTL costs this route nothing on the wire.
    """
    return f"split:{video_id}:{algorithm_version}:{decoder_profile}"


def new_frames_directory(root: str) -> str | None:
    """An empty kept-frames directory the shared deletion guard recognises.

    Named by uuid, not by the film: the name ends up in a database column and a
    report, and a hash of the identifier would be an identifier in disguise.
    """
    try:
        os.makedirs(root, mode=0o700, exist_ok=True)
        return os.path.join(root, f"{FRAMES_PREFIX}{uuid.uuid4().hex}")
    except OSError as exc:
        LOGGER.warning("Could not prepare a face-only frames root (%s)", type(exc).__name__)
        return None


# ``{scope}`` is filled from the two constants below, never from caller data.
COHORT_SQL = """
    SELECT v.id,
           COALESCE(v.provider, '') AS provider,
           COALESCE(v.duration, 0) AS duration,
           COALESCE(v.file_size_bytes, 0) AS file_size_bytes,
           CASE WHEN v.playable = 1 THEN 'yes' WHEN v.playable = 0 THEN 'no'
                ELSE 'unknown' END AS playable_state,
           COALESCE((SELECT a.status FROM video_availability_checks a
                      WHERE a.video_id = v.id
                      ORDER BY a.checked_at DESC, a.id DESC LIMIT 1), 'unchecked')
               AS availability,
           EXISTS (SELECT 1 FROM video_performers p WHERE p.video_id = v.id) AS has_cast,
           EXISTS (SELECT 1 FROM video_face_decisions d WHERE d.video_id = v.id)
               AS has_decision,
           EXISTS (SELECT 1 FROM video_phash_provenance pr
                     JOIN video_fingerprints f ON f.video_id = pr.video_id
                          AND f.algorithm = 'PHASH'
                     WHERE pr.video_id = v.id AND pr.generator_version = %s
                       AND pr.fingerprint = f.fingerprint) AS fingerprint_complete,
           EXISTS (SELECT 1 FROM video_phash_jobs j
                    WHERE j.video_id = v.id AND j.job_kind = ANY(%s)
                      AND j.state = ANY(%s)) AS phash_job_active,
           (SELECT a.state FROM video_face_analysis_jobs a
             WHERE a.video_id = v.id
             ORDER BY CASE WHEN a.state = ANY(%s) THEN 0 ELSE 1 END,
                      a.updated_at DESC, a.created_at DESC
             LIMIT 1) AS analysis_state,
           (SELECT b.state FROM video_face_analysis_jobs b
             WHERE b.video_id = v.id AND b.source_kind = %s
             ORDER BY b.updated_at DESC, b.created_at DESC
             LIMIT 1) AS face_only_state,
           (SELECT count(*) FROM video_face_evidence e
             WHERE e.video_id = v.id) AS stored_moments
    FROM videos v
    WHERE {scope}
    ORDER BY v.id
    LIMIT %s
"""

_SCOPE_ANY = "TRUE"
# The same predicate ``fingerprint_complete`` computes, so the scan stops at the
# films the scheduled route has already answered instead of walking the library.
_SCOPE_COMPLETE_ONLY = (
    "EXISTS (SELECT 1 FROM video_phash_provenance pr3"
    " JOIN video_fingerprints f3 ON f3.video_id = pr3.video_id AND f3.algorithm = 'PHASH'"
    " WHERE pr3.video_id = v.id AND pr3.generator_version = %s"
    " AND pr3.fingerprint = f3.fingerprint)"
)
# Counted with the cohort's own scope predicate, so a plan can name the films it
# declined instead of just returning fewer of them.
IN_SCOPE_COUNT_SQL = "SELECT count(*) FROM videos v WHERE {scope}"


def cohort(conn, *, video_ids: list[str] | None = None, limit: int = 300,
           version: str | None = None, complete_only: bool = True,
           skip_confirmed_duplicates: bool = True,
           confirmed_duplicates: list[str] | None = None) -> list[dict[str, Any]]:
    """The films this route may speak for, with the facts each gate needs.

    Read-only by construction: one SELECT, no writes, and no join wider than the
    per-film sublinks the plan has to answer anyway.

    ``skip_confirmed_duplicates`` drops films an active duplicate decision hides under a
    keeper of identical material before ``LIMIT`` is applied, so the batch spends its
    transfer on films that are still reachable. A film named by ``video_ids`` is never
    dropped: whoever named it asked for it, and an ordering hint is not a verdict. Pass
    ``confirmed_duplicates`` to answer several scans from one read.
    """
    stamp = version or generator_version()
    chosen = [str(value) for value in video_ids] if video_ids else None
    where = [_SCOPE_COMPLETE_ONLY] if complete_only else ["TRUE"]
    scope_params: list[Any] = [stamp] if complete_only else []
    if chosen is not None:
        where.append("v.id = ANY(%s)")
        scope_params.append(chosen)
    elif skip_confirmed_duplicates:
        excluded = sorted(_confirmed_duplicates(conn, confirmed_duplicates))
        if excluded:
            where.append("NOT (v.id = ANY(%s))")
            scope_params.append(excluded)
    params = (stamp, list(LIVE_PHASH_KINDS), list(ACTIVE_STATES), list(ACTIVE_STATES),
              FACE_ONLY_SOURCE, *scope_params, max(1, min(int(limit), MAX_COHORT_SCAN)))
    cursor = conn.execute(COHORT_SQL.format(scope=" AND ".join(where)), params)
    # ``common.db`` hands plain tuples unless the caller asked for Record rows, and it
    # only parameterises positional ``%s``, so the column names come from the cursor.
    columns = list(cursor.columns)
    return [dict(zip(columns, row)) for row in cursor.fetchall()]


def confirmed_duplicate_losers(conn) -> set[str]:
    """Films an active decision hides under material ``common.material_relation`` calls
    identical. Exposed so one read can answer a scan, a count and a report together."""
    from common import material_relation

    return material_relation.confirmed_duplicate_loser_ids(conn)


def _confirmed_duplicates(conn, supplied: list[str] | None) -> set[str]:
    """The caller's set if it has one, otherwise the catalog's answer in one read."""
    if supplied is not None:
        return {str(value) for value in supplied}
    return confirmed_duplicate_losers(conn)


def confirmed_duplicate_films_in_scope(conn, *, version: str | None = None,
                                       complete_only: bool = True,
                                       confirmed_duplicates: list[str] | None = None
                                       ) -> int:
    """How many films this scan would have read, and did not, because they are hidden."""
    excluded = sorted(_confirmed_duplicates(conn, confirmed_duplicates))
    if not excluded:
        return 0
    stamp = version or generator_version()
    scope = _SCOPE_COMPLETE_ONLY if complete_only else _SCOPE_ANY
    row = conn.execute(
        IN_SCOPE_COUNT_SQL.format(scope=f"{scope} AND v.id = ANY(%s)"),
        ([stamp] if complete_only else []) + [excluded],
    ).fetchone()
    return int(row[0] or 0) if row else 0


def _truth(value: Any) -> bool:
    """Accept a bool, a psycopg 't'/'f' or a 1/0 without reading None as yes."""
    if isinstance(value, str):
        return value.strip().lower() in {"t", "true", "1", "yes"}
    return bool(value)


def _source_block(facts: dict[str, Any]) -> str | None:
    """Can this film be read at all? A film that cannot is nobody's work."""
    if str(facts.get("provider") or "") != "telegram":
        return "not_telegram"
    if int(facts.get("duration") or 0) <= 0:
        return "duration_unknown"
    if str(facts.get("playable_state") or "unknown") == "no":
        return "marked_unavailable"
    if str(facts.get("availability") or "unchecked") == "unavailable":
        return "source_unavailable"
    return None


def _ownership_block(facts: dict[str, Any], *, include_cast: bool) -> str | None:
    """Is somebody else already working on this film, or does it need a person?"""
    if not _truth(facts.get("fingerprint_complete")):
        # The opposite case is not our business: an unfinished fingerprint is queue
        # work that the scheduled route already owns.
        return "fingerprint_incomplete"
    if _truth(facts.get("phash_job_active")):
        return "phash_job_active"
    if not include_cast and _truth(facts.get("has_cast")):
        return "cast_present"
    own = str(facts.get("face_only_state") or "") or None
    other = str(facts.get("analysis_state") or "") or None
    if own in ACTIVE_STATES or (own is None and other in ACTIVE_STATES):
        return "analysis_active"
    return None


def _seen_before(facts: dict[str, Any], *, retry_terminal: bool) -> str | None:
    """Has this film already been looked at? Re-looking costs transfer for nothing."""
    own = str(facts.get("face_only_state") or "") or None
    other = str(facts.get("analysis_state") or "") or None
    if retry_terminal:
        return None
    if own == "done" or (own is None and other == "done"):
        # A finished row of another route means its moments are stored already.
        return "analysis_done" if own == "done" else "decision_present"
    if own == "failed":
        return "attempts_exhausted"
    if own == "skipped" or other in {"failed", "skipped"}:
        return "decision_present"
    if own is None and _truth(facts.get("has_decision")):
        return "decision_present"
    return None


def qualify(facts: dict[str, Any], *, include_cast: bool = False,
            retry_terminal: bool = False) -> tuple[bool, str]:
    """One answer per film: may the face-only route look at it, and if not, why.

    The order is the order a reviewer would ask about: is the film readable at all,
    is somebody else already working on it, and has it already been seen. A film
    that fails an earlier gate never reaches a later one, so a blocked film reports
    one reason instead of a pile of them.
    """
    for block in (lambda: _source_block(facts),
                  lambda: _ownership_block(facts, include_cast=include_cast),
                  lambda: _seen_before(facts, retry_terminal=retry_terminal)):
        reason = block()
        if reason:
            return False, reason
    return True, "eligible"


def summarise(facts: list[dict[str, Any]], *, include_cast: bool = False,
              retry_terminal: bool = False,
              estimate: Callable[[int], dict[str, Any]] | None = None) -> dict[str, Any]:
    """Counts for one scanned cohort - the shape a dry run and a report both need."""
    eligible = 0
    skipped: dict[str, int] = {}
    measured_bytes = 0
    for row in facts:
        ok, reason = qualify(row, include_cast=include_cast, retry_terminal=retry_terminal)
        if ok:
            eligible += 1
            measured_bytes += int(row.get("file_size_bytes") or 0)
        else:
            skipped[reason] = skipped.get(reason, 0) + 1
    result: dict[str, Any] = {
        "films_scanned": len(facts),
        "eligible": eligible,
        "skipped": skipped,
        "stored_moments": sum(int(row.get("stored_moments") or 0) for row in facts),
        "source_bytes_upper_bound": measured_bytes,
    }
    result["skipped_total"] = sum(skipped.values())
    if estimate is not None:
        result["cost"] = _plain(estimate(eligible))
    return result


def plan(conn, *, video_ids: list[str] | None = None, limit: int = 300,
         include_cast: bool = False, retry_terminal: bool = False,
         complete_only: bool = True,
         skip_confirmed_duplicates: bool = True,
         estimate: Callable[[int], dict[str, Any]] | None = None) -> dict[str, Any]:
    """The dry-run answer: what would run, what would not, and what it would cost.

    Aggregates only. Film and person identifiers stay in the caller's process, so a
    plan can be pasted into a report without leaking a single row.

    ``duplicate_losers_skipped`` is counted over the same scope the cohort was read
    from, so a plan reports the films it declined to download rather than leaving their
    absence to be inferred from a smaller ``films_scanned``.
    """
    confirmed = None if (video_ids or not skip_confirmed_duplicates) else \
        sorted(_confirmed_duplicates(conn, None))
    facts = cohort(conn, video_ids=video_ids, limit=limit, complete_only=complete_only,
                   skip_confirmed_duplicates=skip_confirmed_duplicates,
                   confirmed_duplicates=confirmed)
    result = summarise(facts, include_cast=include_cast, retry_terminal=retry_terminal,
                       estimate=estimate)
    if confirmed is not None:
        result["duplicate_losers_skipped"] = confirmed_duplicate_films_in_scope(
            conn, complete_only=complete_only, confirmed_duplicates=confirmed)
    return result


def _plain(value: Any) -> Any:
    """A cost estimate can arrive as a Record or a dict; the report wants scalars."""
    if isinstance(value, dict):
        return {str(key): _plain(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return len(value)
    if isinstance(value, (bool, int, float, str)) or value is None:
        return value
    return str(value)



def active_face_only_row(conn, video_id: str) -> dict[str, Any] | None:
    """The in-flight face-only row for this film, if another process filed one."""
    row = conn.execute(
        "SELECT job_id, state, frames_dir, attempts FROM video_face_analysis_jobs"
        " WHERE video_id = %s AND source_kind = %s AND state = ANY(%s)"
        " ORDER BY created_at LIMIT 1",
        (str(video_id), FACE_ONLY_SOURCE, list(ACTIVE_STATES)),
    ).fetchone()
    if row is None:
        return None
    return {"job_id": str(row[0]), "state": str(row[1]), "frames_dir": str(row[2]),
            "attempts": int(row[3])}


def face_only_rows(conn, video_id: str) -> list[dict[str, Any]]:
    """Every row this route filed for one film - a test wants to count them."""
    rows = conn.execute(
        "SELECT job_id, state, attempts, frames_dir FROM video_face_analysis_jobs"
        " WHERE video_id = %s AND source_kind = %s ORDER BY created_at",
        (str(video_id), FACE_ONLY_SOURCE),
    ).fetchall()
    return [{"job_id": str(row[0]), "state": str(row[1]), "attempts": int(row[2]),
             "frames_dir": str(row[3])} for row in rows]


def enqueue(conn, *, video_id: str, frames_dir: str, run_id: str | None = None,
            version: str | None = None, reuse_terminal: bool = False) -> dict[str, Any]:
    """File one face-only analysis, never a second one beside an active row.

    The advisory lock spans the duplicate probe and the insert, so two operators
    starting the same film at the same moment leave one row behind. A row that is
    ``queued`` or ``processing`` belongs to whoever filed it: it is reported and
    left exactly as it was.
    """
    video_id = str(video_id)
    job_id = face_only_job_id(video_id, version)
    frames_dir = str(frames_dir)
    advisory_xact_lock(conn, f"face-only:{job_id}")
    reusable = ["failed", "skipped"] if not reuse_terminal else ["failed", "skipped", "done"]
    held = conn.execute(
        "SELECT state, frames_dir FROM video_face_analysis_jobs"
        " WHERE job_id = %s AND state = ANY(%s)",
        (job_id, list(ACTIVE_STATES)),
    ).fetchone()
    if held is not None:
        return {"queued": False, "outcome": "duplicate", "job_id": job_id,
                "state": str(held[0]), "frames_dir": frames_dir}
    existing = conn.execute(
        "SELECT state, frames_dir FROM video_face_analysis_jobs WHERE job_id = %s",
        (job_id,),
    ).fetchone()
    stale_frames_dir = (
        str(existing[1])
        if existing is not None and existing[1] and str(existing[1]) != frames_dir
        else None
    )
    row = conn.execute(
        """
        INSERT INTO video_face_analysis_jobs
            (job_id, video_id, frames_dir, state, attempts, source_kind, run_id,
             trigger_mode, updated_at)
        VALUES (%s, %s, %s, 'queued', 0, %s, %s, %s, clock_timestamp())
        ON CONFLICT (job_id) DO UPDATE SET
            frames_dir = EXCLUDED.frames_dir,
            state = 'queued',
            attempts = 0,
            model_version = NULL,
            level = NULL,
            reason = NULL,
            error = NULL,
            source_kind = EXCLUDED.source_kind,
            run_id = EXCLUDED.run_id,
            trigger_mode = EXCLUDED.trigger_mode,
            started_at = NULL,
            finished_at = NULL,
            updated_at = clock_timestamp()
        WHERE video_face_analysis_jobs.state = ANY(%s)
        RETURNING state
        """,
        (job_id, video_id, frames_dir, FACE_ONLY_SOURCE, run_id, FACE_ONLY_TRIGGER, reusable),
    ).fetchone()
    if row is None:
        state = str(existing[0]) if existing is not None else "unknown"
        outcome = f"terminal_{state}" if state in TERMINAL_STATES else "terminal_unknown"
        return {"queued": False, "outcome": outcome, "job_id": job_id, "state": state,
                "frames_dir": frames_dir, "stale_frames_dir": stale_frames_dir}
    return {"queued": True, "outcome": "queued", "job_id": job_id, "video_id": video_id,
            "state": str(row[0]), "frames_dir": frames_dir,
            "stale_frames_dir": stale_frames_dir}


def face_only_film(conn, job_id: str) -> str | None:
    """The film a face-only analysis row belongs to, or None when it is not one.

    A ``fo-…`` id is the identity of a queue row and of nothing else, so anything that
    has to know "which film was looked at, and by which task" asks here instead of
    matching the prefix by hand.
    """
    row = conn.execute(
        "SELECT video_id FROM video_face_analysis_jobs"
        " WHERE job_id = %s AND source_kind = %s",
        (str(job_id or ""), FACE_ONLY_SOURCE),
    ).fetchone()
    return None if row is None or row[0] is None else str(row[0])


def defer_for_playback(conn, job_id: str) -> bool:
    """Yield to a viewer without charging the attempt, as ``phash_jobs`` does.

    Waiting for the last viewer is not a failure, and charging it would spend the
    film's only retries on somebody else's playback.
    """
    row = conn.execute(
        "UPDATE video_face_analysis_jobs SET state = 'queued',"
        " attempts = GREATEST(attempts - 1, 0), started_at = NULL, error = NULL,"
        " available_at = clock_timestamp(), updated_at = clock_timestamp()"
        " WHERE job_id = %s AND state = 'processing'"
        " RETURNING job_id",
        (str(job_id),),
    ).fetchone()
    return row is not None


def retry_or_exhaust(conn, job: dict[str, Any], *, error: str) -> dict[str, Any]:
    """Retry with the pHash ladder, or close the row when the ceiling is reached.

    The backoff is written into ``available_at`` and this function returns without
    waiting: the caller still holds the transaction that claimed the row, so a sleep here
    was a row lock held for two minutes, and a worker killed during it left the row
    ``processing`` - invisible to ``claim_next``, and only reclaimed by the recovery pass
    an hour later. The row goes back to ``queued`` now, the caller's commit releases it,
    and the claim order simply does not see it until the delay has passed.

    The write is committed here rather than left to the caller, because this is the one
    decision of the attempt that must not be undone by its death: a worker killed between
    this return and the caller's cleanup used to lose its own retry, and the row sat
    ``processing`` until the recovery pass. Nothing else is outstanding in the transaction
    - the claim was committed before the run started, and a run that reached this point
    wrote no ledger row it would want back.
    """
    attempts = int(job.get("attempts") or 0)
    job_id = str(job["job_id"])
    if attempts >= MAX_ATTEMPTS:
        finish(conn, job_id, state="failed", reason="attempts_exhausted", error=error)
        conn.commit()
        return {"state": "failed", "reason": "attempts_exhausted", "attempts": attempts}
    delay = RETRY_DELAY_SECONDS[min(max(attempts - 1, 0), len(RETRY_DELAY_SECONDS) - 1)]
    abandon(conn, job_id, error=error, delay_seconds=delay)
    conn.commit()
    return {"state": "queued", "reason": error, "attempts": attempts,
            "delay_seconds": delay}


def cancel(conn, job_id: str, *, reason: str, bytes_charged: int = 0,
           attempts: int = 0) -> dict[str, Any]:
    """Close a face-only row that was stopped short, and say what it already cost.

    Reservations are taken before the bytes cross the wire and stay taken - the
    shared ledger's own rule, with 425 the only explicit refund - so cancellation
    must report the spend instead of pretending the film was free. That number is
    what the daily budget has already lost, whether or not the frames survived.
    """
    job_id = str(job_id)
    closed = finish(conn, job_id, state="skipped", reason=f"cancelled:{reason}",
                    error=str(int(bytes_charged)))
    if not closed:
        # Nobody holds the row (it is still queued): close it without the
        # ``processing`` guard that ``finish`` insists on.
        closed = conn.execute(
            "UPDATE video_face_analysis_jobs SET state = 'skipped', reason = %s,"
            " error = %s, finished_at = clock_timestamp(), updated_at = clock_timestamp()"
            " WHERE job_id = %s AND state = ANY(%s) RETURNING job_id",
            (f"cancelled:{reason}", str(int(bytes_charged)), job_id, ["queued"]),
        ).fetchone() is not None
    return {"job_id": job_id, "closed": closed, "state": "skipped",
            "reason": f"cancelled:{reason}", "bytes_charged": int(bytes_charged),
            "attempts": int(attempts), "refunded_bytes": 0}


def _count(tally: dict[str, Any], reason: str) -> None:
    tally["by_reason"][reason] = tally["by_reason"].get(reason, 0) + 1


def _file_frames(conn, tally: dict[str, Any], video_id: str, frames_dir: str, kept: int, *,
                 run_id: str | None, retry_terminal: bool, remove: Callable[[str], bool],
                 charged: int,
                 on_queued: Callable[[dict[str, Any]], Any] | None) -> None:
    """File one set of kept frames, and never leave an orphan if the row refused."""
    filed = enqueue(conn, video_id=video_id, frames_dir=frames_dir, run_id=run_id,
                    reuse_terminal=retry_terminal)
    stale = filed.get("stale_frames_dir")
    if not filed.get("queued"):
        remove(frames_dir)
        if stale:
            remove(str(stale))
        _count(tally, str(filed.get("outcome") or "duplicate"))
        return
    if stale:
        # The previous attempt's frames are named by no row any more; the commit did
        # not delete them, so this route does.
        remove(str(stale))
    tally["queued"] += 1
    tally["frames_kept"] += kept
    _count(tally, "queued")
    if on_queued is not None:
        on_queued({**filed, "frames_written": kept, "bytes_read": charged})


def _film_pass(conn, tally: dict[str, Any], facts_row: dict[str, Any], *,
               extractor: Callable[..., dict[str, Any]], root: str,
               remove: Callable[[str], bool], run_id: str | None, retry_terminal: bool,
               on_queued: Callable[[dict[str, Any]], Any] | None) -> None:
    """Look at one eligible film: extract, keep, file - and charge what it cost."""
    video_id = str(facts_row["id"])
    frames_dir = new_frames_directory(root)
    if frames_dir is None:
        _count(tally, "frames_root_unavailable")
        return
    try:
        outcome = extractor(video_id=video_id, duration=int(facts_row["duration"] or 0),
                           frames_dir=frames_dir, cache_id=range_cache_id(video_id))
    except Exception as exc:  # a film that throws is a skipped film, not a dead run
        remove(frames_dir)
        _count(tally, type(exc).__name__)
        return
    tally["bytes_charged"] += int(outcome.get("bytes_read") or 0)
    if not outcome.get("ok"):
        remove(frames_dir)
        reason = str(outcome.get("reason") or "extraction_failed")
        _count(tally, reason)
        tally["deferred"] += int(reason == "playback_deferred")
        if reason == "daily_transfer_budget_exhausted":
            # The allowance is shared: the rest of the batch would fail the same way.
            tally["stopped_reason"] = reason
        return
    kept = int(outcome.get("frames_written") or 0)
    if kept <= 0:
        remove(frames_dir)
        _count(tally, "no_frames_extracted")
        return
    _file_frames(conn, tally, video_id, frames_dir, kept, run_id=run_id,
                 retry_terminal=retry_terminal, remove=remove,
                 charged=int(outcome.get("bytes_read") or 0), on_queued=on_queued)


def run(conn, *, facts: list[dict[str, Any]], extractor: Callable[..., dict[str, Any]],
        execute: bool = False, include_cast: bool = False, retry_terminal: bool = False,
        max_films: int | None = None, run_id: str | None = None,
        frames_root: str | None = None,
        cancel_requested: Callable[[], bool] = lambda: False,
        on_queued: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
        drop: Callable[[str], bool] | None = None) -> dict[str, Any]:
    """Walk the cohort: look, file, keep going - and never touch a fingerprint.

    ``extractor`` is the only thing that touches the network, and it is supplied by
    the caller so this function can be driven against a double in a test. The loop
    keeps the properties that matter on a production run: a dry run creates no
    directory, a film that yields to a viewer costs nothing, a film whose extraction
    failed leaves nothing behind, and a stopped run reports the films it never
    reached instead of counting them as done.
    """
    root = frames_root if frames_root is not None else ml_frames_root()
    # Deletion is guarded against the same root the directories came from.
    remove = drop or (lambda path: drop_frames_dir(path, root=root))
    tally: dict[str, Any] = {
        "dry_run": not execute, "films_seen": 0, "eligible": 0, "queued": 0,
        "by_reason": {}, "bytes_charged": 0, "frames_kept": 0, "deferred": 0,
        "not_reached": 0, "cancelled": False, "stopped_reason": None,
    }
    for facts_row in facts:
        if _halt(tally, cancel_requested=cancel_requested, max_films=max_films):
            break
        tally["films_seen"] += 1
        ok, reason = qualify(facts_row, include_cast=include_cast,
                             retry_terminal=retry_terminal)
        if not ok:
            _count(tally, reason)
            continue
        tally["eligible"] += 1
        _count(tally, "eligible")
        if not execute:
            continue  # a dry run never creates a directory
        _film_pass(conn, tally, facts_row, extractor=extractor, root=root, remove=remove,
                   run_id=run_id, retry_terminal=retry_terminal, on_queued=on_queued)
        if tally["stopped_reason"] == "daily_transfer_budget_exhausted":
            break
    tally["not_reached"] = _not_reached(tally, len(facts))
    return tally


def _halt(tally: dict[str, Any], *, cancel_requested: Callable[[], bool],
          max_films: int | None) -> bool:
    """Whether the batch is over, and which reason the report should carry."""
    if cancel_requested():
        tally["cancelled"] = True
        tally["stopped_reason"] = "cancelled"
        return True
    if max_films is not None and tally["queued"] >= max(int(max_films), 0):
        tally["stopped_reason"] = "max_films"
        return True
    return False


def _not_reached(tally: dict[str, Any], scanned: int) -> int:
    """Films the run never looked at - a stopped batch must say how big it was."""
    if tally.get("cancelled") or tally.get("stopped_reason") == "cancelled":
        return max(0, scanned - int(tally.get("films_seen") or 0))
    if tally.get("stopped_reason") == "daily_transfer_budget_exhausted":
        return max(0, scanned - int(tally.get("films_seen") or 0))
    return int(tally.get("not_reached") or 0)


_SAFE_KEYS = frozenset({
    "ok", "mode", "dry_run", "run_id", "films_seen", "films_scanned", "eligible", "queued",
    "by_reason", "skipped", "skipped_total", "reason", "reasons", "states", "processed",
    "worker", "guardian", "cost", "history", "estimate", "basis", "bytes", "bytes_charged",
    "bytes_reserved", "bytes_per_second", "daily_limit", "daily_budget_bytes",
    "remaining_bytes", "per_film_estimate", "estimate_basis", "budget_days", "worker_seconds",
    "window_days", "jobs", "day", "percent_used", "frames_kept", "frames", "deferred",
    "not_reached", "cancelled", "stopped_reason", "source_bytes_upper_bound", "stored_moments",
    "rows_seen", "rows_closed", "refunded_bytes", "attempts", "delay_seconds", "closed",
    "hint", "error", "privacy_guard",
    # A worker cycle that could not keep its ledger: a count, never an identifier.
    "ledger_unwritten", "ledger_unattributed",
    # Moment-gain report (``common.face_moment_gain``): counts of films by ledger state.
    "since", "films_requested", "films_known", "films_unknown_id", "buckets", "support",
    "transfer", "eligible_now", "unique_films_with_two_or_more", "films_needing_a_look",
    "moment_rows", "max_moments_for_one_film", "films_with_several_ledgers",
    # Selection scope: how many reachable films a duplicate skip removed, never which.
    "duplicate_losers_skipped", "duplicate_losers_known", "duplicate_losers_in_window",
    # The batch this run was asked for - a count, so the paced supply stays auditable.
    "max_films",
})
_ID_PATTERNS = (
    re.compile(r"telegram:-\d+:\d+"),   # a film identifier
    re.compile(r"\b[0-9a-f]{12,16}\b"),  # an artwork or phash fingerprint
    re.compile(r"(?:^|[\s\"'/(])(?:/data|/app|/home|/var|/tmp)/"),  # a filesystem path
)


def aggregates_only(payload: dict[str, Any]) -> dict[str, Any]:
    """Strip everything that could name a film, a person or a path before printing.

    A queue report is a count, not a list: the caller keeps the identifiers in its own
    process, keys outside ``_SAFE_KEYS`` are dropped wherever they sit, and a sequence
    leaves as its length so no row can ride out inside a payload.
    """
    pruned = {str(key): _prune(value, 1, key=str(key)) for key, value in payload.items()
              if str(key) in _SAFE_KEYS}
    pruned = {key: value for key, value in pruned.items() if value is not None}
    pruned["privacy_guard"] = _privacy_verdict(pruned)
    return pruned


# Reason and cost tables are maps *by* name: their keys are vocabulary, not rows, so
# they survive the allowlist as long as their values stay scalars.
_MAP_KEYS = frozenset({"by_reason", "skipped", "states", "cost", "history", "guardian",
                       "estimate", "reasons", "buckets", "support", "transfer"})


def _prune(value: Any, depth: int, *, key: str | None = None) -> Any:
    if isinstance(value, dict):
        if key in _MAP_KEYS:
            return _flat_map(value)
        if depth >= 4:
            return None
        nested: dict[str, Any] = {}
        for name, item in value.items():
            kept = _prune(item, depth + 1, key=str(name))
            if str(name) in _SAFE_KEYS and kept is not None:
                nested[str(name)] = kept
        return nested
    if isinstance(value, (list, tuple, set, frozenset)):
        return len(value)
    if isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        return value if len(value) <= 120 else None
    return None


def _flat_map(value: dict) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, item in value.items():
        if isinstance(item, (bool, int, float)):
            out[str(key)[:60]] = item
        elif isinstance(item, str) and len(item) <= 120:
            out[str(key)[:60]] = item
    return out


def _privacy_verdict(report: dict[str, Any]) -> str:
    """Self-check the printed shape; a leak must be loud rather than silent."""
    text = json.dumps(report, sort_keys=True, default=str)
    return "rejected" if any(pattern.search(text) for pattern in _ID_PATTERNS) else "clean"
