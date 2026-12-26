"""Read-only catalog coverage for the Admin v2 ML panel.

``common.ml_run_stats`` answers "what happened in this period". This module answers
the question an operator asks next: "how much of the catalog is left, and when will
it be done at the rate the pipeline actually measured". Four rules keep the two
panels from contradicting each other or inventing a number:

* the denominator is the catalog's own scope definition - the films whose current
  fingerprint the scan route would accept - so coverage is measured against the work
  that exists, not against every row in ``videos``;
* "same material" is never re-derived here. The exclusion set comes from
  ``common.material_relation``, the only place allowed to say two films are the same,
  and enters the SQL as an array parameter instead of a join;
* a film is counted once whatever the tables say about it: ``count(DISTINCT video_id)``
  and ``EXISTS`` throughout, because one film may hold several jobs, several decisions
  and twenty evidence moments;
* tempo, ETA and the transfer cost are measured in the same unit the backlog is stated
  in - unique films. Job rows are reported beside them, never divided by them, because a
  catalog drained by repeat work on the same film has not drained;
* a completion without a stored decision is a measurement that was thrown away, so it
  is reported apart from a completion with one, and a rate needs samples.

Nothing here writes, and no film, performer or frame identifier leaves the module:
every block is a count. Relevance is deliberately absent because no independent label
store exists - see ``relevance``.
"""

from __future__ import annotations

import logging
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any

from common import db
from common.ml_run_stats import (
    CHANNELS,
    DECISION_PARENT_JOIN,
    DECISION_SOURCE_KIND,
    DEFAULT_PERIOD,
    MIN_RATE_SAMPLES,
    _bounds,
    _channel_clause,
    _float,
    _in_window,
    _int,
    _iso,
    _section,
    resolve_window,
)

logger = logging.getLogger(__name__)

DEFAULT_STATEMENT_TIMEOUT_SECONDS = 10


@contextmanager
def _verdict_section(conn: Any, name: str, unavailable: list[str]) -> Any:
    """``_section`` only survives SQL errors; reading the duplicate verdict also runs Python.

    A verdict that fails for any other reason has to degrade the dedup-dependent blocks
    rather than abort the whole panel, so the savepoint is rolled back for every error.
    """
    conn.execute("SAVEPOINT ml_section")
    try:
        yield
    except Exception as exc:  # deliberately broad: no failure mode may leak identifiers or abort
        conn.execute("ROLLBACK TO SAVEPOINT ml_section")
        logger.debug("ML coverage section %s unavailable", name, exc_info=True)
        unavailable.append(f"{name}:{type(exc).__name__}")
    else:
        conn.execute("RELEASE SAVEPOINT ml_section")

# The stages a per-film ledger would need to speak for this pipeline. ``common.processing_state``
# names neither of them today, which is exactly the gap ``ledger`` reports instead of hiding.
FACE_STAGES = ("face", "face_analysis")
# The stages that do exist and gate the pipeline: no fingerprint, no face analysis.
PIPELINE_STAGES = ("phash", "artwork")

# Fingerprints only count for the generation the writer produces today, the same stamp
# ``common.face_only_analysis.generator_version`` and ``material_relation`` compare against.
CATALOG_SQL = """
WITH complete AS (
    SELECT DISTINCT pr.video_id
    FROM video_phash_provenance pr
    JOIN video_fingerprints f ON f.video_id = pr.video_id
         AND f.algorithm = 'PHASH' AND f.fingerprint = pr.fingerprint
    WHERE pr.generator_version = %s
),
answered AS (
    SELECT DISTINCT j.video_id
    FROM video_face_analysis_jobs j
    WHERE j.state = 'done'
      AND EXISTS (SELECT 1 FROM video_face_decisions d WHERE d.job_id = j.job_id)
)
SELECT (SELECT count(*) FROM videos) AS films_total,
       (SELECT count(*) FROM complete) AS films_in_scope,
       (SELECT count(*) FROM complete c WHERE c.video_id = ANY(%s::text[])) AS in_scope_hidden_duplicates,
       (SELECT count(*) FROM videos v WHERE v.id = ANY(%s::text[])) AS catalog_hidden_duplicates,
       (SELECT count(*) FROM complete c WHERE EXISTS (
            SELECT 1 FROM answered a WHERE a.video_id = c.video_id)
            AND NOT (c.video_id = ANY(%s::text[]))) AS answered_unique,
       (SELECT count(*) FROM complete c WHERE NOT EXISTS (
            SELECT 1 FROM video_face_analysis_jobs j WHERE j.video_id = c.video_id)
            AND NOT (c.video_id = ANY(%s::text[]))) AS untouched_films
"""

# One pass over the analysis queue. Every film-level figure is count(DISTINCT video_id)
# and "has a stored result" is an EXISTS, so neither a second job nor a second decision
# row can move a number here.
PROGRESS_SQL = """
SELECT count(DISTINCT j.video_id) AS films_ever_queued,
       count(DISTINCT j.video_id) FILTER (WHERE j.state = 'done') AS films_completed,
       count(DISTINCT j.video_id) FILTER (WHERE j.state = 'done' AND {has_decision}) AS films_completed_persisted,
       count(DISTINCT j.video_id) FILTER (WHERE j.state = 'done' AND {has_moment}) AS films_completed_with_moments,
       count(DISTINCT j.video_id) FILTER (WHERE j.state IN ('queued', 'processing')) AS films_queued_now,
       count(DISTINCT j.video_id) FILTER (WHERE j.state = 'failed') AS films_failed,
       count(DISTINCT j.video_id) FILTER (WHERE j.state = 'skipped') AS films_skipped,
       count(*) AS job_rows,
       count(*) FILTER (WHERE j.state = 'done') AS done_rows,
       count(*) FILTER (WHERE j.state = 'done' AND NOT EXISTS (
           SELECT 1 FROM video_face_decisions d WHERE d.job_id = j.job_id)) AS done_rows_without_decision
FROM video_face_analysis_jobs j
WHERE {scope}
"""

# Lifetime identity claims and the material facts behind them, straight off the decision
# rows: no join to jobs unless the caller names a channel, and never a per-film read.
PERSONS_SQL = """
SELECT count(DISTINCT d.performer_id) AS identities_claimed,
       count(DISTINCT d.performer_id) FILTER (WHERE d.level = 'auto') AS identities_at_auto,
       count(DISTINCT d.video_id) FILTER (WHERE d.performer_id IS NOT NULL) AS films_with_a_claim,
       count(DISTINCT d.video_id) FILTER (WHERE d.level = 'auto') AS films_at_auto,
       count(*) AS decision_rows,
       count(*) FILTER (WHERE d.run_token IS NULL) AS decision_rows_without_run_token,
       count(DISTINCT d.video_id) FILTER (WHERE COALESCE(d.frames_in, 0) > 0) AS films_with_frames_read,
       count(DISTINCT d.video_id) FILTER (WHERE COALESCE(d.faces_usable, 0) > 0) AS films_with_usable_face,
       count(DISTINCT d.video_id) FILTER (WHERE COALESCE(d.frames_in, 0) > 0
           AND COALESCE(d.faces_usable, 0) = 0) AS films_faceless
FROM video_face_decisions d{join}
WHERE TRUE{channel}
"""

AUDIT_SQL = """
SELECT a.outcome, a.mode,
       count(*) AS rows,
       count(*) FILTER (WHERE a.reverted_at IS NOT NULL) AS reverted_rows
FROM face_cast_decisions_audit a
WHERE TRUE{channel}
GROUP BY a.outcome, a.mode
"""

# ``count(DISTINCT ...)`` cannot be rolled up afterwards (summing distinct counts would doublecount
# a film that appears in two modes), and it is not orderable, so the true distinct counts get their
# own grouped read instead of a second pass over the first one.
AUDIT_FILMS_SQL = """
SELECT a.outcome,
       count(DISTINCT a.video_id) AS films,
       count(DISTINCT a.performer_id) AS persons
FROM face_cast_decisions_audit a
WHERE TRUE{channel}
GROUP BY a.outcome
"""

PROPOSALS_SQL = """
SELECT count(*) AS total,
       count(*) FILTER (WHERE p.status = 'pending') AS pending,
       count(*) FILTER (WHERE p.status = 'approved' AND p.applied_at IS NOT NULL) AS applied,
       count(*) FILTER (WHERE p.status = 'approved' AND p.applied_at IS NULL) AS approved_not_applied,
       count(*) FILTER (WHERE p.status = 'rejected') AS rejected,
       count(*) FILTER (WHERE p.status = 'withdrawn') AS withdrawn,
       count(*) FILTER (WHERE p.status = 'skipped') AS skipped,
       count(*) FILTER (WHERE p.source = 'phash') AS from_face_pipeline,
       count(*) FILTER (WHERE p.source = 'phash' AND p.status = 'pending') AS face_pending,
       count(DISTINCT p.video_id) AS films,
       count(DISTINCT p.performer_id) AS persons
FROM video_cast_proposals p
"""

LEDGER_SQL = """
SELECT s.stage,
       count(*) AS rows,
       count(*) FILTER (WHERE s.outcome = 'done') AS done,
       count(*) FILTER (WHERE s.outcome = 'error') AS errored,
       EXTRACT(EPOCH FROM max(s.updated_at)) AS last_updated
FROM processing_state s
GROUP BY s.stage
ORDER BY s.stage
"""

# Tempo is a film rate, so the window is collapsed to one event per film before any
# arithmetic: the moment the film was first answered. Re-analysing an answered film is a
# real job row and a real cost, but it is not backlog progress, and dividing a film
# backlog by a row rate would promise a completion time the pipeline cannot keep.
RATE_SQL = """
WITH film_completions AS (
    SELECT j.video_id,
           min(EXTRACT(EPOCH FROM j.finished_at)) AS first_done,
           count(*) AS done_rows,
           sum(EXTRACT(EPOCH FROM j.finished_at - j.started_at)) FILTER (
               WHERE j.started_at IS NOT NULL AND j.finished_at >= j.started_at) AS service_seconds
    FROM video_face_analysis_jobs j
    WHERE j.state = 'done' AND {window}{channel}
    GROUP BY j.video_id
)
SELECT count(*) AS completed_films,
       coalesce(sum(done_rows), 0) AS completed_rows,
       coalesce(max(done_rows), 0) AS max_rows_per_film,
       min(first_done) AS first_completion,
       max(first_done) AS last_completion,
       avg(service_seconds) AS mean_service,
       percentile_cont(0.95) WITHIN GROUP (ORDER BY service_seconds) AS p95_service,
       count(service_seconds) AS films_with_service
FROM film_completions
"""

# One fingerprint job per film is the unit the backlog is priced in, so the window is
# grouped by film first: a retry really did move bytes and belongs in that film's cost,
# while a job that stored no size makes the film unmeasured rather than free.
TRANSFER_SQL = """
WITH done_jobs AS (
    SELECT p.video_id,
           p.job_kind = 'phash' AS counted,
           p.bytes_read
    FROM video_phash_jobs p
    WHERE p.state = 'done' AND {window}{channel}
),
film_transfer AS (
    SELECT video_id,
           count(*) FILTER (WHERE counted) AS counted_rows,
           count(*) FILTER (WHERE counted AND bytes_read IS NOT NULL) AS measured_rows,
           sum(bytes_read) FILTER (WHERE counted AND bytes_read IS NOT NULL) AS bytes
    FROM done_jobs
    GROUP BY video_id
)
SELECT count(*) FILTER (WHERE counted_rows > 0) AS films_done,
       count(*) FILTER (WHERE bytes IS NOT NULL) AS films_measured,
       coalesce(sum(counted_rows), 0) AS counted_rows,
       coalesce(sum(measured_rows), 0) AS measured_rows,
       coalesce(max(counted_rows), 0) AS max_rows_per_film,
       avg(bytes) AS bytes_mean,
       percentile_cont(0.5) WITHIN GROUP (ORDER BY bytes) AS bytes_median,
       sum(bytes) AS bytes_total,
       max(bytes) AS bytes_max,
       (SELECT count(*) FROM done_jobs WHERE NOT counted) AS rows_other_kind
FROM film_transfer
"""

_HAS_DECISION = "EXISTS (SELECT 1 FROM video_face_decisions d WHERE d.job_id = j.job_id)"
_HAS_MOMENT = ("EXISTS (SELECT 1 FROM video_face_evidence e WHERE e.job_id = j.job_id"
               " AND e.moment_ordinal >= 1)")


def _count(row: Any, key: str) -> int:
    return _int(row[key]) or 0


def _share(part: Any, whole: Any, digits: int = 4) -> float | None:
    """A ratio, or None when the denominator was never measured - never a fake zero."""
    numerator, denominator = _int(part), _int(whole)
    if numerator is None or denominator is None or denominator <= 0:
        return None
    return round(numerator / denominator, digits)


def _hidden_clause(hidden: list[str], alias: str) -> tuple[str, list[Any]]:
    """Exclude confirmed duplicate losers as data, the way the queue itself does.

    An empty verdict adds no placeholder at all: an untyped empty array is a planning
    hazard and would make the panel fail on a catalog with no duplicates.
    """
    if not hidden:
        return "", []
    return f" AND NOT ({alias}.video_id = ANY(%s::text[]))", [hidden]


def _catalog(conn: Any, stamp: str, hidden: list[str], *, dedup_read: bool) -> dict[str, Any]:
    """The denominator: what the scan route could still be pointed at, dedup aside."""
    placeholders = hidden if hidden else []
    row = conn.execute(CATALOG_SQL,
                       (stamp, placeholders, placeholders, placeholders, placeholders)).fetchone()
    in_scope = _count(row, "films_in_scope")
    hidden_in_scope = _count(row, "in_scope_hidden_duplicates") if hidden else 0
    answered = _count(row, "answered_unique")
    unique = (in_scope - hidden_in_scope) if dedup_read else None
    return {
        "available": True,
        "films_total": _count(row, "films_total"),
        "fingerprint_complete": in_scope,
        "hidden_duplicate_films": len(hidden) if dedup_read else None,
        "hidden_duplicates_in_scope": hidden_in_scope if dedup_read else None,
        "unique_in_scope": unique,
        # Both sides of this subtraction come from the same read over the same set, so a film that
        # was answered but is not in the denominator cannot shrink the backlog by accident.
        "answered_unique": answered if dedup_read else None,
        "remaining_unique": (unique - answered) if dedup_read else None,
        "never_queued": _count(row, "untouched_films") if dedup_read else None,
        "hidden_share": _share(hidden_in_scope, in_scope) if dedup_read else None,
        "answered_share": _share(answered, unique) if dedup_read else None,
        "basis": ("videos rows, current-generation fingerprints only, minus the films "
                  "common.material_relation calls identical to a live keeper"),
        "meaning": "The catalog the face pipeline speaks for. Films an active decision hides under "
                   "provably identical material are removed once, because analysing them changes "
                   "nothing a viewer can reach; a near fingerprint or another cut stays in.",
    }


def _progress(conn: Any, hidden: list[str], channel: str, *, dedup_read: bool) -> dict[str, Any]:
    """Films ever queued, completed, and completed with a result still in the database."""
    clause, params = _hidden_clause(hidden if dedup_read else [], "j")
    extra, channel_params = _channel_clause("j.source_kind", channel)
    params.extend(channel_params)
    row = conn.execute(
        PROGRESS_SQL.format(scope="TRUE" + clause + extra,
                            has_decision=_HAS_DECISION, has_moment=_HAS_MOMENT),
        tuple(params),
    ).fetchone()
    completed = _count(row, "films_completed")
    persisted = _count(row, "films_completed_persisted")
    return {
        "available": True,
        "ever_queued": _count(row, "films_ever_queued"),
        "completed": completed,
        "completed_persisted": persisted,
        "completed_with_moments": _count(row, "films_completed_with_moments"),
        "completed_without_record": completed - persisted,
        "queued_now": _count(row, "films_queued_now"),
        "failed": _count(row, "films_failed"),
        "skipped": _count(row, "films_skipped"),
        "job_rows": _count(row, "job_rows"),
        "done_rows": _count(row, "done_rows"),
        "done_rows_without_decision": _count(row, "done_rows_without_decision"),
        "persisted_share": _share(persisted, completed),
        "duplicates_excluded": (bool(hidden) if dedup_read else None),
        "basis": "lifetime over video_face_analysis_jobs; a film counts once however many jobs it has",
        "meaning": "'completed' is a closed job row. 'completed_persisted' additionally has the "
                   "decision that run was supposed to store, so the difference between them is work "
                   "that ran and left nothing behind.",
    }


def _persons(conn: Any, channel: str) -> dict[str, Any]:
    """Identities the matcher put forward, and the material it had to work with."""
    join, clause, params = "", "", []
    if channel != "all":
        join = DECISION_PARENT_JOIN
        clause, params = _channel_clause(DECISION_SOURCE_KIND, channel)
    row = conn.execute(PERSONS_SQL.format(join=join, channel=clause), tuple(params)).fetchone()
    return {
        "available": True,
        "identities_claimed": _count(row, "identities_claimed"),
        "identities_at_auto": _count(row, "identities_at_auto"),
        "films_with_a_claim": _count(row, "films_with_a_claim"),
        "films_at_auto": _count(row, "films_at_auto"),
        "decision_rows": _count(row, "decision_rows"),
        "decision_rows_without_run_token": _count(row, "decision_rows_without_run_token"),
        # A film can have one run that found a face and another that did not; this counts the
        # films with at least one faceless run, not the films that never produced a face.
        "films_with_faceless_run": _count(row, "films_faceless"),
        "films_with_frames_read": _count(row, "films_with_frames_read"),
        "films_with_usable_face": _count(row, "films_with_usable_face"),
        "face_found_share": _share(row["films_with_usable_face"], row["films_with_frames_read"]),
        "basis": "lifetime over video_face_decisions",
        "meaning": "A claim is a name the matcher attached to a face, not a confirmed person: "
                   "'at auto' is the level it would accept on its own. What actually reached the "
                   "catalog is in 'cast_outcomes'.",
    }


def _relevance(proposals: dict[str, Any]) -> dict[str, Any]:
    """Relevance needs an independent label per film; the catalog stores none."""
    readable = bool(proposals.get("available"))
    verdicts = {
        "approved": _int(proposals.get("approved_total")) if readable else None,
        "rejected": _int(proposals.get("rejected")) if readable else None,
        "skipped": _int(proposals.get("skipped")) if readable else None,
    }
    known = [value for value in verdicts.values() if value is not None]
    return {
        "available": False,
        "reported": False,
        "reason": "no_independent_labels",
        "independent_label_rows": 0,
        "human_verdicts": verdicts,
        "human_verdict_rows": sum(known) if len(known) == len(verdicts) else None,
        "meaning": "Precision, recall and a false-match rate need labels the pipeline did not "
                   "produce. The catalog stores only reviewer verdicts on proposals it chose to "
                   "make, which says nothing about the faces it never matched, so no accuracy "
                   "figure is reported here. A labelled sample is passed to "
                   "tools/evaluate_face_pilot.py --labels, not stored in the database.",
    }


def _cast_outcomes(conn: Any, channel: str) -> dict[str, Any]:
    """Three different things: a catalog write, a proposal for a person, a shadow answer."""
    clause, params = _channel_clause("a.source_kind", channel)
    rows = conn.execute(AUDIT_SQL.format(channel=clause), tuple(params)).fetchall()
    outcomes: dict[str, dict[str, int]] = {}
    modes: dict[str, dict[str, int]] = {}
    for item in rows:
        outcome, mode = str(item["outcome"] or "unknown"), str(item["mode"] or "unknown")
        bucket = outcomes.setdefault(outcome, {"rows": 0, "films": 0, "persons": 0,
                                               "reverted_rows": 0})
        bucket["rows"] += _count(item, "rows")
        bucket["reverted_rows"] += _count(item, "reverted_rows")
        per_mode = modes.setdefault(mode, {"rows": 0, "applied": 0, "shadow": 0, "refused": 0})
        per_mode["rows"] += _count(item, "rows")
        if outcome == "applied":
            per_mode["applied"] += _count(item, "rows")
        elif outcome == "shadow_would_apply":
            per_mode["shadow"] += _count(item, "rows")
        else:
            per_mode["refused"] += _count(item, "rows")
    for item in conn.execute(AUDIT_FILMS_SQL.format(channel=clause), tuple(params)).fetchall():
        bucket = outcomes.setdefault(str(item["outcome"] or "unknown"),
                                     {"rows": 0, "films": 0, "persons": 0, "reverted_rows": 0})
        bucket["films"] = _count(item, "films")
        bucket["persons"] = _count(item, "persons")
    applied = outcomes.get("applied") or {}
    shadow = outcomes.get("shadow_would_apply") or {}
    return {
        "available": True,
        "source": "face_cast_decisions_audit",
        "outcomes": outcomes,
        "modes": modes,
        "applied_rows": _count(applied, "rows") if applied else 0,
        "applied_films": _count(applied, "films") if applied else 0,
        "applied_persons": _count(applied, "persons") if applied else 0,
        "reverted_rows": sum(bucket["reverted_rows"] for bucket in outcomes.values()),
        "shadow_rows": _count(shadow, "rows") if shadow else 0,
        "shadow_films": _count(shadow, "films") if shadow else 0,
        "basis": "lifetime audit rows",
        "meaning": "Only an 'applied' row changed catalog cast. 'shadow_would_apply' is the answer "
                   "the gate would have given had it been allowed to write - it wrote nothing.",
    }


def _proposal_totals(conn: Any) -> dict[str, Any]:
    """The standing review queue, kept apart from the writes that came out of it."""
    row = conn.execute(PROPOSALS_SQL, None).fetchone()
    applied, approved_pending = _count(row, "applied"), _count(row, "approved_not_applied")
    return {
        "available": True,
        "total": _count(row, "total"),
        "pending": _count(row, "pending"),
        "applied": applied,
        "approved_not_applied": approved_pending,
        "approved_total": applied + approved_pending,
        "rejected": _count(row, "rejected"),
        "withdrawn": _count(row, "withdrawn"),
        "skipped": _count(row, "skipped"),
        "from_face_pipeline": _count(row, "from_face_pipeline"),
        "face_pending": _count(row, "face_pending"),
        "films": _count(row, "films"),
        "persons": _count(row, "persons"),
        "meaning": "Proposals ask a person to decide; they are not cast changes. 'applied' here is a "
                   "proposal that reached the catalog, whose write of record is the audit table.",
    }


def _ledger(progress: dict[str, Any], persons: dict[str, Any], rows: list[Any]) -> dict[str, Any]:
    """How complete the per-film bookkeeping is, stated as a gap when it is one."""
    stages = {
        str(item["stage"]): {
            "rows": _count(item, "rows"),
            "done": _count(item, "done"),
            "errored": _count(item, "errored"),
            "last_updated": _iso(item["last_updated"]),
        }
        for item in rows
    }
    rows_for_stage = {name: values["rows"] for name, values in stages.items()}
    face_rows = sum(rows_for_stage.get(name, 0) for name in FACE_STAGES)
    pipeline_rows = sum(rows_for_stage.get(name, 0) for name in PIPELINE_STAGES)
    progress_ok = bool(progress.get("available"))
    persons_ok = bool(persons.get("available"))
    holes = _int(progress.get("done_rows_without_decision")) if progress_ok else None
    unattributed = (_int(persons.get("decision_rows_without_run_token")) if persons_ok else None)
    gaps = []
    if not face_rows:
        gaps.append("no_face_stage_in_the_per_film_ledger")
    if not pipeline_rows:
        gaps.append("no_per_film_ledger_rows_for_pipeline_stages")
    if holes:
        gaps.append(f"{holes}_completed_jobs_left_no_decision_row")
    if unattributed:
        gaps.append(f"{unattributed}_decision_rows_name_no_run")
    if not (progress_ok and persons_ok):
        gaps.append("cross_checks_unavailable")
    return {
        "available": True,
        "stages": stages,
        "face_stage_rows": face_rows,
        "pipeline_stage_rows": pipeline_rows,
        "complete": not gaps,
        "gaps": gaps,
        "face_stages": list(FACE_STAGES),
        "pipeline_stages": list(PIPELINE_STAGES),
        "meaning": "The per-film ledger is what lets a stage say 'this film is already answered'. "
                   "Without it, repeat work is prevented only by the job rows themselves, and a "
                   "completed job with no decision row is a hole in the record.",
    }


def _measurement(conn: Any, window: dict[str, Any], channel: str,
                 catalog: dict[str, Any]) -> dict[str, Any]:
    """A film rate the period measured, and the estimate that rate supports - or refuses."""
    start, end = _bounds(window)
    rate_clause, rate_params = _channel_clause("j.source_kind", channel)
    row = conn.execute(RATE_SQL.format(window=_in_window("j", "finished_at"),
                                       channel=rate_clause),
                       (start, end, *rate_params)).fetchone()
    films = _count(row, "completed_films")
    rows = _count(row, "completed_rows")
    first, last = _float(row["first_completion"], 3), _float(row["last_completion"], 3)
    span = (last - first) if (first and last and last > first) else None
    mean_service = _float(row["mean_service"], 3)
    # Mean gap between the films this window answered, so a repeat run of one film cannot
    # stand in for a second film and shorten the wait for the rest of the catalog.
    observed = (3600.0 / (span / (films - 1))) if (span and films >= 2) else None
    service_rate = (3600.0 / mean_service) if (mean_service and mean_service > 0) else None

    rate: float | None = None
    basis: str | None = None
    reason: str | None = None
    if films >= MIN_RATE_SAMPLES and observed:
        rate, basis = observed, "measured_completion_interval"
    elif films >= MIN_RATE_SAMPLES and service_rate:
        rate, basis = service_rate, "measured_mean_service_time"
    elif films > 0:
        reason = "too_few_completions"
    else:
        reason = "no_completions_in_period"

    transfer_clause, transfer_params = _channel_clause("p.source_kind", channel)
    bytes_row = conn.execute(TRANSFER_SQL.format(window=_in_window("p", "finished_at"),
                                                 channel=transfer_clause),
                             (start, end, *transfer_params)).fetchone()
    films_measured = _count(bytes_row, "films_measured")
    films_done = _count(bytes_row, "films_done")
    counted_rows = _count(bytes_row, "counted_rows")
    measured_rows = _count(bytes_row, "measured_rows")
    # Per film, because the figure is spent per film: a film that needed two attempts cost
    # both transfers, and a film whose only job recorded no size is unmeasured, never free.
    bytes_mean = _int(bytes_row["bytes_mean"]) if films_measured else None

    # Both terms come from the one catalog read: a real zero is a finished backlog, None is a
    # denominator that was never counted, and only the second one refuses an estimate.
    remaining = _int(catalog.get("remaining_unique"))
    hours = (remaining / rate) if (rate and remaining) else None
    if remaining == 0:
        # An empty backlog is a fact the catalog states on its own, rate or no rate.
        state, eta_reason = "clear", None
    elif remaining is None:
        state, eta_reason = "unavailable", "backlog_unknown"
    elif not rate:
        state, eta_reason = "unavailable", reason
    else:
        state, eta_reason = "estimated", None

    return {
        "rate": {
            "available": True,
            "unit": "unique_films",
            "completed_films_in_window": films,
            "completion_rows_in_window": rows,
            "max_rows_per_film": _count(row, "max_rows_per_film"),
            "rate_per_hour": _float(rate, 3),
            "window_seconds": _float(max(end - start, 0.0001), 0),
            "active_span_seconds": _float(span, 1) if span else None,
            "rate_per_hour_observed": _float(observed, 3),
            "rate_per_hour_from_service_time": _float(service_rate, 3),
            "rate_per_hour_over_window": _float(films / max(end - start, 0.0001) * 3600.0, 3),
            "mean_service_seconds": mean_service,
            "p95_service_seconds": _float(row["p95_service"], 3),
            "films_with_service": _count(row, "films_with_service"),
            "min_rate_samples": MIN_RATE_SAMPLES,
            "measured": bool(rate),
            "basis": basis,
            "reason": reason,
            "meaning": "Unique films per hour that this period's own completion timestamps produced; "
                       "a film answered several times is one film. Below the sample floor no rate is "
                       "published, because a handful of films extrapolates just as far in either "
                       "direction.",
        },
        "transfer": {
            "available": True,
            "unit": "bytes_per_unique_film",
            "measured_films": films_measured,
            "films_in_window": films_done,
            "films_unmeasured": films_done - films_measured,
            "measured_jobs": measured_rows,
            "unmeasured_jobs": counted_rows - measured_rows,
            "max_jobs_per_film": _count(bytes_row, "max_rows_per_film"),
            "jobs_per_measured_film": (_float(measured_rows / films_measured, 2)
                                       if films_measured else None),
            "excluded_rows": _count(bytes_row, "rows_other_kind"),
            "bytes_mean": bytes_mean,
            "bytes_median": _float(bytes_row["bytes_median"], 0) if films_measured else None,
            "bytes_total": _int(bytes_row["bytes_total"]) if films_measured else None,
            "bytes_max": _int(bytes_row["bytes_max"]) if films_measured else None,
            "basis": ("video_phash_jobs.bytes_read summed per film over job_kind='phash' rows "
                      "finished in the window"),
            "meaning": "Bytes a film cost, not bytes a job row cost: retry transfers stay in the "
                       "film they belong to, rows of another job kind are excluded, and a "
                       "fingerprint job with no recorded size makes its film unmeasured rather "
                       "than free.",
        },
        "eta": {
            "available": True,
            "state": state,
            "reason": eta_reason,
            "remaining_unique_films": remaining,
            "rate_per_hour": _float(rate, 3),
            "rate_basis": basis,
            "hours_remaining": _float(hours, 1) if hours else None,
            "days_remaining": _float(hours / 24.0, 1) if hours else None,
            "estimated_bytes_for_backlog": (bytes_mean * remaining
                                           if (bytes_mean and remaining) else None),
            "bytes_basis": "per_unique_film" if bytes_mean else None,
            "measurement": {
                "period": window["period"],
                "from": window["from"].isoformat(timespec="seconds"),
                "to": window["to"].isoformat(timespec="seconds"),
                "unit": "unique_films",
                "completions_used": films,
                "completion_rows_in_window": rows,
            },
            "meaning": "Unique films still without a stored result, divided by the film rate this "
                       "window measured, assuming one worker keeps going at that pace. Nothing "
                       "measured means nothing estimated; an empty backlog is a real zero, not a "
                       "missing number.",
        },
    }


def _unavailable_sections() -> dict[str, Any]:
    return {
        "catalog": {"available": False, "films_total": None, "fingerprint_complete": None,
                    "unique_in_scope": None, "answered_unique": None, "remaining_unique": None},
        "progress": {"available": False, "completed": None, "completed_persisted": None},
        "persons": {"available": False, "identities_claimed": None},
        "duplicate_relations": {"available": False, "counts": {}, "identical_losers": None},
        "relevance": {"available": False, "reported": False, "reason": "source_unavailable"},
        "cast_outcomes": {"available": False, "applied_rows": None, "shadow_rows": None},
        "proposals": {"available": False, "total": None},
        "ledger": {"available": False, "complete": None, "gaps": []},
        "rate": {"available": False, "measured": False},
        "transfer": {"available": False, "bytes_mean": None},
        "eta": {"available": False, "state": "unavailable", "reason": "source_unavailable"},
    }


def ml_catalog_coverage(
    db_url: str,
    *,
    period: Any = DEFAULT_PERIOD,
    date_from: Any = None,
    date_to: Any = None,
    channel: Any = "all",
    statement_timeout_seconds: int = DEFAULT_STATEMENT_TIMEOUT_SECONDS,
    generator_version: str | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Coverage of the catalog by the face pipeline: one read-only transaction, counts only."""
    window = resolve_window(period, date_from=date_from, date_to=date_to, now=now)
    source = str(channel or "all").strip().lower()
    if source not in CHANNELS:
        raise ValueError(f"channel must be one of {', '.join(sorted(CHANNELS))}")
    timeout = max(1, min(60, int(statement_timeout_seconds)))

    from common.duplicate_evidence import PHASH_GENERATOR
    stamp = generator_version or PHASH_GENERATOR

    unavailable: list[str] = []
    collected: dict[str, Any] = {}
    hidden: list[str] = []
    conn = db.connect(db_url)
    try:
        conn.row_factory = db.Record
        conn.execute("SET TRANSACTION READ ONLY")
        conn.execute("SELECT set_config('statement_timeout', %s, true)", (f"{timeout}s",))
        confirmed = str(conn.execute("SHOW transaction_read_only").fetchone()[0]).strip().lower()
        if confirmed not in {"on", "true", "1"}:
            raise RuntimeError("PostgreSQL did not confirm a read-only transaction; nothing was read.")

        # One read of the live duplicate decisions answers the whole dedup question, and its
        # verdict is handed to the aggregates as data instead of joining the decision table twice.
        before = len(unavailable)
        with _verdict_section(conn, "duplicates", unavailable):
            from common import material_relation
            relations: dict[str, int] = {}
            for pair in material_relation.active_duplicate_pairs(conn, generator_version=stamp):
                relations[pair["relation"]] = relations.get(pair["relation"], 0) + 1
                if pair["relation"] == material_relation.IDENTICAL:
                    hidden.append(pair["loser_id"])
            hidden.sort()
            collected["duplicate_relations"] = {"available": True, "counts": relations,
                                                "identical_losers": len(hidden)}
        # A verdict that could not be read is not a verdict of "no duplicates": every number that
        # claims to exclude duplicates would be a guess, so it is reported as missing instead.
        dedup_read = len(unavailable) == before
        if not dedup_read:
            del hidden[:]  # a partial verdict would exclude films on incomplete evidence
        with _section(conn, "catalog", unavailable):
            collected["catalog"] = _catalog(conn, stamp, hidden, dedup_read=dedup_read)
        with _section(conn, "progress", unavailable):
            collected["progress"] = _progress(conn, hidden, source, dedup_read=dedup_read)
        with _section(conn, "persons", unavailable):
            collected["persons"] = _persons(conn, source)
        with _section(conn, "proposals", unavailable):
            collected["proposals"] = _proposal_totals(conn)
        with _section(conn, "cast_outcomes", unavailable):
            collected["cast_outcomes"] = _cast_outcomes(conn, source)
        with _section(conn, "ledger", unavailable):
            collected["ledger"] = _ledger(collected.get("progress") or {},
                                          collected.get("persons") or {},
                                          conn.execute(LEDGER_SQL, None).fetchall())
        with _section(conn, "throughput", unavailable):
            collected.update(_measurement(conn, window, source,
                                          collected.get("catalog") or {}))
        collected["relevance"] = _relevance(collected.get("proposals") or {})
    finally:
        try:
            conn.rollback()
        except db.Error:
            logger.debug("ML coverage read transaction rollback failed", exc_info=True)
        conn.close()

    missing = sorted({item.split(":", 1)[0] for item in unavailable})
    sections = _unavailable_sections() | {key: value for key, value in collected.items() if value}
    if {"catalog", "progress", "throughput"} & set(missing):
        sections["rate"].update(available=False, measured=False, reason="source_unavailable")
        sections["eta"].update(available=False, state="unavailable", reason="source_unavailable")

    return {
        "ok": True,
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "window": {
            "period": window["period"],
            "from": window["from"].isoformat(timespec="seconds"),
            "to": window["to"].isoformat(timespec="seconds"),
            "hours": _float((window["to"] - window["from"]).total_seconds() / 3600.0, 2),
            "explicit_range": window["explicit_range"],
        },
        "channel": source,
        **sections,
        "completeness": {
            "unavailable": missing,
            "detail": unavailable,
            "statement_timeout_seconds": timeout,
            "read_only": True,
            "aggregate_only": True,
            "per_film_queries": 0,
        },
    }
