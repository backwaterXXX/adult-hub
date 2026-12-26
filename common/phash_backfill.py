"""Choose which films to fingerprint next, and say what that batch costs.

Most of the library has no cast, and recognising a performer needs a pHash: the
fingerprint finds the scene in StashDB, and the frames taken from the same
download feed the face matcher. pHash work is therefore the gate to everything
else, but each job downloads part of a film, so it is spent from the Telegram
budget and paced by the worker.

This module answers the two questions a person needs before starting a batch:
which films are worth fingerprinting next, and what the batch will cost in
transfer and in worker time. It never guesses: the estimates come from what past
jobs actually read and how long they actually took.

On request only, the plan can also pull forward films whose *existing* cover the
offline detector already found a usable face on. That is an ordering hint about
which backlog film is likeliest to pay off, never a statement about who appears
in the image, and it is switched off by default.

Films an active duplicate decision hides under a keeper of identical material are left
out before the batch size is applied: the catalog answers for them with another row, so a
fingerprint of one is transfer spent on a film no viewer can reach. The verdict is
``common.material_relation``'s and never this module's, and a near match, another cut, a
clip or an undone decision leaves the film in the backlog.
"""

from __future__ import annotations

import os
from typing import Any

PHASH_ALGORITHM_VERSION = "stash-phash-689a6b400625d6da2afb58a7f908c88bcdb6f8ab-v2"
PHASH_DECODER_PROFILE = "resolver-ffmpeg-stash-v2"
# Behind anything a person asked for (duplicate-likelihood work sits at 0/100) and
# behind the approved cover wave (150/170), ahead of the unranked backlog.
BACKFILL_PRIORITY = 200
# A cover that already carries a face big enough to measure is a reason to look at
# the film earlier inside the background band, and nothing else: it says nothing
# about who is in the picture, so it never outranks real evidence or a person.
USEFUL_COVER_PRIORITY = 180
DEFAULT_DAILY_BYTE_BUDGET = 30_000_000_000

ORDERS = ("popularity", "duration", "size", "id")

_ORDER_SQL = {
    "popularity": "favourites DESC, views DESC, v.duration DESC, v.id",
    "duration": "v.duration DESC, v.id",
    "size": "v.file_size_bytes DESC NULLS LAST, v.id",
    "id": "v.id",
}

# Films a person is waiting on first, then the largest (best quality) ones; every
# candidate lacks a trusted fingerprint of the current generator and has no job
# already in flight.
CANDIDATE_SQL = """
    SELECT v.id, v.title, v.duration, v.channel_name, v.file_size_bytes,
           coalesce(f.favourites, 0) AS favourites, coalesce(w.views, 0) AS views
    FROM videos v
    LEFT JOIN (SELECT video_id, count(*) AS favourites
                 FROM client_user_favorites GROUP BY video_id) f ON f.video_id = v.id
    LEFT JOIN (SELECT video_id, count(*) AS views
                 FROM client_user_watch_progress GROUP BY video_id) w ON w.video_id = v.id
    WHERE v.provider = 'telegram'
      AND coalesce(v.duration, 0) > 0
      AND (%s OR v.performers IS NULL OR jsonb_array_length(v.performers) = 0)
      AND NOT EXISTS (
            SELECT 1 FROM video_phash_provenance p
             WHERE p.video_id = v.id AND p.generator_version = %s)
      AND NOT EXISTS (
            SELECT 1 FROM video_phash_jobs j
             WHERE j.video_id = v.id AND j.state IN ('queued', 'processing'))
"""

# Appended only when there is something to exclude. Films an active duplicate decision
# hides under a keeper of identical material are not backlog: the catalog already answers
# for them, and every byte spent on one is spent on a film no viewer can reach. The set
# comes from ``common.material_relation``, never from this predicate.
DUPLICATE_LOSER_CLAUSE = "      AND NOT (v.id = ANY(%s))\n"


def duplicate_loser_ids(conn) -> list[str]:
    """The films an active decision hides under provably identical material."""
    from common import material_relation

    return sorted(material_relation.confirmed_duplicate_loser_ids(conn))

HISTORY_SQL = """
    SELECT count(*) AS jobs,
           coalesce(avg(bytes_read), 0) AS avg_bytes,
           coalesce(avg(processing_duration_ms), 0) AS avg_ms
    FROM video_phash_jobs
    WHERE job_kind = 'phash' AND state = 'done'
      AND finished_at >= now() - make_interval(days => %s)
"""


def daily_budget() -> int:
    """The configured daily transfer budget, in bytes."""
    try:
        limit = int(os.environ.get("TELEGRAM_FINGERPRINT_DAILY_BYTE_BUDGET",
                                   str(DEFAULT_DAILY_BYTE_BUDGET)))
    except (TypeError, ValueError):
        return DEFAULT_DAILY_BYTE_BUDGET
    return limit if limit > 0 else DEFAULT_DAILY_BYTE_BUDGET


def candidates(conn, *, limit: int = 50, order: str = "popularity",
               include_with_cast: bool = False,
               skip_confirmed_duplicates: bool = True,
               confirmed_duplicates: list[str] | None = None) -> list[dict[str, Any]]:
    """The next films to fingerprint, in the order they should be queued.

    ``skip_confirmed_duplicates`` removes the already-hidden half of the backlog before
    ``LIMIT``, so a batch of twenty is twenty films a viewer can still reach rather than
    twenty minus whatever a dedup pass retired. Pass ``confirmed_duplicates`` to reuse one
    read across several selections; pass the flag as false to plan the whole backlog
    including its duplicate losers.
    """
    if order not in _ORDER_SQL:
        raise ValueError(f"Unsupported order: {order}")
    if confirmed_duplicates is None and skip_confirmed_duplicates:
        confirmed_duplicates = duplicate_loser_ids(conn)
    excluded = sorted({str(value) for value in (confirmed_duplicates or [])}) \
        if skip_confirmed_duplicates else []
    sql = CANDIDATE_SQL
    params: list[Any] = [bool(include_with_cast),
                         PHASH_ALGORITHM_VERSION + ":" + PHASH_DECODER_PROFILE]
    if excluded:
        sql += DUPLICATE_LOSER_CLAUSE
        params.append(excluded)
    sql += " ORDER BY " + _ORDER_SQL[order] + " LIMIT %s"
    params.append(max(1, min(int(limit), 5000)))
    rows = conn.execute(sql, tuple(params)).fetchall()
    return [{"video_id": row[0], "title": row[1], "duration": int(row[2] or 0),
             "channel_name": row[3], "file_size_bytes": row[4],
             "favourites": int(row[5] or 0), "views": int(row[6] or 0)} for row in rows]


HINT_DROP_REASONS = (
    "film_missing", "cast_present", "cover_missing", "cover_ambiguous", "cover_drift",
)

# One read answers both questions the hint needs: is the film still cast-free by
# the planner's own definition, and is the cover the ranking measured still the one
# the catalog declares. ``synced_files`` has no unique video row, so the digests are
# collected as a set and more than one is treated as unconfirmed, never guessed at.
COVER_CONFIRM_SQL = """
    SELECT v.id,
           coalesce(jsonb_array_length(v.performers), 0) > 0 AS has_cast,
           s.digests
    FROM videos v
    LEFT JOIN (
        SELECT video_id, array_agg(DISTINCT left(artwork_sha256, 12)) AS digests
        FROM synced_files
        WHERE coalesce(artwork_sha256, '') <> ''
        GROUP BY video_id
    ) s ON s.video_id = v.id
    WHERE v.id = ANY(%s)
"""


def cover_confirmations(conn, video_ids: list[str]) -> dict[str, dict[str, Any]]:
    """Live, per-film: whether the cast is still empty and what cover digest is declared."""
    if not video_ids:
        return {}
    confirmed: dict[str, dict[str, Any]] = {}
    for row in conn.execute(COVER_CONFIRM_SQL, (list(video_ids),)).fetchall():
        digests = tuple(sorted(str(digest) for digest in (row[2] or ())))
        confirmed[str(row[0])] = {"has_cast": bool(row[1]), "digests": digests}
    return confirmed


def hint_drop_reason(video_id: str, hint: dict[str, Any],
                     confirmed: dict[str, dict[str, Any]]) -> str:
    """Why this film does not get the hint today, or "" when it does."""
    facts = confirmed.get(video_id)
    if facts is None:
        return "film_missing"
    if facts["has_cast"]:
        return "cast_present"
    if not facts["digests"]:
        return "cover_missing"
    if len(facts["digests"]) > 1:
        return "cover_ambiguous"
    if facts["digests"][0] != hint.get("image_ref"):
        return "cover_drift"
    return ""


def _hint_sort_key(film: dict[str, Any]) -> tuple:
    """The 960 band first, then the bigger measured face, then the film id as tie-break."""
    return (0 if film.get("cover_band") == "ge_960" else 1,
            -int(film.get("cover_face_px") or 0),
            str(film["video_id"]))


def apply_cover_hint(chosen: list[dict[str, Any]], hints: dict[str, dict[str, Any]],
                     *, confirmed: dict[str, dict[str, Any]]) -> tuple[list, dict[str, Any]]:
    """Reorder a plan so a usable cover goes first, and say what could not be confirmed.

    ``confirmed`` is the live answer for these films - cast and served cover - and it
    is not optional: a snapshot alone never moves the queue. Films with no hint keep
    their relative order exactly, so the base ``order`` still decides everything about
    the backlog; only the hinted slice moves, and it moves into a queue priority that
    stays behind every request a person made.
    """
    stats: dict[str, Any] = {"ranking_films": len(hints or {}), "planned": len(chosen),
                             "hinted": 0, "priority": USEFUL_COVER_PRIORITY}
    stats.update(dict.fromkeys(HINT_DROP_REASONS, 0))
    hinted, plain = [], []
    for original in chosen:
        film = dict(original)
        hint = (hints or {}).get(str(film["video_id"]))
        if hint is None:
            film["cover_useful"] = False
            plain.append(film)
            continue
        reason = hint_drop_reason(str(film["video_id"]), hint, confirmed)
        if reason:
            film["cover_useful"] = False
            stats[reason] += 1
            plain.append(film)
            continue
        film.update({"cover_useful": True, "priority": USEFUL_COVER_PRIORITY,
                     "cover_band": hint.get("band") or "",
                     "cover_face_px": int(hint.get("largest_face_side_px") or 0)})
        stats["hinted"] += 1
        hinted.append(film)
    hinted.sort(key=_hint_sort_key)
    stats["unhinted"] = len(plain)
    return hinted + plain, stats


def history(conn, *, days: int = 30) -> dict[str, Any]:
    """What recent finished jobs actually cost, so a plan is not a guess."""
    row = conn.execute(HISTORY_SQL, (max(1, min(int(days), 3650)),)).fetchone()
    jobs = int(row[0] or 0) if row else 0
    avg_bytes = float(row[1] or 0) if row else 0.0
    avg_ms = float(row[2] or 0) if row else 0.0
    return {"window_days": int(days), "jobs": jobs,
            "avg_bytes": None if not jobs else avg_bytes,
            "avg_seconds": None if not jobs else avg_ms / 1000.0}


def estimate(planned: int, past: dict[str, Any], *, budget: int | None = None) -> dict:
    """Transfer and worker time a batch of ``planned`` films implies."""
    budget = daily_budget() if budget is None else max(1, int(budget))
    avg_bytes = past.get("avg_bytes")
    avg_seconds = past.get("avg_seconds")
    if not planned or not avg_bytes:
        return {"films": int(planned), "bytes": None, "budget_days": None,
                "worker_seconds": None, "daily_budget_bytes": budget,
                "basis": "no finished job to measure yet"}
    total = int(avg_bytes * planned)
    return {"films": int(planned), "bytes": total,
            "budget_days": round(total / budget, 2),
            "worker_seconds": None if not avg_seconds else int(avg_seconds * planned),
            "daily_budget_bytes": budget,
            "basis": f"{past['jobs']} finished jobs in the last {past['window_days']} days"}


def plan(conn, *, limit: int = 50, order: str = "popularity",
         include_with_cast: bool = False, days: int = 30,
         prefer_useful_cover: bool = False,
         cover_hints: dict[str, dict[str, Any]] | None = None,
         skip_confirmed_duplicates: bool = True) -> dict[str, Any]:
    """One answer: the films to queue and what queueing them costs.

    ``prefer_useful_cover`` is the only departure from the plain ``order``: films the
    private cover scan measured a usable face on are pulled forward inside the
    background band. It is off by default, changes no gate, and buys nothing on its
    own - a hint about sequence, never a claim about a person.

    The plan also says what it declined: ``duplicate_losers_known`` is every film the
    catalog hides under an identical keeper, and ``duplicate_losers_in_window`` is how
    many of them this batch would have spent transfer on had they not been skipped.
    """
    confirmed = duplicate_loser_ids(conn) if skip_confirmed_duplicates else []
    chosen = candidates(conn, limit=limit, order=order, include_with_cast=include_with_cast,
                        skip_confirmed_duplicates=skip_confirmed_duplicates,
                        confirmed_duplicates=confirmed)
    past = history(conn, days=days)
    hint: dict[str, Any] = {"requested": bool(prefer_useful_cover), "applied": False,
                            "priority": USEFUL_COVER_PRIORITY,
                            "backfill_priority": BACKFILL_PRIORITY}
    if prefer_useful_cover:
        if not cover_hints:
            hint["reason"] = "no_ranking_supplied"
        else:
            chosen, stats = apply_cover_hint(
                chosen, cover_hints,
                confirmed=cover_confirmations(conn, [film["video_id"] for film in chosen]))
            hint.update(stats)
            hint["applied"] = True
    skipped = 0
    if confirmed:
        # One unfiltered pass over the same window is what turns "we skip some" into a
        # number: it is the transfer this run does not pay.
        window = candidates(conn, limit=limit, order=order,
                            include_with_cast=include_with_cast,
                            skip_confirmed_duplicates=False)
        marked = set(confirmed)
        skipped = sum(1 for film in window if str(film["video_id"]) in marked)
    return {"order": order, "films": len(chosen), "candidates": chosen,
            "history": past, "estimate": estimate(len(chosen), past), "hint": hint,
            "duplicate_losers_known": len(confirmed),
            "duplicate_losers_in_window": skipped}


def enqueue(db_url: str | None, chosen: list[dict[str, Any]], *,
            algorithm_version: str = PHASH_ALGORITHM_VERSION,
            decoder_profile: str = PHASH_DECODER_PROFILE, user_id: str = "backfill",
            priority: int = BACKFILL_PRIORITY) -> dict[str, Any]:
    """Queue the chosen films; each one keeps its own transaction and outcome.

    A film the planner ranked carries its own ``priority``; anything else keeps the
    batch default, so a plan that hinted some films still queues the rest normally.
    """
    from common import phash_jobs

    queued, existing, failed = [], [], []
    for film in chosen:
        try:
            result = phash_jobs.enqueue(
                db_url, video_id=film["video_id"],
                duration_us=int(film["duration"]) * 1_000_000,
                algorithm_version=algorithm_version, decoder_profile=decoder_profile,
                user_id=user_id, priority=int(film.get("priority", priority)))
        except Exception as exc:  # a single film must not end the batch
            failed.append({"video_id": film["video_id"], "error": type(exc).__name__})
            continue
        outcome = str(result.get("outcome") or "")
        if outcome == "queued":
            queued.append({"video_id": film["video_id"], "outcome": outcome,
                           "priority": int(film.get("priority", priority))})
        else:
            # existing: already in flight, terminal: nothing left to do,
            # not_found: no such film. None of them is a queued job, and
            # reporting them as one would make a plan look successful.
            existing.append({"video_id": film["video_id"], "outcome": outcome})
    return {"queued": len(queued), "existing": existing, "failed": failed,
            "queued_films": queued}
