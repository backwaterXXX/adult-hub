"""Read-only ML run statistics for the Admin v2 panel.

The panel answers one question for one chosen period: how much face-analysis
work actually ran, what it produced, and how long the queue behind it should
take at the rate the pipeline itself measured. Three rules keep it honest:

* a decision is not a change - ``decisions`` counts matcher levels, while
  ``cast_writes`` counts the audit rows that moved catalog cast;
* a share is not accuracy - scores stay scores, and no level count is turned
  into a correctness rate anywhere in this payload;
* a missing measurement is not zero - every section reports its own
  availability, and a forecast exists only when a rate was measured.

Nothing here decides or writes. The transaction is set READ ONLY and confirms
that before anything is read; each section runs behind a savepoint so a missing
or slow table costs one card instead of the whole panel; and no film, performer
or frame identifier reaches the response.
"""

from __future__ import annotations

import json
import logging
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import Any, Iterator

from common import db

logger = logging.getLogger(__name__)

PERIODS: dict[str, int] = {"6h": 6, "24h": 24, "7d": 168, "30d": 720}
CHANNELS = frozenset({"all", "phash-generation", "queue"})
DEFAULT_PERIOD = "24h"
SCHEDULE_ID = "phash-generation"
PHASH_ACTION = "phash_generation"

MAX_WINDOW_SECONDS = 92 * 24 * 3600
DEFAULT_STATEMENT_TIMEOUT_SECONDS = 10
MIN_RATE_SAMPLES = 3
LABEL_LIMIT = 12
RUN_LIMIT = 200
RUN_DETAIL_LIMIT = 10
LEVELS = ("auto", "candidate", "no_result")
COUNTER_KEYS = (
    "videos_checked", "phash_generated", "face_analysis_queued",
    "face_analysis_no_frames", "face_analysis_skipped", "face_analysis_errors",
)

# ``common.db`` rewrites a bare ``created_at >= %s`` comparison into
# ``to_timestamp(%s)`` for legacy epoch callers and leaves other timestamp
# columns alone. Writing the conversion ourselves means one rule for every
# column, so no statement depends on which names that legacy list holds.

# A decision's parent is whichever task ran it: a scheduled pHash generation writes
# ``phash_job_id`` and may never file an analysis row, a face-only analysis writes
# ``analysis_job_id`` with an id that is not in ``video_phash_jobs`` at all. Joining only
# one of the two tables made the channel card count a subset of the decisions it was
# asked about, so both are joined and the channel is read off whichever one matched.
DECISION_PARENT_JOIN = (
    " LEFT JOIN video_phash_jobs jp ON jp.id = d.phash_job_id"
    " LEFT JOIN video_face_analysis_jobs ja ON ja.job_id = d.analysis_job_id"
)
DECISION_SOURCE_KIND = "coalesce(jp.source_kind, ja.source_kind)"


def _iso(epoch_seconds: Any) -> str | None:
    if epoch_seconds is None:
        return None
    try:
        value = float(epoch_seconds)
    except (TypeError, ValueError):
        return None
    if value <= 0:
        return None
    return datetime.fromtimestamp(value, tz=timezone.utc).isoformat(timespec="seconds")


def _int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _float(value: Any, digits: int = 2) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return round(float(value), digits)
    except (TypeError, ValueError):
        return None


def _count(row: Any, key: str) -> int:
    return _int(row[key]) or 0


def _parse_time(value: Any, field: str) -> datetime:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} must be an ISO-8601 timestamp")
    text = value.strip()
    if text[-1:] in {"Z", "z"}:
        text = f"{text[:-1]}+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        raise ValueError(f"{field} must be an ISO-8601 timestamp") from None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def resolve_window(
    period: Any = DEFAULT_PERIOD,
    *,
    date_from: Any = None,
    date_to: Any = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Absolute window for a request: a named preset, or an explicit from/to range."""
    moment = now or datetime.now(timezone.utc)
    moment = moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)
    if date_from not in (None, "") or date_to not in (None, ""):
        if date_from in (None, "") or date_to in (None, ""):
            raise ValueError("date_from and date_to must be given together")
        start, end = _parse_time(date_from, "date_from"), _parse_time(date_to, "date_to")
        if start >= end:
            raise ValueError("date_from must be earlier than date_to")
        if (end - start).total_seconds() > MAX_WINDOW_SECONDS:
            raise ValueError("the period may not span more than 92 days")
        return {"period": "custom", "explicit_range": True, "from": start, "to": end, "now": moment}
    key = str(period or DEFAULT_PERIOD).strip().lower()
    hours = PERIODS.get(key)
    if hours is None:
        raise ValueError(f"period must be one of {', '.join(PERIODS)}")
    return {"period": key, "explicit_range": False,
            "from": moment - timedelta(hours=hours), "to": moment, "now": moment}


def _bounds(window: dict[str, Any]) -> tuple[float, float]:
    return window["from"].timestamp(), window["to"].timestamp()


def _in_window(alias: str, column: str = "created_at") -> str:
    return (f"{alias}.{column} >= to_timestamp(%s) "
            f"AND {alias}.{column} < to_timestamp(%s)")


def _channel_clause(column: str, channel: str) -> tuple[str, list[Any]]:
    """A channel filter on an arbitrary source_kind expression."""
    if channel == "all":
        return "", []
    return f" AND {column} = %s", [channel]


def _channel_filter(channel: str, alias: str) -> tuple[str, list[Any]]:
    return _channel_clause(f"{alias}.source_kind", channel)


@contextmanager
def _section(conn: Any, name: str, unavailable: list[str]) -> Iterator[None]:
    """Run one section in a savepoint so a failure degrades a single card."""
    conn.execute("SAVEPOINT ml_section")
    try:
        yield
    except db.Error as exc:
        conn.execute("ROLLBACK TO SAVEPOINT ml_section")
        state = str(getattr(exc, "sqlstate", "") or "database_error")
        logger.debug("ML statistics section %s unavailable", name, exc_info=True)
        unavailable.append(f"{name}:{state}")
    else:
        conn.execute("RELEASE SAVEPOINT ml_section")


def _film_funnel(conn: Any, window: dict[str, Any], channel: str) -> dict[str, Any]:
    """One pass over the face-analysis queue for the period: films, jobs, timing."""
    start, end = _bounds(window)
    extra, params = _channel_filter(channel, "j")
    completed = "j.state = 'done' AND j.finished_at >= to_timestamp(%s) AND j.finished_at < to_timestamp(%s)"
    served = "j.state = 'done' AND j.started_at IS NOT NULL AND j.finished_at >= j.started_at"
    row = conn.execute(
        f"""
        SELECT count(*) AS job_rows,
               count(DISTINCT j.video_id) AS films,
               count(*) FILTER (WHERE j.state = 'done') AS done,
               count(*) FILTER (WHERE j.state = 'queued') AS queued,
               count(*) FILTER (WHERE j.state = 'processing') AS processing,
               count(*) FILTER (WHERE j.state = 'failed') AS failed,
               count(*) FILTER (WHERE j.state = 'skipped') AS skipped,
               count(DISTINCT j.video_id) FILTER (WHERE j.state = 'done') AS films_done,
               count(DISTINCT j.video_id) FILTER (WHERE j.state = 'failed') AS films_failed,
               count(DISTINCT j.video_id) FILTER (WHERE j.state = 'skipped') AS films_skipped,
               count(*) FILTER (WHERE j.attempts > 1) AS retried,
               count(*) FILTER (WHERE j.state = 'done' AND j.finished_at IS NULL) AS done_unfinished,
               count(*) FILTER (WHERE {completed}) AS completed_in_window,
               min(EXTRACT(EPOCH FROM j.finished_at)) FILTER (WHERE {completed}) AS first_completion,
               max(EXTRACT(EPOCH FROM j.finished_at)) FILTER (WHERE {completed}) AS last_completion,
               avg(EXTRACT(EPOCH FROM j.finished_at - j.started_at)) FILTER (WHERE {served}) AS mean_service,
               percentile_cont(0.95) WITHIN GROUP (
                   ORDER BY EXTRACT(EPOCH FROM j.finished_at - j.started_at)) FILTER (WHERE {served}) AS p95_service
        FROM video_face_analysis_jobs j
        WHERE {_in_window("j")}{extra}
        """,
        (start, end, start, end, start, end, start, end, *params),
    ).fetchone()

    by_channel = conn.execute(
        f"""
        SELECT j.source_kind,
               count(DISTINCT j.video_id) AS films,
               count(*) AS job_rows,
               count(*) FILTER (WHERE j.state = 'done') AS done,
               count(*) FILTER (WHERE j.state = 'failed') AS failed,
               count(*) FILTER (WHERE j.state = 'skipped') AS skipped
        FROM video_face_analysis_jobs j
        WHERE {_in_window("j")}
        GROUP BY j.source_kind
        ORDER BY count(DISTINCT j.video_id) DESC, j.source_kind ASC
        """,
        (start, end),
    ).fetchall()

    repeats = conn.execute(
        f"""
        SELECT count(*) AS films,
               count(*) FILTER (WHERE seen.first_seen < to_timestamp(%s)) AS repeat
        FROM (
            SELECT j.video_id, min(j.created_at) AS first_seen
            FROM video_face_analysis_jobs j
            WHERE j.video_id IN (
                SELECT DISTINCT w.video_id
                FROM video_face_analysis_jobs w
                WHERE {_in_window("w")})
            GROUP BY j.video_id
        ) seen
        """,
        (start, start, end),
    ).fetchone()

    analyzed = _count(row, "films")
    repeat = _int(repeats["repeat"]) if repeats else None
    return {
        "films": {
            "available": True,
            "analyzed": analyzed,
            "with_completed_analysis": _count(row, "films_done"),
            "with_failed_analysis": _count(row, "films_failed"),
            "skipped": _count(row, "films_skipped"),
            "first_time": (_count(repeats, "films") - (repeat or 0)) if repeats else None,
            "repeat": repeat,
            "by_channel": [
                {
                    "channel": str(item["source_kind"] or "unknown"),
                    "films": _count(item, "films"),
                    "jobs": _count(item, "job_rows"),
                    "done": _count(item, "done"),
                    "failed": _count(item, "failed"),
                    "skipped": _count(item, "skipped"),
                }
                for item in by_channel
            ],
            "meaning": "Unique films with a face-analysis job created in the period. A film counted "
                       "as repeat already had one earlier.",
        },
        "jobs": {
            "rows": _count(row, "job_rows"),
            "done": _count(row, "done"),
            "queued": _count(row, "queued"),
            "processing": _count(row, "processing"),
            "failed": _count(row, "failed"),
            "skipped": _count(row, "skipped"),
            "retried": _count(row, "retried"),
            "done_without_finish_timestamp": _count(row, "done_unfinished"),
        },
        "measure": {
            "completed_in_window": _int(row["completed_in_window"]),
            "first_completion": row["first_completion"],
            "last_completion": row["last_completion"],
            "mean_service_seconds": _float(row["mean_service"], 3),
            "p95_service_seconds": _float(row["p95_service"], 3),
        },
    }


def _queues(conn: Any, channel: str) -> dict[str, Any]:
    """What is waiting right now, which is deliberately not bounded by the period."""
    extra, params = _channel_filter(channel, "j")
    face = conn.execute(
        f"""
        SELECT count(*) FILTER (WHERE j.state = 'queued') AS queued,
               count(*) FILTER (WHERE j.state = 'processing') AS processing,
               count(DISTINCT j.video_id) FILTER (WHERE j.state IN ('queued', 'processing')) AS films,
               EXTRACT(EPOCH FROM CURRENT_TIMESTAMP - min(j.created_at) FILTER (
                   WHERE j.state = 'queued')) AS oldest_queued,
               EXTRACT(EPOCH FROM CURRENT_TIMESTAMP - min(j.updated_at) FILTER (
                   WHERE j.state = 'processing')) AS oldest_running,
               count(*) FILTER (WHERE j.state = 'failed') AS failed_total
        FROM video_face_analysis_jobs j
        WHERE j.state IN ('queued', 'processing', 'failed'){extra}
        """,
        tuple(params),
    ).fetchone()

    phash_extra, phash_params = _channel_filter(channel, "p")
    phash = conn.execute(
        f"""
        SELECT count(*) FILTER (WHERE p.state = 'queued') AS queued,
               count(*) FILTER (WHERE p.state = 'processing') AS processing,
               count(DISTINCT p.video_id) FILTER (WHERE p.state = 'queued') AS films,
               EXTRACT(EPOCH FROM CURRENT_TIMESTAMP - min(p.created_at) FILTER (
                   WHERE p.state = 'queued')) AS oldest_queued
        FROM video_phash_jobs p
        WHERE p.state IN ('queued', 'processing'){phash_extra}
        """,
        tuple(phash_params),
    ).fetchone()

    queued, running = _count(face, "queued"), _count(face, "processing")
    return {
        "available": True,
        "analysis_queued": queued,
        "analysis_processing": running,
        "analysis_backlog": queued + running,
        "analysis_backlog_films": _count(face, "films"),
        "oldest_queued_seconds": _float(face["oldest_queued"], 0),
        "oldest_running_seconds": _float(face["oldest_running"], 0),
        "analysis_failed_recorded": _count(face, "failed_total"),
        "phash_queued": _count(phash, "queued"),
        "phash_processing": _count(phash, "processing"),
        "phash_queued_films": _count(phash, "films"),
        "phash_oldest_queued_seconds": _float(phash["oldest_queued"], 0),
    }


def _label_breakdown(conn: Any, window: dict[str, Any], channel: str,
                     *, expression: str, predicate: str) -> dict[str, Any]:
    """Exact totals plus the largest reason labels, so a truncated list stays honest."""
    start, end = _bounds(window)
    extra, params = _channel_filter(channel, "j")
    where = f"{_in_window('j')} AND {predicate}{extra}"
    totals = conn.execute(
        f"""
        SELECT count(*) AS job_rows, count(DISTINCT j.video_id) AS films
        FROM video_face_analysis_jobs j
        WHERE {where}
        """,
        (start, end, *params),
    ).fetchone()
    rows = conn.execute(
        f"""
        SELECT COALESCE(NULLIF(btrim(left(regexp_replace(COALESCE({expression}, ''),
                            '[[:space:]]+', ' ', 'g'), 80)), ''), 'unspecified') AS label,
               count(*) AS job_rows,
               count(DISTINCT j.video_id) AS films
        FROM video_face_analysis_jobs j
        WHERE {where}
        GROUP BY 1
        ORDER BY count(*) DESC, 1 ASC
        LIMIT {LABEL_LIMIT + 1}
        """,
        (start, end, *params),
    ).fetchall()
    return {
        "jobs": _count(totals, "job_rows"),
        "films": _count(totals, "films"),
        "labels": [{"reason": str(item["label"]), "jobs": _count(item, "job_rows"),
                    "films": _count(item, "films")} for item in rows[:LABEL_LIMIT]],
        "labels_truncated": len(rows) > LABEL_LIMIT,
    }


def _errors_and_skips(conn: Any, window: dict[str, Any], channel: str) -> dict[str, Any]:
    errors = _label_breakdown(
        conn, window, channel, expression = "j.error",
        predicate="(j.state = 'failed' OR btrim(COALESCE(j.error, '')) <> '')")
    errors["available"] = True
    errors["meaning"] = "Job rows carrying an error label in the period; the label is the stored " \
                        "exception name, truncated to 80 characters."
    skips = _label_breakdown(conn, window, channel, expression="j.reason",
                             predicate="j.state = 'skipped'")
    skips["reasons"] = skips.pop("labels")
    skips["reasons_truncated"] = skips.pop("labels_truncated")
    skips["available"] = True
    skips["meaning"] = "Analyses recorded as skipped, by stored reason. A skip is not a failure."
    return {"errors": errors, "skips": skips}


def _decisions(conn: Any, window: dict[str, Any], channel: str) -> dict[str, Any]:
    start, end = _bounds(window)
    join = ""
    where = _in_window("d")
    params: list[Any] = [start, end]
    if channel != "all":
        # Whichever task ran the decision is its parent: a face-only analysis row has an id
        # that never appears in video_phash_jobs, and a pHash generation often has no
        # analysis row of its own. Joining one of the two tables alone dropped whichever
        # group the channel named, so the card reported a fraction of the films it claimed
        # to have decided on.
        join = DECISION_PARENT_JOIN
        clause, extra = _channel_clause(DECISION_SOURCE_KIND, channel)
        where += clause
        params.extend(extra)

    def scan(body: str, tail: str = "") -> Any:
        return conn.execute(
            f"SELECT {body} FROM video_face_decisions d {join} WHERE {where}{tail}",
            tuple(params),
        )

    level_rows = scan(
        """d.level,
               count(*) AS decisions,
               count(DISTINCT d.video_id) AS films,
               avg(d.score) FILTER (WHERE d.score >= 0) AS score_mean,
               max(d.score) FILTER (WHERE d.score >= 0) AS score_max,
               count(*) FILTER (WHERE d.score IS NULL OR d.score < 0) AS score_missing,
               count(*) FILTER (WHERE d.performer_id IS NOT NULL) AS with_candidate""",
        " GROUP BY d.level",
    ).fetchall()

    totals = scan(
        """count(*) AS decisions,
               count(DISTINCT d.video_id) AS films,
               min(d.threshold) AS threshold_min, max(d.threshold) AS threshold_max,
               sum(d.frames_in) AS frames_in,
               sum(d.frames_without_face) AS frames_without_face,
               sum(d.frames_multiple_faces) AS frames_multiple_faces,
               sum(d.frames_small_face) AS frames_small_face,
               sum(d.frames_invalid) AS frames_invalid,
               sum(d.faces_usable) AS faces_usable,
               count(*) FILTER (WHERE d.auto_gate IS NULL) AS gate_unrecorded,
               count(*) FILTER (WHERE d.auto_gate = 'would_apply') AS gate_would_apply,
               count(*) FILTER (WHERE d.auto_gate = 'blocked') AS gate_blocked,
               count(*) FILTER (WHERE d.auto_gate = 'already_in_cast') AS gate_already_in_cast,
               count(*) FILTER (WHERE d.auto_gate = 'failed') AS gate_failed"""
    ).fetchone()

    reason_rows = scan(
        """COALESCE(NULLIF(btrim(d.reason), ''), 'unspecified') AS label,
               count(*) AS decisions,
               count(DISTINCT d.video_id) AS films""",
        f" GROUP BY 1 ORDER BY count(*) DESC, 1 ASC LIMIT {LABEL_LIMIT + 1}",
    ).fetchall()

    levels: dict[str, Any] = {name: {"decisions": None, "films": None} for name in LEVELS}
    unexpected: list[str] = []
    for item in level_rows:
        name = str(item["level"] or "unknown")
        if name not in levels:
            unexpected.append(name)
        levels[name] = {
            "decisions": _count(item, "decisions"),
            "films": _count(item, "films"),
            "score_mean": _float(item["score_mean"], 4),
            "score_max": _float(item["score_max"], 4),
            "score_missing": _count(item, "score_missing"),
            "with_candidate": _count(item, "with_candidate"),
        }

    frames_read = _count(totals, "frames_in")
    usable = _count(totals, "faces_usable")
    return {
        "decisions": {
            "available": True,
            "total": _count(totals, "decisions"),
            "films": _count(totals, "films"),
            "levels": levels,
            "unexpected_levels": unexpected,
            "threshold_range": {"min": _float(totals["threshold_min"], 4),
                                "max": _float(totals["threshold_max"], 4)},
            "reasons": [{"reason": str(item["label"]), "decisions": _count(item, "decisions"),
                         "films": _count(item, "films")} for item in reason_rows[:LABEL_LIMIT]],
            "reasons_truncated": len(reason_rows) > LABEL_LIMIT,
            "meaning": "Matcher output levels. 'auto' is the level the matcher would accept on its "
                       "own, not a confirmed identity, and the share of a level is not accuracy.",
        },
        "frames": {
            "available": True,
            "read": frames_read or None,
            "without_face": _count(totals, "frames_without_face"),
            "multiple_faces": _count(totals, "frames_multiple_faces"),
            "small_face": _count(totals, "frames_small_face"),
            "invalid": _count(totals, "frames_invalid"),
            "usable": usable or None,
            "usable_share": _float(usable / frames_read, 4) if frames_read else None,
            "meaning": "Frame material for the period. A low usable share limits results and says "
                       "nothing about whether a match was correct.",
        },
        "auto_gate": {
            "available": True,
            "unrecorded": _count(totals, "gate_unrecorded"),
            "would_apply": _count(totals, "gate_would_apply"),
            "blocked": _count(totals, "gate_blocked"),
            "already_in_cast": _count(totals, "gate_already_in_cast"),
            "failed": _count(totals, "gate_failed"),
            "meaning": "Gate answers written onto the decision row. An unrecorded row does not show "
                       "that no gate ran.",
        },
    }


def _cast_writes(conn: Any, window: dict[str, Any], channel: str) -> dict[str, Any]:
    start, end = _bounds(window)
    extra, params = _channel_filter(channel, "a")
    audit_rows = conn.execute(
        f"""
        SELECT a.outcome,
               count(*) AS row_count,
               count(DISTINCT a.video_id) AS films,
               count(*) FILTER (WHERE a.reverted_at IS NOT NULL) AS later_reverted,
               count(*) FILTER (WHERE a.cast_action = 'cast_first') AS cast_first,
               count(*) FILTER (WHERE a.cast_action = 'cast_widened') AS cast_widened
        FROM face_cast_decisions_audit a
        WHERE {_in_window("a")}{extra}
        GROUP BY a.outcome
        ORDER BY count(*) DESC, a.outcome ASC
        """,
        (start, end, *params),
    ).fetchall()

    outcomes = {
        str(item["outcome"] or "unknown"): {
            "rows": _count(item, "row_count"),
            "films": _count(item, "films"),
            "later_reverted": _count(item, "later_reverted"),
            "cast_first": _count(item, "cast_first"),
            "cast_widened": _count(item, "cast_widened"),
        }
        for item in audit_rows
    }
    empty = {"rows": 0, "films": 0, "later_reverted": 0, "cast_first": 0, "cast_widened": 0}

    proposals = conn.execute(
        """
        SELECT count(*) FILTER (WHERE p.created_at >= to_timestamp(%s)
                                  AND p.created_at < to_timestamp(%s)) AS created,
               count(*) FILTER (WHERE p.decided_at >= to_timestamp(%s)
                                  AND p.decided_at < to_timestamp(%s)) AS decided,
               count(*) FILTER (WHERE p.applied_at >= to_timestamp(%s)
                                  AND p.applied_at < to_timestamp(%s)) AS applied,
               count(DISTINCT p.video_id) FILTER (WHERE p.applied_at >= to_timestamp(%s)
                                                    AND p.applied_at < to_timestamp(%s)) AS applied_films,
               count(*) FILTER (WHERE p.status = 'pending') AS awaiting_review,
               count(*) FILTER (WHERE p.status = 'approved' AND p.applied_at IS NULL) AS approved_not_applied,
               count(*) FILTER (WHERE p.status = 'skipped') AS skipped_total
        FROM video_cast_proposals p
        """,
        (start, end, start, end, start, end, start, end),
    ).fetchone()

    return {
        "cast_writes": {
            "available": True,
            "source": "face_cast_decisions_audit",
            "outcomes": outcomes,
            "applied": outcomes.get("applied") or dict(empty),
            "no_cast_history": "video_performers records no timestamp, so a catalog cast delta for a "
                               "past period can only be read from these audit rows.",
            "meaning": "Only an 'applied' audit row changed catalog cast. Matcher levels are not writes.",
        },
        "proposals": {
            "available": True,
            "created": _count(proposals, "created"),
            "decided": _count(proposals, "decided"),
            "applied": _count(proposals, "applied"),
            "applied_films": _count(proposals, "applied_films"),
            "awaiting_review_now": _count(proposals, "awaiting_review"),
            "approved_not_applied": _count(proposals, "approved_not_applied"),
            "skipped_total": _count(proposals, "skipped_total"),
            "meaning": "Review queue movement inside the period. 'awaiting_review_now' is the standing "
                       "backlog, not a figure for the period.",
        },
    }


def _counter(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def _runs(conn: Any, window: dict[str, Any]) -> dict[str, Any]:
    start, end = _bounds(window)
    rows = conn.execute(
        f"""
        SELECT d.id, d.state, d.attempts,
               EXTRACT(EPOCH FROM d.created_at) AS created_epoch,
               EXTRACT(EPOCH FROM d.updated_at) AS updated_epoch,
               d.result
        FROM video_duplicate_jobs d
        WHERE d.action = %s AND {_in_window("d")}
        ORDER BY d.created_at DESC
        LIMIT %s
        """,
        (PHASH_ACTION, start, end, RUN_LIMIT),
    ).fetchall()

    totals = dict.fromkeys(COUNTER_KEYS, 0)
    reported = 0
    in_flight = 0
    checked_samples: list[int] = []
    runs: list[dict[str, Any]] = []
    for row in rows:
        try:
            raw = row["result"]
            payload = json.loads(raw.decode("utf-8") if isinstance(raw, bytes) else (raw or "{}"))
        except (ValueError, UnicodeDecodeError, AttributeError):
            payload = {}
        if not isinstance(payload, dict):
            payload = {}
        state = str(row["state"] or "unknown")
        if state in {"queued", "processing"}:
            in_flight += 1
        counters = {key: _counter(payload.get(key)) for key in COUNTER_KEYS}
        if any(value is not None for value in counters.values()):
            reported += 1
            for key, value in counters.items():
                if value is not None:
                    totals[key] += value
        checked = counters["videos_checked"]
        if checked is not None:
            checked_samples.append(checked)
        progress = payload.get("progress") if isinstance(payload.get("progress"), dict) else {}
        runs.append({
            "job_id": str(row["id"]),
            "state": state,
            "attempts": _int(row["attempts"]) or 0,
            "created_at": _iso(row["created_epoch"]),
            "updated_at": _iso(row["updated_epoch"]),
            "counters": counters,
            "batch_limit": _counter(payload.get("batch_limit")),
            "progress": ({
                "stage": str(progress["stage"]) if progress.get("stage") else None,
                "completed": _counter(progress.get("completed")),
                "total": _counter(progress.get("total")),
            } if progress else None),
        })

    schedule_row = conn.execute(
        """
        SELECT enabled, cron_expression, revision,
               EXTRACT(EPOCH FROM next_run_at) AS next_run_epoch,
               EXTRACT(EPOCH FROM last_run_at) AS last_run_epoch,
               EXTRACT(EPOCH FROM last_finished_at) AS last_finished_epoch
        FROM system_schedules
        WHERE id = %s
        """,
        (SCHEDULE_ID,),
    ).fetchone()

    window_hours = max((end - start) / 3600.0, 0.0001)
    return {
        "runs": {
            "available": True,
            "count": len(rows),
            "with_reported_counters": reported,
            "in_flight": in_flight,
            "list_limit": RUN_LIMIT,
            "truncated": len(rows) >= RUN_LIMIT,
            "counters": {key: (totals[key] if reported else None) for key in COUNTER_KEYS},
            "films_per_run": _float(sum(checked_samples) / len(checked_samples)) if checked_samples else None,
            "runs_per_day_measured": _float(len(rows) / window_hours * 24) if rows else None,
            "latest": runs[:RUN_DETAIL_LIMIT],
            "meaning": "Counters are each run's own result record, which the writer fills in only when "
                       "the run ends; an in-flight run shows progress instead.",
        },
        "schedule": ({
            "available": True,
            "enabled": bool(schedule_row["enabled"]),
            "cron": str(schedule_row["cron_expression"] or ""),
            "revision": _int(schedule_row["revision"]),
            "next_run_at": _iso(schedule_row["next_run_epoch"]),
            "last_run_at": _iso(schedule_row["last_run_epoch"]),
            "last_finished_at": _iso(schedule_row["last_finished_epoch"]),
        } if schedule_row else {"available": False, "reason": "schedule_row_missing"}),
    }


def _transfer(conn: Any, window: dict[str, Any], channel: str) -> dict[str, Any]:
    start, end = _bounds(window)
    extra, params = _channel_filter(channel, "p")
    row = conn.execute(
        f"""
        SELECT count(*) AS row_count,
               count(*) FILTER (WHERE p.bytes_read IS NOT NULL) AS measured,
               count(DISTINCT p.video_id) AS films,
               count(DISTINCT p.video_id) FILTER (WHERE p.bytes_read IS NOT NULL) AS films_measured,
               sum(p.bytes_read) AS bytes_total,
               avg(p.bytes_read) AS bytes_mean,
               percentile_cont(0.5) WITHIN GROUP (ORDER BY p.bytes_read) AS bytes_median,
               max(p.bytes_read) AS bytes_max,
               min(EXTRACT(EPOCH FROM p.created_at)) AS first_job,
               max(EXTRACT(EPOCH FROM p.created_at)) AS last_job
        FROM video_phash_jobs p
        WHERE p.state = 'done' AND {_in_window("p")}{extra}
        """,
        (start, end, *params),
    ).fetchone()

    row_count, measured = _count(row, "row_count"), _count(row, "measured")
    films = _count(row, "films")
    return {
        "available": True,
        "range": {
            "from": _iso(start), "to": _iso(end), "explicit": True,
            "first_job_at": _iso(row["first_job"]), "last_job_at": _iso(row["last_job"]),
            "basis": "video_phash_jobs.created_at",
        },
        "jobs": row_count,
        "measured_jobs": measured,
        "unmeasured_jobs": row_count - measured,
        "films": films,
        "films_without_measurement": films - _count(row, "films_measured"),
        "bytes_total": _int(row["bytes_total"]) if measured else None,
        "bytes_mean": _float(row["bytes_mean"], 0) if measured else None,
        "bytes_median": _float(row["bytes_median"], 0) if measured else None,
        "bytes_max": _int(row["bytes_max"]) if measured else None,
        "unit": "bytes",
        "meaning": "Measured bytes_read for finished fingerprint jobs inside the stated range. "
                   "A job with no recorded size is unmeasured, not zero.",
    }


def _throughput_and_forecast(
    measure: dict[str, Any], queue: dict[str, Any], window: dict[str, Any],
) -> dict[str, Any]:
    completed = _int(measure.get("completed_in_window")) or 0
    first, last = _float(measure.get("first_completion"), 3), _float(measure.get("last_completion"), 3)
    span = (last - first) if (first and last and last > first) else None
    window_seconds = max((window["to"] - window["from"]).total_seconds(), 0.0001)

    mean_gap = (span / (completed - 1)) if (span and completed >= 2) else None
    observed_rate = (3600.0 / mean_gap) if mean_gap else None
    mean_service = _float(measure.get("mean_service_seconds"), 3)
    service_rate = (3600.0 / mean_service) if (mean_service and mean_service > 0) else None

    rate: float | None = None
    basis: str | None = None
    reason: str | None = None
    if completed >= MIN_RATE_SAMPLES and observed_rate:
        rate, basis = observed_rate, "measured_completion_interval"
    elif completed >= MIN_RATE_SAMPLES and service_rate:
        rate, basis = service_rate, "measured_mean_service_time"
    elif completed > 0:
        reason = "too_few_completions"
    else:
        reason = "no_completions_in_period"

    backlog = _int(queue.get("analysis_backlog")) or 0
    remaining = (backlog / rate * 3600.0) if (rate and backlog > 0) else None
    if rate and not backlog:
        state, eta_reason = "clear", None
    elif rate:
        state, eta_reason = "estimated", None
    else:
        state, eta_reason = "unavailable", reason

    return {
        "throughput": {
            "available": True,
            "completed_in_window": completed,
            "window_seconds": _float(window_seconds, 0),
            "active_span_seconds": _float(span, 1) if span else None,
            "mean_gap_seconds": _float(mean_gap, 2),
            "rate_per_hour_observed": _float(observed_rate, 3),
            "rate_per_hour_from_service_time": _float(service_rate, 3),
            "rate_per_hour_over_window": _float(completed / window_seconds * 3600.0, 3),
            "mean_service_seconds": mean_service,
            "p95_service_seconds": _float(measure.get("p95_service_seconds"), 3),
            "min_rate_samples": MIN_RATE_SAMPLES,
            "reliable": bool(rate),
            "basis": basis,
            "reason": reason,
        },
        "forecast": {
            "available": True,
            "state": state,
            "reason": eta_reason,
            "backlog_jobs": backlog,
            "backlog_films": _int(queue.get("analysis_backlog_films")) or 0,
            "rate_per_hour": _float(rate, 3),
            "rate_basis": basis,
            "seconds_remaining": _float(remaining, 0) if remaining is not None else None,
            "eta_at": _iso(window["now"].timestamp() + float(remaining)) if remaining else None,
            "meaning": "Current backlog divided by the rate this period actually measured. No measured "
                       "rate means no estimate; a cleared queue is a real zero, not a missing number.",
        },
    }


def _budget() -> dict[str, Any]:
    try:
        from common.telegram_transfer_budget import budget_usage

        return budget_usage()
    except Exception:
        logger.debug("Ignored exception in ML panel budget read", exc_info=True)
        return {"available": False, "reason": "ledger_unreadable"}


def _unavailable_sections() -> dict[str, Any]:
    return {
        "films": {"available": False, "analyzed": None, "by_channel": []},
        "jobs": {},
        "queue": {"available": False, "analysis_backlog": None},
        "errors": {"available": False, "jobs": None, "labels": []},
        "skips": {"available": False, "jobs": None, "reasons": []},
        "decisions": {"available": False,
                      "levels": {name: {"decisions": None, "films": None} for name in LEVELS}},
        "frames": {"available": False},
        "auto_gate": {"available": False},
        "cast_writes": {"available": False},
        "proposals": {"available": False},
        "runs": {"available": False},
        "schedule": {"available": False, "reason": "unavailable"},
        "transfer": {"available": False},
    }


def ml_run_statistics(
    db_url: str,
    *,
    period: Any = DEFAULT_PERIOD,
    date_from: Any = None,
    date_to: Any = None,
    channel: Any = "all",
    statement_timeout_seconds: int = DEFAULT_STATEMENT_TIMEOUT_SECONDS,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Aggregate ML work for one period; every section reports its own availability."""
    window = resolve_window(period, date_from=date_from, date_to=date_to, now=now)
    source = str(channel or "all").strip().lower()
    if source not in CHANNELS:
        raise ValueError(f"channel must be one of {', '.join(sorted(CHANNELS))}")
    timeout = max(1, min(60, int(statement_timeout_seconds)))

    unavailable: list[str] = []
    collected: dict[str, Any] = {}
    measure: dict[str, Any] = {}
    conn = db.connect(db_url)
    try:
        conn.row_factory = db.Record
        conn.execute("SET TRANSACTION READ ONLY")
        conn.execute("SELECT set_config('statement_timeout', %s, true)", (f"{timeout}s",))
        confirmed = str(conn.execute("SHOW transaction_read_only").fetchone()[0]).strip().lower()
        if confirmed not in {"on", "true", "1"}:
            raise RuntimeError("PostgreSQL did not confirm a read-only transaction; nothing was read.")

        with _section(conn, "films", unavailable):
            funnel = _film_funnel(conn, window, source)
            collected["films"], collected["jobs"], measure = funnel["films"], funnel["jobs"], funnel["measure"]
        with _section(conn, "queue", unavailable):
            collected["queue"] = _queues(conn, source)
        with _section(conn, "errors", unavailable):
            collected.update(_errors_and_skips(conn, window, source))
        with _section(conn, "decisions", unavailable):
            collected.update(_decisions(conn, window, source))
        with _section(conn, "cast_writes", unavailable):
            collected.update(_cast_writes(conn, window, source))
        with _section(conn, "runs", unavailable):
            collected.update(_runs(conn, window))
        with _section(conn, "transfer", unavailable):
            collected["transfer"] = _transfer(conn, window, source)
    finally:
        try:
            conn.rollback()
        except db.Error:
            logger.debug("ML panel read transaction rollback failed", exc_info=True)
        conn.close()

    missing = sorted({item.split(":", 1)[0] for item in unavailable})
    sections = _unavailable_sections() | {key: value for key, value in collected.items() if value}
    derived = _throughput_and_forecast(measure, sections["queue"], window)
    if "films" in missing or "queue" in missing:
        derived["throughput"].update(available=False, reliable=False, reason="source_unavailable")
        derived["forecast"].update(available=False, state="unavailable", reason="source_unavailable")
    sections["throughput"] = derived["throughput"]
    sections["forecast"] = derived["forecast"]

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
        "transfer_ledger": _budget(),
        "completeness": {
            "unavailable": missing,
            "detail": unavailable,
            "statement_timeout_seconds": timeout,
            "read_only": True,
        },
    }
