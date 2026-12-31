"""How much of the face-only gain a film can still prove after migration 0058.

0058 changed what one row of ``video_face_evidence`` means: from "the one crop this
job kept" to "one certified moment of one run". The number the 25.12 reports were
missing is therefore not "how big is the table" (``ledger_summary`` already answers
that) but "for the films I care about, how many independent moments does the durable
record show *now*" - and that answer is only honest if three very different states are
kept apart:

* **absent** - the film has no ledger rows at all, so the moment count is unknown.
  Counting it as zero would turn a blind spot into a measurement (the 48-film face-only
  cohort of ``raport-efficient-face48-2512`` is exactly this case);
* **legacy** - rows written before the start time. Under the old key a job could hold
  one row, so a film whose decision counted twenty supporting moments still has
  evidence of one, and its real answer is "not recorded", not "one";
* **measured zero** - a run wrote its ledger with the ``moment_ordinal = 0`` row and
  certified nothing: a genuine finding, and the only kind of zero this report counts.

The moment counts themselves are read, never recomputed: they are what
``video_face_evidence.certify_moments`` left behind, which applies the production
selection rule (``select_moment_timestamps`` with the matcher's own gap). Nothing here
re-derives a moment from a timestamp list, so the report cannot certify a moment the
matcher would not have counted.

Everything this module returns is a count. Film and job identifiers are used to build
the counts and are not in the payload, so a report can be printed without carrying a
unit record out of the process.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Sequence

from common import face_only_analysis as face_only
from common.face_cast_auto import MIN_SUPPORT_FRAMES
from common.phash_backfill import estimate as transfer_estimate
from common.phash_backfill import history as transfer_history
from common.video_face_evidence import film_ledgers

# A film answers exactly one of these, and the first two are not the third.
ABSENT = "ledger_absent"
LEGACY = "legacy_evidence"
ZERO = "measured_zero"
ONE = "recorded_one_moment"
TWO_OR_MORE = "recorded_two_or_more_moments"
BUCKETS = (ABSENT, LEGACY, ZERO, ONE, TWO_OR_MORE)

# The buckets that hold no answer about independent moments, so a second look is the
# only way to get one - and the only ones that cost transfer to resolve.
NEEDS_A_LOOK = (ABSENT, LEGACY)

_DECISION_SUPPORT_SQL = """
    SELECT video_id, job_id, support, level, created_at
    FROM video_face_decisions
    WHERE video_id = ANY(%s)
    ORDER BY video_id, created_at DESC, job_id
    LIMIT %s
"""


def normalise_since(value: Any) -> datetime:
    """The start time as an aware datetime: the boundary between old and new rows.

    A naive stamp is read in the machine's own zone (the ledger is written with
    ``CURRENT_TIMESTAMP`` and comes back aware), so the comparison cannot silently
    shift by hours and move a legacy row into the measured bucket.
    """
    if isinstance(value, datetime):
        moment = value
    else:
        text = str(value or "").strip()
        if not text:
            raise ValueError("A start time is required to tell old evidence from measured zero")
        try:
            moment = datetime.fromisoformat(text)
        except ValueError:
            raise ValueError("The start time must be an ISO date or timestamp") from None
    if moment.tzinfo is None:
        return moment.astimezone()
    return moment


def _written_at(entry: dict[str, Any]) -> datetime | None:
    stamp = entry.get("newest_at") or entry.get("oldest_at")
    if isinstance(stamp, datetime):
        return stamp if stamp.tzinfo else stamp.astimezone()
    if isinstance(stamp, (int, float)) and not isinstance(stamp, bool):
        # The ledger arrives through ``common/db.py``, which hands every timestamp back
        # as epoch seconds, so the age of a real row is a number and not a datetime.
        # Reading it as unreadable would file every measured film as legacy and the
        # report would answer "nothing was recorded" about rows it can see.
        try:
            return datetime.fromtimestamp(float(stamp), timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None
    return None


def film_answers(entries: Sequence[dict[str, Any]], *, since: datetime) -> dict[str, dict[str, Any]]:
    """One answer per film: its newest ledger, and what that ledger can support.

    A film can hold a ledger per job (a scheduled pass and a face-only pass), so the
    newest written one is what a reviewer would be shown today; ties fall back to the
    higher run, then to the job id, so the pick does not depend on row order. An entry
    with no readable age is treated as legacy - refusing to claim gain from a row that
    cannot be placed after the start time.
    """
    answers: dict[str, dict[str, Any]] = {}
    jobs = {str(entry.get("video_id") or ""): 0 for entry in entries or ()}
    for entry in entries or ():
        video_id = str(entry.get("video_id") or "")
        if not video_id:
            continue
        jobs[video_id] += 1
        stamp = _written_at(entry)
        moments = int(entry.get("moments") or 0)
        best = answers.get(video_id)
        if best is not None and not _newer(stamp, best["_stamp"], entry, best["_entry"]):
            continue
        bucket = (LEGACY if stamp is None or stamp < since
                  else TWO_OR_MORE if moments >= MIN_SUPPORT_FRAMES
                  else ONE if moments == 1 else ZERO)
        answers[video_id] = {"bucket": bucket, "moments": moments, "_stamp": stamp,
                             "_entry": entry, "jobs": jobs[video_id],
                             "run_number": entry.get("run_number"),
                             "crop_bytes": int(entry.get("crop_bytes") or 0)}
    for answer in answers.values():
        answer["jobs"] = jobs[str(answer["_entry"].get("video_id") or "")]
    return answers


def _newer(stamp: datetime | None, best_stamp: datetime | None,
           entry: dict[str, Any], best: dict[str, Any]) -> bool:
    if (stamp is None) != (best_stamp is None):
        # The age is the only thing that tells a measurement from old evidence, so a row
        # whose age cannot be read must not displace one that can: the run number is a
        # weaker claim than a date, and losing a measured gain would be a silent one.
        return stamp is not None
    if stamp is not None and best_stamp is not None and stamp != best_stamp:
        return stamp > best_stamp
    run = int(entry.get("run_number") or 0)
    best_run = int(best.get("run_number") or 0)
    if run != best_run:
        return run > best_run
    return str(entry.get("job_id") or "") > str(best.get("job_id") or "")


def _film_buckets(answers: dict[str, dict[str, Any]], video_ids: Sequence[str]) -> dict[str, int]:
    """Unique films per bucket - the 0/1/>=2 split, with unknown kept out of zero."""
    counts = dict.fromkeys(BUCKETS, 0)
    for video_id in video_ids:
        answer = answers.get(str(video_id))
        counts[answer["bucket"] if answer else ABSENT] += 1
    return counts


def support_split(answers: dict[str, dict[str, Any]], decisions: Sequence[dict[str, Any]],
                  *, support_floor: int = MIN_SUPPORT_FRAMES) -> dict[str, int]:
    """Does the durable record back what the decision claimed it counted?

    Counted per film, against its newest decision, so the numbers sit in the same unit
    as the buckets above. ``ledger_thin`` is the divergence ``face_shadow`` logs as a
    thin ledger, and it is a post-0058 fault. ``legacy_claimed_multi`` is the population
    0058 was written for - a claim of several moments with one crop kept - and it is not
    counted as a loss, because no durable record of those moments was ever possible.
    """
    out = {"decisions": 0, "films_with_decisions": 0, "claimed_two_or_more": 0,
           "backed_by_ledger": 0, "ledger_thin": 0, "legacy_claimed_multi": 0,
           "claimed_without_ledger": 0}
    newest: dict[str, int] = {}
    seen: set[tuple[str, str]] = set()
    for row in decisions or ():
        video_id = str(row.get("video_id") or "")
        if not video_id:
            continue
        key = (video_id, str(row.get("job_id") or ""))
        if key in seen:
            continue
        seen.add(key)
        out["decisions"] += 1
        # Rows arrive newest first, so the first one per film is its current answer.
        newest.setdefault(video_id, int(row.get("support") or 0))
    out["films_with_decisions"] = len(newest)
    for video_id, claimed in newest.items():
        if claimed < int(support_floor):
            continue
        out["claimed_two_or_more"] += 1
        answer = answers.get(video_id)
        if answer is None:
            out["claimed_without_ledger"] += 1
        elif answer["bucket"] == LEGACY:
            out["legacy_claimed_multi"] += 1
        elif int(answer.get("moments") or 0) < claimed:
            out["ledger_thin"] += 1
        else:
            out["backed_by_ledger"] += 1
    return out


def transfer_cost(conn, *, films_needing_a_look: int, eligible_now: int,
                  upper_bound_bytes: int, days: int = 30) -> dict[str, Any]:
    """What a second look would cost, or an explicit statement that it cannot be said.

    Measured the way the face-only route measures it: the average of what finished jobs
    in the window actually read (``phash_backfill.history``), never a per-film guess.
    A window with no finished job is reported as unmeasurable rather than as a zero,
    and the catalog's own ``file_size_bytes`` total is kept beside it labelled for what
    it is - an upper bound the 25.12 measurement found about thirteen times too high.
    """
    past = transfer_history(conn, days=days)
    jobs = int(past.get("jobs") or 0)
    avg_bytes = past.get("avg_bytes")
    measurable = bool(jobs) and bool(avg_bytes)
    planned = max(0, int(films_needing_a_look))
    basis = (f"no finished phash job in {days} days" if not measurable
             else "no film in the cohort needs a second look" if not planned else "")
    if not measurable or not planned:
        return {"measurable": measurable, "basis": basis,
                "window_days": int(days), "jobs": jobs, "films_to_look_at": planned,
                "eligible_now": int(eligible_now), "avg_bytes": avg_bytes, "bytes": None,
                "worker_seconds": None, "budget_days": None,
                "source_bytes_upper_bound": int(upper_bound_bytes)}
    cost = transfer_estimate(planned, past)
    return {"measurable": True, "basis": str(cost.get("basis") or ""),
            "window_days": int(days), "jobs": jobs, "films_to_look_at": planned,
            "eligible_now": int(eligible_now), "avg_bytes": float(avg_bytes),
            "bytes": cost.get("bytes"), "worker_seconds": cost.get("worker_seconds"),
            "budget_days": cost.get("budget_days"), "daily_budget_bytes": cost.get("daily_budget_bytes"),
            "source_bytes_upper_bound": int(upper_bound_bytes)}


def measure(conn, *, video_ids: Sequence[str], since: Any, include_cast: bool = False,
            retry_terminal: bool = False, limit: int | None = None,
            history_days: int = 30) -> dict[str, Any]:
    """The gain for one explicit set of films, as counts only.

    ``video_ids`` is the cohort under audit - films are counted once each, however many
    jobs or decisions they have. The production gates come from the same
    ``face_only.qualify`` a real run would apply, so "eligible" here means the films the
    face-only route would actually start, not the films someone hoped for.
    """
    chosen = list(dict.fromkeys(str(value) for value in video_ids if str(value or "").strip()))
    if not chosen:
        raise ValueError("The gain report needs an explicit set of film ids")
    boundary = normalise_since(since)
    scan = max(len(chosen), 1) if limit is None else max(1, int(limit))
    facts = face_only.cohort(conn, video_ids=chosen, limit=scan, complete_only=False)
    entries = film_ledgers(conn, video_ids=chosen, limit=max(scan, 1) * 4)
    decisions = _decision_rows(conn, chosen, limit=max(scan, 1) * 4)
    known = {str(row.get("id")) for row in facts}
    answers = film_answers(entries, since=boundary)
    buckets = _film_buckets(answers, chosen)
    gate = face_only.summarise(facts, include_cast=include_cast,
                               retry_terminal=retry_terminal)
    needing = buckets[ABSENT] + buckets[LEGACY]
    return {
        "ok": True, "mode": "moments-gain", "since": boundary.isoformat(timespec="seconds"),
        "films_requested": len(chosen), "films_known": len(known & set(chosen)),
        "films_unknown_id": len([v for v in chosen if v not in known]),
        "buckets": buckets,
        "unique_films_with_two_or_more": buckets[TWO_OR_MORE],
        "films_needing_a_look": needing,
        "moment_rows": sum(int(item.get("moments") or 0) for item in entries),
        "max_moments_for_one_film": max((int(item.get("moments") or 0) for item in entries),
                                        default=0),
        "films_with_several_ledgers": sum(1 for item in answers.values()
                                          if int(item.get("jobs") or 1) > 1),
        "support": support_split(answers, decisions),
        "transfer": transfer_cost(conn, films_needing_a_look=needing,
                                  eligible_now=int(gate.get("eligible") or 0),
                                  upper_bound_bytes=int(gate.get("source_bytes_upper_bound") or 0),
                                  days=history_days),
        "eligible_now": int(gate.get("eligible") or 0),
        "skipped": gate.get("skipped"),
        "stored_moments": int(gate.get("stored_moments") or 0),
    }


def _decision_rows(conn, video_ids: list[str], *, limit: int) -> list[dict[str, Any]]:
    cursor = conn.execute(_DECISION_SUPPORT_SQL, (video_ids, max(1, int(limit))))
    columns = list(cursor.columns)
    return [dict(zip(columns, record)) for record in cursor.fetchall()]


def read_only_session(db, db_url: str | None, purpose: str = "moments-gain",
                      on_statement=None):
    """A connection the server itself declares read only, or no connection at all.

    Autocommit is switched on before the ``BEGIN`` so that the explicit read-only clause
    is the transaction PostgreSQL starts; the driver would otherwise have opened a plain
    one and the clause would only warn. The flag is then confirmed, not trusted.

    ``on_statement`` (optional) is handed the head of every statement this helper sends
    itself, so a caller can account for the whole session rather than only the reads it
    made after the connection was handed over. Same head form the statement guards use.
    """
    conn = db.connect(db_url)

    def send(sql, params=None):
        if on_statement is not None:
            on_statement(" ".join(str(sql).split())[:40].lower())
        return conn.execute(sql, params)

    try:
        conn.autocommit = True
        send(f"BEGIN READ ONLY /* {purpose} */")
        if str(send("SHOW transaction_read_only").fetchone()[0]) != "on":
            raise RuntimeError(f"The {purpose} session is not read only")
        send("SELECT set_config('statement_timeout', %s, true)", ("60s",))
        send("SELECT set_config('lock_timeout', %s, true)", ("1s",))
    except Exception:
        conn.close()
        raise
    return conn


def close_session(conn) -> None:
    """End the read-only transaction and the session; nothing can be committed here."""
    try:
        conn.execute("ROLLBACK")
    finally:
        conn.close()
